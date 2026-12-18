"""Immutable department-input baselines and auditable three-way refreshes."""
from collections import OrderedDict
from copy import deepcopy
from functools import lru_cache
from itertools import chain
import json
from typing import Annotated, Any, get_args, get_origin
import uuid

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import func, select, true
from sqlalchemy.orm import defer, object_session

from . import models as m
from .errors import require
from .serialization import clear_generation_recovery_marker, generation_defaults_record, json_value, record
from .settings import Settings
from .snapshots import SNAPSHOT_INPUT_BASELINE, checked_policy_shapes, snapshot_hash, snapshot_inputs, snapshot_input_specs
from packages.contracts import schemas as s
from packages.domain.conditions import (FLAT_ONE, SAFETY_SCOPE_DEFINITIONS, active_rules, obligation_slot,
                                        safety_scope_uses_changes, _requirements)
from packages.domain.generation_scope import selected_session_ids
from packages.domain.input_manifest import (bound_policy_ids, catalogue_overlay_input, draft_covered_slots,
                                            multiple_versions, policy_input, review_selectors)
from packages.domain.rule_lines import (binding_strictness, bound_policies, fact_policy, retired_pin,
                                        scope_revision as _scope_revision, seeded_policies)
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
# and folded families (tag members, catalogue conversions) never arrive as keys of their own.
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


def _live_successor(ident, department_id, policies):
    """The one active row that replaced this retired conversion target, through any retired successors."""
    successors = {}
    for row in policies:
        if row.get("department_id") != department_id:
            continue
        definition = row.get("definition") or {}
        for previous in (row.get("replaces_id"), definition.get("replaces_id"), *(definition.get("merged_ids") or ())):
            if previous:
                successors.setdefault(previous, []).append(row)
    found, seen, pending = {}, set(), [ident]
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        seen.add(current)
        for row in successors.get(current, ()):
            if row.get("status") == "active" and row.get("active", True):
                found.setdefault(row["id"], row)
            else:
                pending.append(row["id"])
    return next(iter(found.values())) if len(found) == 1 else None


def _rebound_live_bindings(bindings, ident, recheck):
    """Bind a revised live conversion target to the same source lines and facts as its captured row.

    Each copy is rebuilt under its own id, so captured and live obligations stay independent, while
    it still resolves the original source's pins.
    """
    rebound = []
    for row in bindings:
        binding = row.get("data", row)
        if (row.get("status", "active") != "active" or not row.get("active", True)
                or not any(dest["kind"] == "policy" and dest["id"] == ident for dest in binding["destinations"])):
            continue
        source_id = binding["source_policy_id"]
        key = json.dumps(["workspace-policy-projection", source_id, recheck["id"]], separators=(",", ":"))
        alias = str(uuid.uuid5(uuid.NAMESPACE_OID, key))
        rebound.append({
            **binding, "source_policy_id": alias, "pinned_source": [source_id, binding["source_revision"]],
            "source": {**binding["source"], "id": alias, "_source_policy_id": source_id},
            "destinations": [{**dest, "id": recheck["id"], **({"revision": recheck["revision"]} if "revision" in dest else {})}
                             if dest["kind"] == "policy" and dest["id"] == ident else dest
                             for dest in binding["destinations"]]})
    return rebound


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
        if (old_rule.get("kind") == "catalogue" and old_rule.get("id") == rule.get("id")
                and old_rule.get("catalogue_version", 1) == rule.get("catalogue_version", 1)):
            yield previous, max(1, _scope_revision(old)[1] - 1)
            pending.extend(predecessors(old))


def _draft_rechecks(frozen, current, live, bound_ids, *, saved_seeds, live_seeds, independent_ids, saved_masks):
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
                saved = next((captured[key] for key, _ in _catalogue_ancestors(policy, by_id)
                              if key in captured), None)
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
                    # A captured slot delegated to this revision cannot also cover the live copy.
                    covered = set(covered).difference(saved_masks.get(_scope_revision(saved), ()))
                policy = _exclude_draft_slots(policy, covered, advisory=True)
        rechecks.append(policy)
    return rechecks, retained


def _exclude_draft_slots(policy, slots, *, advisory=False):
    excluded = policy.get("_draft_exclusions") or {}
    return {**policy, "_draft_exclusions": {"advisory": advisory or excluded.get("advisory", False),
                                           "slots": dict.fromkeys(set(slots) | set(excluded.get("slots", ())), True)}}


