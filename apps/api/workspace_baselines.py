"""Immutable department-input baselines and auditable three-way refreshes."""
from collections import OrderedDict
from collections.abc import Mapping
from copy import deepcopy
from functools import lru_cache
from itertools import chain
import json
import sys
from threading import Lock
from typing import Annotated, Any, get_args, get_origin
import uuid
from weakref import ref

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import and_, case, func, null, select, true
from sqlalchemy.orm import defer, object_session
from sqlalchemy.orm.attributes import set_committed_value

from . import models as m
from .errors import require
from .serialization import clear_generation_recovery_marker, generation_defaults_record, json_value, record
from .settings import Settings
from .snapshots import SNAPSHOT_INPUT_BASELINE, checked_policy_shapes, snapshot_hash, snapshot_inputs, snapshot_input_specs
from packages.contracts import schemas as s
from packages.domain.conditions import SAFETY_SCOPE_DEFINITIONS, active_rules, safety_scope_uses_changes
from packages.domain.generation_scope import selected_session_ids
from packages.domain.input_manifest import (FIELDS as INPUT_FIELDS, bound_policy_ids, catalogue_overlay_input,
                                            draft_covered_slots, multiple_versions, policy_input)
from packages.domain.rule_lines import fact_policy, seeded_policies
from packages.domain.time import aware
from packages.domain.validation import TYPE_LABEL_FIELDS, ancestor_ids


# Rollback-safe stored format (Delivery ruling on issue 204): read schema 1 and 2, write schema 1.
# A later release switches writing to 2 once its rollback target reads 2.
BASELINE_WRITE_SCHEMA_VERSION = 1
# Schema 2 captures every configured family for every source group; department values are only defaults.
FULL_CAPTURE_SCHEMA_VERSION = 2
BASELINE_READ_SCHEMA_VERSIONS = frozenset({1, FULL_CAPTURE_SCHEMA_VERSION})
_OMITTED_DEFAULT_HASH_VERSION = 4
_OMITTED_HASH_VERSION_BY_SOURCE = {"calendars": 2, "rules": 4, "duties": 3}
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
_DEPARTMENT_FIELDS = SNAPSHOT_INPUT_BASELINE["departments"].fields
DEPARTMENT_SETTING_FIELDS = {
    source: fields for source in SOURCE_NAMES
    if (fields := [field for field, groups in _DEPARTMENT_FIELDS.items() if source in groups])
}
SOURCE_KEYS = {source: {key for key, spec in SNAPSHOT_INPUT_BASELINE.items() if source in spec.groups}
               | ({"departments"} if source in DEPARTMENT_SETTING_FIELDS else set())
               for source in SOURCE_NAMES}
CAPTURED_GENERATION_STATES = frozenset({"draft", "submitted", "approved"})
ALWAYS_KEYS = {"organisation", "departments", "department_ids"}
# Payload keys holding every family a draft captures as configuration, projected through folded families.
CONFIGURED_KEYS = frozenset(spec.payload_key or key for key, spec in SNAPSHOT_INPUT_BASELINE.items()
                            if spec.classification != "live" and (spec.groups or spec.fields))
# Every payload key the registry can project. Leave, requests and other window facts have no source group,
# and folded families (tag members) never arrive as keys of their own.
PROJECTED_PAYLOAD_KEYS = frozenset(spec.payload_key or key for key, spec in SNAPSHOT_INPUT_BASELINE.items()
                                   if spec.groups) | ALWAYS_KEYS
# Schema 2 coverage contract. It is fixed for the format: a family the registry gains later is not in it,
# is captured once it exists and otherwise follows the department, as uncaptured families do in schema 1.
FULL_CAPTURE_V2_CONFIGURED = {
    **dict.fromkeys(("capabilities", "categories", "cohorts", "date_sets", "departments", "location_types",
                     "locations", "operating_calendars", "programmes", "resource_pools", "rotation_types",
                     "services", "tags", "types"), dict),
    **dict.fromkeys(("exceptions", "policies", "policy_seed_lines", "recurring_series", "source_bindings"), list),
}
FULL_CAPTURE_V2_STORED = {
    **FULL_CAPTURE_V2_CONFIGURED, "organisation": dict, "department_ids": list, "people": dict,
    **dict.fromkeys(("closures", "eligibilities", "grants", "memberships", "mentorships", "programme_memberships",
                     "rotations", "scheduling_facts", "type_lead_ownership"), list),
}
# Families the registry gained after the format was fixed: a new capture must hold them, an older one may not.
FULL_CAPTURE_V2_LATER = {"catalogue_conversions": list}
LIVE_SAFETY_KINDS = frozenset(s.NEVER_OVERRIDDEN)
ZERO_LIMIT_KINDS = frozenset({"max_duties", "max_hours", "max_consecutive_days", "max_consecutive_weekends", "block_quota"})
LIVE_DRIFT_KEYS = frozenset(key for key, spec in SNAPSHOT_INPUT_BASELINE.items() if spec.classification == "live")
LIVE_QUALIFICATION_KEYS = tuple(key for key, spec in SNAPSHOT_INPUT_BASELINE.items()
                                if key in LIVE_DRIFT_KEYS and spec.overlay == "qualification")
_ISSUED_QUALIFICATION_DEFINITIONS = tuple(
    key for key, spec in SNAPSHOT_INPUT_BASELINE.items() if key not in LIVE_DRIFT_KEYS and spec.overlay == "qualification"
)
_OPERATIONAL_KEYS = tuple(key for key, spec in SNAPSHOT_INPUT_BASELINE.items() if spec.overlay == "operational")
_OPENING_KEYS = tuple(key for key, spec in SNAPSHOT_INPUT_BASELINE.items() if spec.overlay == "openings")
_DEPARTMENT_INPUT_KEYS = frozenset(spec.key for spec in snapshot_input_specs() if spec.scope == "department")
LIVE_OPERATIONAL_KEYS = tuple(key for key in _OPERATIONAL_KEYS if key in LIVE_DRIFT_KEYS)
_LIVE_TAG_MEMBER_KINDS = SNAPSHOT_INPUT_BASELINE["tag_members"].live_member_kinds
LIVE_VALIDITY_FIELDS = tuple(m.Effective.__annotations__)
LIVE_VALIDITY_SOURCES = {spec.key: spec.model for spec in snapshot_input_specs() if spec.baseline.live_validity}
REVIEWED_CATALOGUES = {
    spec.key: spec.model.__tablename__ for spec in snapshot_input_specs()
    if spec.scope == "department" and spec.baseline.classification != "live"
    and {"duties", "calendars"}.intersection(spec.baseline.groups)
    and spec.model.__tablename__ in s.CATALOGUE_SCHEMAS
}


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


def _projected_policy_alias(policy, bound_ids, *, role):
    """Name an unbound copy by its source and its role in the overlay."""
    if policy["id"] in bound_ids:
        return _distinct_live_policy(policy)
    source_id = policy["id"]
    key = json.dumps(["workspace-policy-projection", source_id, role], separators=(",", ":"))
    ident = str(uuid.uuid5(uuid.NAMESPACE_OID, key))
    return {**deepcopy(policy), "id": ident, "_source_policy_id": source_id}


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
    if not definition.get("listed_only") and len(indexes) < len(original):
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
    whole = s.has_quota_policy(rule)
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
        zeros[index] = line if whole else _project_maximum(entry, rule, line)
    if not zeros:
        return None
    if whole:
        # An exact pair is the unit of validation and precedence. Select the live
        # bound at primitive expansion, keeping even positive donors intact.
        projected = deepcopy({**policy, "definition": definition, "_zero_max_projection": True})
        for index, line in enumerate(projected["definition"]["rule"]["lines"]):
            if index not in zeros:
                line["_source_default_only"] = True
        return projected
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
    whole = s.has_quota_policy(rule)
    delegated = set(policy.get("_live_zero_line_ids", ()))
    for index, line in enumerate(rule.get("lines") or []):
        live = live_lines.get(line.get("id")) or {}
        covered = ({key: value for key, value in line.items() if key != "numbers"} ==
                   {key: value for key, value in live.items() if key != "numbers"}
                   and (live.get("numbers") or {}).get("max", {}).get("value") == 0
                   and (live.get("numbers") or {}).get("max", {}).get("level", "mandatory") == "mandatory")
        numbers = line.get("numbers") or {}
        maximum = numbers.get("max") or {}
        if covered and maximum.get("value") == 0 and maximum.get("level", "mandatory") == "mandatory":
            delegated.add(line["id"])
            numbers = {key: value for key, value in numbers.items() if key != "max"}
        if numbers and not whole:
            lines.append((index, _with_catalogue_numbers(line, numbers)))
    if whole:
        return _delegate_catalogue_zeros(policy, delegated)
    if not lines:
        return None
    return {**deepcopy(policy), "definition": {**deepcopy(definition),
        "rule": {**deepcopy(rule), "lines": _indexed_catalogue_lines(lines)}}}


def _without_projected_catalogue_zeros(policy, zero):
    # Keep line definitions for specificity and inherited strengths. Only the zero projection emits these caps.
    zero_lines = {line["id"] for line in zero["definition"]["rule"]["lines"] if not line.get("_source_default_only")}
    return _delegate_catalogue_zeros(policy, zero_lines)


def _delegate_catalogue_zeros(policy, zero_lines):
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


def _captured_safety_numbers(policy):
    from packages.contracts.rule_catalogue import catalogue_entry, slot_for_number

    definition = policy["definition"]
    rule = definition["rule"]
    entry = catalogue_entry(rule["id"], rule.get("catalogue_version", 1))
    if not entry:
        return policy
    projected = []
    for index, line in enumerate(rule.get("lines") or ()):
        numbers = line.get("numbers") or {}
        kept = {}
        for key, number in numbers.items():
            slot = slot_for_number(entry, key, rule, line, numbers)
            if slot["kind"] in LIVE_SAFETY_KINDS and not slot["advisory"]:
                kept[key] = number
        if kept:
            projected.append((index, _with_catalogue_numbers(line, kept)))
    if not projected:
        return None
    if len(projected) == len(rule["lines"]) and all(
            line["numbers"] == rule["lines"][index]["numbers"] for index, line in projected):
        return policy
    return {**policy, "definition": {**definition, "rule": {**rule, "lines": _indexed_catalogue_lines(projected)}}}


def _same_catalogue_safety(saved, live, *, current_mandatory):
    """Check governance and source bindings before comparing the effective scopes and limits."""
    if any(row["definition"]["rule"]["kind"] != "catalogue" for row in (saved, live)):
        return False
    captured, current = _captured_safety_numbers(saved), _captured_safety_numbers(live)
    if captured is None or current is None or policy_input(captured, live=True) != policy_input(current, live=True):
        return False
    # Review takes ordinary limits from the current rule. Draft rechecks can
    # still need both versions of those limits, even if the safety slots agree.
    return (catalogue_overlay_input(saved, include_mandatory=not current_mandatory)
            == catalogue_overlay_input(live, include_mandatory=not current_mandatory))


def _catalogue_ancestors(row, current_by_id):
    """Follow approved edits only through retired versions of the same department entry."""
    rule = row["definition"]["rule"]
    if rule.get("kind") != "catalogue" or not row.get("approved_by"):
        return

    def predecessors(policy):
        definition = policy["definition"]
        return [*(definition.get("merged_ids") or ()), definition.get("replaces_id")]

    seen, pending = {row["id"]}, predecessors(row)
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
            yield previous
            pending.extend(predecessors(old))


def _draft_rechecks(frozen, current, live, bound_ids, *, saved_seeds, live_seeds, independent_ids):
    """Drafts retain captured objectives. Only new mandatory obligations come from live mixed rules."""
    captured = {p["id"]: p for p in frozen if p["status"] == "active" and p.get("active", True)}
    by_id = {p["id"]: p for p in current}
    independent_ids = independent_ids | {ident for p in chain(frozen, current)
                                         for ident in p["definition"].get("overrides") or ()}
    bound_ids = bound_ids | independent_ids
    seeded_saved = {row["id"]: row for row in seeded_policies(captured.values(), saved_seeds)} if saved_seeds else captured
    seeded_live = seeded_policies(live, live_seeds) if live_seeds else live
    retained, rechecks = set(), []
    for policy, live_comparison in zip(live, seeded_live, strict=True):
        rule = policy["definition"]["rule"]
        if rule["kind"] in ("catalogue", "block_quota"):
            saved = captured.get(policy["id"])
            if saved is None:
                saved = next((captured[key] for key in _catalogue_ancestors(policy, by_id)
                              if key in captured and captured[key]["definition"]["rule"].get("catalogue_version", 1)
                              == rule.get("catalogue_version", 1)), None)
            bound = policy["id"] in bound_ids or (saved is not None and saved["id"] in bound_ids)
            saved_comparison = seeded_saved.get(saved["id"]) if saved is not None else None
            # A seed pinned to the capture has done its job once its exact line
            # is stored on the restored source. Keep every other revision pin.
            materialized_seed = (saved is not None and saved["id"] == policy["id"]
                                 and saved_comparison is not saved and live_comparison is policy
                                 and saved_comparison["definition"]["rule"] == rule
                                 and policy["id"] not in independent_ids)
            if materialized_seed:
                covered = draft_covered_slots(saved_comparison, live_comparison, bound=False)
            else:
                covered = draft_covered_slots(saved, policy, bound=bound)
            if covered is not None:
                if saved is not None:
                    retained.add(saved["id"])
                policy = {**policy, "_draft_exclusions": {"advisory": True, "slots": covered}}
        rechecks.append(policy)
    return rechecks, retained


def _overlay_zero_limits(frozen, current, safety_ids=(), *, bound_ids=(), draft=False):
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

    successors = {}
    for ident in live_zeros:
        for previous in _catalogue_ancestors(current_by_id[ident], current_by_id):
            successors.setdefault(previous, set()).add(ident)

    out = []
    for policy in frozen:
        source_id = policy.get("_source_policy_id", policy.get("id"))
        candidates = successors.get(source_id, ())
        live_id = next(iter(candidates)) if source_id not in live_zeros and len(candidates) == 1 else source_id
        live_zero = live_zeros.get(live_id)
        if live_zero is None or (saved_zero := _zero_limit_policy(policy)) is None:
            out.append(policy)
            continue
        if draft and policy["definition"]["rule"]["kind"] == "block_quota":
            # A legacy line can own both a zero and a target. Delegate the
            # matching bound to the dated live zero without losing its target.
            bound = source_id in bound_ids and policy.get("revision") != live_zero.get("revision")
            covered = draft_covered_slots(live_zero, policy, bound=bound)
            if covered is not None:
                out.append({**policy, "_draft_exclusions": {"slots": covered}})
                continue
        zero_lines = saved_zero["definition"]["rule"].get("lines", ())
        inherits_level = any(line["numbers"]["max"].get("level", "mandatory") is None
                             for line in zero_lines if "max" in line["numbers"])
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
        if draft and zero["definition"]["rule"]["kind"] == "block_quota":
            zero["_draft_exclusions"] = {"advisory": True}
        zero.update(_live_zero=True, _source_policy_id=source_id)
        out.append(_projected_policy_alias(zero, bound_ids, role="zero-limit") if source_id in retained_ids else zero)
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


