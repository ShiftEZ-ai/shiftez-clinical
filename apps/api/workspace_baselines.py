"""Immutable department-input baselines and auditable three-way refreshes."""
from collections import OrderedDict
from copy import deepcopy
import json
import uuid

from pydantic import Field, ValidationError
from sqlalchemy import func, select, true
from sqlalchemy.orm import defer, object_session

from . import models as m
from .errors import require
from .serialization import generation_defaults_record, json_value, record
from .settings import Settings
from .snapshots import snapshot_hash, snapshot_inputs, snapshot_input_specs
from packages.contracts import schemas as s
from packages.domain.generation_scope import selected_session_ids


BASELINE_SCHEMA_VERSION = 1
SOURCE_NAMES = ("people", "duties", "calendars", "rules", "score", "auto", "receipts", "display")
GENERATION_MANIFEST_VERSION = 1
SOURCE_DEPENDENCIES = {
    "people": (),
    "duties": (),
    "calendars": (),
    "rules": ("people", "duties", "calendars"),
    "score": ("rules", "people"),
    "auto": ("rules", "score", "people", "duties", "calendars"),
    "receipts": (),
    "display": (),
}
SOURCE_KEYS = {
    "people": {"people", "memberships", "eligibilities", "grants", "rotations", "programme_memberships", "mentorships"},
    "duties": {"types", "services", "locations", "location_types", "categories", "capabilities", "resource_pools", "recurring_series"},
    "calendars": {"operating_calendars", "closures", "date_sets", "programmes", "rotation_types", "cohorts", "tags", "tag_members"},
    "rules": {"policies", "exceptions", "scheduling_facts", "type_lead_ownership", "policy_seed_lines", "source_bindings", "catalogue_conversions"},
    "score": {"departments"},
    "auto": {"departments"},
    "receipts": set(),
    "display": {"departments"},
}
# S4 owns these settings; every other Department model column follows live.
DEPARTMENT_SETTING_FIELDS = {
    "score": ["generation_defaults"],
    "auto": ["generation_defaults"],
    "display": ["display_settings"],
}
CAPTURED_GENERATION_STATES = frozenset({"draft", "submitted", "approved"})
ALWAYS_KEYS = {"organisation", "departments", "department_ids"}
LIVE_SAFETY_KINDS = frozenset(s.NEVER_OVERRIDDEN)
ZERO_LIMIT_KINDS = frozenset({"max_duties", "max_hours", "max_consecutive_days", "max_consecutive_weekends", "block_quota"})
LIVE_QUALIFICATION_KEYS = ("memberships", "eligibilities", "grants", "rotations", "programme_memberships", "mentorships")
LIVE_QUALIFICATION_DEFINITIONS = ("programmes", "rotation_types", "cohorts", "tags", "tag_members", "capabilities", "categories")
LIVE_OPERATIONAL_KEYS = ("operating_calendars", "closures", "date_sets", "resource_pools")
LIVE_OVERLAY_KEYS = LIVE_QUALIFICATION_KEYS + LIVE_QUALIFICATION_DEFINITIONS + LIVE_OPERATIONAL_KEYS
# Governed/listed rules stay captured; keyed Effective catalogues follow live validity.
LIVE_VALIDITY_FIELDS = tuple(m.Effective.__annotations__)
LIVE_VALIDITY_SOURCES = {key: cls for key, cls, _category, _scope, shape, _excluded in snapshot_input_specs()
                         if shape == "keyed" and issubclass(cls, m.Effective) and key not in LIVE_OVERLAY_KEYS}


def _rule_shape(policy, kind):
    """Return an obligation shape with numeric values removed for comparison."""
    definition = deepcopy(policy.get("definition") or {})
    rule = definition.get("rule") or {}
    if kind == "catalogue":
        lines = []
        for line in rule.get("lines") or []:
            line = deepcopy(line)
            line["numbers"] = {key: {k: value for k, value in number.items() if k != "value"}
                                for key, number in (line.get("numbers") or {}).items()}
            lines.append(line)
        rule["lines"] = sorted(lines, key=lambda line: line.get("id", ""))
    else:
        for field in s.SAFETY_STRICTNESS.get(kind, {}):
            rule.pop(field, None)
    definition["rule"] = rule
    return definition


def _distinct_live_policy(policy):
    """Give a differently scoped live obligation its own transient evaluation id."""
    payload = json.dumps(policy.get("definition") or {}, sort_keys=True, default=str, separators=(",", ":"))
    ident = str(uuid.uuid5(uuid.NAMESPACE_URL,
                           f"fmuc:live-safety:{policy.get('id')}:{policy.get('revision')}:{payload}"))
    return {**deepcopy(policy), "id": ident, "_source_policy_id": policy.get("id")}


def _ceiling(rule):
    kind = rule.get("kind")
    if kind == "block_quota":
        return {"maximum": rule.get("amount"), "range": rule.get("maximum_amount")}.get(rule.get("comparison"))
    if kind in ZERO_LIMIT_KINDS:
        return rule.get("hours" if kind == "max_hours" else "maximum")
    return None


def _with_catalogue_numbers(line, numbers):
    projected = {**deepcopy(line), "numbers": deepcopy(numbers)}
    if "source_bindings" in projected:
        projected["source_bindings"] = {key: value for key, value in projected["source_bindings"].items()
                                         if key in numbers}
    return projected


def _indexed_catalogue_lines(lines):
    return [line if source_index == index else {**line, "_source_index": line.get("_source_index", source_index)}
            for index, (source_index, line) in enumerate(lines)]


def _legacy_projection_scope(projected, original, indexes):
    """Keep the original identities and selectors when part of a legacy template is projected."""
    definition = projected["definition"]
    if definition["rule"]["kind"] == "block_quota":
        projected["_quota_line_indices"] = indexes
        if len(indexes) < len(original):
            projected["_quota_template_people"] = sorted({line["person_id"] for line in original if line.get("person_id")})
    elif not definition.get("listed_only") and len(indexes) < len(original):
        kept = set(indexes)
        projected["_legacy_shadow_rows"] = [
            *projected.get("_legacy_shadow_rows", []),
            *[{key: line[key] for key in ("person_id", "starts_on", "ends_on") if key in line}
              for index, line in enumerate(original) if index not in kept and line.get("person_id")],
        ]
    return projected


def _zero_limit_policy(policy):
    """Return the mandatory at-most-zero part of a policy, if it has one."""
    definition = policy.get("definition") or {}
    if definition.get("overrides"):
        definition = {**definition, "overrides": []}
    rule = definition.get("rule") or {}
    if rule.get("kind") != "catalogue":
        if definition.get("severity") != "mandatory" or rule.get("kind") not in ZERO_LIMIT_KINDS:
            return None
        default_zero = _ceiling(rule) == 0
        lines = definition.get("per_person") or []
        if not lines:
            return deepcopy({**policy, "definition": definition}) if default_zero and not definition.get("listed_only") else None
        field = s.line_field(definition)
        zeros = [(index, line) for index, line in enumerate(lines)
                 if _ceiling(s.line_rule(rule, line, field)) == 0]
        listed = definition.get("listed_only") or not default_zero
        if not zeros and listed:
            return None
        projected = {**deepcopy(policy), "definition": {
            **deepcopy(definition), "per_person": [deepcopy(line) for _, line in zeros], "listed_only": listed}}
        return _legacy_projection_scope(projected, lines, [index for index, _ in zeros])

    from packages.contracts.rule_catalogue import catalogue_entry, slot_for_number
    entry = catalogue_entry(rule.get("id"), rule.get("catalogue_version", 1))
    if not entry or "max" not in entry["numbers"] or not rule.get("on", True):
        return None
    source = rule.get("lines") or []
    delegated = set(policy.get("_live_zero_line_ids", ()))
    zeros = {}
    for index, line in enumerate(source):
        numbers = line.get("numbers") or {}
        maximum = numbers.get("max") or {}
        level = maximum.get("level", "mandatory")
        if line["id"] in delegated or maximum.get("value") != 0 or level not in ("mandatory", None):
            continue
        slot = slot_for_number(entry, "max", rule, line, numbers)
        if slot["kind"] not in ZERO_LIMIT_KINDS or slot["advisory"]:
            continue
        zeros[index] = _project_maximum(entry, rule, line)
    if not zeros:
        return None
    # Resolve precedence after tag expansion, with positive maxima and level donors still available.
    for index, line in enumerate(source):
        if index not in zeros and "max" in (line.get("numbers") or {}):
            zeros[index] = {**_project_maximum(entry, rule, line), "_source_default_only": True}
    return {**deepcopy(policy), "_zero_max_projection": True, "definition": {**deepcopy(definition),
        "rule": {**deepcopy(rule), "lines": _indexed_catalogue_lines(sorted(zeros.items()))}}}


def _project_maximum(entry, rule, line):
    from packages.contracts.rule_catalogue import slot_for_number

    kind = slot_for_number(entry, "max", rule, line, line["numbers"])["kind"]
    projected = _with_catalogue_numbers(line, {"max": line["numbers"]["max"]})
    # A removed minimum or target can otherwise change which measure the maximum counts.
    if slot_for_number(entry, "max", rule, projected, projected["numbers"])["kind"] != kind:
        projected.setdefault("settings", {}).setdefault(kind, {})
    return projected