def _maximum_scope(copy, copies, cache):
    """Compare the counted work, original period anchor and all duty-time selectors."""
    definition = _comparable_definition(copy["definition"])
    rule = definition["rule"]
    if (limit := binding_strictness(copy)) is not None and _ceiling(rule) is not None:
        rule.pop(limit[1])
    return snapshot_hash([copy.get("starts_on"), copy.get("ends_on"), copy.get("_quota_full_window"),
                          definition["scope"], definition.get("calendar_entry_id"), rule,
                          review_selectors(copies, [copy], cache)])


def _raised_captured_limits(source, destination):
    """Keep only positive bounds raised by a converted fact on the same scope."""
    before, after = active_rules([source]), active_rules([destination])
    cache, current = {}, {}
    for copy in after:
        value = _ceiling(copy["definition"]["rule"])
        if value is not None and copy["definition"]["severity"] == "mandatory":
            key = _maximum_scope(copy, after, cache)
            current[key] = min(current.get(key, value), value)
    retained = set()
    for copy in before:
        value = _ceiling(copy["definition"]["rule"])
        if (value and copy["definition"]["severity"] == "mandatory"
                and current.get(_maximum_scope(copy, before, cache), value) > value):
            retained.add(obligation_slot(copy))
    if retained:
        return _exclude_draft_slots(source, {obligation_slot(row) for row in before} - retained, advisory=True)
    return None


def _catalogue_edit_bounds(captured, current, current_scopes, *, include_mandatory, review):
    """Compare effective mandatory obligations only when the live version will bind."""
    from packages.domain.rule_lines import captured_maximum_selectors, expand

    def workload(row):
        rule = row["definition"]["rule"]
        return rule["kind"] == "catalogue" and any("max" in line["numbers"] for line in rule.get("lines", ()))

    def obligations(row):
        # One namespace allows the scope comparator to recognize the same selectors across approvals.
        copies = expand({**row, "_catalogue_source_id": "comparison"})
        cache = {}
        for copy in copies:
            if copy["definition"]["severity"] != "mandatory":
                continue
            number = _ceiling(copy["definition"]["rule"])
            if number is None and copy["kind"] != "restriction":
                continue
            key = (row["definition"].get("workspace_id"), copy["definition"].get("exception_allowed"),
                   _maximum_scope(copy, copies, cache))
            yield key, (obligation_slot(copy), number)

    before = {_scope_revision(row): row for row in captured
              if row["status"] == "active" and row.get("active", True) and workload(row)}
    if not before:
        return captured, {}, {}
    versions = {}
    for key in before:
        versions.setdefault(key[0], set()).add(key)
    current_by_id = {row["id"]: row for row in current}
    saved_masks, live_masks = {}, {}
    for row in current:
        if row["status"] != "active" or not row.get("active", True) or not workload(row):
            continue
        live_key = _scope_revision(row)
        if live_key in current_scopes or not (include_mandatory or review or s.safety_rule(row["definition"])):
            continue
        ancestors = {key for ancestor, revision in _catalogue_ancestors(row, current_by_id)
                     for key in versions.get(ancestor, ()) if key[1] <= revision}
        ancestors.update(key for key in versions.get(live_key[0], ()) if key[1] < live_key[1])
        if not ancestors & before.keys():
            continue
        live_slots = list(obligations(row))
        for key in ancestors & before.keys():
            saved = before[key]
            if saved.get("department_id") != row.get("department_id"):
                continue
            if saved["id"] == row["id"] and policy_input(saved, live=True) == policy_input(row, live=True):
                continue
            saved = before[key] = captured_maximum_selectors(saved, row)
            saved_slots = dict(obligations(saved))
            if not saved_slots and not live_slots:
                # Nothing here is a comparable bound; the ordinary strictest-limit reader keeps both versions.
                continue
            # Distinct scopes still need both revisions, even with no matching slots.
            saved_masks.setdefault(key, set())
            live_masks.setdefault(live_key, set())
            mixed = not review and draft_covered_slots(saved, row, bound=False) is not None
            for scope, (live_slot, live_number) in live_slots:
                if scope not in saved_slots:
                    continue
                saved_slot, saved_number = saved_slots[scope]
                # A changed hard bound beside a captured objective remains independently reportable.
                if mixed and saved_number != live_number:
                    continue
                if (saved_number is not None and saved_number < live_number
                        or saved_number is None and key[0] == live_key[0] and not review):
                    live_masks[live_key].add(live_slot)
                else:
                    saved_masks[key].add(saved_slot)
    return [before.get(_scope_revision(row), row) for row in captured], saved_masks, live_masks