def _strictest_policy(frozen, live, kind, *, include_mandatory=False, bound_ids=()):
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
        return [frozen, _projected_policy_alias(live, bound_ids, role="strictest")]
    if kind == "team_lead_requirement":
        merged = deepcopy(live)
        # Keep the captured identity for the draft grouping. Conflict targets below name the editable live line.
        merged["id"] = frozen.get("id", merged.get("id"))
        frozen_lines = ((frozen.get("definition") or {}).get("rule") or {}).get("lines") or []
        lines = ((merged.get("definition") or {}).get("rule") or {}).get("lines") or []

        def place_key(line):
            # The live line supplies Who and group order. Neither changes the place of the safety bounds.
            settings = dict(line.get("settings") or {})
            lead_settings = {key: value for key, value in (settings.pop("team_lead_requirement", None) or {}).items()
                             if key != "selection_order"}
            if lead_settings:
                settings["team_lead_requirement"] = lead_settings
            return line.get("where"), settings

        sources = {}
        for index, line in enumerate(lines):
            match = next(((n, old) for n, old in enumerate(frozen_lines)
                          if place_key(old) == place_key(line)), None)
            if match is None:
                continue
            old_index, old_line = match
            bound_sources = {}
            live_values = {}
            for key in ("min", "max"):
                old_number = (old_line.get("numbers") or {}).get(key) or {}
                new_number = (line.get("numbers") or {}).get(key) or {}
                live_source = {"policy_id": live["id"], "revision": live.get("revision", 1),
                               "line_id": line["id"], "line_index": index, "slot": key}
                bound_sources[key] = live_source
                if "value" in old_number and "value" in new_number:
                    live_values[key] = new_number["value"]
                    value = _strict_value(
                        "team_lead_requirement", "minimum" if key == "min" else "maximum",
                        old_number.get("value"), new_number.get("value"))
                    if value != new_number["value"]:
                        bound_sources[key] = {"policy_id": frozen["id"], "revision": frozen.get("revision", 1),
                                              "line_id": old_line["id"], "line_index": old_index,
                                              "slot": key, "captured": True}
                    new_number["value"] = value
            old_settings = (old_line.get("settings") or {}).get("team_lead_requirement") or {}
            new_settings = line.setdefault("settings", {}).setdefault("team_lead_requirement", {})
            if old_settings.get("continuity") == "continuous" or new_settings.get("continuity") == "continuous":
                new_settings["continuity"] = "continuous"
            if old_settings.get("count_scope") == "concurrent_duties" or new_settings.get("count_scope") == "concurrent_duties":
                new_settings["count_scope"] = "concurrent_duties"
            numbers = line.get("numbers") or {}
            minimum = (numbers.get("min") or {}).get("value")
            maximum = (numbers.get("max") or {}).get("value")
            if isinstance(minimum, (int, float)) and isinstance(maximum, (int, float)) and maximum < minimum:
                # Keep the authored line valid. Rule expansion reads the two effective bounds separately.
                target = {"policy_id": live["id"], "line_id": line["id"], "line_index": index}
                sources[line["id"]] = {
                    key: {"bound": {**bound_sources[key], "value": numbers[key]["value"]},
                          "target": {**target, "slot": key}} for key in ("min", "max")}
                for key, value in live_values.items():
                    numbers[key]["value"] = value
        if sources:
            merged["_lead_count_sources"] = sources
        return [merged]

    if _rule_shape(frozen, kind) != _rule_shape(live, kind):
        return [frozen, _projected_policy_alias(live, bound_ids, role="strictest")]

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
                        return [frozen, _projected_policy_alias(
                            {**live, "_live_mandatory_recheck": True}, bound_ids, role="strictest-mandatory")]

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
                    return [frozen, _projected_policy_alias(live, bound_ids, role="strictest")]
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
        target = next((candidate for candidate in destination_rules
                       if candidate.get("kind") == kind and shape(candidate, kind) == shape(source_rule, kind)
                       and (candidate.get("starts_on") or "") <= (source_rule.get("starts_on") or "")
                       and (candidate.get("ends_on") or "\uffff") >= (source_rule.get("ends_on") or "\uffff")), None)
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


def follow_uncaptured_inputs(payload, current, included):
    captured = set().union(*(SOURCE_KEYS[name] for name in included))
    for key, spec in SNAPSHOT_INPUT_BASELINE.items():
        if spec.groups and spec.classification != "live" and key in current and (key not in captured or key not in payload):
            payload[key] = current[key]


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
    return {field: department[field] for field, groups in _DEPARTMENT_FIELDS.items() if not groups and field in department}


def _tag_members(tag, *, live):
    return {kind: ids for kind, ids in tag.get("members", {}).items() if (kind in _LIVE_TAG_MEMBER_KINDS) == live}


def _safety_policy_ids(policies):
    return {row.get("id") for row in policies if isinstance(row.get("definition"), dict)
            and isinstance(row["definition"].get("rule"), dict) and s.safety_rule(row["definition"])}


def _safety_scope_values(key, row):
    if key == "tags":
        return row["name"], row.get("members", {})
    if key == "locations":
        return row.get("parent_id")
    fields = ("active", "entries") if key == "date_sets" else (*LIVE_VALIDITY_FIELDS, "programme_id")
    return tuple(row.get(field) for field in fields)


def safety_selector_currency(db, actor):
    """Bind prospective selectors before an inactive proposal can affect a baseline check token."""
    from .snapshots import activation_shared_inputs

    current = activation_shared_inputs(db, db.get(m.Organisation, actor.organisation_id))
    return snapshot_hash({key: {
        ident: _safety_scope_values(key, row) for ident, row in current[key].items()
        if row.get("department_id") == actor.department_id
    } for key in {*SAFETY_SCOPE_DEFINITIONS.values(), "tags"}})


def _scope_revision(row):
    return row["id"], row.get("revision", 1)


def moved_places(draft, current, department_id):
    """The department's rooms and pools that a duty type reads otherwise today than the draft would: the kind of a room,
    the places around it and the area of a pool. Nothing is said of one that did not move."""
    before, after = draft.get("locations") or {}, current["locations"]

    def around(rows, ident):
        return rows[ident].get("location_type_id"), ancestor_ids({"locations": rows}, ident)
    rooms, pools = {}, {}
    if any(ident in after and (row.get("location_type_id"), row.get("parent_id")) !=
           (after[ident].get("location_type_id"), after[ident].get("parent_id")) for ident, row in before.items()):
        for ident in before.keys() & after.keys():
            if after[ident]["department_id"] == department_id and (now := around(after, ident)) != around(before, ident):
                rooms[ident] = {"kind": now[0], "areas": now[1]}
    live = current.get("resource_pools") or {}
    for ident, row in (draft.get("resource_pools") or {}).items():
        if ident in live and row["department_id"] == department_id and row.get("location_id") != live[ident].get("location_id"):
            pools[ident] = live[ident].get("location_id")
    kinds = {ident: row for ident, row in (current.get("location_types") or {}).items()
             if ident in {room["kind"] for room in rooms.values()} and ident not in (draft.get("location_types") or {})}
    return {"rooms": rooms, "pools": pools, "kinds": kinds} if rooms or pools else None


CALENDAR_FIELDS = INPUT_FIELDS["operating_calendars"]  # everything a check reads of a calendar


def _working_days(data, department_id, clinics):
    """What sizes a quota in a part of its period: the department's calendar or its weekend, and the calendars of the
    clinics where its rotations take place."""
    department = (data.get("departments") or {}).get(department_id) or data.get("department") or {}
    calendars, services = data.get("operating_calendars") or {}, data.get("services") or {}

    def kept(idents):
        return {ident: {key: calendars[ident].get(key) for key in CALENDAR_FIELDS}
                for ident in sorted(idents) if ident in calendars}
    own = department.get("operating_calendar_id")
    held = {ident: services[ident].get("calendar_id") for ident in sorted(clinics) if ident in services}
    return {"department": {"operating_calendar_id": own, **({"weekend_days": department["weekend_days"]}
                                                            if not own and "weekend_days" in department else {})},
            "department_calendar": kept({own} - {None}), "clinics": held, "clinic_calendars": kept(set(held.values()) - {None})}


def _moved_working_days(frozen, current, department_id, date_sets):
    """Today's working days of the department, and which part of them moved; None where they are as the draft has them."""
    clinics = {row["service_id"] for row in current.get("rotations") or () if row["department_id"] == department_id and row.get("service_id")}
    before, after = (_working_days(data, department_id, clinics) for data in (frozen, current))

    def moved(*keys, calendars):
        rules = (rule for row in after[calendars].values() for rule in (row["definition"] or {}).get("date_set_rules") or ())
        return any(before[key] != after[key] for key in (*keys, calendars)) or any(rule["date_set_id"] in date_sets for rule in rules)
    parts = [part for part, changed in (("department", moved("department", calendars="department_calendar")),
                                        ("clinics", moved("clinics", calendars="clinic_calendars"))) if changed]
    return {**after, "moved": parts} if parts else None


def _changed_lists(frozen, current, department_id):
    """Return today's rows of every list that moved since the draft was made, and the entries that moved."""
    captured_tags = frozen.get("tags") or {}
    live_tags = current.get("tags") or {}

    inputs, changes = {}, {}
    granted_skills = {grant["capability_id"] for grant in current.get("grants", []) if not grant.get("revoked")}
    for key in {*SAFETY_SCOPE_DEFINITIONS.values(), "tags"}:
        before = frozen.get(key) or {}
        after = current.get(key) or {}
        if key == "tags":
            before = {ident: {**tag, "members": {**_tag_members(tag, live=False),
                                                **_tag_members(live_tags.get(ident, {}), live=True)}}
                      for ident, tag in captured_tags.items()}
        changed = {ident for ident in before.keys() | after.keys()
                   if ident not in before or ident not in after
                   or _safety_scope_values(key, before[ident]) != _safety_scope_values(key, after[ident])}
        if key == "capabilities":
            changed &= granted_skills
        if key == "locations":
            changed = {parent for ident in changed for places in (before, after)
                       for parent in ancestor_ids({"locations": places}, ident)}
        if changed:
            inputs[key] = after
            changes[key] = changed
    if "tags" in changes:
        changes["tags"].update(row[ident]["name"].lower() for row in (captured_tags, live_tags)
                               for ident in changes["tags"] & row.keys())
        # Preserve the normal tag names held by each person when today's view has a different definition.
        inputs["_safety_person_tags"] = {ident: {"tags": row.get("tags", [])}
                                         for ident, row in (current.get("people") or {}).items()}
    if department_id and (days := _moved_working_days(frozen, current, department_id, changes.get("date_sets", ()))):
        changes["working_days"] = days
    return inputs, changes, (captured_tags, live_tags)


def _current_safety_scopes(frozen, current, policies, *, department_id=None, lists=None):
    """Split differently bound safety obligations before combining numeric limits."""
    inputs, changes, tag_views = lists or _changed_lists(frozen, current, department_id)
    if not changes:
        return inputs, {}
    affected = {}
    for policy in policies:
        if not s.safety_rule(policy["definition"]):
            continue
        projected = (_captured_safety_numbers(policy)
                     if policy["definition"]["rule"]["kind"] == "catalogue" else policy)
        if projected is not None and safety_scope_uses_changes(
                projected["definition"], changes, tag_views=tag_views):
            affected[_scope_revision(policy)] = projected
    return inputs, affected


def _ordinary_kinds(policy):
    """The kinds of mandatory limits, safety kinds apart, that a rule can hold; expansion decides a blank strength."""
    from packages.contracts.rule_catalogue import catalogue_entry, slot_for_number
    from packages.domain.rule_lines import strength_of

    definition = policy["definition"]
    rule = definition["rule"]
    if policy.get("status", "active") != "active" or not policy.get("active", True):
        return set()
    if rule["kind"] != "catalogue":
        mandatory = definition.get("severity", "mandatory") == "mandatory" and not s.safety_rule(definition)
        return {rule["kind"]} if mandatory else set()
    entry = catalogue_entry(rule["id"], rule.get("catalogue_version", 1))
    if entry is None:
        return set()
    kinds = set()
    for line in rule.get("lines") or ():
        numbers = line.get("numbers") or {}
        for key, number in numbers.items():
            if strength_of(number) in (None, "mandatory"):
                kinds.add(slot_for_number(entry, key, rule, line, numbers)["kind"])
    return kinds - s.NEVER_OVERRIDDEN


def binds_on_todays_lists(definition):
    """Whether a rule, once active, holds a mandatory limit; a check of it is then only as current as today's lists."""
    return s.safety_rule(definition) or bool(_ordinary_kinds({"definition": definition}))


def sized_by_working_days(policy, moved):
    """Whether a mandatory quota is made smaller in a part of its period, by days that moved: every least number, and
    whichever the rule asks for. The clinics' calendars count only where the rule counts by rotation."""
    def sized(settings, sides):
        bounds = settings.get("proration_bounds")
        return ("minimum" in sides if bounds is None else bool(sides) if bounds == "both" else bounds in sides) and (
            "department" in moved or settings.get("proration_basis") == "rotation_weekdays")

    if "block_quota" not in _ordinary_kinds(policy):
        return False
    rule = policy["definition"]["rule"]
    if rule["kind"] != "catalogue":
        return sized(rule, {"minimum", "maximum"} if rule["comparison"] == "range" else {rule["comparison"]})
    sides = {"min": "minimum", "max": "maximum"}
    return any(sized((line.get("settings") or {}).get("block_quota") or {}, {sides[key] for key in line.get("numbers") or {} if key in sides})
               for line in rule.get("lines") or ())


def _needs_todays_lists(policy, memberships, changes, tag_views):
    """A rule that names a moved entry; or a quota, which counts a person's days in the department by their rank, and
    the working days of a part of its period."""
    kinds = _ordinary_kinds(policy)
    return bool(kinds) and (
        "working_days" in changes and sized_by_working_days(policy, changes["working_days"]["moved"]) or
        "block_quota" in kinds and any(row["category_id"] in changes.get("categories", ()) for row in memberships)
        or safety_scope_uses_changes(policy["definition"], changes, tag_views=tag_views))


def bind_todays_lists(data, lists):
    """Let every mandatory limit read today's lists, as safety kinds do; advice keeps the draft's lists.

    The rule stays one rule: ``active_rules`` decides line by line, because only expansion knows a strength left blank.
    """
    inputs, changes, tag_views = lists
    if not changes:
        return
    moved = [not policy.get("_current_safety_scope")
             and _needs_todays_lists(policy, data.get("memberships", ()), changes, tag_views) for policy in data["policies"]]
    # A duty type's own lead, from before such rules existed, names lists in its conditions too.
    leads = any(safety_scope_uses_changes(lead, changes, tag_views=tag_views) for row in (data.get("types") or {}).values()
                if (lead := (row.get("definition") or {}).get("lead")))
    if leads:
        data["_current_safety_scope_inputs"] = inputs
    if any(moved):
        data["policies"] = [{**policy, "_todays_lists": True} if needs else policy
                            for policy, needs in zip(data["policies"], moved, strict=True)]
        days = changes.get("working_days")
        if days and any(needs and sized_by_working_days(policy, days["moved"]) for policy, needs in zip(data["policies"], moved, strict=True)):
            inputs = {**inputs, "_working_days": days}
        data["_current_safety_scope_inputs"] = inputs


def reads_todays_lists(before, current, policy):
    """Whether a changed rule reads today's lists, or did before."""
    _, changes, tag_views = _changed_lists(before, current, policy["department_id"])
    return bool(changes) and (any(row["id"] == policy["id"] and "_todays_lists" in row for row in before["policies"])
                              or _needs_todays_lists(policy, before.get("memberships", ()), changes, tag_views))