def _without_zero_limit(policy, covered_by):
    """Remove only frozen zeros whose complete scope is also zero live."""
    definition = policy.get("definition") or {}
    rule = definition.get("rule") or {}

    def scope(row, *, omit_person_lines=False):
        value = {key: value for key, value in (row.get("definition") or {}).items()
                 if key not in {"merged_ids", "replaces_id"}}
        if omit_person_lines:
            value.pop("per_person", None)
        return {**{key: row.get(key) for key in ("department_id", "starts_on", "ends_on")},
                "definition": {**value, "rule": {key: value for key, value in
                    (value.get("rule") or {}).items() if key != "lines"}}}

    # Equality proves coverage without guessing containment of condition trees.
    captured_default = (rule.get("kind") != "catalogue" and _ceiling(rule) == 0
                        and not definition.get("per_person") and not definition.get("listed_only"))
    if scope(policy, omit_person_lines=captured_default) != scope(covered_by, omit_person_lines=captured_default):
        return deepcopy(policy)
    if rule.get("kind") != "catalogue":
        field = s.line_field(definition)
        original = definition.get("per_person") or []
        lines = [(index, line) for index, line in enumerate(original)
                 if _ceiling(s.line_rule(rule, line, field)) != 0]
        listed = definition.get("listed_only", False) or _ceiling(rule) == 0
        if listed and not lines:
            return None
        retained = {**policy, "definition": {
            **definition, "per_person": [line for _, line in lines], "listed_only": listed}}
        return (_legacy_projection_scope(retained, original, [index for index, _ in lines])
                if len(lines) < len(original) else retained)
    live_lines = {line.get("id"): line for line in
                  ((covered_by.get("definition") or {}).get("rule") or {}).get("lines") or []}
    lines = []
    for index, line in enumerate(rule.get("lines") or []):
        live = live_lines.get(line.get("id")) or {}
        covered = ({key: value for key, value in line.items() if key != "numbers"} ==
                   {key: value for key, value in live.items() if key != "numbers"}
                   and (live.get("numbers") or {}).get("max", {}).get("value") == 0
                   and (live.get("numbers") or {}).get("max", {}).get("level", "mandatory") == "mandatory")
        numbers = {key: deepcopy(number) for key, number in (line.get("numbers") or {}).items()
                   if not (covered and key == "max" and number.get("value") == 0 and
                           number.get("level", "mandatory") == "mandatory")}
        if numbers:
            lines.append((index, _with_catalogue_numbers(line, numbers)))
    if not lines:
        return None
    return {**deepcopy(policy), "definition": {**deepcopy(definition),
        "rule": {**deepcopy(rule), "lines": _indexed_catalogue_lines(lines)}}}


def _without_projected_catalogue_zeros(policy, zero):
    # Keep line definitions for specificity and inherited strengths. Only the zero projection emits these caps.
    zero_lines = {line["id"] for line in zero["definition"]["rule"]["lines"] if not line.get("_source_default_only")}
    if all(line["id"] in zero_lines and set(line["numbers"]) == {"max"}
           and line["numbers"]["max"].get("level", "mandatory") == "mandatory"
           for line in policy["definition"]["rule"]["lines"]):
        return None
    return {**policy, "_live_zero_line_ids": sorted(zero_lines)}


def _mandatory_recheck_policy(policy):
    zero = _zero_limit_policy(policy)
    if zero is None:
        return policy
    projected = (_without_projected_catalogue_zeros(policy, zero) if policy["definition"]["rule"]["kind"] == "catalogue"
                 else _without_zero_limit(policy, policy))
    # A partial live rule is additive. The captured definitions own any replacement.
    if projected is not None and projected["definition"].get("overrides"):
        projected = {**projected, "definition": {**projected["definition"], "overrides": []}}
    return projected


def _overlay_zero_limits(frozen, current, safety_ids=()):
    """Overlay live zero ceilings without relaxing frozen draft obligations."""
    # shortcut: a captured zero is suppressed only when its projection or legacy scope equals live, else it binds twice (stricter, never looser); fold into one overlay after v0.1.0 (#1006)
    def newest(rows):
        result = {}
        for row in sorted(rows, key=lambda item: (item.get("revision", 0),
                                                   str(item.get("approved_at") or ""),
                                                   str(item.get("created_at") or ""),
                                                   str(item.get("id") or ""))):
            result[row.get("id")] = row
        return result

    def obligation(row):
        definition = {key: value for key, value in row["definition"].items()
                      if key not in {"merged_ids", "replaces_id"}}
        rule = definition["rule"]
        if rule.get("kind") == "catalogue":
            lines = []
            for line in rule.get("lines", ()):
                line = {key: value for key, value in line.items() if key != "_source_index"}
                if line.get("_source_default_only"):
                    line["numbers"] = {
                        name: {key: value for key, value in number.items() if key != "value"}
                        for name, number in line["numbers"].items()
                    }
                lines.append(line)
            definition = {**definition, "rule": {**rule, "lines": lines}}
        return (row.get("department_id"), row.get("starts_on"), row.get("ends_on"), definition)

    current_by_id = newest(current)
    live_zeros = {key: zero for key, policy in current_by_id.items()
                  if policy.get("status") == "active" and policy.get("active", True)
                  and (zero := _zero_limit_policy(policy)) is not None}

    def predecessors(row):
        definition = row["definition"]
        return [*(definition.get("merged_ids") or ()), definition.get("replaces_id")]

    successors = {}
    for ident in live_zeros:
        row = current_by_id[ident]
        rule = row["definition"]["rule"]
        if rule.get("kind") != "catalogue" or not row.get("approved_by"):
            continue
        # Approved catalogue edits create new IDs. Only follow retired versions of the same entry.
        seen, pending = {ident}, predecessors(row)
        while pending:
            previous = pending.pop()
            if previous in seen:
                continue
            seen.add(previous)
            old = current_by_id.get(previous)
            if not old or old.get("status") != "retired" or old.get("department_id") != row.get("department_id"):
                continue
            old_rule = old["definition"]["rule"]
            if old_rule.get("kind") == "catalogue" and old_rule.get("id") == rule.get("id"):
                successors.setdefault(previous, set()).add(ident)
                pending.extend(predecessors(old))

    out = []
    for policy in frozen:
        source_id = policy.get("_source_policy_id", policy.get("id"))
        candidates = successors.get(source_id, ())
        live_id = next(iter(candidates)) if source_id not in live_zeros and len(candidates) == 1 else source_id
        live_zero = live_zeros.get(live_id)
        if live_zero is None or (saved_zero := _zero_limit_policy(policy)) is None:
            out.append(policy)
            continue
        zero_lines = saved_zero["definition"]["rule"].get("lines", ())
        inherits_level = any(line["numbers"]["max"].get("level", "mandatory") is None for line in zero_lines)
        if inherits_level or policy.get("id") in safety_ids or s.safety_rule(policy.get("definition") or {}):
            # Inherited and mixed-safety lines require equivalent zero projections before suppressing a copy.
            same_zero = obligation(saved_zero) == obligation(live_zero)
            retained = _without_projected_catalogue_zeros(policy, saved_zero) if same_zero else policy
        else:
            retained = _without_zero_limit(policy, current_by_id[live_id])
        if retained is not None:
            out.append(retained)
    retained_ids = {policy.get("id") for policy in out}
    for source_id, zero in live_zeros.items():
        zero.update(_live_zero=True, _source_policy_id=source_id)
        out.append(_distinct_live_policy(zero) if source_id in retained_ids else zero)
    return out


def _strict_value(kind, field, left, right):
    if not isinstance(left, (int, float)):
        return right
    if not isinstance(right, (int, float)):
        return left
    direction = s.safety_merge_policy(kind, field)
    if direction == "max":
        return max(left, right)
    if direction == "min":
        return min(left, right)
    raise ValueError(f"Cannot numerically merge safety slot {kind}.{field}")


def _strictest_policy(frozen, live, kind, *, include_mandatory=False):
    """Resolve one live safety revision without losing a differently scoped obligation."""
    frozen_active = frozen.get("status") == "active" and frozen.get("active", True)
    live_active = live.get("status") == "active" and live.get("active", True)
    # A proposed/retired baseline row contributes no obligation.  Once the
    # same live revision is active it must be the row downstream consumers see.
    if live_active and not frozen_active:
        return [deepcopy(live)]
    if frozen_active and not live_active:
        return [deepcopy(frozen)]
    if kind in s.SAFETY_KEEP_BOTH:
        return [frozen, _distinct_live_policy(live)]
    if kind == "team_lead_requirement":
        merged = deepcopy(live)
        merged["id"] = frozen.get("id", merged.get("id"))
        frozen_lines = ((frozen.get("definition") or {}).get("rule") or {}).get("lines") or []
        lines = ((merged.get("definition") or {}).get("rule") or {}).get("lines") or []

        def place_key(line):
            # Leadership qualification subjects are deliberately excluded: the
            # live line supplies WHO, while this key identifies the required place.
            return line.get("where"), line.get("settings") or {}

        for line in lines:
            match = next((old for old in frozen_lines if place_key(old) == place_key(line)), None)
            if not match:
                continue
            for key in ("min", "max"):
                old_number = (match.get("numbers") or {}).get(key) or {}
                new_number = (line.get("numbers") or {}).get(key) or {}
                if "value" in old_number and "value" in new_number:
                    line.setdefault("numbers", {}).setdefault(key, {})["value"] = _strict_value(
                        "team_lead_requirement", "minimum" if key == "min" else "maximum",
                        old_number.get("value"), new_number.get("value"))
            old_settings = (match.get("settings") or {}).get("team_lead_requirement") or {}
            new_settings = line.setdefault("settings", {}).setdefault("team_lead_requirement", {})
            if old_settings.get("continuity") == "continuous" or new_settings.get("continuity") == "continuous":
                new_settings["continuity"] = "continuous"
            if old_settings.get("count_scope") == "concurrent_duties" or new_settings.get("count_scope") == "concurrent_duties":
                new_settings["count_scope"] = "concurrent_duties"
            numbers = line.get("numbers") or {}
            minimum = (numbers.get("min") or {}).get("value")
            maximum = (numbers.get("max") or {}).get("value")
            if isinstance(minimum, (int, float)) and isinstance(maximum, (int, float)) and maximum < minimum:
                numbers.setdefault("max", {})["value"] = minimum
        return [merged]

    if _rule_shape(frozen, kind) != _rule_shape(live, kind):
        return [frozen, _distinct_live_policy(live)]

    if kind == "catalogue":
        from packages.contracts.rule_catalogue import catalogue_entry, safety_slot_policy

        merged = deepcopy(frozen)
        frozen_rule = (merged.get("definition") or {}).get("rule") or {}
        live_rule = (live.get("definition") or {}).get("rule") or {}
        entry = catalogue_entry(live_rule.get("id"), live_rule.get("catalogue_version", 1)) or {}
        if include_mandatory and entry:
            prior = {line["id"]: line.get("numbers") or {} for line in frozen_rule.get("lines") or []}
            changed = {(line.get("_source_identity", line["id"]), key) for line in live_rule.get("lines") or []
                       for key, number in (line.get("numbers") or {}).items()
                       if prior[line["id"]][key].get("value") != number.get("value")}
            if changed:
                from packages.domain.rule_lines import expand

                for copy in expand(live, outrank=False):
                    definition, template = copy["definition"], copy["template_line"]
                    if (definition["severity"] == "mandatory" and definition["rule"]["kind"] not in LIVE_SAFETY_KINDS
                            and any((template["id"], key) in changed for key in template["slot"].split("+"))):
                        return [frozen, _distinct_live_policy({**live, "_live_mandatory_recheck": True})]

        def line_key(line):
            return (line.get("where"), line.get("who"), tuple(line.get("weekdays") or ()),
                    line.get("start_time"), line.get("end_time"), line.get("settings") or {},
                    line.get("starts_on"), line.get("ends_on"), line.get("calendar_entry_id"))

        def safety_number(rule, line, key):
            try:
                return safety_slot_policy(entry, key, rule, line)
            except (KeyError, TypeError):
                return False

        frozen_lines = frozen_rule.get("lines") or []
        for live_line in live_rule.get("lines") or []:
            match = next((line for line in frozen_lines if line_key(line) == line_key(live_line)), None)
            if match is None:
                continue
            for key, number in (live_line.get("numbers") or {}).items():
                policy = safety_number(live_rule, live_line, key)
                if not policy or policy[0] not in LIVE_SAFETY_KINDS:
                    continue
                slot_kind, slot_field, direction = policy
                if direction == "keep_both":
                    return [frozen, _distinct_live_policy(live)]
                old = (match.get("numbers") or {}).get(key)
                if old is None:
                    match.setdefault("numbers", {})[key] = deepcopy(number)
                elif "value" in old and "value" in number:
                    old["value"] = _strict_value(slot_kind, slot_field, old.get("value"), number.get("value"))
        return [merged]

    rule = (frozen.get("definition") or {}).get("rule") or {}
    live_rule = (live.get("definition") or {}).get("rule") or {}
    merged = deepcopy(frozen)
    merged_rule = merged.setdefault("definition", {}).setdefault("rule", {})
    for field in s.SAFETY_STRICTNESS.get(kind, {}):
        if field in live_rule and field in merged_rule:
            merged_rule[field] = _strict_value(kind, field, merged_rule[field], live_rule[field])
    return [merged]