def _overlay_zero_limits(frozen, current, safety_ids=(), *, bound_ids=(), draft=False, converted=()):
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
        if _scope_revision(policy) in converted:
            # Its approved successor owns the binding. Only the unpreserved zero remains independent.
            policy = {**_zero_limit_policy(policy), "_captured_zero": True}
        source_id = policy.get("_source_policy_id", policy.get("id"))
        candidates = successors.get((source_id, _scope_revision(policy)[1]), ())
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


_REQUIREMENT_SCOPE_FIELDS = frozenset({"person_id", "person_ids", "category_id", "category_ids", "service_id",
                                       "service_ids", *FLAT_ONE.values(), "tags", "capability_ids", "conditions"})


def _comparable_definition(definition):
    """Compare expanded copies by meaning: a one-value scope field and its list form select the same rows."""
    value = {key: item for key, item in deepcopy(definition).items() if key not in {"merged_ids", "replaces_id"}}
    if not value.get("per_person"):
        # An expanded copy already names its people; its parent's listed-only flag selects nothing more.
        value.pop("listed_only", None)
    scope = value.get("scope") or {}
    value["scope"] = {**{key: item for key, item in scope.items() if key not in _REQUIREMENT_SCOPE_FIELDS},
                      "requirements": sorted(json.dumps(line, sort_keys=True, default=str)
                                             for line in _requirements(scope))}
    return value


def _catalogue_destination_at_least_as_strict(source, destination):
    """Return whether a catalogue destination preserves every source safety obligation."""
    from packages.domain.conditions import active_rules

    def shape(policy, kind):
        definition = _comparable_definition(policy.get("definition") or {})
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


def _v1_conversion_sources(policy, current_by_id):
    """Return the retired same-department ancestors reached solely through conversions.

    A conversion merges at least one legacy rule and may carry forward an earlier catalogue
    version. A catalogue-only replacement ends the walk so its captured predecessor still binds.
    """
    def kind(row):
        return ((row.get("definition") or {}).get("rule") or {}).get("kind")

    department_id = policy.get("department_id")
    seen, sources, pending = {_scope_revision(policy)}, set(), [policy]
    while pending:
        row = pending.pop()
        if kind(row) != "catalogue" or not row.get("approved_by"):
            continue
        definition = row.get("definition") or {}
        predecessors = [previous for ident in (
            *(definition.get("merged_ids") or ()), definition.get("replaces_id"), row.get("replaces_id"))
            if (previous := current_by_id.get(ident)) is not None and previous.get("status") == "retired"
            and previous.get("department_id") == department_id]
        if any(kind(predecessor) != "catalogue" for predecessor in predecessors):
            for predecessor in predecessors:
                version = _scope_revision(predecessor)
                if version not in seen:
                    seen.add(version)
                    sources.add((version[0], max(1, version[1] - 1)))
                    pending.append(predecessor)
    return sources


def _zero_limit_destination_preserves_frozen(source, destination):
    """Return whether a destination still enforces every frozen mandatory zero ceiling on the same scope and dates."""
    frozen_zero = _zero_limit_policy(source)
    if frozen_zero is None:
        return True
    if destination is None or (live_zero := _zero_limit_policy(destination)) is None:
        return False

    def zeros(policy):
        return [copy for copy in active_rules([policy])
                if copy.get("kind") in ZERO_LIMIT_KINDS and _ceiling(copy["definition"].get("rule") or {}) == 0
                and copy["definition"].get("severity", "mandatory") == "mandatory"]

    def covers(target, copy):
        return (_comparable_definition(target["definition"]) == _comparable_definition(copy["definition"])
                and (target.get("starts_on") or "") <= (copy.get("starts_on") or "")
                and (target.get("ends_on") or "\uffff") >= (copy.get("ends_on") or "\uffff"))

    targets, frozen_copies = zeros(live_zero), zeros(frozen_zero)
    # A frozen zero that does not expand cannot be proven covered.
    return bool(frozen_copies) and all(any(covers(target, copy) for target in targets) for copy in frozen_copies)