def prospective_safety_policies(frozen, current, overrides):
    """Simulate activation before resolving safety scope on the captured and current catalogues."""
    active = [row for row in overrides if row["status"] == "active" and row.get("active", True)
              and s.safety_rule(row["definition"])]
    if not active:
        return {}, set()
    by_id = {row["id"]: row for row in current["policies"]}

    def predecessors(row):
        definition = row["definition"]
        return (set(definition.get("merged_ids") or ()) | {definition.get("replaces_id")}) - {None, row["id"]}

    related = {row["id"]: predecessors(row) for row in active}
    replaced = set().union(*related.values())
    prior = [row for row in (*frozen.get("policies", ()), *current["policies"])
             if row["id"] in related.keys() | replaced and row["status"] == "active" and row.get("active", True)]
    _, affected = _current_safety_scopes(frozen, current, [*checked_policy_shapes(prior), *active])
    affected_ids = {ident for ident, _revision in affected}
    selected = {row["id"]: row for row in active
                if row["id"] in affected_ids or related[row["id"]] & affected_ids}
    if not selected:
        return {}, set()

    retired = set().union(*(related[ident] for ident in selected))
    explicit = {row["id"]: row for row in overrides
                if row["status"] == "retired" and s.safety_rule(row["definition"])}
    prospective = dict(explicit)
    for ident in retired - selected.keys():
        if ident not in explicit and ident in by_id and by_id[ident]["status"] == "active":
            previous = by_id[ident]
            prospective[ident] = {**previous, "status": "retired", "active": False, "revision": previous["revision"] + 1}
    for ident, row in selected.items():
        previous = by_id.get(ident)
        advances = previous and (previous["status"] == "proposed" or previous["definition"] != row["definition"])
        prospective[ident] = {**row, "revision": row["revision"] + int(bool(advances))}
    return prospective, set(selected) | explicit.keys()


def _drift_group_hash(payload, source, department_id=None, *, workspace_id=None):
    """Hash only refreshable baseline inputs; live person data is never a refresh conflict."""
    return snapshot_hash(_drift_group(payload, source, department_id, workspace_id=workspace_id))


def _workspace_rule(row, department_id, workspace_id):
    source = row.get("source") if isinstance(row.get("source"), dict) else row
    definition = source.get("definition")
    return (source.get("department_id") == department_id and
            (not isinstance(definition, dict) or definition.get("workspace_id") in (None, workspace_id)))


def _drift_group(payload, source, department_id=None, *, tag_owners=None, workspace_id=None):
    value = {key: item for key, item in group_payload(payload, source).items() if key not in LIVE_DRIFT_KEYS}
    if department_id is not None:
        def belongs(row):
            return row.get("department_id", (tag_owners or {}).get(row.get("id"))) == department_id

        if source == "rules" and workspace_id is not None:
            for key in {"policies", "source_bindings"} & value.keys():
                value[key] = [row for row in value[key] if _workspace_rule(row, department_id, workspace_id)]
            if "policies" in value and "policy_seed_lines" in value:
                policy_ids = {row["id"] for row in value["policies"]}
                value["policy_seed_lines"] = [row for row in value["policy_seed_lines"] if row["policy_id"] in policy_ids]
        for key in value.keys() & (_DEPARTMENT_INPUT_KEYS - {"source_bindings"}):
            rows = value[key]
            if isinstance(rows, dict):
                value[key] = {ident: row for ident, row in rows.items() if belongs(row)}
            elif isinstance(rows, list):
                value[key] = [row for row in rows if belongs(row)]
    if "tags" in value:
        value["tags"] = {ident: {**{k: v for k, v in tag.items() if k != "department_id"},
                                  "members": _tag_members(tag, live=False)}
                         for ident, tag in value["tags"].items()}
    if "exceptions" in value:
        safety_ids = _safety_policy_ids(value.get("policies") or [])
        value["exceptions"] = sorted((row for row in value["exceptions"] if row.get("policy_id") in safety_ids),
                                     key=lambda row: row["id"])
    if "recurring_series" in value:
        value["recurring_series"] = sorted(value["recurring_series"], key=lambda row: row["id"])
    for key in LIVE_VALIDITY_SOURCES:
        if key in value:
            ignored = (*LIVE_VALIDITY_FIELDS, "revision", *(TYPE_LABEL_FIELDS if key == "types" else ()))
            value[key] = {ident: {field: item for field, item in row.items() if field not in ignored}
                          for ident, row in (value[key] or {}).items()}
    if source in DEPARTMENT_SETTING_FIELDS:
        departments = payload.get("departments", {})
        ids = departments if department_id is None else departments.keys() & {department_id}
        value["departments"] = {ident: frozen_department_settings(payload, ident, [source]) for ident in ids}
    return value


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


def _current_safety_inputs(db, workspace, organisation, current):
    source = (current or {}).get("organisation") or {}
    source_id = source.get("id")
    if source_id is not None and source_id != organisation.id:
        raise ValueError("Snapshot inputs belong to another organisation")
    required_keys = {"policies", "exceptions", "types", "locations", "tags", *SAFETY_SCOPE_DEFINITIONS.values()}
    if (
        source_id is None
        or source.get("input_revision") != organisation.input_revision
        or source.get("availability_revision") != organisation.availability_revision
        or not required_keys <= current.keys()
    ):
        return _live_safety_snapshot(db, workspace)
    return current


def _draft_catalogue_limits(key, row, before, live):
    if key == "resource_pools" and live is not None:
        return {**row, "capacity": min((before or row)["capacity"], live["capacity"])}
    if key == "types" and before is not None and live is not None:
        fields = ("requirements", "supervision")
        captured_safety = {field: before["definition"].get(field) for field in fields}
        live_safety = {field: live["definition"].get(field) for field in fields}
        if captured_safety != live_safety:
            return {**row, "draft_safety": {"captured": captured_safety, "live": live_safety}}
    return row


def _destination_referenced(workspace, current, target_ids):
    # The captured source cannot stand in for an independently named destination.
    references = chain(current.get("exceptions") or (), current.get("policy_seed_lines") or (),
                       workspace.rule_adjustments or (), workspace.target_overrides or ())
    if any(row["policy_id"] in target_ids for row in references):
        return True

    def references_target(line):
        pins = (line.get("source_bindings") or {}).values()
        settings = (line.get("settings") or {}).values()
        return (any(pin.get("policy_id") in target_ids for pin in pins)
                or any(target_ids.intersection(rule.get("required_policy_ids") or ()) for rule in settings))

    for fact in current.get("scheduling_facts", ()):
        if fact.get("status") != "active" or not fact.get("on", True):
            continue
        data = fact["data"]
        if (data.get("goal_ref") or {}).get("policy_id") in target_ids or references_target(data.get("line") or {}):
            return True
    for policy in current["policies"]:
        if policy["id"] in target_ids or policy["status"] != "active" or not policy.get("active", True):
            continue
        definition = policy["definition"]
        rule = definition["rule"]
        if (target_ids.intersection(definition.get("overrides") or ())
                or target_ids.intersection(rule.get("required_policy_ids") or ())
                or references_target(rule) or any(map(references_target, rule.get("lines") or ()))):
            return True
    return False


def _equivalent_conversion(db, workspace, input_revision, frozen, current):
    """Unverifiable historical evidence leaves the ordinary overlay intact."""
    if not current.get("source_bindings"):
        return None
    try:
        return _match_conversion(db, workspace, input_revision, frozen, current)
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        # Only the optional proof can fail here. Active rule validation runs before this comparison.
        return None


def _match_conversion(db, workspace, input_revision, frozen, current):
    from .services.rule_catalogue_v2 import activation_payload, approved_receipt
    from packages.domain.rule_catalogue_migration import source_manifest_entry
    from packages.domain.rule_migration_proof import same_expanded

    department_id = workspace.department_id

    def local(binding):
        return binding["source"]["department_id"] == department_id

    bindings = [b for b in current["source_bindings"] if local(b)]
    if not bindings or any(map(local, frozen.get("source_bindings", ()))):
        return None
    receipt = approved_receipt(db, department_id, input_revision)
    if receipt is None:
        return None
    plan = receipt.plan
    if (plan.get("version") != 2 or plan.get("department_id") != department_id
            or plan.get("scheduling_facts") != [] or plan.get("blocked") != []
            or not isinstance(plan.get("targets"), list) or not plan["targets"]):
        return None

    target_lines = set()
    for binding in bindings:
        order = binding.get("source_order")
        if (type(order) is not int or order < 0 or not isinstance(binding.get("destinations"), list)
                or not binding["destinations"]):
            return None
        for dest in binding["destinations"]:
            if dest.get("kind") != "policy" or not dest.get("id") or not dest.get("line_id"):
                return None
            link = dest["id"], dest["line_id"]
            if link in target_lines:
                return None
            target_lines.add(link)
    target_ids = {ident for ident, _ in target_lines}
    if (sorted(bindings, key=lambda b: b["source_order"]) != plan.get("bindings")
            or len(target_ids) != len(plan["targets"]) or _destination_referenced(workspace, current, target_ids)):
        return None

    # Activation carries seed lines into the retired row and advances its revision.
    # Compare each full captured source to both the approved manifest and the retired version.
    manifest = {entry["id"]: entry for entry in plan["source_manifest"]}
    source_ids = {b["source_policy_id"] for b in bindings}
    sources = [p for p in frozen["policies"] if p["id"] in source_ids and p["department_id"] == department_id]
    live = {p["id"]: p for p in current["policies"]}
    if (len(manifest) != len(plan["source_manifest"]) or len(live) != len(current["policies"])
            or len(sources) != len(bindings) or {p["id"] for p in sources} != source_ids):
        return None
    sources = seeded_policies(sources, frozen.get("policy_seed_lines", ()))
    for source in sources:
        if (source["status"] != "active" or not source["active"] or s.safety_rule(source["definition"])
                or manifest.get(source["id"]) != source_manifest_entry(source)
                or live.get(source["id"]) != {**source, "status": "retired", "active": False,
                                              "revision": source["revision"] + 1}):
            return None
    targets = []
    for target in plan["targets"]:
        if (not isinstance(target.get("row"), dict) or not isinstance(target.get("payload"), dict)
                or not isinstance(target["payload"].get("definition"), dict)):
            return None
        row = live.get(target["row"].get("id"))
        if (not row or row["department_id"] != department_id or row["status"] != "active" or row["revision"] != 1
                or row["kind"] != "catalogue" or row.get("created_by") != receipt.proposed_by
                or row.get("approved_by") != receipt.approved_by or s.safety_rule(row["definition"])
                or _zero_limit_policy(row) is not None
                or any(row.get(k) != v for k, v in activation_payload(target).items())):
            return None
        for line in row["definition"]["rule"]["lines"]:
            link = row["id"], line["id"]
            if link not in target_lines:
                return None
            target_lines.remove(link)
        targets.append(row)
    after = {"policies": targets, "source_bindings": bindings, "policy_seed_lines": current.get("policy_seed_lines", ())}
    if target_lines or not same_expanded({"policies": sources}, after):
        return None
    return sources, target_ids