def _catalogue_destination_at_least_as_strict(source, destination):
    """Return whether a catalogue destination preserves every source safety obligation."""
    from packages.domain.conditions import active_rules

    def shape(policy, kind):
        definition = deepcopy(policy.get("definition") or {})
        definition.pop("merged_ids", None)
        definition.pop("replaces_id", None)
        rule = definition.get("rule") or {}
        for field in s.SAFETY_STRICTNESS.get(kind, {}):
            rule.pop(field, None)
        definition["rule"] = rule
        return definition

    source_rules = [rule for rule in active_rules([source]) if rule.get("kind") in LIVE_SAFETY_KINDS]
    destination_rules = [rule for rule in active_rules([destination]) if rule.get("kind") in LIVE_SAFETY_KINDS]
    for source_rule in source_rules:
        kind = source_rule["kind"]
        target = next((rule for rule in destination_rules
                       if rule.get("kind") == kind and shape(rule, kind) == shape(source_rule, kind)), None)
        if target is None:
            return False
        source_body = (source_rule.get("definition") or {}).get("rule") or {}
        destination_body = (target.get("definition") or {}).get("rule") or {}
        for field in s.SAFETY_STRICTNESS.get(kind, {}):
            direction = s.safety_merge_policy(kind, field)
            if field not in source_body:
                continue
            if field not in destination_body:
                return False
            if direction == "max" and destination_body[field] < source_body[field]:
                return False
            if direction == "min" and destination_body[field] > source_body[field]:
                return False
        if not s.SAFETY_STRICTNESS.get(kind):
            # Non-numeric safety kinds use the contract's explicit keep-both policy;
            # the shape match above is the complete obligation comparison.
            if s.safety_merge_policy(kind, None) != "keep_both":
                return False
    return True


def _live_safety_snapshot(db, workspace):
    """Reacquire the same shared inputs used by a fresh draft snapshot."""
    department = db.get(m.Department, workspace.department_id)
    organisation = db.get(m.Organisation, department.organisation_id)
    cache = db.info.setdefault("_live_safety_sources", {})
    cache_key = (organisation.id, organisation.input_revision, organisation.availability_revision)
    if cache_key not in cache:
        cache[cache_key] = snapshot_inputs(db, organisation)
    return cache[cache_key]


def _scope(value):
    """Validate a bounded scope and return the transitive dependency closure."""
    try:
        value = s.WorkspaceBaselineScope.model_validate(value or {})
    except Exception as error:
        require(False, "BASELINE_SCOPE_INVALID", "Review the baseline scope fields", 422,
                [{"field": ".", "message": str(error)}])
    mode = value.mode
    requested = list(SOURCE_NAMES if mode == "department" else value.sources)
    require(requested and len(requested) == len(set(requested)), "BASELINE_SCOPE_INVALID",
            "Custom scope must include at least one source once", 422)
    included = set(requested)
    closure = {name: [] for name in requested}
    changed = True
    while changed:
        changed = False
        for name in sorted(tuple(included)):
            for dependency in SOURCE_DEPENDENCIES[name]:
                closure.setdefault(name, [])
                if dependency not in closure[name]:
                    closure[name].append(dependency)
                if dependency not in included:
                    included.add(dependency)
                    changed = True
    for name in SOURCE_NAMES:
        closure.setdefault(name, [])
    included.update({"receipts"})
    return mode, requested, [name for name in SOURCE_NAMES if name in included], [name for name in SOURCE_NAMES if name not in included], closure


def _empty_like(value):
    if isinstance(value, dict):
        return {}
    if isinstance(value, list):
        return []
    return value


def scoped_payload(payload, included):
    """Keep the shared-input shape while omitting unselected source groups."""
    payload = json_value(payload)
    keys = set().union(*(SOURCE_KEYS[name] for name in included)) | ALWAYS_KEYS
    return {key: value if key in keys else _empty_like(value) for key, value in payload.items()}


def group_payload(payload, source):
    keys = SOURCE_KEYS[source]
    return {key: payload.get(key) for key in sorted(keys) if key in payload}


def group_hash(payload, source):
    return snapshot_hash(group_payload(payload, source))


def frozen_department_settings(payload, department_id, sources=DEPARTMENT_SETTING_FIELDS):
    department = (payload.get("departments") or {}).get(department_id) or {}
    return {field: deepcopy(department[field]) for source in sources
            for field in DEPARTMENT_SETTING_FIELDS.get(source, ()) if field in department}


def live_department_settings(department):
    frozen = {field for fields in DEPARTMENT_SETTING_FIELDS.values() for field in fields}
    return {field: department[field] for field in m.Department.__mapper__.column_attrs.keys()
            if field not in frozen and field in department}


LIVE_DRIFT_KEYS = frozenset({*LIVE_OVERLAY_KEYS, "people", "exceptions", "scheduling_facts", "_baseline_availability"})


DUTY_CATALOGUES = {key: cls.__tablename__ for key, cls, *_ in snapshot_input_specs()
                   if key in SOURCE_KEYS["duties"] - LIVE_DRIFT_KEYS}


def _source_revisions(payload, included):
    revisions = {}
    for source in included:
        rows = []
        for key in SOURCE_KEYS[source]:
            value = payload.get(key)
            rows.extend(value.values() if isinstance(value, dict) else value or [])
        revisions[source] = max((int(row.get("revision", 1)) for row in rows if isinstance(row, dict)), default=1)
    return revisions


def _provenance(db, workspace, actor_id, payload, reason=None):
    department = db.get(m.Department, workspace.department_id)
    organisation = db.get(m.Organisation, department.organisation_id)
    from packages.domain.fairness import VERSION as fairness_version
    from packages.domain.score import VERSION as score_version
    from packages.domain.solver_rules import COMPILER_VERSION
    from packages.domain.validation import ENGINE_VERSION
    from packages.domain.generation import ALGORITHM_VERSION
    return {
        "captured_at": m.now().isoformat(),
        "actor_id": actor_id,
        "workspace_id": workspace.id,
        "workspace_revision": workspace.revision,
        "organisation_revision": organisation.revision,
        "organisation_input_revision": organisation.input_revision,
        "organisation_availability_revision": organisation.availability_revision,
        "department_revision": department.revision,
        "department_catalogue_revision": department.catalogue_revision,
        "versions": {"validator": ENGINE_VERSION, "compiler": COMPILER_VERSION, "scheduler": ALGORITHM_VERSION,
                      "score": score_version, "fairness": fairness_version},
        "payload_keys": sorted(payload),
        **({"capture_reason": reason[:500]} if reason else {}),
    }


def _canonical(payload, included):
    return scoped_payload(payload, included)


def _draft_catalogue_limits(key, row, before, live):
    if key == "locations" and live:
        return {**row, "capacity": min((before or row)["capacity"], live["capacity"])}
    if key == "types" and before and live:
        limits = {side: {field: value["definition"].get(field) for field in ("requirements", "supervision")}
                  for side, value in (("captured", before), ("live", live))}
        if limits["captured"] != limits["live"]:
            return {**row, "draft_safety": limits}
    return row