def _adopted_source(binding, policies, facts, seeds):
    """Rebuild one converted source from its destinations, or None when it cannot be rebuilt."""
    source_id = binding["source_policy_id"]
    try:
        rows = bound_policies(deepcopy(policies), deepcopy({"source_bindings": [binding], "scheduling_facts": facts,
                                                            "policy_seed_lines": seeds}), read_quality={})
    except (KeyError, TypeError, ValueError):
        return None
    return next((row for row in rows if row.get("id") == source_id), None)


def _verified_draft_conversion(db, workspace, frozen, current, bindings, approved):
    """Adopt conversion lineage only with the same approval evidence as a direct replacement."""
    from .services.rule_catalogue_v2 import activation_payload, approved_receipt
    from packages.domain.rule_catalogue_migration import source_manifest_entry

    department = workspace.department_id
    receipt = approved_receipt(db, department, current["organisation"]["input_revision"])
    if not receipt:
        return False
    plan = receipt.plan
    if (plan["version"] != 2 or plan["department_id"] != department or plan["blocked"]
            or sorted(bindings, key=lambda row: row["source_order"]) != plan["bindings"]):
        return False
    targets = {target["row"]["id"]: target for target in plan["targets"]}
    if _destination_referenced(workspace, current, set(targets)):
        return False
    manifest = {row["id"]: row for row in plan["source_manifest"]}
    saved = {_scope_revision(row): row for row in seeded_policies(
        frozen["policies"], frozen.get("policy_seed_lines", ()))}
    for binding in bindings:
        key = binding["source_policy_id"], binding["source_revision"]
        if key in saved and manifest.get(key[0]) != source_manifest_entry(saved[key]):
            return False
    for (ident, _), row in approved.items():
        payload = activation_payload(targets[ident])
        if (row.get("approved_by") != receipt.approved_by or row.get("created_by") != receipt.proposed_by
                or (not s.safety_rule(row["definition"]) and any(row.get(k) != v for k, v in payload.items()))):
            return False
    return True


def _draft_conversions(db, workspace, captured, current, frozen, inputs):
    """Read the approved policy versions that a draft missed while it was open."""
    declined = [], {}, {}, {}
    frozen_bindings = frozen.get("source_bindings") or ()
    bindings = [row.get("data", row) for row in inputs["source_bindings"] if isinstance(row, dict)]
    bindings = [binding for binding in bindings if isinstance(binding, dict)
                and isinstance(binding.get("source"), dict)
                and binding["source"].get("department_id") == workspace.department_id]
    if any(type(binding.get("source_order")) is not int or not binding.get("source_policy_id")
           or type(binding.get("source_revision")) is not int or not isinstance(binding.get("destinations"), list)
           or any(not isinstance(item, dict) or not item.get("id") or item.get("kind") not in {"policy", "fact"}
                  for item in binding["destinations"]) for binding in bindings):
        return declined
    carried = {(b["source_policy_id"], b["source_revision"]) for b in frozen_bindings}
    by_id = {row["id"]: row for row in current}
    adopted, ancestors, revisions = [], {}, {}
    for binding in bindings:
        if binding.get("status", "active") != "active" or not binding.get("active", True):
            continue
        source_id, revision = binding["source_policy_id"], binding["source_revision"]
        predecessor = by_id.get(source_id)
        if predecessor is None or predecessor["status"] != "retired":
            continue
        lineage = _v1_conversion_sources(predecessor, by_id) & captured.keys()
        source = captured.get((source_id, revision))
        if lineage:
            ancestors[source_id, revision] = lineage
        if (source_id, revision) not in carried and (source is not None or lineage):
            adopted.append(binding)
            if source is not None:
                revisions[source_id, revision] = _scope_revision(source)[1]

    if not adopted:
        return declined
    destinations = {(item["id"], 1) for binding in adopted for item in binding["destinations"]
                    if item["kind"] == "policy"}
    known = {_scope_revision(row): row for row in current if row["status"] == "active"} | captured
    approved = {key: known[key] for key in destinations & known.keys()}
    if missing := destinations - approved.keys():
        H = m.DefinitionHistory
        for row in db.scalars(select(H.snapshot).where(
                H.department_id == workspace.department_id, H.kind == "policy",
                H.object_id.in_(sorted(ident for ident, _ in missing)), H.object_revision == 1)):
            approved[_scope_revision(row)] = {key: value for key, value in row.items() if key != "approval_transition"}
    approved = {_scope_revision(row): row for row in checked_policy_shapes(list(approved.values()))
                if row.get("department_id") == workspace.department_id and row["status"] == "active"
                and row.get("active", True)}
    require(destinations <= approved.keys(), "BASELINE_CONVERSION_MISSING",
            "A converted rule version is unavailable for this draft", 409)
    try:
        if not _verified_draft_conversion(db, workspace, frozen, inputs, bindings, approved):
            return declined
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        # A damaged receipt cannot authorize substitution. The original and live rules bind separately.
        return declined
    if missing:
        # A historical version can replace a current row only along its recorded revision chain.
        persisted = dict(db.execute(select(m.Policy.id, m.Policy.revision).where(
            m.Policy.department_id == workspace.department_id,
            m.Policy.id.in_([ident for ident, _ in missing]))).tuples().all())
        if any(ident in by_id and by_id[ident]["revision"] != persisted.get(ident) for ident, _ in missing):
            return declined
    return adopted, ancestors, revisions, approved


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