def live_safety_inputs(db, workspace, frozen, *, kinds=LIVE_SAFETY_KINDS, current=None, include_mandatory=False,
                       current_mandatory=False, validity_baseline=None, policies_captured=True,
                       operational=False, prospective_policies=None, prospective_facts=None):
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
    current = _current_safety_inputs(db, workspace, organisation, current)
    result = dict(frozen)
    captured_state = workspace.status in CAPTURED_GENERATION_STATES
    operational_keys = LIVE_OPERATIONAL_KEYS if captured_state else _OPERATIONAL_KEYS + _OPENING_KEYS
    for key in operational_keys:
        if current.get(key) is not None:
            result[key] = current[key]
    if captured_state or workspace.status == "published" or operational:
        # Rebuilt snapshots use live qualifications evaluated on the duty date.
        for key in LIVE_QUALIFICATION_KEYS:
            value = current.get(key, result.get(key, []))
            # The shared projection already orders clinic eligibility by creation.
            result[key] = value if key == "eligibilities" else sorted_rows(value)
    if not captured_state:
        if operational:
            # Rechecks of issued rotas resolve current qualifications against their current definitions.
            result.update({key: value for key in _ISSUED_QUALIFICATION_DEFINITIONS
                           if (value := current.get(key)) is not None})
        result["_live_safety_staleness"] = {
            key: sorted_rows(current.get(key, []))
            for key in ("policies", "exceptions", "grants", "availability", "scheduling_facts")
        }
        result["_live_safety_departments"] = sorted_rows(current.get("departments", []))
        return result

    # Intrinsic duty qualification uses current definitions. Each governed rule
    # still resolves its selectors on the basis on which it independently binds.
    result["_duty_categories"] = current["categories"]
    result["_duty_capabilities"] = current["capabilities"]
    result["_duty_programmes"] = current["programmes"]
    # Whether a rotation allows leave is a setting, not advice: rotations on this rota's days use today's.
    types, live_types = result.get("rotation_types") or {}, current.get("rotation_types") or {}
    held = {row.get("rotation_type_id") for row in rows(current.get("rotations"))
            if row["department_id"] == workspace.department_id and str(row["starts_on"]) < str(workspace.ends_on)
            and (not row.get("ends_on") or str(workspace.starts_on) < str(row["ends_on"]))}
    result["rotation_types"] = {**types, **{
        ident: {**types.get(ident, live_types[ident]), "leave_policy": live_types[ident]["leave_policy"]}
        for ident in sorted(held & live_types.keys())}}
    frozen_policies = checked_policy_shapes(frozen.get("policies", []))
    if current_mandatory:
        captured_active_rules = {row["id"]: row["definition"]["rule"] for row in frozen_policies
                                 if row.get("status") == "active" and row.get("active", True)
                                 and row["department_id"] == workspace.department_id}
        # Submit and approve must fingerprint the same current rows, even after a source refresh.
        if missing := captured_active_rules.keys() - {row["id"] for row in current["policies"]}:
            retired = [record(row) for row in db.scalars(select(m.Policy).where(
                m.Policy.department_id == workspace.department_id,
                m.Policy.id.in_(missing), m.Policy.status == "retired"))]
            current = {**current, "policies": current["policies"] + retired}
    current_policies = current.get("policies", [])
    if prospective_policies:
        current_policies = list(({row["id"]: row for row in current_policies} | prospective_policies).values())
    current_policies = checked_policy_shapes(current_policies)
    live_rows = current["policies"]
    check_conversion = policies_captured and not current_mandatory and not prospective_policies and not prospective_facts
    if check_conversion:
        conversion = _equivalent_conversion(db, workspace, organisation.input_revision, frozen, current)
        if conversion:
            sources, targets = conversion
            # The captured rows already bind. Do not materialize their destinations a second time.
            current_policies = [p for p in current_policies if p["id"] not in targets]
            replaced = targets | {p["id"] for p in sources}
            live_rows = sources + [p for p in live_rows if p["id"] not in replaced]
    active_current_policies = [policy for policy in current_policies
                               if policy.get("status") == "active" and policy.get("active", True)]
    current_safety_ids = {policy["id"] for policy in active_current_policies
                          if s.safety_rule(policy.get("definition") or {})}
    current_by_id = {policy["id"]: policy for policy in active_current_policies}
    concurrent_live_ids = multiple_versions(active_current_policies)
    saved_seeds = result.get("policy_seed_lines") or []
    live_seeds = current.get("policy_seed_lines") or []
    independent_ids = (multiple_versions(frozen_policies) | concurrent_live_ids
                       | bound_policy_ids(frozen, include_seed_lines=False)
                       | bound_policy_ids(current, include_seed_lines=False))
    independent_ids.update(row["policy_id"]
                           for row in chain(workspace.rule_adjustments or (), workspace.target_overrides or ()))
    for binding in chain(frozen.get("source_bindings", ()), current.get("source_bindings", ())):
        if (not isinstance(binding, dict) or not isinstance(binding.get("source_policy_id"), str)
                or not isinstance(binding.get("destinations"), list)
                or any(not isinstance(dest, dict) or not isinstance(dest.get("id"), str)
                       for dest in binding["destinations"])):
            # An incomplete historical binding cannot establish that a revision is unbound.
            independent_ids.update(policy["id"] for policy in chain(frozen_policies, active_current_policies))
            break
        independent_ids.add(binding["source_policy_id"])
        independent_ids.update(dest["id"] for dest in binding["destinations"])
    bound_ids = independent_ids | {seed["policy_id"] for seed in chain(saved_seeds, live_seeds)}
    # checked_policy_shapes may return the original list from the stored snapshot.
    frozen_policies = list(frozen_policies)
    equivalent = set()
    for index, row in enumerate(frozen_policies):
        ident = row["id"]
        live_row = current_by_id.get(ident)
        if ident in bound_ids or live_row is None or live_row.get("revision", 1) == row.get("revision", 1):
            continue
        if policy_input(row, live=True) == policy_input(live_row, live=True):
            # An unbound rename adds neither another safety obligation nor a
            # partial mandatory recheck beside a personal zero.
            if (ident in current_safety_ids or include_mandatory and not current_mandatory
                    and _zero_limit_policy(live_row) is not None):
                equivalent.add(ident)
        elif (ident in current_safety_ids and (include_mandatory or current_mandatory)
              and _same_catalogue_safety(row, live_row, current_mandatory=current_mandatory)):
            if current_mandatory:
                # Review uses the complete live rule, including the edited target.
                frozen_policies[index] = live_row
            else:
                # Draft objectives stay on the captured basis until refresh.
                equivalent.add(ident)
    if current_mandatory:
        # AGENTS.md, Product rules: captured and current safety rules both bind, using the strictest limit.
        def mandatory(policy):
            return (policy["definition"].get("severity") == "mandatory"
                    and not s.safety_rule(policy["definition"]))

        captured_ids = {policy["id"] for policy in frozen_policies if mandatory(policy)}
        live = {policy["id"]: policy for policy in current_policies
                if (policy["id"] in captured_ids or mandatory(policy))
                and not s.safety_rule(policy["definition"])}
        live_rule_ids = set(live) | current_safety_ids
        safety_only_versions = set()
        result["source_bindings"] = [
            *(binding for binding in frozen.get("source_bindings", []) if not mandatory(binding["source"])),
            *(binding for binding in current.get("source_bindings", []) if mandatory(binding["source"])),
        ]
        if workspace.status == "draft":
            changed = {p["id"] for p in current_policies if p["id"] in captured_active_rules
                       and (p["definition"]["rule"] != captured_active_rules[p["id"]] or p["status"] == "retired")}
            result["_changed_department_rules"] = sorted(changed | {
                p["id"] for p in active_current_policies
                if changed.intersection(p["definition"].get("merged_ids") or ())
                or p["definition"].get("replaces_id") in changed})
        retained = []
        for policy in frozen_policies:
            ident = policy["id"]
            if s.safety_rule(policy["definition"]):
                current_version = current_by_id.get(ident)
                if (policy["kind"] == "catalogue" and policy["status"] == "active" and policy.get("active", True)
                        and ident not in equivalent
                        and (current_version is None or current_version["revision"] != policy["revision"])):
                    safety_only_versions.add((ident, policy["revision"]))
                    projected = _captured_safety_numbers(policy)
                    if projected is None:
                        continue
                    # The current policy still supplies every live number. Keep an edited same-id
                    # projection distinct so downstream maps preserve both safety obligations.
                    if projected is not policy:
                        policy = (_projected_policy_alias(projected, bound_ids, role="captured-safety")
                                  if current_version is not None else projected)
                retained.append(policy)
            elif ident in live:
                retained.append(live.pop(ident))
            elif ident not in captured_ids:
                retained.append(policy)
        frozen_policies = retained + list(live.values())
    frozen_ids = {(policy.get("id"), policy.get("revision"), policy.get("status"), policy.get("active", True))
                  for policy in frozen_policies}
    live_policies = [policy for policy in active_current_policies
                     if policy["id"] not in equivalent
                     and (policy["id"] in current_safety_ids or include_mandatory and not current_mandatory
                         and (policy.get("definition") or {}).get("severity") == "mandatory") and
                     (policy.get("id"), policy.get("revision"), policy.get("status"), policy.get("active", True)) not in frozen_ids]
    retained_objectives = set()
    if policies_captured and not current_mandatory and live_policies:
        live_policies, retained_objectives = _draft_rechecks(
            frozen_policies, current_policies, live_policies, bound_ids,
            saved_seeds=saved_seeds, live_seeds=live_seeds, independent_ids=independent_ids)
    if include_mandatory and not current_mandatory:
        filtered = [(policy, policy if policy["id"] in current_safety_ids else _mandatory_recheck_policy(policy))
                    for policy in live_policies]
        # A partly filtered policy still needs the captured numbers for the excluded slots.
        replaced = {policy["id"] for policy, projected in filtered if projected is policy} - retained_objectives
        live_policies = [projected if projected is policy else
                         _projected_policy_alias(
                             {**projected, "_live_mandatory_recheck": True}, bound_ids, role="mandatory-recheck")
                         for policy, projected in filtered if projected is not None]
        frozen_policies = [policy for policy in frozen_policies
                           if (policy.get("id") not in replaced or s.safety_rule(policy.get("definition") or {})
                               or _zero_limit_policy(policy) is not None)]
    facts = (current.get("scheduling_facts", result.get("scheduling_facts", []))
             if prospective_facts is None else prospective_facts)
    protection = [fact for fact in facts if fact["kind"] == "protected_time"
                  and fact.get("status", "active") == "active" and fact.get("on", True)]
    lists = result["_todays_lists"] = _changed_lists(frozen, current, workspace.department_id)
    scope_inputs, current_scopes = _current_safety_scopes(
        frozen, current, chain(active_current_policies, map(fact_policy, protection)), lists=lists)
    fact_scopes = {_scope_revision(fact) for fact in protection if _scope_revision(fact) in current_scopes}
    for version in fact_scopes:
        del current_scopes[version]
    if current_scopes or fact_scopes:
        result["_current_safety_scope_inputs"] = scope_inputs

    # A reviewed catalogue conversion replaces its source only when the destination
    # is itself present and at least as strict in the same overlay.
    frozen_by_id = {policy.get("id"): policy for policy in frozen_policies}
    overlay_keys = {(policy.get("id"), policy.get("revision"), policy.get("status"), policy.get("active", True))
                    for policy in frozen_policies + live_policies}
    converted_source_ids = {source_id
                            for policy in active_current_policies
                            if ((policy.get("definition") or {}).get("rule") or {}).get("kind") == "catalogue"
                            and _scope_revision(policy) not in current_scopes
                            and s.safety_rule(policy.get("definition") or {})
                            and (policy.get("id"), policy.get("revision"), policy.get("status"), policy.get("active", True)) in overlay_keys
                            for source_id in (policy.get("definition") or {}).get("merged_ids") or ()
                            if source_id not in retained_objectives and source_id in frozen_by_id and s.safety_rule(
                                frozen_by_id[source_id].get("definition") or {})
                            and _catalogue_destination_at_least_as_strict(frozen_by_id[source_id], policy)}
    frozen_policies = [policy for policy in frozen_policies if policy.get("id") not in converted_source_ids]
    if current_scopes:
        def ordinary_scopes(policies):
            ordinary = []
            for policy in policies:
                projection = current_scopes.get(_scope_revision(policy))
                if projection is not policy:
                    ordinary.append({**policy, "_skip_safety_scope": True} if projection is not None else policy)
            return ordinary

        if not policies_captured:
            frozen_policies = ordinary_scopes(frozen_policies)
        captured_ids = {policy["id"] for policy in frozen_policies}
        live_policies = ordinary_scopes(live_policies)
        ordinary_ids = {policy["id"] for policy in live_policies}
        for (ident, _revision), policy in current_scopes.items():
            variant = {**policy, "_current_safety_scope": True}
            # A mixed catalogue keeps its ordinary numbers on the draft input basis.
            if ident in captured_ids or ident in ordinary_ids or ident in concurrent_live_ids:
                variant = _projected_policy_alias(variant, bound_ids, role="current-scope")
            live_policies.append(variant)
    result["organisation"] = current["organisation"]
    result["department_ids"] = current.get("department_ids", result.get("department_ids", []))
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
                after = _draft_catalogue_limits(key, after, before, live.get(ident))
                overlaid[ident] = after
                if (before and before.get("department_id") == workspace.department_id
                        and any(before.get(field) != after.get(field) for field in LIVE_VALIDITY_FIELDS)):
                    validity_changes.append({"catalogue": key, "record_id": ident, "name": before.get("name", ident),
                        "before": {field: before.get(field) for field in LIVE_VALIDITY_FIELDS},
                        "after": {field: after.get(field) for field in LIVE_VALIDITY_FIELDS}})
            result[key] = overlaid
    result["_live_validity_changes"] = validity_changes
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
        latest_leadership[policy.get("department_id")] = policy
    live_leadership = list(latest_leadership.values())
    result["policies"] = list(frozen_policies)
    # Apply can carry a positive replacement alongside a stricter captured zero.
    if not current_mandatory:
        retained_ids = {policy["id"] for policy in frozen_policies}
        live_policies = [_projected_policy_alias(
                         {**policy, "_live_mandatory_recheck": True}, bound_ids, role="mandatory-recheck")
                         if policy["id"] in retained_ids
                         and ("_draft_exclusions" in policy or include_mandatory and policy["id"] not in current_safety_ids)
                         else policy for policy in live_policies]
    result["policies"] += live_leadership
    result["policies"] += [policy for policy in live_policies if policy not in live_leadership]
    # A revised safety row keeps one policy id for every downstream consumer;
    # choose the strict numeric revision instead of allowing a live relaxation
    # to replace the frozen row in id-keyed solver/evidence maps.
    grouped = {}
    for policy in result["policies"]:
        rule = (policy.get("definition") or {}).get("rule") or {}
        kind = "team_lead_requirement" if rule.get("kind") == "catalogue" and rule.get("id") == "team_leads" else rule.get("kind")
        ident = (policy.get("department_id"), "team_leads") if kind == "team_lead_requirement" else policy.get("id")
        grouped.setdefault((ident, kind, bool(policy.get("_current_safety_scope"))), []).append(policy)
    merged = []
    for (_ident, kind, _scope_basis), policies in grouped.items():
        grouped_rows = [policies[0]]
        for policy in policies[1:]:
            safety = (kind in LIVE_SAFETY_KINDS or kind == "team_lead_requirement"
                      or kind == "catalogue" and (s.safety_rule(policy.get("definition") or {})
                          or include_mandatory and s.safety_rule(grouped_rows[0].get("definition") or {})))
            if safety:
                resolved = _strictest_policy(grouped_rows[0], policy, kind, include_mandatory=include_mandatory,
                                              bound_ids=bound_ids)
                # An earlier live version may already occupy a separate alias.
                grouped_rows[0] = resolved[0]
                grouped_rows.extend(resolved[1:])
            else:
                grouped_rows.append(policy)
        merged.extend(grouped_rows)
    # Make migration defaults available to the zero projection without changing safety merging.
    if current_mandatory:
        # Immutable seed defaults are ordinary goals or counts. They must not put a captured
        # non-safety number back into a projection after its policy revision was superseded.
        seeds = {seed["id"]: seed for seed in saved_seeds
                 if (seed["policy_id"], seed["policy_revision"]) not in safety_only_versions}
        seeds.update((seed["id"], seed) for seed in live_seeds if seed["policy_id"] in live_rule_ids)
        saved_seeds = list(seeds.values())
    result["policies"] = _overlay_zero_limits(seeded_policies(merged, saved_seeds),
        seeded_policies(current_policies, live_seeds), current_safety_ids, bound_ids=bound_ids,
        draft=policies_captured and not current_mandatory)
    if result.get("policy_seed_lines") or saved_seeds:
        result["policy_seed_lines"] = []
    if "team_lead_requirement" in kinds:
        result["type_lead_ownership"] = current.get("type_lead_ownership", [])
    # Tag definitions and rota configuration memberships travel together in the projection.
    live_tags = current.get("tags") or {}
    result["tags"] = {ident: {**tag, "members": {**_tag_members(tag, live=False),
                                                **_tag_members(live_tags.get(ident, {}), live=True)}}
                      for ident, tag in (result.get("tags") or {}).items()}
    # Person exceptions and scheduling facts are live data. A safety policy's
    # frozen exception is retained so an approved exception can never waive a
    # NEVER_OVERRIDDEN rule inside an existing draft.
    safety_ids = _safety_policy_ids(result["policies"])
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
    result["scheduling_facts"] = [({**fact, "_current_safety_scope": True} if _scope_revision(fact) in fact_scopes else fact)
                                  for fact in facts]
    result["people"] = {ident: dict(row) for ident, row in (current.get("people") or {}).items()}
    result["_live_safety_staleness"] = {
        key: sorted_rows(current.get(key, []))
        for key in ("exceptions", "grants", "availability", "scheduling_facts")
    }
    if check_conversion and live_seeds:
        # A saved and a converted source must carry the same seed lines. Keep
        # inactive evidence even when a historical definition cannot be expanded.
        valid = checked_policy_shapes(live_rows)
        valid_ids = {id(row) for row in valid}
        live_rows = seeded_policies(valid, live_seeds) + [row for row in live_rows if id(row) not in valid_ids]
    result["_live_safety_staleness"]["policies"] = sorted_rows(live_rows)
    result["_live_safety_departments"] = sorted_rows(current.get("departments", []))
    return result


def full_capture_problems(payload, required=FULL_CAPTURE_V2_STORED.keys()):
    """Name what keeps a schema 2 payload from meeting its coverage contract; empty when it meets it."""
    allowed = PROJECTED_PAYLOAD_KEYS | FULL_CAPTURE_V2_STORED.keys()
    problems = {"missing": sorted(required - payload.keys()), "unknown": sorted(payload.keys() - allowed),
                "malformed": sorted(key for key, kind in {**FULL_CAPTURE_V2_STORED, **FULL_CAPTURE_V2_LATER}.items()
                                    if key in payload and not isinstance(payload[key], kind))}
    return {name: keys for name, keys in problems.items() if keys}


def _require_full_capture(payload):
    """Fail closed unless a full capture holds every configured family and no live window facts."""
    problems = full_capture_problems(payload, FULL_CAPTURE_V2_STORED.keys() | CONFIGURED_KEYS)
    require(not problems, "BASELINE_CAPTURE_FAILED",
            "The draft baseline could not capture its configuration; scheduling is unavailable", 409, problems)


def capture(db, workspace, actor_id, scope=None, *, payload=None, workspace_revision=None, reason=None,
            schema_version=BASELINE_WRITE_SCHEMA_VERSION):
    require(schema_version in BASELINE_READ_SCHEMA_VERSIONS, "BASELINE_CAPTURE_FAILED",
            "The draft baseline format is not supported", 409)
    full = schema_version == FULL_CAPTURE_SCHEMA_VERSION
    # A full capture takes every source group: department values are only defaults, never followed live.
    mode, requested, included, omitted, closure = _scope(None if full else scope)
    current = payload if payload is not None else snapshot_inputs(
        db, db.get(m.Organisation, db.get(m.Department, workspace.department_id).organisation_id))
    payload = _canonical(current, included)
    if full:
        _require_full_capture(payload)
    provenance = _provenance(db, workspace, actor_id, payload, reason)
    if omitted:
        provenance["omitted_default_hashes"] = {
            source: _drift_group_hash(current, source, workspace.department_id, workspace_id=workspace.id)
            for source in omitted
        }
        provenance["omitted_default_hash_version"] = _OMITTED_DEFAULT_HASH_VERSION
        if "rules" in omitted:
            provenance["omitted_mandatory_rules_hash"] = _mandatory_rules_hash(current, workspace)
            provenance["omitted_rules_workspace_scoped"] = True
    row = m.WorkspaceBaseline(
        department_id=workspace.department_id,
        workspace_id=workspace.id,
        workspace_revision=workspace.revision if workspace_revision is None else workspace_revision,
        schema_version=schema_version,
        scope_mode=mode,
        requested_sources=requested,
        included_sources=included,
        omitted_sources=omitted,
        dependency_closure=closure,
        source_revisions=_source_revisions(payload, included),
        provenance=provenance,
        canonical_payload=payload,
        payload_hash=snapshot_hash(payload),
        actor_id=actor_id,
    )
    db.add(row)
    db.flush()
    # Keep the aggregate baseline as authority while indexing every captured
    # payload row for explainability and paged dependency review.
    from .baseline_manifest import capture_manifest
    capture_manifest(db, row, payload, included)
    clear_baseline_rows(db, workspace.id)
    return row