def live_safety_inputs(db, workspace, frozen, *, kinds=LIVE_SAFETY_KINDS, current=None, include_mandatory=False,
                       current_mandatory=False, validity_baseline=None, operational=False):
    """Overlay live facts; rows can share nested values, so callers must copy before writing."""
    def rows(value):
        return value.values() if isinstance(value, dict) else value or []

    def sorted_rows(value):
        return sorted(rows(value), key=lambda row: row.get("id", ""))

    kinds = set(kinds)
    if not kinds:
        return frozen
    department = db.get(m.Department, workspace.department_id)
    organisation = db.get(m.Organisation, department.organisation_id)
    if (current is None or current.get("organisation", {}).get("input_revision") != organisation.input_revision
            or current.get("organisation", {}).get("availability_revision") != organisation.availability_revision
            or not {"policies", "exceptions", "types", "locations"} <= set(current)):
        current = _live_safety_snapshot(db, workspace)
    result = dict(frozen)
    for key in LIVE_OPERATIONAL_KEYS:
        if current.get(key) is not None:
            result[key] = current[key]
    draft = workspace.status in CAPTURED_GENERATION_STATES
    if draft or operational:
        # Current checks use dated qualifications even after a draft is issued.
        for key in LIVE_QUALIFICATION_KEYS:
            value = current.get(key, result.get(key, []))
            # The shared projection already orders clinic eligibility by creation.
            result[key] = value if key == "eligibilities" else sorted_rows(value)
        for key in LIVE_QUALIFICATION_DEFINITIONS:
            value = current.get(key)
            if value is not None:
                values = value.values() if isinstance(value, dict) else value
                result[key] = ({row.get("id"): row for row in values}
                                 if key in {"programmes", "rotation_types", "cohorts", "tags", "capabilities", "categories"}
                                 else value)
    if not draft:
        result["_live_safety_staleness"] = {
            key: sorted_rows(current.get(key, []))
            for key in ("policies", "exceptions", "grants", "availability", "scheduling_facts")
        }
        result["_live_safety_departments"] = sorted_rows(current.get("departments", []))
        return result

    # Time settings are live scheduling facts, including inside an existing draft.
    live_organisation = current.get("organisation") or {}
    result["organisation"] = {
        **(result.get("organisation") or {}),
        "input_revision": live_organisation.get("input_revision", organisation.input_revision),
        "availability_revision": live_organisation.get("availability_revision", organisation.availability_revision),
        "timezone": live_organisation.get("timezone", organisation.timezone),
        "week_start": live_organisation.get("week_start", organisation.week_start),
    }
    live_departments = {row["id"]: row for row in rows(current.get("departments"))}
    result["departments"] = {ident: {**row, **live_department_settings(live_departments.get(ident, row))}
                             for ident, row in (result.get("departments") or {}).items()}
    validity_changes = []
    for key in LIVE_VALIDITY_SOURCES:
        if key in current:
            live = current[key]
            captured = (validity_baseline if validity_baseline is not None else frozen).get(key) or {}
            overlaid = {}
            for ident, row in (result.get(key) or {}).items():
                after = ({**row, **{field: live[ident].get(field, row.get(field)) for field in LIVE_VALIDITY_FIELDS}}
                         if ident in live else {**row, "active": False})
                before = captured.get(ident)
                # Referenced rows may already come from live. Read the previous
                # limits from the verified capture before comparing them.
                if key in ("locations", "types"):
                    after = _draft_catalogue_limits(key, after, before, live.get(ident))
                overlaid[ident] = after
                if (before and before.get("department_id") == workspace.department_id
                        and any(before.get(field) != after.get(field) for field in LIVE_VALIDITY_FIELDS)):
                    validity_changes.append({"catalogue": key, "record_id": ident, "name": before.get("name", ident),
                        "before": {field: before.get(field) for field in LIVE_VALIDITY_FIELDS},
                        "after": {field: after.get(field) for field in LIVE_VALIDITY_FIELDS}})
            result[key] = overlaid
    result["_live_validity_changes"] = validity_changes
    result = _draft_rule_inputs(workspace, result, current, kinds=kinds, include_mandatory=include_mandatory,
                                current_mandatory=current_mandatory)
    result["people"] = {ident: dict(row) for ident, row in (current.get("people") or {}).items()}
    result["_live_safety_staleness"] = {
        key: sorted_rows(current.get(key, []))
        for key in ("policies", "exceptions", "grants", "availability", "scheduling_facts")
    }
    result["_live_safety_departments"] = sorted_rows(current.get("departments", []))
    return result


def _draft_rule_inputs(workspace, frozen, current, *, kinds=LIVE_SAFETY_KINDS, include_mandatory, current_mandatory=False):
    """Materialize the same effective rules for scheduling and the planner's draft column."""
    result = dict(frozen)
    frozen_policies = frozen.get("policies", [])
    current_policies = current.get("policies", [])
    active_current_policies = [policy for policy in current_policies
                               if policy.get("status") == "active" and policy.get("active", True)]
    current_safety_ids = {policy["id"] for policy in active_current_policies
                          if s.safety_rule(policy.get("definition") or {})}
    if current_mandatory:
        # AGENTS.md section 3: captured and current safety rules both bind, using the strictest limit.
        def mandatory(policy):
            return (policy["definition"].get("severity") == "mandatory"
                    and not s.safety_rule(policy["definition"]))

        captured_ids = {policy["id"] for policy in frozen_policies if mandatory(policy)}
        live = {policy["id"]: policy for policy in current_policies
                if (policy["id"] in captured_ids or mandatory(policy))
                and not s.safety_rule(policy["definition"])}
        live_rule_ids = set(live)
        result["source_bindings"] = [
            *(binding for binding in frozen.get("source_bindings", []) if not mandatory(binding["source"])),
            *(binding for binding in current.get("source_bindings", []) if mandatory(binding["source"])),
        ]
        if workspace.status == "draft":
            captured = {p["id"]: p["definition"]["rule"] for p in frozen_policies
                        if p.get("status") == "active" and p.get("active", True)
                        and p["department_id"] == workspace.department_id}
            changed = {p["id"] for p in current_policies if p["id"] in captured
                       and (p["definition"]["rule"] != captured[p["id"]] or p["status"] == "retired")}
            result["_changed_department_rules"] = sorted(changed | {
                p["id"] for p in active_current_policies
                if changed.intersection(p["definition"].get("merged_ids") or ())
                or p["definition"].get("replaces_id") in changed})
        retained = []
        for policy in frozen_policies:
            ident = policy["id"]
            if s.safety_rule(policy["definition"]):
                retained.append(policy)
            elif ident in live:
                retained.append(live.pop(ident))
            elif ident not in captured_ids:
                retained.append(policy)
        frozen_policies = retained + list(live.values())
    frozen_ids = {(policy.get("id"), policy.get("revision"), policy.get("status"), policy.get("active", True))
                  for policy in frozen_policies}
    live_policies = [policy for policy in active_current_policies
                     if (policy["id"] in current_safety_ids or include_mandatory and not current_mandatory
                         and (policy.get("definition") or {}).get("severity") == "mandatory") and
                     (policy.get("id"), policy.get("revision"), policy.get("status"), policy.get("active", True)) not in frozen_ids]
    if include_mandatory and not current_mandatory:
        filtered = [(policy, policy if policy["id"] in current_safety_ids else _mandatory_recheck_policy(policy))
                    for policy in live_policies]
        # A partly filtered policy still needs the captured numbers for the excluded slots.
        replaced = {policy["id"] for policy, projected in filtered if projected is policy}
        live_policies = [projected if projected is policy else
                         _distinct_live_policy({**projected, "_live_mandatory_recheck": True})
                         for policy, projected in filtered if projected is not None]
        frozen_policies = [policy for policy in frozen_policies
                           if (policy.get("id") not in replaced or s.safety_rule(policy.get("definition") or {})
                               or _zero_limit_policy(policy) is not None)]
    # A reviewed catalogue conversion replaces its source only when the destination
    # is itself present and at least as strict in the same overlay.
    frozen_by_id = {policy.get("id"): policy for policy in frozen_policies}
    overlay_keys = {(policy.get("id"), policy.get("revision"), policy.get("status"), policy.get("active", True))
                    for policy in frozen_policies + live_policies}
    converted_source_ids = {source_id
                            for policy in active_current_policies
                            if ((policy.get("definition") or {}).get("rule") or {}).get("kind") == "catalogue"
                            and s.safety_rule(policy.get("definition") or {})
                            and (policy.get("id"), policy.get("revision"), policy.get("status"), policy.get("active", True)) in overlay_keys
                            for source_id in (policy.get("definition") or {}).get("merged_ids") or ()
                            if source_id in frozen_by_id and s.safety_rule(
                                frozen_by_id[source_id].get("definition") or {})
                            and _catalogue_destination_at_least_as_strict(frozen_by_id[source_id], policy)}
    frozen_policies = [policy for policy in frozen_policies if policy.get("id") not in converted_source_ids]
    # Leadership qualification is a live fact. If a replacement is active, it
    # supersedes the frozen qualification; a retirement without replacement
    # retains the frozen safety obligation.
    live_leadership = [policy for policy in live_policies
                       if ((policy.get("definition") or {}).get("rule") or {}).get("kind") == "catalogue"
                           and ((policy.get("definition") or {}).get("rule") or {}).get("id") == "team_leads"]
    # Some historical rows remain active while a catalogue replacement is being
    # materialised. Qualification is a live fact, so use the newest active row
    # deterministically; the frozen row still supplies the numeric baseline.
    latest_leadership = {}
    for policy in sorted(live_leadership, key=lambda row: (row.get("revision", 0), row.get("id", ""))):
        latest_leadership[((policy.get("definition") or {}).get("rule") or {}).get("id")] = policy
    live_leadership = list(latest_leadership.values())
    result["policies"] = list(frozen_policies)
    # Apply can carry a positive replacement alongside a stricter captured zero.
    if include_mandatory and not current_mandatory:
        retained_ids = {policy["id"] for policy in frozen_policies}
        live_policies = [_distinct_live_policy({**policy, "_live_mandatory_recheck": True}) if policy["id"] in retained_ids
                         and policy["id"] not in current_safety_ids else policy for policy in live_policies]
    result["policies"] += live_leadership
    result["policies"] += [policy for policy in live_policies if policy not in live_leadership]
    # A revised safety row keeps one policy id for every downstream consumer;
    # choose the strict numeric revision instead of allowing a live relaxation
    # to replace the frozen row in id-keyed solver/evidence maps.
    grouped = {}
    for policy in result["policies"]:
        rule = (policy.get("definition") or {}).get("rule") or {}
        kind = "team_lead_requirement" if rule.get("kind") == "catalogue" and rule.get("id") == "team_leads" else rule.get("kind")
        ident = "team_leads" if kind == "team_lead_requirement" else policy.get("id")
        grouped.setdefault((ident, kind), []).append(policy)
    merged = []
    for (_ident, kind), policies in grouped.items():
        grouped_rows = [policies[0]]
        for policy in policies[1:]:
            safety = (kind in LIVE_SAFETY_KINDS or kind == "team_lead_requirement"
                      or kind == "catalogue" and (s.safety_rule(policy.get("definition") or {})
                          or include_mandatory and s.safety_rule(grouped_rows[0].get("definition") or {})))
            if safety:
                base = grouped_rows.pop(0)
                grouped_rows = _strictest_policy(base, policy, kind, include_mandatory=include_mandatory)
            else:
                grouped_rows.append(policy)
        merged.extend(grouped_rows)
    from packages.domain.rule_lines import seeded_policies
    # Make migration defaults available to the zero projection without changing safety merging.
    saved_seeds = result.get("policy_seed_lines") or []
    live_seeds = current.get("policy_seed_lines") or []
    if current_mandatory:
        seeds = {seed["id"]: seed for seed in saved_seeds}
        seeds.update((seed["id"], seed) for seed in live_seeds if seed["policy_id"] in live_rule_ids)
        saved_seeds = list(seeds.values())
    result["policies"] = _overlay_zero_limits(seeded_policies(merged, saved_seeds),
        seeded_policies(current_policies, live_seeds), current_safety_ids)
    if saved_seeds:
        result["policy_seed_lines"] = []
    if "team_lead_requirement" in kinds:
        result["type_lead_ownership"] = current.get("type_lead_ownership", [])
    # Person exceptions and scheduling facts are live data. A safety policy's
    # frozen exception is retained so an approved exception can never waive a
    # NEVER_OVERRIDDEN rule inside an existing draft.
    safety_ids = {row.get("id") for row in result["policies"] if s.safety_rule(row.get("definition") or {})}
    frozen_exceptions = result.get("exceptions") or []
    live_exceptions = current.get("exceptions") or []
    result["exceptions"] = [row for row in frozen_exceptions if row.get("policy_id") in safety_ids]
    result["exceptions"] += [row for row in live_exceptions if row.get("policy_id") not in safety_ids]
    aliases = {}
    for policy in result["policies"]:
        if policy.get("_live_zero") or policy.get("_live_mandatory_recheck"):
            source_id = policy["_source_policy_id"]
            if source_id != policy["id"]:
                aliases.setdefault((source_id, policy["revision"]), []).append(policy["id"])
    result["exceptions"] += [{**row, "policy_id": alias} for row in live_exceptions
                             for alias in aliases.get((row.get("policy_id"), row.get("policy_revision")), ())]
    result["scheduling_facts"] = current.get("scheduling_facts", result.get("scheduling_facts", []))
    # Existing amendments read live person facts, including the tags used by qualification rules.
    if getattr(workspace, "base_publication_id", None) and "people" in current:
        result["people"] = current["people"]
    return result