def _current_safety_scopes(frozen, current, policies):
    """Split differently bound safety obligations before combining numeric limits."""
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
    if not changes:
        return inputs, {}
    affected = {}
    for policy in policies:
        if not s.safety_rule(policy["definition"]):
            continue
        projected = (_captured_safety_numbers(policy)
                     if policy["definition"]["rule"]["kind"] == "catalogue" else policy)
        if projected is not None and safety_scope_uses_changes(
                projected["definition"], changes, tag_views=(captured_tags, live_tags)):
            affected[_scope_revision(policy)] = projected
    if affected and "tags" in inputs:
        # Preserve the normal tag names held by each person when the safety view has a different definition.
        inputs["_safety_person_tags"] = {ident: {"tags": row.get("tags", [])}
                                         for ident, row in (current.get("people") or {}).items()}
    return inputs, affected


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
    conversion = None
    if check_conversion:
        conversion = _equivalent_conversion(db, workspace, organisation.input_revision, frozen, current)
        if conversion:
            sources, targets = conversion
            # The captured rows already bind. Do not materialize their destinations a second time.
            current_policies = [p for p in current_policies if p["id"] not in targets]
            replaced = targets | {p["id"] for p in sources}
            live_rows = sources + [p for p in live_rows if p["id"] not in replaced]
    captured = {_scope_revision(policy): policy for policy in frozen_policies
                if policy["status"] == "active" and policy.get("active", True)
                and policy.get("department_id") == workspace.department_id}
    adopted, v2_ancestors, adopted_revisions, approved = [], {}, {}, {}
    if policies_captured and not conversion and current.get("source_bindings"):
        adopted, v2_ancestors, adopted_revisions, approved = _draft_conversions(
            db, workspace, captured, current_policies, frozen, current)
        frozen_policies = [*frozen_policies, *(row for key, row in approved.items() if key not in captured)]
    # A new binding that could not be authenticated must not retire a captured
    # obligation indirectly through review or native fact projection.
    adopted_keys = {(row["source_policy_id"], row["source_revision"]) for row in adopted}
    binding_ids = {row.get("source_policy_id") for row in current.get("source_bindings", ())
                   if isinstance(row, dict) and isinstance(row.get("source_policy_id"), str)}
    unverified = {key for key in captured.keys() - adopted_keys if not conversion and key[0] in binding_ids}
    active_current_policies = [policy for policy in current_policies
                               if policy.get("status") == "active" and policy.get("active", True)]
    facts = (current.get("scheduling_facts", result.get("scheduling_facts", []))
             if prospective_facts is None else prospective_facts)
    protection = [fact for fact in facts if fact["kind"] == "protected_time"
                  and fact.get("status", "active") == "active" and fact.get("on", True)]
    scope_inputs, current_scopes = _current_safety_scopes(
        frozen, current, chain(active_current_policies, map(fact_policy, protection)))
    fact_scopes = {_scope_revision(fact) for fact in protection if _scope_revision(fact) in current_scopes}
    for version in fact_scopes:
        del current_scopes[version]
    if current_scopes or fact_scopes:
        result["_current_safety_scope_inputs"] = scope_inputs
    saved_masks, live_masks = {}, {}
    if policies_captured:
        frozen_policies, saved_masks, live_masks = _catalogue_edit_bounds(
            frozen_policies, current_policies, current_scopes,
            include_mandatory=include_mandatory, review=current_mandatory)
    if live_masks:
        current_policies = [_exclude_draft_slots(row, live_masks[key]) if (key := _scope_revision(row)) in live_masks
                            else row for row in current_policies]
        active_current_policies = [row for row in current_policies if row["status"] == "active" and row.get("active", True)]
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
    conversion_target_ids = set()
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
        conversion_target_ids.update(dest["id"] for dest in binding["destinations"] if dest.get("kind") == "policy")
    bound_ids = independent_ids | {seed["policy_id"] for seed in chain(saved_seeds, live_seeds)}
    # checked_policy_shapes may return the original list from the stored snapshot.
    frozen_policies = list(frozen_policies)
    equivalent = set()
    for index, row in enumerate(frozen_policies):
        ident = row["id"]
        if _scope_revision(row) in saved_masks:
            continue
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
        unverified_ids = {ident for ident, _ in unverified}
        result["source_bindings"] = [
            *(binding for binding in frozen.get("source_bindings", []) if not mandatory(binding["source"])),
            *(binding for binding in current.get("source_bindings", [])
              if isinstance(binding, dict) and isinstance(binding.get("source"), dict)
              and isinstance(binding.get("destinations"), list)
              and all(isinstance(dest, dict) and dest.get("id") for dest in binding["destinations"])
              and binding.get("source_policy_id") not in unverified_ids and mandatory(binding["source"])),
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
            if _scope_revision(policy) in unverified:
                retained.append(policy)
                live.pop(ident, None)
                continue
            if _scope_revision(policy) in saved_masks:
                # The same governed edit supplies review objectives and any additional live bounds.
                projected = _exclude_draft_slots(policy, saved_masks[_scope_revision(policy)], advisory=True)
                if ident in current_by_id and ident not in conversion_target_ids:
                    projected = _projected_policy_alias(projected, bound_ids, role="captured-workload")
                elif ident in conversion_target_ids:
                    # The conversion root owns its captured binding. Check a revised live row separately.
                    newer = live.get(ident)
                    if newer is not None and _scope_revision(newer) != _scope_revision(policy):
                        recheck = _projected_policy_alias(newer, bound_ids, role="mandatory-recheck")
                        # An approved successor replaces a retired target under its own id.
                        target = (recheck if newer.get("status") == "active" and newer.get("active", True)
                                  else _live_successor(ident, newer.get("department_id"), current_policies))
                        rebound = (_rebound_live_bindings(result["source_bindings"], ident, target)
                                   if target is not None else [])
                        if rebound:
                            # The live copy keeps its personal facts' precedence and supplies the objectives.
                            result["source_bindings"] = [*result["source_bindings"], *rebound]
                        live[ident] = recheck
                retained.append(projected)
                continue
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
    def version_state(policy):
        return _scope_revision(policy), policy["status"], policy.get("active", True)

    frozen_ids = {version_state(policy) for policy in frozen_policies}
    live_policies = [policy for policy in active_current_policies
                     if policy["id"] not in equivalent
                     and (policy["id"] in current_safety_ids or include_mandatory and not current_mandatory
                         and (policy.get("definition") or {}).get("severity") == "mandatory") and
                     version_state(policy) not in frozen_ids]
    retained_objectives = set()
    if policies_captured and not current_mandatory and live_policies:
        live_policies, retained_objectives = _draft_rechecks(
            frozen_policies, current_policies, live_policies, bound_ids,
            saved_seeds=saved_seeds, live_seeds=live_seeds, independent_ids=independent_ids, saved_masks=saved_masks)
    retained_objectives.update(ident for ident, _ in saved_masks)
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
    # A conversion replaces only the captured versions that its effective destination covers.
    lineage = {policy["id"]: policy for policy in current_policies}
    represented = {(policy.get("_source_policy_id", policy["id"]), _scope_revision(policy)[1]): policy
                   for policy in frozen_policies + live_policies}
    converted, retained_zeros = set(), set()
    # A draft captured after the conversion holds the safety source at its retired revision; the
    # conversion's lineage still names the revision it converted.
    replaceable = {**{retired_pin(row): row for row in frozen_policies
                      if retired_pin(row) is not None and s.safety_rule(row.get("definition") or {})
                      and row.get("department_id") == workspace.department_id}, **captured}
    for policy in active_current_policies:
        key = _scope_revision(policy)
        sources = _v1_conversion_sources(policy, lineage) & replaceable.keys()
        if not sources or key in current_scopes:
            continue
        destination = represented.get(key)
        if destination is None and _zero_limit_policy(policy) is not None and _mandatory_recheck_policy(policy) is None:
            destination = policy  # The zero overlay emits this entire destination.
        if destination is None:
            continue
        for source_key in sources:
            source = replaceable[source_key]
            if (source["id"] in retained_objectives
                    or not _catalogue_destination_at_least_as_strict(source, destination)
                    or _raised_captured_limits(source, policy) is not None):
                continue
            copies = active_rules([source])
            if (destination.get("_draft_exclusions", {}).get("advisory")
                    and any(row["definition"]["severity"] == "advisory" for row in copies)):
                # The live conversion supplies the hard bounds, but the draft still owns its target.
                if _zero_limit_destination_preserves_frozen(source, policy):
                    saved_masks[source_key] = {obligation_slot(row) for row in copies
                                               if row["definition"]["severity"] == "mandatory"}
            elif _zero_limit_destination_preserves_frozen(source, policy):
                converted.add(source_key)
            else:
                retained_zeros.add(source_key)
    def binding_key(row):
        binding = row.get("data", row)
        return binding["source_policy_id"], binding["source_revision"]

    if adopted:
        bindings = {binding_key(row): row for row in result.get("source_bindings") or ()}
        bindings.update((binding_key(row), row) for row in adopted)
        result["source_bindings"] = list(bindings.values())
        if adopted_revisions:
            result["_conversion_source_revisions"] = adopted_revisions
    if adopted or v2_ancestors:
        pinned_facts = {}
        for fact in facts:
            pins = (fact.get("data") or {}).get("line", {}).get("source_bindings") or {}
            for key in {(pin["policy_id"], pin.get("revision", 1)) for pin in pins.values()}:
                pinned_facts.setdefault(key, []).append(fact)
        for row in result["source_bindings"]:
            binding = row.get("data", row)
            source_id, revision = binding["source_policy_id"], binding["source_revision"]
            key = source_id, revision
            source = captured.get((source_id, adopted_revisions[key])) if key in adopted_revisions else None
            ancestors = v2_ancestors.get(key, ())
            if not (ancestors or source is not None):
                continue
            roots = {(item["id"], 1) for item in binding["destinations"] if item["kind"] == "policy"}
            if key in adopted_keys:
                policies = [approved[version] for version in roots]
            else:
                policies = frozen_policies + live_policies
            source_facts = pinned_facts.get(key, ())
            rebuilt = _adopted_source(binding, policies, source_facts, live_seeds)
            same_scope = not roots & current_scopes.keys() and not any(
                _scope_revision(fact) in fact_scopes for fact in source_facts)
            for ancestor in ancestors:
                previous = captured[ancestor]
                if (rebuilt is not None
                        and (not s.safety_rule(previous["definition"]) or same_scope)
                        and _catalogue_destination_at_least_as_strict(previous, rebuilt)
                        and _zero_limit_destination_preserves_frozen(previous, rebuilt)
                        and _raised_captured_limits(previous, rebuilt) is None):
                    converted.add(ancestor)
            if source is not None:
                if rebuilt is None:
                    retained = source
                elif (s.safety_rule(source["definition"]) and (not same_scope
                        or not _catalogue_destination_at_least_as_strict(source, rebuilt))):
                    retained = (_captured_safety_numbers(source) if source["kind"] == "catalogue" else source)
                elif not _zero_limit_destination_preserves_frozen(source, rebuilt):
                    retained = _zero_limit_policy(source)
                else:
                    retained = _raised_captured_limits(source, rebuilt)
                if retained is not None:
                    frozen_policies.append(_distinct_live_policy(retained))
    frozen_policies = [policy for policy in frozen_policies
                       if _scope_revision(policy) not in converted and retired_pin(policy) not in converted]
    if not current_mandatory and saved_masks:
        frozen_policies = [_exclude_draft_slots(row, saved_masks[key]) if (key := _scope_revision(row)) in saved_masks
                           else row for row in frozen_policies]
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
    if approved:
        seeds = {seed["id"]: seed for seed in saved_seeds}
        seeds.update((seed["id"], seed) for seed in live_seeds
                     if (seed["policy_id"], seed["policy_revision"]) in approved)
        saved_seeds = list(seeds.values())
    result["policies"] = _overlay_zero_limits(seeded_policies(merged, saved_seeds),
        seeded_policies(current_policies, live_seeds), current_safety_ids, bound_ids=bound_ids,
        draft=policies_captured and not current_mandatory, converted=retained_zeros)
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
    def projected_fact(fact):
        if _scope_revision(fact) in fact_scopes:
            return {**fact, "_current_safety_scope": True}
        if unverified:
            pins = (fact["data"].get("line") or {}).get("source_bindings") or {}
            if any((pin["policy_id"], pin.get("revision", 1)) in unverified for pin in pins.values()):
                return {**fact, "_independent_fact": True}
        return fact

    result["scheduling_facts"] = [projected_fact(fact) for fact in facts]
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
                "malformed": sorted(key for key, kind in FULL_CAPTURE_V2_STORED.items()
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
    for name in ('_baseline_rows', '_baseline_hints'):
        rows = db.info.get(name, {})
        for key in list(rows):
            if key[0] == workspace.id:
                del rows[key]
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
    from .serialization import job_result_with_reconciliation
    input_manifest = bind_generation_admission(snapshot.get("input_manifest") or {}, snapshot)
    result = job_result_with_reconciliation(job, result) or {}
    created_at = getattr(job, "created_at", None) or snapshot.get("created_at") or m.now()
    started_at = getattr(job, "started_at", None)
    completed_at = getattr(job, "completed_at", None)
    status = status or getattr(job, "status", None) or result.get("status") or "queued"
    job_id = job_id or getattr(job, "id", None)
    predecessor = (snapshot.get("continuation") or {}).get("from_job_id")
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
    manifest = snapshot.get('generation_manifest')
    if not manifest or manifest['job']['id'] != job.id or manifest['input_fingerprint'] != job.input_fingerprint:
        return
    result = job.result
    owner = {key: value for key, value in manifest['job'].items() if key != 'from_job_id'}
    predecessor = (snapshot.get('continuation') or {}).get('from_job_id')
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


def baseline_reference(row):
    """Canonical baseline identity shared by projections, jobs and worker validation."""
    if row is None:
        return None
    return {
        "id": row.id,
        "hash": row.payload_hash,
        "snapshot_hash": row.payload_hash,
        "schema_version": row.schema_version,
        "created_at": aware(row.created_at).isoformat() if row.created_at else None,
        "included_sources": row.included_sources or [],
    }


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
    from packages.domain.rule_lines import bound_policies
    from .services.planning import adjusted_rules

    def belongs(row):
        return _workspace_rule(row, workspace.department_id, workspace.id)

    policies = [row for row in payload.get("policies", []) if belongs(row)]
    bindings = [row for row in payload.get("source_bindings", []) if belongs(row)]
    known = {row["id"] for row in policies} | {row["source_policy_id"] for row in bindings}
    facts = [row for row in (payload if live_facts is None else live_facts).get("scheduling_facts", [])
             if belongs(row) and (not (goal := (row.get("data") or {}).get("goal_ref")) or goal["policy_id"] in known)]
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
               "baseline": projection(row), "current_hash": snapshot_hash(scoped_payload(current, included)),
               "comparison_hash": comparison_hash, "changes": changes, "unknown_sources": unknown,
               "unknown_omitted_sources": [source for source in unknown if source in omitted],
               "conflicts": [item["source"] for item in changes if item["status"] == "conflict"],
               "ready": not any(item["status"] == "conflict" for item in changes),
               "local_adjustments": deepcopy(workspace.rule_adjustments or []),
               "target_overrides": deepcopy(workspace.target_overrides or [])}
    return preview, workspace, row, current, base


def refresh_preview(db, actor, command):
    return _refresh_comparison(db, actor, command)[0]


def refresh(db, actor, command):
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
    workspace.revision += 1
    # Refreshing immutable department inputs does not edit the rota content;
    # preserve the latest Undo/Redo change-set's content revision.
    workspace.last_edited_by = actor.identity_id
    workspace.validation = None
    scope = {"mode": row.scope_mode, "sources": row.requested_sources} if row is not None else None
    new_row = capture_draft_baseline(db, workspace, actor.identity_id, scope, payload=merged,
                                     reason="Refreshed draft baseline after reviewed source decisions")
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