def capture_draft_baseline(db, workspace, actor_id, scope=None, *, payload=None,
                           workspace_revision=None, reason="Captured draft baseline",
                           schema_version=BASELINE_WRITE_SCHEMA_VERSION):
    """Capture one immutable draft baseline and fail closed unless it is readable immediately."""
    row = capture(db, workspace, actor_id, scope, payload=payload,
                  workspace_revision=workspace_revision, reason=reason, schema_version=schema_version)
    saved = latest(db, workspace.id)
    require(saved is not None and saved.id == row.id, "BASELINE_CAPTURE_FAILED",
            "The draft baseline could not be saved; scheduling is unavailable", 409)
    verify_in_transaction(db, saved)
    baseline_rows(db)[(workspace.id, workspace.revision)] = saved
    return saved


def _latest_ordering():
    B = m.WorkspaceBaseline
    return B.workspace_revision.desc(), B.created_at.desc(), B.id.desc()


def latest_baseline_id():
    """Correlate the latest immutable baseline with a workspace in a collection query."""
    B, W = m.WorkspaceBaseline, m.Workspace
    return select(B.id).where(B.workspace_id == W.id).order_by(*_latest_ordering()).limit(1).correlate(W).scalar_subquery()


_VERIFIED_BASELINES_LIMIT = 8
_VERIFIED_BASELINES_MAX_BYTES = 128 * 1024 * 1024  # 128 MiB Python object heap cap across cached baselines (< 4.2% of 3 GiB)
_VERIFIED_BASELINES: OrderedDict[tuple, tuple[dict, int]] = OrderedDict()
_VERIFIED_BASELINES_LOCK = Lock()


def _estimated_bytes(value) -> int:
    """Iterative Python heap estimate for one verified baseline payload (computed once on cache-miss store)."""
    total = 0
    seen = set()
    stack = [value]
    while stack:
        item = stack.pop()
        ident = id(item)
        if ident in seen:
            continue
        seen.add(ident)
        total += sys.getsizeof(item)
        if isinstance(item, dict):
            stack.extend(item.keys())
            stack.extend(item.values())
        elif isinstance(item, (list, tuple, set, frozenset)):
            stack.extend(item)
    return total


def _entry_bytes(entry) -> int:
    return entry[1] if isinstance(entry, tuple) else _estimated_bytes(entry)


def _baseline_cache_meta(row):
    return (row.department_id, row.workspace_id, row.id, row.payload_hash, row.workspace_revision,
            row.schema_version, row.scope_mode,
            tuple(row.requested_sources or ()), tuple(row.included_sources or ()), tuple(row.omitted_sources or ()))


def _cached_baseline_entry(engine_ref, organisation_id, workspace_id):
    with _VERIFIED_BASELINES_LOCK:
        dead = [k for k in _VERIFIED_BASELINES if k[0]() is None]
        for k in dead:
            _VERIFIED_BASELINES.pop(k, None)
        for key in reversed(_VERIFIED_BASELINES):
            if key[0] == engine_ref and key[1] == organisation_id and key[3] == workspace_id:
                entry = _VERIFIED_BASELINES[key]
                _VERIFIED_BASELINES.move_to_end(key)
                return key, entry[0] if isinstance(entry, tuple) else entry
    return None, None


def _lookup_verified_baseline(key):
    with _VERIFIED_BASELINES_LOCK:
        entry = _VERIFIED_BASELINES.get(key)
        if entry is not None:
            _VERIFIED_BASELINES.move_to_end(key)
            return entry[0] if isinstance(entry, tuple) else entry
        return None


def _prune_dead_baseline_state(state):
    dead = [row_id for row_id, item in state.items() if item[0]() is None]
    for row_id in dead:
        state.pop(row_id, None)


def _set_baseline_state(db, row, workspace_id, entry):
    baseline_rows(db)
    state = db.info.setdefault('_verified_baseline_state', {})
    _prune_dead_baseline_state(state)
    state[id(row)] = (ref(row), workspace_id, row.id, row.payload_hash, entry)


def _pop_baseline_state(db, row):
    state = db.info.get('_verified_baseline_state')
    if not state:
        return None
    _prune_dead_baseline_state(state)
    item = state.get(id(row))
    # The address is only an index.  Both the weak-reference identity and the
    # immutable row key must match before any payload can leave this cache.
    if (item is None or item[0]() is not row
            or (item[2], item[3]) != (row.id, row.payload_hash)):
        return None
    state.pop(id(row), None)
    return item[4]


def clear_baseline_rows(db, workspace_id=None, *, evicted_key=None):
    """Clear per-transaction baseline row/hint caches together with any matching `id(row)` state."""
    state = db.info.get('_verified_baseline_state')
    if workspace_id is None and evicted_key is None:
        db.info.pop('_baseline_rows', None)
        db.info.pop('_verified_baselines', None)
        db.info.pop('_verified_baseline_keys', None)
        db.info.pop('_verified_baseline_state', None)
        return
    dropped_row_ids = set()
    if workspace_id is not None:
        for name in ('_baseline_rows', '_baseline_hints'):
            rows = db.info.get(name, {})
            for key in [k for k in rows if k[0] == workspace_id]:
                value = rows.pop(key, None)
                if name == '_baseline_rows' and value is not None:
                    dropped_row_ids.add(id(value))
    if state:
        for row_id in [rid for rid, item in state.items()
                       if item[0]() is None or rid in dropped_row_ids
                       or (workspace_id is not None and item[1] == workspace_id)
                       or (evicted_key is not None and (item[2], item[3]) == evicted_key)]:
            state.pop(row_id, None)


def _store_verified_baseline(db, row, payload, organisation_id):
    if (row is None or organisation_id is None or object_session(row) is not db
            or not db.in_transaction() or row in db.new or row in db.dirty
            or db.info.get('_planner_preview')):
        return
    prep = db.info.get('_planning_preparation')
    if prep is not None and not prep.get('replay'):
        return
    size = _estimated_bytes(payload)
    if size > _VERIFIED_BASELINES_MAX_BYTES:
        return
    if state := db.info.get('_verified_baseline_state'):
        _prune_dead_baseline_state(state)
    engine_ref = ref(db.get_bind().engine)
    key = (engine_ref, organisation_id, *_baseline_cache_meta(row))
    with _VERIFIED_BASELINES_LOCK:
        for existing in [k for k in _VERIFIED_BASELINES
                         if k[0]() is None or (k[0] == engine_ref and k[1] == organisation_id
                                               and k[3] == row.workspace_id and k != key)]:
            _VERIFIED_BASELINES.pop(existing, None)
        _VERIFIED_BASELINES[key] = (payload, size)
        _VERIFIED_BASELINES.move_to_end(key)
        total_bytes = sum(_entry_bytes(v) for v in _VERIFIED_BASELINES.values())
        while (len(_VERIFIED_BASELINES) > _VERIFIED_BASELINES_LIMIT
               or total_bytes > _VERIFIED_BASELINES_MAX_BYTES and len(_VERIFIED_BASELINES) > 1):
            _, evicted = _VERIFIED_BASELINES.popitem(last=False)
            total_bytes -= _entry_bytes(evicted)


def latest(db, workspace_id, *, include_payload=True):
    query = select(m.WorkspaceBaseline).where(m.WorkspaceBaseline.workspace_id == workspace_id)
    if not include_payload:
        query = query.options(defer(m.WorkspaceBaseline.canonical_payload, raiseload=True))
    return db.scalar(query.order_by(*_latest_ordering()).limit(1))


def latest_for_verified(db, workspace_id, organisation_id):
    """Read the latest baseline in one query, skipping TOAST payload transfer on a process-cache hit."""
    engine_ref = ref(db.get_bind().engine)
    cached_key, cached_payload = (_cached_baseline_entry(engine_ref, organisation_id, workspace_id)
                                  if organisation_id else (None, None))
    if cached_key is None:
        row = latest(db, workspace_id)
        if row is not None and organisation_id:
            _set_baseline_state(db, row, workspace_id, ('org', organisation_id))
        return row
    cached_id, cached_hash, cached_workspace_revision = cached_key[4], cached_key[5], cached_key[6]
    B = m.WorkspaceBaseline
    raw_payload = case(
        (and_(B.id == cached_id, B.payload_hash == cached_hash, B.workspace_revision == cached_workspace_revision), null()),
        else_=B.canonical_payload,
    ).label('raw_payload')
    found = db.execute(
        select(B, raw_payload)
        .options(defer(B.canonical_payload))
        .where(B.workspace_id == workspace_id)
        .order_by(*_latest_ordering())
        .limit(1)
    ).first()
    if found is None:
        return None
    row, payload = found
    if (payload is None and row.id == cached_id and row.payload_hash == cached_hash
            and row.workspace_revision == cached_workspace_revision and cached_payload is not None):
        set_committed_value(row, 'canonical_payload', cached_payload)
        _set_baseline_state(db, row, workspace_id, ('hit', organisation_id, cached_key, cached_payload))
    elif payload is not None:
        set_committed_value(row, 'canonical_payload', payload)
        _set_baseline_state(db, row, workspace_id, ('raw', organisation_id, payload))
    elif organisation_id:
        _set_baseline_state(db, row, workspace_id, ('org', organisation_id))
    return row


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


def seed_generation_defaults(db, workspaces):
    """Batch the baseline settings used to verify stored fingerprint stamps."""
    from .snapshots import _baseline_hint
    from .services.read_projections import CANONICAL_AUDIENCE, cached

    memo = db.info.setdefault('read_projection_inputs', {})
    keys, departments = {}, {}
    for workspace in workspaces:
        baseline_id, payload_hash = _baseline_hint(db, workspace)
        key = ('generation_defaults', baseline_id, payload_hash)
        if baseline_id is not None and key not in memo:
            keys[workspace.id] = key
            departments[workspace.id] = workspace.department_id
    if not keys:
        return

    def read(ids):
        missing = {}
        for wid in ids:
            missing.setdefault(departments[wid], {})[keys[wid][1]] = wid
        settings = {wid: {} for wid in ids}
        B = m.WorkspaceBaseline
        for department_id, by_id in missing.items():
            for sources, values, baseline_id in db.execute(
                    _generation_settings_query(department_id).add_columns(B.id).where(B.id.in_(by_id))):
                settings[by_id[baseline_id]] = _captured_generation_settings(department_id, sources, values)
        return settings

    stamps = {wid: snapshot_hash({"baseline": baseline_id, "hash": payload_hash})
              for wid, (_, baseline_id, payload_hash) in keys.items()}
    values = cached(db, keys, "generation_defaults", stamps, build_many=read, audience=CANONICAL_AUDIENCE)
    memo.update({keys[wid]: value for wid, value in values.items()})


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
        memo = db.info.setdefault('read_projection_inputs', {})
        key = ('generation_defaults', baseline_id, payload_hash)
        if key not in memo:
            seed_generation_defaults(db, [workspace])
        frozen_settings = memo[key]
    if workspace.input_entries:
        from .services.workspace_inputs import entry_department_settings
        frozen_settings = entry_department_settings(dict(frozen_settings), workspace, {"generation_defaults"})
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
    db = object_session(row) if isinstance(row, m.WorkspaceBaseline) else None
    read_only = bool(db is not None and db.info.get('_verify_read_only'))
    state_entry = None
    organisation_id = None
    raw_payload = None
    if db is not None and db.in_transaction() and row not in db.dirty and row not in db.new:
        state_entry = _pop_baseline_state(db, row)
        if state_entry is not None:
            kind = state_entry[0]
            organisation_id = state_entry[1]
            if kind == 'hit':
                cached_key = state_entry[2]
                if cached_key[2:] == _baseline_cache_meta(row):
                    cached = state_entry[3] if len(state_entry) > 3 else _lookup_verified_baseline(cached_key)
                    if cached is not None:
                        return cached if read_only else json_value(cached)
            elif kind == 'raw':
                raw_payload = state_entry[2]
        elif read_only:
            # A caller that loaded the row via latest() (e.g. capture_draft_baseline or direct query)
            # can still skip re-hashing if this exact immutable baseline is already verified.
            dept = db.get(m.Department, row.department_id)
            if dept is not None:
                organisation_id = dept.organisation_id
                key = (ref(db.get_bind().engine), organisation_id, *_baseline_cache_meta(row))
                cached = _lookup_verified_baseline(key)
                if cached is not None:
                    return cached
    source = raw_payload if raw_payload is not None else row.canonical_payload
    payload = json_value(source, copy_containers=not read_only)
    require(type(row.schema_version) is int and row.schema_version in BASELINE_READ_SCHEMA_VERSIONS
            and isinstance(payload, dict), "BASELINE_INVALID",
            "The saved draft baseline is incomplete; recreate the draft", 409)
    require(snapshot_hash(payload) == row.payload_hash, "BASELINE_INVALID",
            "The saved draft baseline failed its integrity check; recreate the draft", 409)
    require(isinstance(row.included_sources, (list, tuple)) and set(row.included_sources) <= set(SOURCE_NAMES),
            "BASELINE_INVALID", "The saved draft baseline contains an unknown source", 409)
    if row.schema_version == FULL_CAPTURE_SCHEMA_VERSION:
        # The hash proves integrity, not coverage: a rehashed partial or malformed payload must still fail.
        # A family the registry gained after capture is absent here and follows the department, as in schema 1.
        whole = (row.scope_mode == "department"
                 and isinstance(row.omitted_sources, (list, tuple)) and not row.omitted_sources
                 and isinstance(row.requested_sources, (list, tuple))
                 and list(row.requested_sources) == list(row.included_sources) == list(SOURCE_NAMES))
        require(whole and not full_capture_problems(payload)
                and isinstance((payload.get("departments") or {}).get(row.department_id), dict)
                and row.department_id in (payload.get("department_ids") or ())
                and isinstance((payload.get("organisation") or {}).get("id"), str),
                "BASELINE_INVALID", "The saved draft baseline is incomplete; recreate the draft", 409)
    if read_only and db is not None:
        if organisation_id is None and row.department_id:
            dept = db.get(m.Department, row.department_id)
            organisation_id = dept.organisation_id if dept is not None else None
        _store_verified_baseline(db, row, payload, organisation_id)
    return payload