def capture(db, workspace, actor_id, scope=None, *, payload=None, workspace_revision=None, reason=None):
    mode, requested, included, omitted, closure = _scope(scope)
    payload = _canonical(payload if payload is not None else snapshot_inputs(
        db, db.get(m.Organisation, db.get(m.Department, workspace.department_id).organisation_id)), included)
    row = m.WorkspaceBaseline(
        department_id=workspace.department_id,
        workspace_id=workspace.id,
        workspace_revision=workspace.revision if workspace_revision is None else workspace_revision,
        schema_version=BASELINE_SCHEMA_VERSION,
        scope_mode=mode,
        requested_sources=requested,
        included_sources=included,
        omitted_sources=omitted,
        dependency_closure=closure,
        source_revisions=_source_revisions(payload, included),
        provenance=_provenance(db, workspace, actor_id, payload, reason),
        canonical_payload=payload,
        payload_hash=snapshot_hash(payload),
        actor_id=actor_id,
    )
    db.add(row)
    db.flush()
    for name in ('_baseline_rows', '_baseline_hints'):
        rows = db.info.get(name, {})
        for key in list(rows):
            if key[0] == workspace.id:
                del rows[key]
    return row


def capture_draft_baseline(db, workspace, actor_id, scope=None, *, payload=None,
                           workspace_revision=None, reason="Captured draft baseline"):
    """Capture one immutable draft baseline and fail closed unless it is readable immediately."""
    row = capture(db, workspace, actor_id, scope, payload=payload,
                  workspace_revision=workspace_revision, reason=reason)
    saved = latest(db, workspace.id)
    require(saved is not None and saved.id == row.id, "BASELINE_CAPTURE_FAILED",
            "The draft baseline could not be saved; scheduling is unavailable", 409)
    verify_in_transaction(db, saved)
    baseline_rows(db)[(workspace.id, workspace.revision)] = saved
    return saved


def _latest_ordering():
    B = m.WorkspaceBaseline
    return B.workspace_revision.desc(), B.created_at.desc(), B.id.desc()


def latest(db, workspace_id, *, include_payload=True):
    query = select(m.WorkspaceBaseline).where(m.WorkspaceBaseline.workspace_id == workspace_id)
    if not include_payload:
        query = query.options(defer(m.WorkspaceBaseline.canonical_payload, raiseload=True))
    return db.scalar(query.order_by(*_latest_ordering()).limit(1))


def ranked_baseline_keys(query):
    """Rank candidate baseline identities without reading their payloads."""
    B = m.WorkspaceBaseline
    return query.with_only_columns(B.id, B.workspace_id, B.payload_hash, func.row_number().over(
        partition_by=B.workspace_id, order_by=_latest_ordering()).label('position')).subquery()


def latest_many(db, workspace_ids):
    """Read only the latest baseline identity and hash for each workspace."""
    B = m.WorkspaceBaseline
    ranked = ranked_baseline_keys(select(B.id).where(B.workspace_id.in_(workspace_ids)))
    rows = db.execute(select(ranked.c.id, ranked.c.workspace_id, ranked.c.payload_hash).where(ranked.c.position == 1))
    return {row.workspace_id: row for row in rows}


def _generation_settings_query(department_id):
    baseline = m.WorkspaceBaseline
    return select(baseline.included_sources,
                  baseline.canonical_payload["departments"][department_id].as_json().label("settings"))


def _captured_generation_settings(department_id, sources, settings):
    frozen = frozen_department_settings({"departments": {department_id: settings}}, department_id, sources or ())
    return {"generation_defaults": frozen["generation_defaults"]} if "generation_defaults" in frozen else {}


def workspace_generation_defaults(db, workspace, department, *, frozen_settings=None):
    """Read captured options for an unissued rota, with a fallback for uncaptured settings."""
    current = generation_defaults_record(department.generation_defaults) or {}
    if workspace.status not in CAPTURED_GENERATION_STATES:
        return current
    if frozen_settings is None:
        from .snapshots import _baseline_hint
        baseline_id, payload_hash = _baseline_hint(db, workspace)
        if baseline_id is None:
            return current

        def read(_workspace_id):
            row = db.execute(_generation_settings_query(department.id)
                             .where(m.WorkspaceBaseline.id == baseline_id)).one_or_none()
            return _captured_generation_settings(department.id, *row) if row is not None else {}

        # Warm reads use baseline metadata. Only a projection miss reads the JSON settings.
        from .services.read_projections import CANONICAL_AUDIENCE, cached
        memo = db.info.setdefault('read_projection_inputs', {})
        key = ('generation_defaults', baseline_id, payload_hash)
        if key not in memo:
            stamp = snapshot_hash({"baseline": baseline_id, "hash": payload_hash})
            memo[key] = cached(db, [workspace.id], "generation_defaults", {workspace.id: stamp},
                               read, audience=CANONICAL_AUDIENCE)[workspace.id]
        frozen_settings = memo[key]
    return (generation_defaults_record(frozen_settings["generation_defaults"]) or {}
            if "generation_defaults" in frozen_settings else current)


def workspace_generation_context(db, workspace, *, current_goals=False):
    """Load the parent rows together, and inline the settings when building a goals projection."""
    D, O = m.Department, m.Organisation
    query = select(D, O).join(O, O.id == D.organisation_id).where(D.id == workspace.department_id)
    frozen_settings = None
    if current_goals and workspace.status in CAPTURED_GENERATION_STATES:
        # The goals result is already cached. A second projection would add writes on its cold path.
        baseline = (_generation_settings_query(workspace.department_id)
                    .where(m.WorkspaceBaseline.workspace_id == workspace.id)
                    .order_by(*_latest_ordering()).limit(1).subquery())
        department, organisation, sources, settings = db.execute(
            query.add_columns(*baseline.c).outerjoin(baseline, true())).one()
        frozen_settings = _captured_generation_settings(department.id, sources, settings)
    else:
        department, organisation = db.execute(query).one()
    return department, organisation, workspace_generation_defaults(
        db, workspace, department, frozen_settings=frozen_settings)


def verify(row):
    if row is None:
        return None
    payload = json_value(row.canonical_payload)
    require(row.schema_version == BASELINE_SCHEMA_VERSION and isinstance(payload, dict), "BASELINE_INVALID",
            "The saved draft baseline is incomplete; recreate the draft", 409)
    require(snapshot_hash(payload) == row.payload_hash, "BASELINE_INVALID",
            "The saved draft baseline failed its integrity check; recreate the draft", 409)
    require(set(row.included_sources) <= set(SOURCE_NAMES), "BASELINE_INVALID",
            "The saved draft baseline contains an unknown source", 409)
    return payload


def baseline_rows(db):
    transaction = db.get_transaction()
    if db.info.get('_verified_baseline_transaction') is not transaction:
        db.info['_verified_baseline_transaction'] = transaction
        db.info.pop('_baseline_rows', None)
        db.info.pop('_verified_baselines', None)
        db.info.pop('_verified_baseline_keys', None)
    return db.info.setdefault('_baseline_rows', {})


def verified_baseline_keys(db):
    baseline_rows(db)
    return db.info.setdefault('_verified_baseline_keys', set())


def verify_in_transaction(db, row):
    """Return a verified payload for read-only use by this transaction."""
    if row is None:
        return None
    if object_session(row) is not db or not db.in_transaction() or row in db.dirty:
        return verify(row)
    keys = verified_baseline_keys(db)
    cache = db.info.setdefault('_verified_baselines', OrderedDict())
    key = row.id, row.payload_hash
    if key not in cache:
        cache[key] = json_value(row.canonical_payload) if key in keys else verify(row)
        keys.add(key)
    cache.move_to_end(key)
    settings = db.get_bind().get_execution_options().get('rota_write_settings') or Settings()
    while len(cache) > settings.verified_baseline_cache_entries:
        cache.popitem(last=False)
    return cache[key]