def baseline_rows(db):
    transaction = db.get_transaction()
    if db.info.get('_verified_baseline_transaction') is not transaction:
        db.info['_verified_baseline_transaction'] = transaction
        clear_baseline_rows(db)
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
    if key in cache:
        _pop_baseline_state(db, row)
    else:
        if key in keys:
            # Previously verified in this transaction (evicted by the small transaction LRU).
            state_entry = _pop_baseline_state(db, row)
            if state_entry is not None and state_entry[0] == 'hit':
                cached = state_entry[3] if len(state_entry) > 3 else _lookup_verified_baseline(state_entry[2])
                cache[key] = cached if cached is not None else json_value(row.canonical_payload, copy_containers=False)
            elif state_entry is not None and state_entry[0] == 'raw':
                cache[key] = json_value(state_entry[2], copy_containers=False)
            else:
                cache[key] = json_value(row.canonical_payload, copy_containers=False)
        else:
            previous = db.info.get('_verify_read_only')
            db.info['_verify_read_only'] = True
            try:
                cache[key] = verify(row)
            finally:
                if previous is None:
                    db.info.pop('_verify_read_only', None)
                else:
                    db.info['_verify_read_only'] = previous
        keys.add(key)
    cache.move_to_end(key)
    settings = db.get_bind().get_execution_options().get('rota_write_settings') or Settings()
    while len(cache) > settings.verified_baseline_cache_entries:
        evicted_key, _ = cache.popitem(last=False)
        clear_baseline_rows(db, evicted_key=evicted_key)
    return cache[key]


def verify_generation_snapshot(db, workspace, snapshot):
    """Verify the immutable baseline reference carried by a generation snapshot."""
    reference = snapshot.get("baseline") or {}
    baseline_id = reference.get("id") if isinstance(reference, Mapping) else None
    require(isinstance(baseline_id, str) and baseline_id, "BASELINE_MISSING", "The generation snapshot has no immutable baseline reference", 409)
    row = db.get(m.WorkspaceBaseline, baseline_id)
    require(row is not None and workspace is not None and row.workspace_id == workspace.id,
            "BASELINE_INVALID", "The generation baseline is missing or belongs to another draft", 409)
    expected = baseline_reference(row)
    require(reference.get("hash") == expected["hash"] and
            reference.get("snapshot_hash", reference.get("hash")) == expected["snapshot_hash"],
            "BASELINE_INVALID", "The generation baseline hash no longer matches its reference", 409)
    require(reference.get("schema_version") in (None, expected["schema_version"]),
            "BASELINE_INVALID", "The generation baseline schema no longer matches its reference", 409)
    # Row-level manifest provenance is additive.  Legacy baselines without a
    # manifest row continue to verify against the aggregate baseline hash; when
    # a manifest row exists it must always pass its integrity check.
    from .baseline_manifest import require_intact_manifest, saved_manifest_reference
    db_manifest, _ = require_intact_manifest(db, row.id)
    manifest_ref = saved_manifest_reference(reference)
    if manifest_ref is not None:
        require(isinstance(manifest_ref, Mapping),
                "BASELINE_INVALID", "The generation baseline manifest reference is invalid", 409)
        require(db_manifest is not None,
                "BASELINE_INVALID", "The generation baseline manifest is missing", 409)
        require(isinstance(manifest_ref.get("manifest_hash"), str)
                and manifest_ref.get("manifest_hash") == db_manifest.manifest_hash
                and manifest_ref.get("id") in (None, db_manifest.id)
                and manifest_ref.get("baseline_id") in (None, row.id)
                and manifest_ref.get("workspace_id") in (None, workspace.id)
                and manifest_ref.get("dependency_count") in (None, db_manifest.dependency_count),
                "BASELINE_INVALID", "The generation baseline manifest no longer matches its reference", 409)
    verify(row)
    return row


def bind_generation_baseline_reference(db, workspace, snapshot):
    """Verify and bind the immutable baseline and manifest reference on a generation snapshot."""
    if not isinstance(snapshot, Mapping) or not snapshot.get("baseline"):
        return snapshot, None
    row = verify_generation_snapshot(db, workspace, snapshot)
    bound = baseline_reference(row, include_manifest=True)
    if snapshot["baseline"] == bound:
        return snapshot, row
    updated = {**snapshot, "baseline": bound}
    verify_generation_snapshot(db, workspace, updated)
    return updated, row


def generation_manifest(row, snapshot, *, job_id=None, requester_id=None, job=None, result=None, status=None):
    """Compact, indexed provenance for a generation job; the full input stays in the snapshot."""
    payload = verify(row)
    info = projection(row)
    source_hashes = {source: group_hash(payload, source) for source in info["included_sources"]}
    from packages.domain.input_manifest import bind_generation_admission
    from .serialization import job_result_with_reconciliation
    saved = snapshot.get("input_manifest")
    input_manifest = bind_generation_admission(saved, snapshot) \
        if isinstance(saved, Mapping) and isinstance(saved.get("components"), Mapping) else {}
    result = job_result_with_reconciliation(job, result) or {}
    created_at = getattr(job, "created_at", None) or snapshot.get("created_at") or m.now()
    started_at = getattr(job, "started_at", None)
    completed_at = getattr(job, "completed_at", None)
    status = status or getattr(job, "status", None) or result.get("status") or "queued"
    job_id = job_id or getattr(job, "id", None)
    from .services.generation_resume import valid_continuation
    continuation = snapshot.get("continuation")
    require("continuation" not in snapshot or valid_continuation(continuation),
            "STALE_SCHEDULER", "The previous run cannot be verified. Start a fresh run", 409)
    predecessor = continuation["from_job_id"] if continuation else None
    from .baseline_manifest import baseline_manifest_summary, generation_manifest_fields
    row_manifest = baseline_manifest_summary(row)
    return {
        "format": GENERATION_MANIFEST_VERSION,
        "workspace": {"id": snapshot.get("workspace", {}).get("id", row.workspace_id),
                      "revision": snapshot.get("workspace", {}).get("revision", row.workspace_revision)},
        "baseline": {**baseline_reference(row), **({"manifest": row_manifest} if row_manifest else {})},
        # The draft's inputs the run used: its baseline with its store entries (issue 195); None for older runs.
        "effective_inputs": snapshot.get("effective_inputs"),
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
                       "build_digest": input_manifest.get("token"),
                       **(generation_manifest_fields(row_manifest) if row_manifest else {})},
        "scope": {"session_ids": selected_session_ids(snapshot),
                  "population": snapshot.get("planning_population"), "generation_scope": snapshot.get("generation_scope"),
                  "source_identity": snapshot.get("generation_scope_source")},
        "currency": snapshot.get("currency_hint"), "input_fingerprint": snapshot.get("fingerprint"),
        "audit_watermark": snapshot.get("audit_watermark"),
        "refresh": snapshot.get("baseline_refresh"),
        "job": {"id": job_id, "run_id": job_id,
                "requester": requester_id or getattr(job, "requested_by", None), "created_at": created_at.isoformat() if hasattr(created_at, "isoformat") else created_at,
                "started_at": started_at.isoformat() if hasattr(started_at, "isoformat") else started_at,
                "completed_at": completed_at.isoformat() if hasattr(completed_at, "isoformat") else completed_at,
                "status": status,
                **({"from_job_id": predecessor} if predecessor and predecessor != job_id else {})},
        "result": generation_result_manifest(result),
    }


def generation_result_manifest(result):
    from .serialization import CANDIDATE_EVIDENCE_REF
    value = {key: child for key, child in (result or {}).items()
             if key not in {'generation_manifest', 'resume_available'}}
    edits = {key: value.get(key) for key in ('additions', 'removals')}
    return {'status': value.get('status'), 'hash': snapshot_hash(value) if value else None,
            'candidate_hash': value.get('candidate_hash') or (snapshot_hash(edits) if any(
                child is not None for child in edits.values()) else None),
            'rollback': value.get('reconciliation') or value.get('rollback'),
            **({CANDIDATE_EVIDENCE_REF: value[CANDIDATE_EVIDENCE_REF]} if CANDIDATE_EVIDENCE_REF in value else {})}


def retain_terminal_generation_manifest(job):
    """Settle the verified launch manifest even when the run produces no candidate."""
    from packages.domain.generation_outcome import unvalidated_checkpoint

    job.result = clear_generation_recovery_marker(job.result)
    snapshot = job.input_snapshot
    manifest = snapshot.get('generation_manifest') if isinstance(snapshot, Mapping) else None
    # Unusable provenance stays exactly as stored: the caller still settles the attempt and its checkpoint.
    owner = manifest.get('job') if isinstance(manifest, Mapping) else None
    if not isinstance(owner, Mapping) or owner.get('id') != job.id \
            or 'input_fingerprint' not in manifest or manifest['input_fingerprint'] != job.input_fingerprint:
        return
    result = job.result
    owner = {key: value for key, value in owner.items() if key != 'from_job_id'}
    continuation = snapshot.get('continuation')
    from .services.generation_resume import valid_continuation
    predecessor = continuation['from_job_id'] if valid_continuation(continuation) else None
    if predecessor and predecessor != job.id:
        owner['from_job_id'] = predecessor
    owner.update(status=job.status, started_at=aware(job.started_at).isoformat() if job.started_at else None,
                 completed_at=aware(job.completed_at).isoformat() if job.completed_at else None)
    job.input_snapshot = {**snapshot, 'generation_manifest': {
        **manifest, 'job': owner, 'result': generation_result_manifest(None if unvalidated_checkpoint(result) else result)}}


def projection(row):
    if row is None:
        return None
    return {
        **baseline_reference(row),
        "workspace_id": row.workspace_id,
        "scope": row.scope_mode,
        "requested_sources": row.requested_sources or [],
        "included_sources": row.included_sources or [],
        "omitted_sources": row.omitted_sources or [],
        "dependency_closure": row.dependency_closure or {},
        "source_revisions": row.source_revisions or {},
        "snapshot_hash": row.payload_hash,
        "baseline_hash": row.payload_hash,
        "workspace_revision": row.workspace_revision,
        "created_at": aware(row.created_at).isoformat() if row.created_at else None,
        "provenance": row.provenance or {},
    }


def baseline_reference(row, *, include_manifest=False):
    """Canonical baseline identity shared by projections, jobs and worker validation."""
    if row is None:
        return None
    reference = {
        "id": row.id,
        "hash": row.payload_hash,
        "snapshot_hash": row.payload_hash,
        "schema_version": row.schema_version,
        "created_at": aware(row.created_at).isoformat() if row.created_at else None,
        "included_sources": row.included_sources or [],
    }
    if include_manifest:
        from .baseline_manifest import MANIFEST_REFERENCE, baseline_manifest_summary
        row_manifest = baseline_manifest_summary(row)
        if row_manifest is not None:
            reference[MANIFEST_REFERENCE] = row_manifest
    return reference


def attach(db, workspace, value, *, baseline=None):
    row = latest(db, workspace.id, include_payload=False) if baseline is None else baseline
    if row is None:
        return value
    info = projection(row)
    return {**value, "baseline": info, "snapshot_hash": row.payload_hash, "baseline_hash": row.payload_hash,
            "snapshot_provenance": info["provenance"]}


def _known_group(group, base):
    """Compare only fields present in the historical capture."""
    result = {key: value for key, value in group.items() if key in base}
    if "departments" in result:
        result["departments"] = {ident: {field: value for field, value in fields.items()
                                         if field in base["departments"].get(ident, {})}
                                 for ident, fields in result["departments"].items() if ident in base["departments"]}
    return result


def _diff(row, workspace, current, *, people_labels=None, tag_labels=None):
    base = verify(row)
    if workspace.input_entries:
        # Compare the draft's own values: its captured baseline with its store entries.
        from .services.workspace_inputs import apply_input_entries
        apply_input_entries(base, workspace.input_entries, workspace.department_id)
    included = set(row.included_sources or ())
    adjustments = workspace.rule_adjustments or []
    changes, unknown, department_hashes = [], [], {}
    provenance = row.provenance or {}
    omitted_hashes = provenance.get("omitted_default_hashes") or {}
    department_id = workspace.department_id
    # Old tags lacked ownership. An extant tag supplies its department; a
    # missing tag from a multi-department capture has no attributable comparison.
    owners = {ident: tag.get("department_id") for ident, tag in current.get("tags", {}).items()}
    if len(base.get("departments", {})) == 1:
        owner, = base["departments"]
        for ident in base.get("tags", {}):
            owners.setdefault(ident, owner)
    unattributed_tags = any(not (tag.get("department_id") or owners.get(ident))
                            for ident, tag in base.get("tags", {}).items())
    for source in SOURCE_NAMES:
        current_group = _drift_group(current, source, department_id, tag_owners=owners, workspace_id=workspace.id)
        department_hashes[source] = snapshot_hash(current_group)
        if source in included:
            base_group = _drift_group(base, source, department_id, tag_owners=owners, workspace_id=workspace.id)
            known_current = _known_group(current_group, base_group)
            missing_values = known_current != current_group
            if missing_values or (source == "calendars" and unattributed_tags):
                unknown.append(source)
            before = snapshot_hash(base_group)
            department = snapshot_hash(known_current) if missing_values else department_hashes[source]
            local = before
        else:
            # An omitted group follows department defaults, with independent rota rule adjustments.
            before = omitted_hashes.get(source)
            old_projection = ((provenance.get("omitted_default_hash_version") or 0)
                              < _OMITTED_HASH_VERSION_BY_SOURCE.get(source, 0))
            if source in {"duties", "rules"} and before == department_hashes[source]:
                old_projection = False  # Matching historical digests already prove the same ordered values.
            if (before is None or old_projection
                    or (source == "rules" and not provenance.get("omitted_rules_workspace_scoped"))):
                unknown.append(source)
                continue
            department = department_hashes[source]
            local = department
        dept_changed, draft_changed = department != before, False
        rule_changes, safety, mandatory = [], False, False
        if source == "rules" and (dept_changed or adjustments):
            captured_rules = source in included and "policies" in base
            missing_fact_history = captured_rules and base.get("source_bindings") and "scheduling_facts" not in base
            if missing_fact_history and source not in unknown:
                unknown.append(source)
            before_rules = (_reviewed_rules(base, workspace, captured=True)[0]
                            if captured_rules and not missing_fact_history else None)
            department_rules = _reviewed_rules(current, workspace)[0]
            draft_basis = base if captured_rules else current
            if captured_rules or adjustments:
                unadjusted, adjusted = _reviewed_rules(draft_basis, workspace, live_facts=current,
                                                       adjustments=adjustments, captured=captured_rules)
            else:
                unadjusted = adjusted = department_rules
            draft_changed = _rule_values(unadjusted) != _rule_values(adjusted)
            if draft_changed:
                rules = _rule_values(adjusted)
                local = department if rules == _rule_values(department_rules) else snapshot_hash(rules)
            old_mandatory = (_mandatory_rules_hash(base, workspace, reviewed=unadjusted) if captured_rules
                             else provenance.get("omitted_mandatory_rules_hash"))
            safety = dept_changed and old_mandatory != _mandatory_rules_hash(current, workspace, reviewed=department_rules)
            if dept_changed and missing_fact_history:
                safety |= _changes_mandatory_rule(base_group, known_current)
            mandatory = safety or (draft_changed and
                _rule_values(unadjusted, mandatory_only=True) != _rule_values(adjusted, mandatory_only=True))
            rule_changes = _rule_changes(before_rules, department_rules, unadjusted, adjusted, workspace,
                                         (base, current, draft_basis), dept_changed=dept_changed,
                                         people_labels=people_labels)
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
        if status == "unchanged":
            continue
        change = {"source": source, "status": status, "snapshot_hash": before,
                  "department_hash": department, "draft_hash": local, "safety": safety, "mandatory": mandatory}
        if source == "rules":
            change["rule_changes"] = rule_changes
        changes.append(change)
    for change in changes:
        if change["source"] in {"duties", "calendars"} & included:
            change["keep_available"] = change["source"] not in unknown
    _add_catalogue_changes(changes, base, current, workspace, included, unknown, tag_owners=owners,
                           people_labels=people_labels, tag_labels=tag_labels)
    _add_setting_changes(changes, base, current, included, department_id, unknown)
    return base, changes, unknown, department_hashes


def _mandatory_rules_hash(payload, workspace, *, reviewed=None):
    group = _drift_group(payload, "rules", workspace.department_id, workspace_id=workspace.id)
    rules = _reviewed_rules(payload, workspace)[0] if reviewed is None else reviewed
    return snapshot_hash({"rules": _rule_values(rules, mandatory_only=True), "exceptions": group.get("exceptions", [])})


def _changes_mandatory_rule(*payloads):
    """Conservatively classify changed raw rules when captured binding evidence is incomplete."""
    groups = [_drift_group(payload, "rules") for payload in payloads]
    ancillary = [{key: value for key, value in group.items()
                  if key != "policies" and (key != "exceptions" or value)} for group in groups]
    if any(value != ancillary[0] for value in ancillary):
        return True

    def binds(policy):
        definition = policy.get("definition") or {}
        rule = definition.get("rule") or {}
        if s.safety_rule(definition):
            return True
        if rule.get("kind") == "catalogue":
            return any(number.get("level", "mandatory") in ("mandatory", None)
                       for line in rule.get("lines") or [] for number in (line.get("numbers") or {}).values())
        return definition.get("severity") != "advisory"

    versions = [{row["id"]: row for row in group.get("policies", [])} for group in groups]
    return any(binds(row) and any(other.get(ident) != row for other in versions)
               for version in versions for ident, row in version.items())


def _reviewed_rules(payload, workspace, *, live_facts=None, adjustments=(), captured=False):
    from packages.domain.rule_lines import RuleBindingError, bound_policies, check_policy_envelope, checked_bindings
    from .services.planning import adjusted_rules

    def belongs(row):
        return _workspace_rule(row, workspace.department_id, workspace.id)

    policies = []
    for row in payload.get("policies", []):
        if isinstance(row, dict) and not belongs(row):
            continue
        check_policy_envelope(row)
        policies.append(row)
    bindings = list(checked_bindings([row for row in payload.get("source_bindings", []) if belongs(row)]))
    known = {row["id"] for row in policies} | {row["source_policy_id"] for row in bindings}

    def relevant_fact(row):
        # Even unreadable history can link a destination to its active replacement.
        if row.get("status", "active") != "active" or not row.get("on", True):
            return True
        body = row.get("data", row)
        if not isinstance(body, dict):
            raise RuleBindingError(row, "data", "The scheduling fact needs a data object.")
        goal = body.get("goal_ref")
        if goal is None:
            return True
        if not isinstance(goal, dict) or not isinstance(goal.get("policy_id"), str):
            raise RuleBindingError(row, "data.goal_ref", "The scheduling fact needs a valid source goal.")
        return goal["policy_id"] in known or bool((body.get("line") or {}).get("source_bindings"))

    facts = [row for row in (payload if live_facts is None else live_facts).get("scheduling_facts", [])
             if belongs(row) and relevant_fact(row)]
    context = {"source_bindings": bindings, "scheduling_facts": facts,
               "policy_seed_lines": [row for row in payload.get("policy_seed_lines", []) if belongs(row)]}
    valid, incompatible = [], []
    for row in policies:
        definition = row.get("definition")
        if isinstance(definition, dict) and isinstance(definition.get("rule"), dict):
            valid.append(row)
        elif row["status"] == "active" and row.get("active", True):
            incompatible.append({**row, "definition": {"rule": None, "severity": "mandatory",
                                                        "incompatible_hash": snapshot_hash(definition)}})
    bound = bound_policies(valid, context, match_goal_sources=captured)

    def resolved(rows):
        result = {}
        for row in (*active_rules(rows, context={"_catalogue_v2_materialized": True}), *incompatible):
            if row["id"] in known:
                result.setdefault(row["id"], []).append(row)
        return result

    original = resolved(bound)
    if not adjustments:
        return original, original
    return original, resolved([row for policy in bound if (row := adjusted_rules(policy, adjustments)) is not None])


def _rule_values(rules, *, mandatory_only=False):
    return {ident: values for ident, rows in rules.items() if (values := sorted(
        snapshot_hash({field: row.get(field) for field in ("starts_on", "ends_on", "definition")})
        for row in rows if not mandatory_only or row["definition"].get("severity", "mandatory") == "mandatory"))}


def _rule_changes(saved, department, unadjusted, draft, workspace, payloads, *, dept_changed, people_labels):
    from .snapshots import draft_rule_review_inputs
    from packages.domain.conditions import safety_scope_inputs
    from packages.domain.rule_explainer import rule_value_summary

    department_values, unadjusted_values, draft_values = map(_rule_values, (department, unadjusted, draft))
    ids = {ident for ident in unadjusted_values.keys() | draft_values.keys()
           if unadjusted_values.get(ident) != draft_values.get(ident)}
    if dept_changed:
        # Select governed changes on a shared live-fact basis. Live changes alone are not reviewed defaults.
        comparison = unadjusted_values if saved is not None else {}
        ids.update(ident for ident in comparison.keys() | department_values.keys()
                   if comparison.get(ident) != department_values.get(ident))
    if not ids:
        return []
    people = people_labels() if people_labels else {}

    def labels(payload):
        return {**{key: {ident: row for ident, row in payload[key].items()
                       if row.get("department_id") == workspace.department_id}
                  for key in _DEPARTMENT_INPUT_KEYS & payload.keys() if isinstance(payload[key], dict)},
                "people": people, "_review_rule_labels": True}

    before_labels, department_labels, draft_labels = map(labels, payloads)
    mandatory_ids = {ident for ident in ids for side in (saved or {}, department, draft)
                     if any(row["definition"].get("severity", "mandatory") == "mandatory"
                            for row in side.get(ident, []))}
    effective = {}
    db = object_session(workspace)
    resolved = db is not None and bool(mandatory_ids)
    if resolved:
        from .errors import Problem

        try:
            inputs = draft_rule_review_inputs(db, workspace, payloads[1])
        except Problem as error:
            if error.code != "SOLVER_RULE_INCOMPATIBLE":
                raise
            effective = dict.fromkeys(mandatory_ids, ["Draft rules are incompatible"])
        else:
            effective_labels = labels(inputs)
            live_labels = labels(safety_scope_inputs(inputs, {"_current_safety_scope": True}))
            for rule in active_rules(inputs):
                ident = rule.get("_source_policy_id", rule["id"])
                if ident not in mandatory_ids or not _workspace_rule(rule, workspace.department_id, workspace.id):
                    continue
                rule_labels = live_labels if rule["definition"]["scope"].get("_current_safety_scope") else effective_labels
                effective.setdefault(ident, []).extend(rule_value_summary([rule], rule_labels) or ())
    changes = []
    for ident in sorted(ids):
        before, after, local = (rows.get(ident, []) for rows in (saved or {}, department, draft))
        draft_summary = (sorted(set(effective.get(ident, ()))) or None if resolved and ident in mandatory_ids
                         else rule_value_summary(local, draft_labels))
        changes.append({"id": ident, "name": (after or before or local or unadjusted[ident])[0]["name"],
                        "baseline": rule_value_summary(before, before_labels),
                        "department": rule_value_summary(after, department_labels),
                        "draft": draft_summary, "baseline_known": saved is not None})
    return changes


_SETTING_MODELS = {
    "generation_defaults": s.GenerationOptions, "wish_settings": s.WishSettings, "display_settings": s.DisplaySettingsInput,
}
_SETTING_FIELDS = {key: model.model_fields for key, model in _SETTING_MODELS.items()}
_SETTING_FIELDS["display_settings"] = {**_SETTING_FIELDS["display_settings"],
    "autoschedule_animation": s.DepartmentSettingsInput.model_fields["autoschedule_animation"],
    "print_min_scale": s.DepartmentSettingsInput.model_fields["print_min_scale"],
    "offline_duties_ttl_hours": s.DepartmentSettingsInput.model_fields["offline_duties_ttl_hours"]}
_MISSING = object()


@lru_cache
def _review_adapter(annotation):
    return TypeAdapter(annotation)


def _review_value(value, annotation):
    if value is _MISSING:
        return None
    adapter = _review_adapter(annotation)
    return adapter.dump_python(adapter.validate_json(json.dumps(value), strict=True), mode="json", exclude_unset=True)


def _review_leaf(value, annotation):
    try:
        return _review_value(value, annotation), ()
    except ValidationError as error:
        issues = error.errors(include_url=False)
        if any(issue["type"] != "extra_forbidden" for issue in issues):
            raise
        # Opaque data can stay in a raw Keep only when its keyed owner and value agree on both sides.
        opaque = []
        for issue in issues:
            loc = issue["loc"]
            parent = value
            owners = []
            for part in loc[:-1]:
                if not isinstance(parent, (dict, list)):
                    raise
                try:
                    parent = parent[part]
                except (IndexError, KeyError, TypeError):
                    raise error from None
                if isinstance(part, int):
                    owner = (parent.get("key") or parent.get("id")) if isinstance(parent, dict) else None
                    if not isinstance(owner, str):
                        raise
                    owners.append(owner)
            opaque.append((loc, tuple(owners), issue["input"]))
        adapter = _review_adapter(annotation)
        projected = adapter.validate_json(json.dumps(value), strict=True, extra="ignore")
        return adapter.dump_python(projected, mode="json", exclude_unset=True), tuple(opaque)


def _review_fields(before, after, draft, fields, *, path=(), known=True, references=None):
    """Compare approved fields and typed maps without returning unknown paths or raw containers."""
    rows = []
    incomplete = False

    def visit(values, model_fields, field_path, map_types=()):
        nonlocal incomplete
        if values[0] == values[1] and known:
            return
        if any(value is not _MISSING and not isinstance(value, dict) for value in values):
            incomplete = True
            return
        previous, following, local = (value if isinstance(value, dict) else {} for value in values)
        for key in sorted(previous.keys() | following.keys()):
            sides = tuple(value.get(key, _MISSING) for value in (previous, following, local))
            if sides[0] == sides[1] and known:
                continue
            name = (*field_path, key)
            if map_types:
                key_type, annotation = map_types
                try:
                    _review_value(key, key_type)
                except ValidationError:
                    incomplete = True
                    continue
                title = None
            else:
                field = model_fields.get(key)
                if field is None or field.exclude or key == "reason":
                    incomplete = True
                    continue
                annotation, title = field.rebuild_annotation(), field.title
            descend(sides, annotation, name, title)

    def descend(sides, annotation, path, title):
        nonlocal incomplete
        # Optional nested records use the same field definitions as present ones.
        inner = annotation
        while (args := get_args(inner)) and (get_origin(inner) is Annotated or type(None) in args):
            inner = args[0] if get_origin(inner) is Annotated else next(arg for arg in args if arg is not type(None))
        children = getattr(inner, "model_fields", None)
        if (children is not None or get_origin(inner) is dict) and any(isinstance(side, dict) for side in sides):
            visit(tuple(_MISSING if side is None else side for side in sides), children, path,
                  get_args(inner) if children is None else ())
            return
        if inner is Any:
            incomplete = True
            return
        try:
            values, opaque = zip(*(_review_leaf(side, annotation) for side in sides))
        except ValidationError:
            incomplete = True
            return
        incomplete |= opaque[0] != opaque[1]
        if known and values[0] == values[1] and any(opaque):
            return
        label = title or path[-1].replace("_", " ").capitalize()
        if path == ("generation_defaults", "mode"):
            label = "Scheduling mode"
        elif path == ("display_settings", "autoschedule_animation", "mode"):
            label = "Auto-schedule animation mode"
        elif path == ("display_settings", "print_min_scale"):
            label = "Minimum print scale"
        elif path == ("display_settings", "offline_duties_ttl_hours"):
            label = "Offline duties copy (hours)"
        if references:
            raw_values = values
            names_by_side = references(path, raw_values)
            values = [_review_references(value, names) for value, names in zip(raw_values, names_by_side)]
            if path == ("definition", "default_person_ids") or path[0] == "members":
                incomplete |= any(ident not in labels for side, labels in zip(raw_values, names_by_side)
                                  for ident in side or ())
        rows.append({"field": ".".join(path), "label": label, "baseline": values[0],
                     "department": values[1], "draft": values[2], "baseline_known": known})

    visit((before, after, draft), fields, path)
    return rows, incomplete


def _review_references(value, names):
    if isinstance(value, list):
        return [_review_references(item, names) for item in value]
    if isinstance(value, dict):
        return {key: _review_references(item, names) for key, item in value.items()}
    if isinstance(value, str) and len(value) == 36:
        try:
            _review_value(value, s.ID)
        except ValidationError:
            return value
        return names.get(value, "Unavailable")
    return value


def _catalogue_index(rows):
    return {row["id"]: row for row in rows} if isinstance(rows, list) else rows


def _catalogue_names(payload, department_id):
    return {ident: row["name"] for key in REVIEWED_CATALOGUES for ident, row in
            _catalogue_index(payload.get(key, {})).items() if row.get("department_id") == department_id}


class _ReviewTag(s.TagInput):
    members: dict[s.TagKind, list[s.ID]]


def _catalogue_review_row(key, row):
    ignored = {"id", "department_id", "revision", "created_at", "seq", "draft_safety"}
    if key in LIVE_VALIDITY_SOURCES:
        ignored.update(LIVE_VALIDITY_FIELDS)
    if key == "types":
        ignored.update(TYPE_LABEL_FIELDS)
    value = {field: item for field, item in row.items() if field not in ignored}
    if key == "recurring_series" and isinstance(value.get("definition"), dict):
        value["definition"] = {field: item for field, item in value["definition"].items() if field != "attributes"}
    if key == "tags" and "members" in value:
        value["members"] = _tag_members(value, live=False)
    return value


def _series_attribute_changes(rows, types, department_id):
    values, definitions = [], []
    incomplete = False
    for series, catalogue in zip(rows, types):
        body = series.get("definition", {})
        attributes = body.get("attributes", {}) if isinstance(body, dict) else None
        value = {}
        fields = {}
        if attributes:
            duty = catalogue.get(series.get("assignment_type_id"), {})
            if duty.get("department_id") == department_id and isinstance(attributes, dict):
                try:
                    definition = s.TypeDefinition.model_validate(duty.get("definition"), extra="ignore")
                except ValidationError:
                    pass
                else:
                    fields = {field.key: field for field in definition.fields}
                    for key, item in attributes.items():
                        if key not in fields:
                            continue
                        try:
                            if item not in (None, "", []):
                                s.validate_field_value(fields[key], item)
                        except ValueError:
                            value[key] = _MISSING
                        else:
                            value[key] = item
            incomplete |= not isinstance(attributes, dict) or set(attributes) != set(value)
        values.append(value)
        definitions.append(fields)
    saved, current, _ = values
    changes = []
    for key in sorted(saved.keys() | current.keys()):
        before, after, effective = (item.get(key) for item in values)
        if before is _MISSING or after is _MISSING:
            incomplete = True
            continue
        if key not in definitions[2] and key in saved and rows[2]:
            effective = _MISSING
        if before == after and effective is not _MISSING:
            continue
        label = (definitions[1].get(key) or definitions[0][key]).label
        if effective is _MISSING:
            incomplete = True
            effective = "Unavailable for this draft's duty type"
        changes.append({"field": f"definition.attributes.{key}", "label": label, "baseline": before,
                        "department": after, "draft": effective, "baseline_known": True})
    return changes, incomplete