def verify_generation_snapshot(db, workspace, snapshot):
    """Verify the immutable baseline reference carried by a generation snapshot."""
    reference = snapshot.get("baseline") or {}
    baseline_id = reference.get("id")
    require(baseline_id, "BASELINE_MISSING", "The generation snapshot has no immutable baseline reference", 409)
    row = db.get(m.WorkspaceBaseline, baseline_id)
    require(row is not None and row.workspace_id == workspace.id,
            "BASELINE_INVALID", "The generation baseline is missing or belongs to another draft", 409)
    expected = baseline_reference(row)
    require(reference.get("hash") == expected["hash"] and
            reference.get("snapshot_hash", reference.get("hash")) == expected["snapshot_hash"],
            "BASELINE_INVALID", "The generation baseline hash no longer matches its reference", 409)
    require(reference.get("schema_version") in (None, expected["schema_version"]),
            "BASELINE_INVALID", "The generation baseline schema no longer matches its reference", 409)
    verify(row)
    return row


def generation_manifest(row, snapshot, *, job_id=None, requester_id=None, job=None, result=None, status=None):
    """Compact, indexed provenance for a generation job; the full input stays in the snapshot."""
    payload = verify(row)
    info = projection(row)
    source_hashes = {source: group_hash(payload, source) for source in info["included_sources"]}
    from packages.domain.input_manifest import bind_generation_admission
    from .serialization import CANDIDATE_EVIDENCE_REF, job_result_with_reconciliation
    input_manifest = bind_generation_admission(snapshot.get("input_manifest") or {}, snapshot)
    result = job_result_with_reconciliation(job, result) or {}
    result_copy = {key: value for key, value in result.items() if key != "generation_manifest"}
    result_hash = snapshot_hash(result_copy) if result_copy else None
    candidate_hash = result.get("candidate_hash") or (snapshot_hash({key: result.get(key) for key in ("additions", "removals")})
                                                        if result.get("additions") is not None or result.get("removals") is not None else None)
    created_at = getattr(job, "created_at", None) or snapshot.get("created_at") or m.now()
    started_at = getattr(job, "started_at", None)
    completed_at = getattr(job, "completed_at", None)
    status = status or getattr(job, "status", None) or result.get("status") or "queued"
    return {
        "format": GENERATION_MANIFEST_VERSION,
        "workspace": {"id": snapshot.get("workspace", {}).get("id", row.workspace_id),
                      "revision": snapshot.get("workspace", {}).get("revision", row.workspace_revision)},
        "baseline": baseline_reference(row),
        "sources": {"requested": info["requested_sources"], "included": info["included_sources"],
                    "omitted": info["omitted_sources"], "dependency_closure": info["dependency_closure"],
                    "revisions": info["source_revisions"], "hashes": source_hashes},
        "frozen": {source: {"revision": info["source_revisions"].get(source, 1), "hash": source_hashes[source]}
                   for source in info["included_sources"]},
        "provenance": info.get("provenance") or {},
        "generation": {"defaults": snapshot.get("generation_defaults"), "options": snapshot.get("generation_options"),
                       "engine": snapshot.get("generation_engine"), "compiler": snapshot.get("compiler_version"),
                       "toolchain": input_manifest.get("components", {}).get("toolchain"),
                       "source_digest": snapshot.get("generation_scope_source"),
                       "build_digest": input_manifest.get("token")},
        "scope": {"session_ids": selected_session_ids(snapshot),
                  "population": snapshot.get("planning_population"), "generation_scope": snapshot.get("generation_scope"),
                  "source_identity": snapshot.get("generation_scope_source")},
        "currency": snapshot.get("currency_hint"), "input_fingerprint": snapshot.get("fingerprint"),
        "audit_watermark": snapshot.get("audit_watermark"),
        "refresh": snapshot.get("baseline_refresh"),
        "job": {"id": job_id or getattr(job, "id", None), "run_id": job_id or getattr(job, "id", None),
                "requester": requester_id or getattr(job, "requested_by", None), "created_at": created_at.isoformat() if hasattr(created_at, "isoformat") else created_at,
                "started_at": started_at.isoformat() if hasattr(started_at, "isoformat") else started_at,
                "completed_at": completed_at.isoformat() if hasattr(completed_at, "isoformat") else completed_at,
                "status": status},
        "result": {"status": result.get("status"), "hash": result_hash, "candidate_hash": candidate_hash,
                   "rollback": result.get("reconciliation") or result.get("rollback"),
                   **({CANDIDATE_EVIDENCE_REF: result[CANDIDATE_EVIDENCE_REF]}
                      if CANDIDATE_EVIDENCE_REF in result else {})},
    }


def projection(row):
    if row is None:
        return None
    return {
        **baseline_reference(row),
        "scope": row.scope_mode,
        "requested_sources": row.requested_sources or [],
        "included_sources": row.included_sources or [],
        "omitted_sources": row.omitted_sources or [],
        "dependency_closure": row.dependency_closure or {},
        "source_revisions": row.source_revisions or {},
        "snapshot_hash": row.payload_hash,
        "baseline_hash": row.payload_hash,
        "workspace_revision": row.workspace_revision,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "provenance": row.provenance or {},
    }


def baseline_reference(row):
    """Canonical baseline identity shared by projections, jobs and worker validation."""
    if row is None:
        return None
    return {
        "id": row.id,
        "hash": row.payload_hash,
        "snapshot_hash": row.payload_hash,
        "schema_version": row.schema_version,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "included_sources": row.included_sources or [],
    }


def attach(db, workspace, value, *, baseline=None):
    row = latest(db, workspace.id, include_payload=False) if baseline is None else baseline
    if row is None:
        return value
    info = projection(row)
    return {**value, "baseline": info, "snapshot_hash": row.payload_hash, "baseline_hash": row.payload_hash,
            "snapshot_provenance": info["provenance"]}


def _workspace_rule(row, workspace):
    # A binding embeds the source policy. Other scheduling rows carry their own department.
    source = row.get("source") if isinstance(row.get("source"), dict) else row
    return (source.get("department_id") == workspace.department_id
            and (source.get("definition") or {}).get("workspace_id") in (None, workspace.id))


def _review_rule_inputs(payload, workspace):
    return {key: [row for row in payload[key] if _workspace_rule(row, workspace)]
            for key in SOURCE_KEYS["rules"] - LIVE_DRIFT_KEYS if key in payload}


def _reviewed_rules(inputs, facts, adjustments=()):
    from packages.domain.conditions import active_rules
    from packages.domain.rule_lines import bound_policies
    from .services.planning import adjusted_rules

    policy_ids = {row["id"] for row in inputs.get("policies", [])}
    converted = {row["source_policy_id"] for row in inputs.get("source_bindings", [])
                 if row.get("status", "active") == "active" and row.get("active", True)}
    policies = bound_policies(inputs.get("policies", []), {**inputs, "scheduling_facts": facts},
                              inherited_targets={fact["id"] for fact in facts if fact["data"].get("goal_ref")})
    if adjustments:
        policies = [adjusted for policy in policies if (adjusted := adjusted_rules(policy, adjustments)) is not None]
    reviewed = {}
    for policy in active_rules(policies, context={"_catalogue_v2_materialized": True}):
        if policy["id"] not in policy_ids:
            continue  # Personal facts help resolve bindings but are never department rule changes to disclose.
        definition = policy["definition"]
        ident = policy.get("_source_policy_id", policy["id"])
        reviewed.setdefault(ident, []).append({
            "name": policy["name"], "revision": policy.get("revision"),
            "converted": ident in converted,
            "starts_on": policy.get("starts_on"), "ends_on": policy.get("ends_on"),
            "definition": {key: definition[key] for key in ("rule", "scope", "severity", "strength",
                                                            "exception_allowed", "balance_between_people")
                           if key in definition},
        })
    return reviewed


def _rule_comparison(saved, department, local, *, local_only=False):
    def obligations(rows):
        return [(row["starts_on"], row["ends_on"], row["definition"])
                for row in rows if row["definition"].get("severity", "mandatory") == "mandatory"]

    changes = []
    mandatory = False
    for ident in sorted(saved.keys() | department.keys() | local.keys()):
        before, now, here = (side.get(ident, []) for side in (saved, department, local))
        if now == here and (local_only or before == now):
            continue
        changes.append({"id": ident, "baseline": before, "department": now, "draft": here})
        if obligations(before) != obligations(now):
            mandatory = True
    return changes, mandatory


def _review_rank_labels(changes, base, current, workspace):
    for side, inputs in (("baseline", base), ("department", current), ("draft", current)):
        ranks = inputs.get("categories") or {}
        for change in changes:
            refs = {ident for value in change[side] for field in ("trainee_category_ids", "overflow_category_ids")
                    for ident in value["definition"]["rule"].get(field) or ()}
            if refs:
                change.setdefault("rank_labels", {})[side] = {
                    ident: row["name"] for ident in sorted(refs) if (row := ranks.get(ident))
                    and row["department_id"] == workspace.department_id}


class _DisplayDefaults(s.DisplaySettingsInput):
    reason: str | None = Field(default=None, exclude=True)
    autoschedule_animation: s.AutoscheduleAnimationSettings | None = None
    generation_controls: s.GenerationControls | None = None


def _review_settings(values, field):
    model = s.GenerationOptions if field == "generation_defaults" else _DisplayDefaults
    try:
        return model.model_validate(values or {}, extra="ignore").model_dump(mode="json", exclude_unset=True)
    except ValidationError:
        require(False, "BASELINE_SETTINGS_INVALID", "The stored settings cannot be reviewed", 409)


def _has_opaque(raw, shown):
    if isinstance(raw, dict) and isinstance(shown, dict):
        return any(key not in shown or _has_opaque(value, shown[key]) for key, value in raw.items())
    if isinstance(raw, list) and isinstance(shown, list):
        return len(raw) != len(shown) or any(_has_opaque(a, b) for a, b in zip(raw, shown))
    return False