def _add_catalogue_changes(changes, base, current, workspace, included, unknown, *, tag_owners, people_labels, tag_labels):
    from .snapshots import _draft_catalogue_refs, booked_catalogue_row

    department_id = workspace.department_id
    names = booked = authorized_people = None
    member_names = {}

    def references(path, values):
        nonlocal authorized_people
        if path == ("definition", "default_person_ids"):
            if authorized_people is None:
                authorized_people = {ident: row["display_name"] for ident, row in
                                     (people_labels() if people_labels else {}).items()}
            return (authorized_people,) * 3
        if path[0] == "members" and tag_labels:
            kind = path[-1]
            key = next((key for key, catalogue in REVIEWED_CATALOGUES.items() if catalogue == kind), None)
            if key is not None:
                if key not in member_names:
                    old, new = ({ident: row["name"] for ident, row in (payload.get(key) or {}).items()
                                 if row.get("department_id") == department_id} for payload in (base, current))
                    member_names[key] = (old, new, {**new, **old})
                return member_names[key]
            extra = tag_labels(kind, {ident for side in values for ident in side or []})
            return (extra,) * 3
        return names

    for change in changes:
        source = change["source"]
        if source not in included or source not in {"duties", "calendars"}:
            continue
        groups = [_drift_group(payload, source, department_id, tag_owners=tag_owners) for payload in (base, current)]
        saved, latest = groups
        items = []
        incomplete = False
        for key in sorted((saved.keys() & latest.keys()) - {"departments"}):
            check_series = key == "recurring_series" and saved.get("types") != latest.get("types")
            if saved[key] == latest[key] and not check_series:
                continue
            catalogue = REVIEWED_CATALOGUES.get(key)
            if catalogue is None:
                incomplete = True
                continue
            before, after = (_catalogue_index(group[key]) for group in groups)
            captures, live_rows = (_catalogue_index(payload.get(key, {})) for payload in (base, current))
            if names is None:
                old_names, new_names = (_catalogue_names(payload, department_id) for payload in (base, current))
                names = old_names, new_names, {**new_names, **old_names}
            if booked is None and key in {"types", "locations", "services", "recurring_series"}:
                db = object_session(workspace)
                booked = dict(zip(("types", "locations", "services"), _draft_catalogue_refs(db, workspace))) if db else {}
            if key == "recurring_series":
                old_types, new_types = (payload.get("types") or {} for payload in (base, current))
                draft_types = {**new_types, **old_types,
                               **{ident: new_types[ident] for ident in booked.get("types", ()) if ident in new_types}}
            for ident in sorted(before.keys() | after.keys()):
                if before.get(ident) == after.get(ident) and not check_series:
                    continue
                old, new = (group.get(ident, {}) for group in (before, after))
                captured, live = captures.get(ident), live_rows.get(ident)
                effective = captured
                if live is not None and ident in (booked or {}).get(key, ()):
                    effective = booked_catalogue_row(key, live, captured or {}, draft_capacity=True)
                if effective is not None:
                    effective = _draft_catalogue_limits(key, effective, captured, live)
                model = _ReviewTag if key == "tags" else s.CATALOGUE_SCHEMAS[catalogue]
                fields, missing = _review_fields(
                    _catalogue_review_row(key, old), _catalogue_review_row(key, new),
                    _catalogue_review_row(key, effective or {}), model.model_fields,
                    references=references)
                if key == "recurring_series":
                    attrs, unknown_attributes = _series_attribute_changes((old, new, effective or {}),
                                                                            (old_types, new_types, draft_types),
                                                                            department_id)
                    fields.extend(attrs)
                    missing |= unknown_attributes
                for field in fields:
                    if effective and "draft_safety" in effective and field["field"].split(".")[:2] in (
                            ["definition", "requirements"], ["definition", "supervision"]):
                        field["both_limits"] = True
                incomplete |= missing
                if fields:
                    try:
                        name = _review_value((live or captured)["name"], s.Name)
                    except ValidationError:
                        incomplete = True
                        continue
                    items.append({"catalogue": catalogue, "key": key, "id": ident,
                                  "name": name, "fields": fields})
        if incomplete and source not in unknown:
            unknown.append(source)
        change["catalogue_changes"] = items
        change["keep_available"] = not incomplete and change["keep_available"]


def _add_setting_changes(changes, base, current, included, department_id, unknown):
    saved = frozen_department_settings(base, department_id, included)
    latest = frozen_department_settings(current, department_id)
    sources = {change["source"] for change in changes}
    shared = set(_DEPARTMENT_FIELDS["generation_defaults"]) & sources

    for change in changes:
        source = change["source"]
        if source not in DEPARTMENT_SETTING_FIELDS:
            continue
        settings = []
        for field in DEPARTMENT_SETTING_FIELDS[source]:
            before, after = (side.get(field, _MISSING) for side in (saved, latest))
            if before is _MISSING and after is _MISSING:
                continue
            known = field in saved
            if source == "calendars":
                if not known or before == after:
                    continue
                names = None
                if field == "operating_calendar_id":
                    old_names, new_names = (_catalogue_names(payload, department_id) for payload in (base, current))
                    names = old_names, new_names, old_names
                rows, incomplete = _review_fields({field: before}, {field: after} if after is not _MISSING else {},
                    {field: before}, {field: s.DepartmentSettingsInput.model_fields[field]},
                    references=(lambda *_: names) if names else None)
            else:
                rows, incomplete = _review_fields(before, after, before if known else after,
                                                  _SETTING_FIELDS[field], path=(field,), known=known)
            if incomplete:
                if source not in unknown:
                    unknown.append(source)
                change["keep_available"] = False
            if field == "generation_defaults" and len(shared) > 1:
                # One backing value, with its scoring and scheduling fields displayed once.
                rows = (row for row in rows if row["field"].startswith("generation_defaults.scoring.") == (source == "score"))
                if before != after:
                    change["decision_group"] = field
            settings.extend(rows)
        change["settings_changes"] = settings


def _keep_catalogue_changes(merged, base, items):
    for key in {item["key"] for item in items}:
        original = _catalogue_index(base[key])
        current = _catalogue_index(merged[key])
        for item in items:
            if item["key"] != key:
                continue
            ident = item["id"]
            if ident not in original:
                current.pop(ident, None)
                continue
            row = deepcopy(original[ident])
            if ident in current and key in LIVE_VALIDITY_SOURCES:
                live_fields = (*LIVE_VALIDITY_FIELDS, *(TYPE_LABEL_FIELDS if key == "types" else ()))
                row.update({field: current[ident][field] for field in live_fields if field in current[ident]})
            if key == "tags":
                row["members"] = {**_tag_members(row, live=False),
                                  **_tag_members(current.get(ident, {}), live=True)}
            current[ident] = row
        if isinstance(merged[key], list):
            merged[key] = [current[ident] for ident in sorted(current)]


def _refresh_comparison(db, actor, command, *, applying=False):
    from .auth import can_read_catalogue, department_person, require_catalogue_read
    from .services.common import expected, scoped
    from .services.tags import MEMBER_CLASSES
    from .services.training import catalogue_scope
    from .services.workspace_access import require_edit

    workspace = scoped(db, m.Workspace, command.target_id, actor)
    if applying:
        require_edit(db, actor, workspace)
    require(workspace.status == "draft" and workspace.archived_at is None, "WORKFLOW_STATE",
            "Only an active draft can refresh its baseline", 409)
    if applying:
        expected(workspace, command.expected_revision)
    row = latest(db, workspace.id)
    current = snapshot_inputs(db, db.get(m.Organisation, actor.organisation_id))
    if row is None:
        base, changes, unknown = {}, [], list(SOURCE_NAMES)
        department_hashes = {source: _drift_group_hash(current, source, workspace.department_id, workspace_id=workspace.id)
                             for source in SOURCE_NAMES}
    else:
        @lru_cache(maxsize=1)
        def people_labels():
            require_catalogue_read(actor, "policies")
            return {ident: {"display_name": label} for ident, label in db.execute(
                select(m.Person.id, m.Person.display_name).where(department_person(actor.organisation_id, actor.department_id)))}

        def tag_labels(kind, ids):
            if not ids or not can_read_catalogue(actor, kind):
                return {}
            cls = MEMBER_CLASSES[kind]
            label = cls.heading if cls is m.Event else cls.name
            query = select(cls.id, label).where(cls.department_id == workspace.department_id, cls.id.in_(ids),
                                                catalogue_scope(db, actor, kind, cls))
            if cls is m.Policy:
                destination = cls.definition["workspace_id"].as_string()
                query = query.where(destination.is_(None) | (destination == workspace.id))
            # The normal catalogue exposes events and department content only to managers.
            if cls in {m.Event, m.DepartmentContent} and not actor.permits("admin", "coordinator"):
                return {}
            return dict(db.execute(query).all())

        base, changes, unknown, department_hashes = _diff(row, workspace, current, people_labels=people_labels,
                                                        tag_labels=tag_labels)
        if any(change.get("catalogue_changes") or change["source"] == "calendars" and change.get("settings_changes")
               for change in changes):
            require_catalogue_read(actor)
    included = row.included_sources if row is not None else SOURCE_NAMES
    omitted = (row.omitted_sources or ()) if row is not None else ()
    comparison_hash = snapshot_hash({
        "baseline_id": row.id if row is not None else None, "revision": workspace.revision, "department": department_hashes,
        "changes": changes, "unknown": unknown,
    })
    preview = {"workspace_id": workspace.id, "revision": workspace.revision,
               "baseline": projection(row), "baseline_hash": row.payload_hash if row is not None else None,
               "current_hash": snapshot_hash(scoped_payload(current, included)),
               "comparison_hash": comparison_hash, "changes": changes, "unknown_sources": unknown,
               "unknown_omitted_sources": [source for source in unknown if source in omitted],
               "conflicts": [item["source"] for item in changes if item["status"] == "conflict"],
               "ready": not any(item["status"] == "conflict" for item in changes),
               "captured_initial": None, "manifest": None,
               "local_adjustments": deepcopy(workspace.rule_adjustments or []),
               "target_overrides": deepcopy(workspace.target_overrides or [])}
    if row is not None:
        from .baseline_manifest import visible_manifest
        read = visible_manifest(db, actor, row)
        preview.update(manifest=read["summary"], manifest_state=read["state"])
    return preview, workspace, row, current, base


def refresh_preview(db, actor, command):
    return _refresh_comparison(db, actor, command)[0]


def refresh(db, actor, command):
    from .services.planning_groups import guard_change_authority
    from .snapshots import workspace_content

    payload = dict(command.payload)
    if "snapshot_hash" in payload and "expected_baseline_hash" not in payload:
        payload["expected_baseline_hash"] = payload.pop("snapshot_hash")
    try:
        value = s.WorkspaceBaselineRefreshInput.model_validate(payload)
    except Exception as error:
        require(False, "REFRESH_INPUT_INVALID", "Review the refresh decision fields", 422,
                [{"field": ".", "message": str(error)}])
    require(value.reason is not None, "REASON_REQUIRED", "A reason is required to apply a baseline refresh", 422)
    # Recheck under the command writer and use those same inputs for capture.
    preview, workspace, row, current, base = _refresh_comparison(db, actor, command, applying=True)
    baseline_hash = row.payload_hash if row is not None else None
    require(value.expected_comparison_hash == preview["comparison_hash"]
            and value.expected_baseline_hash in (None, baseline_hash),
            "STALE_BASELINE", "Open a new baseline preview before applying refresh", 409,
            {"current_baseline_hash": baseline_hash})
    conflicts = set(preview["conflicts"])
    aliases = {"accept": "use_department", "use_department": "use_department", "keep": "keep_draft", "keep_draft": "keep_draft"}
    selected = {key: aliases[choice] for key, choice in value.decisions.items()}
    linked = {item["source"] for item in preview["changes"] if item.get("decision_group") == "generation_defaults"}
    linked_choices = {selected[source] for source in linked & selected.keys()}
    require(len(linked_choices) <= 1, "REFRESH_DECISION_CONFLICT",
            "Use the same choice for score and auto-schedule defaults", 409)
    if linked_choices:
        choice, = linked_choices
        selected.update(dict.fromkeys(linked, choice))
    require(conflicts <= set(selected), "REFRESH_DECISION_REQUIRED", "Choose Use department or Keep this draft for each conflict", 409,
            {"conflicts": sorted(conflicts)})
    require(not any(item["safety"] and selected.get(item["source"]) == "keep_draft" for item in preview["changes"]),
            "SAFETY_RULE", "A changed mandatory rule must use the department baseline", 409)
    require(not any(selected.get(item["source"]) == "keep_draft"
                    and (item.get("keep_available") is False
                         or any(not setting["baseline_known"] for setting in item.get("settings_changes", ())))
                    for item in preview["changes"]),
            "REFRESH_DECISION_CONFLICT", "Use department when values cannot be reviewed", 409)
    included = set(row.included_sources or ()) if row is not None else set()
    require(row is not None or not selected, "REFRESH_DECISION_INVALID",
            "There are no saved inputs to keep in this draft", 422)
    merged = deepcopy(current)
    changes = {change["source"]: change for change in preview["changes"]}
    for source in SOURCE_NAMES:
        if source not in included:
            continue
        if selected.get(source) == "keep_draft":
            if source in DEPARTMENT_SETTING_FIELDS:
                ident = workspace.department_id
                merged["departments"][ident].update(frozen_department_settings(base, ident, [source]))
            if source in {"duties", "calendars"}:
                _keep_catalogue_changes(merged, base, changes.get(source, {}).get("catalogue_changes", ()))
                continue
            for key in SOURCE_KEYS[source] - LIVE_DRIFT_KEYS - {"departments"}:
                if key in base:
                    merged[key] = deepcopy(base[key])
    if row is not None:
        from .services.workspace_inputs import require_safety_gate
        require_safety_gate(db, workspace, base, merged, included, live=current)
    before = workspace_content(db, workspace)
    workspace.revision += 1
    # The new capture holds the draft's entry values for kept groups, so the store starts empty again.
    workspace.input_entries = None
    workspace.last_edited_by = actor.identity_id
    workspace.validation = None
    scope = {"mode": row.scope_mode, "sources": row.requested_sources} if row is not None else None
    new_row = capture_draft_baseline(db, workspace, actor.identity_id, scope, payload=merged,
                                     reason="Refreshed draft baseline after reviewed source decisions")
    guard_change_authority(db, actor, workspace, before, after={**before, "_baseline_id": new_row.id})
    # Earlier history was recorded against a different baseline. End that chain without moving the content revision.
    db.add(m.ChangeSet(workspace_id=workspace.id, before_snapshot=before,
                       resulting_content_revision=workspace.content_revision, actor_id=actor.identity_id,
                       reason=value.reason, undone=True))
    from .services.people import with_adjustment_names
    workspace_record = with_adjustment_names(db, actor, record(workspace, exclude=("validation",)))
    return {"workspace_id": workspace.id, "revision": workspace.revision, "applied": True, "decisions": selected,
            "workspace": attach(db, workspace, workspace_record, baseline=new_row),
            "baseline": projection(new_row), "snapshot_hash": new_row.payload_hash, "reason": value.reason,
            "reviewed_conflicts": preview["conflicts"], "comparison_hash": preview["comparison_hash"],
            "captured_initial": row is None}


def capture_missing(db, actor, command):
    """Explicitly capture the first baseline for a legacy draft, idempotently."""
    from .services.common import expected, scoped
    from .services.workspace_access import require_edit

    workspace = scoped(db, m.Workspace, command.target_id, actor)
    require_edit(db, actor, workspace)
    require(workspace.status == "draft" and workspace.archived_at is None, "WORKFLOW_STATE",
            "Only an active draft can capture its baseline", 409)
    expected(workspace, command.expected_revision)
    row = latest(db, workspace.id)
    if row is None:
        row = capture_draft_baseline(db, workspace, actor.identity_id,
                                     reason="Captured draft baseline before scheduling")
    else:
        verify(row)
    return {"workspace": attach(db, workspace, record(workspace, exclude=("validation",))),
            "baseline": projection(row), "snapshot_hash": row.payload_hash}