def _kept_value(raw, shown, desired):
    """Restore reviewed values while carrying current unrecognized siblings with their own records."""
    if not _has_opaque(raw, shown):
        return desired
    if shown == desired:
        return raw
    if isinstance(raw, dict) and isinstance(desired, dict):
        kept = {**desired, **{key: val for key, val in raw.items() if key not in shown and key not in desired}}
        for key in raw.keys() & shown.keys():
            if _has_opaque(raw[key], shown[key]):
                child = _kept_value(raw[key], shown[key], desired.get(key))
                if child is NotImplemented or key not in desired:
                    return NotImplemented
                kept[key] = child
        return kept
    if isinstance(raw, list) and isinstance(desired, list) and len(raw) == len(shown):
        for key in ("key", "id"):
            if not all(isinstance(row, dict) and isinstance(row.get(key), str) for row in (*shown, *desired)):
                continue
            old = {row[key]: row for row in desired}
            if len(old) != len(desired) or len({row[key] for row in shown}) != len(shown):
                continue
            for item, public in zip(raw, shown):
                if _has_opaque(item, public):
                    ident = public[key]
                    child = _kept_value(item, public, old.get(ident))
                    if ident not in old or child is NotImplemented:
                        return NotImplemented
                    old[ident] = child
            return list(old.values())
    return NotImplemented  # No safe identity for the historical data.


def _setting_changes(saved, current, raw_current, path=()):
    changes = []
    for key in sorted(saved.keys() | current.keys()):
        before, after = saved.get(key), current.get(key)
        if key in saved and key in current and before == after:
            continue
        field = (*path, key)
        if ((key not in saved or isinstance(before, dict)) and (key not in current or isinstance(after, dict))
                and (before or after)):
            changes.extend(_setting_changes(before or {}, after or {}, (raw_current or {}).get(key), field))
        else:
            item = {"path": field, **({"baseline": before} if key in saved else {}),
                    **({"department": after} if key in current else {})}
            if _kept_value((raw_current or {}).get(key), after, before) is NotImplemented:
                item["keep_unavailable"] = True
            changes.append(item)
    return changes


def _keep_reviewed_settings(current, saved, changes):
    # Apply the visible differences to this department only. Preserve unrelated and unrecognized settings.
    kept = deepcopy(current or {})
    for item in changes:
        target, old = kept, saved or {}
        parents = []
        for key in item["path"][:-1]:
            parents.append((target, key, key in old))
            target, old = target.setdefault(key, {}), old.get(key) or {}
        key = item["path"][-1]
        if "baseline" in item:
            value = _kept_value(target.get(key), item.get("department"), item["baseline"])
            require(value is not NotImplemented, "BASELINE_KEEP_UNAVAILABLE", "Historical fields cannot be safely matched", 409)
            target[key] = value
        else:
            target.pop(key, None)
        for parent, key, was_present in reversed(parents):
            if not was_present and not parent[key]:
                del parent[key]
    return kept


def _catalogue_index(payload, key):
    rows = payload.get(key) or {}
    return rows if isinstance(rows, dict) else {row["id"]: row for row in rows}


def _review_duty(key, row, types):
    if row is None:
        return {}
    schema = s.CATALOGUE_SCHEMAS[DUTY_CATALOGUES[key]]
    try:
        value = schema.model_validate(row, extra="ignore").model_dump(mode="json", exclude_unset=True)
        if key in LIVE_VALIDITY_SOURCES:
            for field in LIVE_VALIDITY_FIELDS:
                value.pop(field, None)
        if key == "recurring_series" and (attributes := value["definition"].get("attributes")):
            duty = types.get(row["assignment_type_id"]) or {}
            require(duty.get("department_id") == row["department_id"], "BASELINE_CATALOGUE_INVALID",
                    "The recurring duty fields cannot be reviewed", 409)
            declared = (duty.get("definition") or {}).get("fields") or []
            allowed = {}
            for spec in declared:
                field = s.CustomField.model_validate(spec, extra="ignore")
                if field.key in attributes:
                    entry = attributes[field.key]
                    if entry not in (None, "", []):
                        s.validate_field_value(field, entry)
                    allowed[field.key] = entry
            value["definition"]["attributes"] = allowed
        return value
    except ValueError:
        require(False, "BASELINE_CATALOGUE_INVALID", "A stored duty or place cannot be reviewed", 409)


def _duty_review_context(base, current, workspace):
    from .snapshots import _draft_catalogue_refs, booked_catalogue_rows

    refs = _draft_catalogue_refs(object_session(workspace), workspace)
    rows = {key: {i: current[key][i] for i in ids if i in current.get(key, {})}
            for key, ids in zip(("types", "locations", "services"), refs)}
    booked = booked_catalogue_rows(rows, base, current, workspace.department_id)
    draft_types = {**(base.get("types") or {}), **booked["types"]}

    def names(payload, keys):
        return {i: row["name"] for key in keys for i, row in _catalogue_index(payload, key).items()
                if row.get("department_id") == workspace.department_id}

    live_keys = ("categories", "capabilities", "resource_pools", "operating_calendars")
    catalogues = (*DUTY_CATALOGUES, *live_keys)
    labels = {"baseline": names(base, catalogues), "department": names(current, catalogues)}
    labels["draft"] = {**names(base, DUTY_CATALOGUES), **names(current, live_keys), **names(booked, booked)}
    return booked, draft_types, labels


def _review_strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, (list, dict)):
        for child in (value.values() if isinstance(value, dict) else value):
            yield from _review_strings(child)


def _duty_changes(base, current, workspace):
    changes = []
    booked = None
    for key, kind in DUTY_CATALOGUES.items():
        old, new = (_catalogue_index(side, key) for side in (base, current))
        for ident in sorted(old.keys() | new.keys()):
            before, after = old.get(ident), new.get(ident)
            if before == after or any(row.get("department_id") != workspace.department_id for row in (before, after) if row):
                continue
            saved, department = (_review_duty(key, row, side.get("types") or {})
                                 for row, side in ((before, base), (after, current)))
            fields = _setting_changes(saved, department, after)
            if not fields:
                continue
            if booked is None:
                booked, draft_types, names = _duty_review_context(base, current, workspace)
            effective = booked.get(key, {}).get(ident, before)
            if effective is not None:
                effective = _draft_catalogue_limits(key, effective, before, after)
            incompatible = False
            if key == "recurring_series" and effective is not None:
                # Series stay captured. A booked duty type can already use different custom fields.
                draft = saved
                typ = draft_types.get(effective["assignment_type_id"]) or {}
                if typ != (base.get("types") or {}).get(effective["assignment_type_id"]):
                    try:
                        s.validate_attributes(s.TypeDefinition.model_validate(typ.get("definition"), extra="ignore"),
                                              draft["definition"].get("attributes") or {})
                    except ValueError:
                        incompatible = True
            else:
                draft = _review_duty(key, effective, draft_types)
            for field in fields:
                path = field["path"]
                val = draft
                for part in path:
                    if not isinstance(val, dict) or part not in val:
                        break
                    val = val[part]
                else:
                    field["draft"] = val
                if effective and "draft_safety" in effective and path[:2] in (
                        ("definition", "requirements"), ("definition", "supervision")):
                    field["both_limits"] = True
            labels = {side: {ref: lookup[ref] for field in fields for ref in _review_strings(field.get(side)) if ref in lookup}
                      for side, lookup in names.items()}
            changes.append({"key": key, "catalogue": kind, "id": ident, "name": (after or before)["name"],
                            "fields": fields, "labels": labels, **({"draft_attributes_incompatible": True} if incompatible else {})})
    return changes


def _keep_duties(merged, base, changes):
    for key in DUTY_CATALOGUES:
        items = [item for item in changes if item["key"] == key]
        if not items:
            continue
        old, kept = _catalogue_index(base, key), _catalogue_index(merged, key).copy()
        for item in items:
            ident = item["id"]
            if ident not in old:
                del kept[ident]
            elif ident not in kept:
                kept[ident] = old[ident]
            else:
                kept[ident] = _keep_reviewed_settings(kept[ident], old[ident], item["fields"])
                kept[ident]["revision"] = old[ident]["revision"]
        merged[key] = list(kept.values()) if isinstance(merged[key], list) else kept


def _display_assignees(db, actor, changes):
    """Project only current department names for assignees in the returned review."""
    from .auth import can_read_catalogue
    from .services.bulk_selection import _people_query

    group = next((g for g in changes if g.get("duty_changes")), None)
    if group is None:
        return changes
    sides = ("baseline", "department", "draft")

    def assignees(field):
        return tuple(field["path"]) == ("definition", "default_person_ids")

    ids = {i for duty in group["duty_changes"] if duty["key"] == "recurring_series"
           for field in duty["fields"] if assignees(field) for side in sides for i in field.get(side, [])}
    if not ids:
        return changes
    labels = {}
    if can_read_catalogue(actor, "people"):
        query = _people_query(actor).with_only_columns(m.Person.id, m.Person.display_name)
        labels.update(db.execute(query.where(m.Person.id.in_(ids))).all())
    by_name = {}
    for ident in sorted(ids):
        by_name.setdefault(labels.get(ident) or "Unavailable person", []).append(ident)
    for name, matches in by_name.items():
        for n, ident in enumerate(matches, 1):
            labels[ident] = f"{name} ({n})" if len(matches) > 1 else name
    duties = deepcopy(group["duty_changes"])
    for duty in duties:
        if duty["key"] == "recurring_series":
            for field in duty["fields"]:
                if assignees(field):
                    for side in sides:
                        if side in field:
                            field[side] = [labels[i] for i in field[side]]
    return [{**g, "duty_changes": duties} if g is group else g for g in changes]


def _ordered_review_inputs(payload):
    # SQL does not order every outer record collection. Leave nested operator, line and preference lists in order.
    ordered = dict(payload)
    lists = {key for key, _, _, _, shape, _ in snapshot_input_specs() if shape == "listed"}
    for key in (lists | {"rotations", "scheduling_facts"}) & payload.keys():
        ordered[key] = sorted(payload[key], key=lambda row: (row.get("created_at") or "", row.get("seq") or 0, row["id"]))
    if "department_ids" in payload:
        ordered["department_ids"] = sorted(payload["department_ids"])
    return ordered


def _diff(row, workspace, current):
    base = _ordered_review_inputs(verify(row))
    current = _ordered_review_inputs(current)
    changes = []
    settings = {}
    for source in row.included_sources or []:
        reviewed, mandatory = [], False
        if source == "rules":
            old_inputs, new_inputs = (_review_rule_inputs(payload, workspace) for payload in (base, current))
            before, department = map(snapshot_hash, (old_inputs, new_inputs))
            local = before
            if before != department or workspace.rule_adjustments:
                old_facts, new_facts = ([fact for fact in payload.get("scheduling_facts", []) if _workspace_rule(fact, workspace)]
                                        for payload in (base, current))
                saved = _reviewed_rules(old_inputs, old_facts)
                # Personal facts stay live on the rota, even when its captured policy inputs have not changed.
                live_draft = _reviewed_rules(old_inputs, new_facts) if old_facts != new_facts else saved
                now = _reviewed_rules(new_inputs, new_facts) if before != department else live_draft
                if now == live_draft:
                    department = before  # No reviewable department change, even if storage metadata moved.
                here = _reviewed_rules(old_inputs, new_facts, workspace.rule_adjustments) if workspace.rule_adjustments else live_draft
                if here != live_draft:
                    local = department if here == now else snapshot_hash(here)
                from .snapshots import adjustment_source_policies
                overlay = _draft_rule_inputs(workspace, base, current, include_mandatory=True)
                effective = _review_rule_inputs(overlay, workspace)
                admitted = adjustment_source_policies(object_session(workspace), workspace, {p["id"] for p in overlay["policies"]})
                effective["policies"].extend(p for p in admitted if _workspace_rule(p, workspace))
                draft = _reviewed_rules(effective, new_facts, workspace.rule_adjustments)
                reviewed, mandatory = _rule_comparison(saved, now, draft, local_only=before == department)
                if not reviewed:
                    continue
                _review_rank_labels(reviewed, base, current, workspace)
        elif source == "duties":
            duties = _duty_changes(base, current, workspace)
            if not duties:
                continue
            before, department = (snapshot_hash([(item["id"], [(field["path"], field[side]) for field in item["fields"]
                                                   if side in field]) for item in duties])
                                  for side in ("baseline", "department"))
            local = before
        elif source in DEPARTMENT_SETTING_FIELDS:
            field, = DEPARTMENT_SETTING_FIELDS[source]
            if field not in settings:
                old, new = ((side.get("departments", {}).get(workspace.department_id) or {}).get(field)
                            for side in (base, current))
                if old == new:
                    continue
                saved, now = (_review_settings(value, field) for value in (old, new))
                settings[field] = snapshot_hash(saved), snapshot_hash(now), _setting_changes(saved, now, new)
            before, department, fields = settings[field]
            local = before
        else:
            continue  # People and calendars follow live data. Receipts have no captured inputs.
        dept_changed, draft_changed = department != before, local != before
        if not dept_changed and not draft_changed:
            status = "unchanged"
        elif dept_changed and draft_changed and department == local:
            status = "same"
        elif dept_changed and draft_changed:
            status = "conflict"
        elif dept_changed:
            status = "department"
        else:
            status = "draft"
        if status != "unchanged":
            change = {"source": source, "status": status, "snapshot_hash": before,
                      "department_hash": department, "draft_hash": local, "safety": mandatory}
            if source == "rules":
                change["rule_changes"] = reviewed
            elif source == "duties":
                change["duty_changes"] = duties
                if any(f.get("keep_unavailable") for item in duties for f in item["fields"]):
                    change["keep_unavailable"] = True
            elif source in DEPARTMENT_SETTING_FIELDS:
                change.update(setting_field=field, setting_changes=fields)
                if any(f.get("keep_unavailable") for f in fields):
                    change["keep_unavailable"] = True
            changes.append(change)
    return base, current, changes


def refresh(db, actor, command):
    from .services.planning import draft as editable_draft
    from .services.workspace_access import can_edit_visible, require_visible

    preview_only = command.kind.endswith(".preview")
    if preview_only:
        workspace = db.get(m.Workspace, command.target_id)
        require(workspace is not None and workspace.department_id == actor.department_id, "NOT_FOUND", "Record not found", 404)
        access = require_visible(db, actor, workspace)
        require(workspace.status == "draft" and workspace.archived_at is None, "WORKFLOW_STATE",
                "Only an active draft can refresh its baseline", 409)
    else:
        workspace = editable_draft(db, actor, command.target_id, command.expected_revision)
    row = latest(db, workspace.id)
    require(row is not None, "BASELINE_MISSING", "This draft needs a first baseline before its changes can be reviewed", 409)
    from .auth import require_catalogue_read
    if "duties" in row.included_sources:
        require_catalogue_read(actor)
    if "rules" in row.included_sources:
        require_catalogue_read(actor, "policies")
    organisation = db.get(m.Organisation, actor.organisation_id)
    base, current, changes = _diff(row, workspace, scoped_payload(snapshot_inputs(db, organisation), row.included_sources))
    conflicts = [item["source"] for item in changes if item["status"] == "conflict"]
    visible = _display_assignees(db, actor, changes)
    current_hash = snapshot_hash(current)
    comparison_hash = snapshot_hash({"baseline": row.id, "revision": workspace.revision,
                                     "current": current_hash, "changes": visible})
    if preview_only:
        return {"workspace_id": workspace.id, "revision": workspace.revision, "can_apply": can_edit_visible(actor, access),
                "baseline": projection(row), "current_hash": current_hash, "comparison_hash": comparison_hash,
                "changes": visible, "conflicts": conflicts, "ready": not conflicts, "captured_initial": False,
                "local_adjustments": deepcopy(workspace.rule_adjustments or []),
                "target_overrides": deepcopy(workspace.target_overrides or [])}
    payload = dict(command.payload)
    if "snapshot_hash" in payload and "expected_baseline_hash" not in payload:
        payload["expected_baseline_hash"] = payload.pop("snapshot_hash")
    try:
        value = s.WorkspaceBaselineRefreshInput.model_validate(payload)
    except Exception as error:
        require(False, "REFRESH_INPUT_INVALID", "Review the refresh decision fields", 422,
                [{"field": ".", "message": str(error)}])
    require(value.reason is not None, "REASON_REQUIRED", "A reason is required to apply a baseline refresh", 422)
    require(value.expected_comparison_hash == comparison_hash and value.expected_baseline_hash in (None, row.payload_hash),
            "STALE_BASELINE", "The comparison changed. Reload it and review the changes before applying.", 409,
            {"current_baseline_hash": row.payload_hash})
    aliases = {"accept": "use_department", "use_department": "use_department", "keep": "keep_draft", "keep_draft": "keep_draft"}
    selected = {key: aliases[choice] for key, choice in value.decisions.items()}
    require(set(selected) <= {item["source"] for item in changes}, "REFRESH_INPUT_INVALID",
            "Choose an outcome only for a group in this comparison", 422)
    require(set(conflicts) <= set(selected), "REFRESH_DECISION_REQUIRED", "Choose Use department or Keep this draft for each conflict", 409,
            {"conflicts": sorted(conflicts)})
    require(not any(item["safety"] and selected.get(item["source"]) == "keep_draft"
                    for item in changes), "SAFETY_RULE", "Use department for a changed mandatory rule", 409)
    # Score and auto-schedule capture the same generation_defaults value on this baseline schema.
    shared = {item["source"] for item in changes} & {"score", "auto"}
    choices = {selected[key] for key in shared if key in selected}
    require(len(choices) <= 1, "REFRESH_INPUT_INVALID",
            "Score and auto-schedule share department defaults. Choose the same outcome for both.", 422)
    if choices:
        selected.update(dict.fromkeys(shared, choices.pop()))
    require(not any(item.get("keep_unavailable") and selected.get(item["source"]) == "keep_draft" for item in changes),
            "BASELINE_KEEP_UNAVAILABLE", "Historical fields cannot be safely matched. Use the department values.", 409)
    merged = current  # Apply choices to the exact department inputs checked above.
    kept_fields = set()
    for item in changes:
        source = item["source"]
        if selected.get(source) == "keep_draft":
            if source == "duties":
                _keep_duties(merged, base, item["duty_changes"])
                continue
            if source in DEPARTMENT_SETTING_FIELDS:
                ident = workspace.department_id
                field = item["setting_field"]
                if field not in kept_fields:
                    target = merged["departments"][ident]
                    old = (base.get("departments", {}).get(ident) or {}).get(field)
                    current_settings = target.get(field)
                    if field == "generation_defaults":
                        current_settings = s.GenerationOptions.legacy_fairness_window(current_settings)
                        old = s.GenerationOptions.legacy_fairness_window(old)
                    target[field] = _keep_reviewed_settings(current_settings, old, item["setting_changes"])
                    if field == "display_settings" and "autoschedule_animation" in target:
                        target["autoschedule_animation"] = s.AutoscheduleAnimationSettings.model_validate(
                            target[field].get("autoschedule_animation") or {}).model_dump(mode="json")
                    kept_fields.add(field)
                continue
            for key in SOURCE_KEYS[source]:
                if source == "rules" and key in base and key not in LIVE_DRIFT_KEYS and key != "type_lead_ownership":
                    # Keep the original department inputs. The rota reapplies its adjustments separately.
                    merged[key] = ([r for r in current.get(key) or [] if not _workspace_rule(r, workspace)] +
                                   [r for r in base[key] if _workspace_rule(r, workspace)])
    workspace.revision += 1
    # Refreshing immutable department inputs does not edit the rota content;
    # preserve the latest Undo/Redo change-set's content revision.
    workspace.last_edited_by = actor.identity_id
    workspace.validation = None
    new_row = capture_draft_baseline(db, workspace, actor.identity_id,
                                     {"mode": row.scope_mode, "sources": row.requested_sources},
                                     payload=merged, workspace_revision=workspace.revision,
                                     reason="Refreshed draft baseline after reviewed source decisions")
    db.flush()
    return {"workspace_id": workspace.id, "revision": workspace.revision, "applied": True,
            "comparison_hash": comparison_hash, "reviewed_conflicts": conflicts, "decisions": selected,
            "reason": value.reason, "workspace": attach(db, workspace, record(workspace, exclude=("validation",))),
            "baseline": projection(new_row), "snapshot_hash": new_row.payload_hash}


def capture_missing(db, actor, command):
    """Explicitly capture the first baseline for a legacy draft, idempotently."""
    from .services.planning import draft

    workspace = draft(db, actor, command.target_id, command.expected_revision)
    row = latest(db, workspace.id)
    if row is None:
        row = capture_draft_baseline(db, workspace, actor.identity_id,
                                     reason="Captured draft baseline before scheduling")
    else:
        verify(row)
    return {"workspace": attach(db, workspace, record(workspace, exclude=("validation",))),
            "baseline": projection(row), "snapshot_hash": row.payload_hash}
