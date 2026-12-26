"""Full draft capture (schema 2) beside the schema 1 reader, live scoped leave and the registry guard."""
from copy import deepcopy
from datetime import date
import json
import uuid

import pytest
from sqlalchemy import select

from .unit_seed import PgTemplatePool, SqliteScenarioPool, fast_shift, fast_workspace, restore_scenario
from apps.api import models as m, workspace_baselines
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.snapshots import SNAPSHOT_INPUT_BASELINE, domain_snapshot, snapshot_hash, snapshot_inputs
from apps.api.workspace_baselines import (
    BASELINE_READ_SCHEMA_VERSIONS, BASELINE_WRITE_SCHEMA_VERSION, CONFIGURED_KEYS, FULL_CAPTURE_SCHEMA_VERSION,
    LIVE_VALIDITY_FIELDS, SOURCE_NAMES, capture_draft_baseline, latest, verify, verify_generation_snapshot,
)
from packages.contracts.schemas import safety_rule


BOTH = pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
# The approved live input contract (issue 195, Q7) and the live safety overlay. Each live family says why.
LIVE_BY_NATURE = {
    "people": "person facts", "memberships": "rank memberships", "eligibilities": "clinic eligibility",
    "grants": "skill grants", "programme_memberships": "programme memberships", "mentorships": "mentorships",
    "rotations": "rotations", "closures": "operational closures", "scheduling_facts": "scheduling facts",
    "type_lead_ownership": "lead ownership", "programme_calendar_entries": "protected-time facts source",
    "workspaces": "other rotas", "planning_group_versions": "other rotas' planning groups",
    "organisation": "organisation identity", "department_ids": "organisation identity",
    "publications": "publications", "staff_wishes": "wishes", "wish_overrides": "wishes",
    "rotation_attachments": "rotations", "fairness_ledger": "fairness ledger", "wish_ledger": "wish ledger",
    "availability": "leave", "requests": "leave and other requests", "availability_patterns": "weekly unavailability",
    "publication_changes": "publications", "role_bindings": "access", "identities": "access",
    "events": "events", "event_occurrences": "events", "announcement_receipts": "announcements",
}
LEAVE_FAMILIES = ("availability", "requests", "availability_patterns")
FOLDED = {key: spec.payload_key for key, spec in SNAPSHOT_INPUT_BASELINE.items() if spec.payload_key}
EXPECTED_V2_CONFIGURED = {
    **dict.fromkeys(("capabilities", "categories", "cohorts", "date_sets", "departments", "location_types",
                     "locations", "operating_calendars", "programmes", "resource_pools", "rotation_types",
                     "services", "tags", "types"), dict),
    **dict.fromkeys(("exceptions", "policies", "policy_seed_lines", "recurring_series", "source_bindings"), list),
}
EXPECTED_V2_STORED = {
    **EXPECTED_V2_CONFIGURED, "organisation": dict, "department_ids": list, "people": dict,
    **dict.fromkeys(("closures", "eligibilities", "grants", "memberships", "mentorships", "programme_memberships",
                     "rotations", "scheduling_facts", "type_lead_ownership"), list),
}
# Issue 195 gave catalogue conversions a payload key of their own after the format was fixed.
EXPECTED_V2_LATER = {"catalogue_conversions": list}
EXPECTED_PROJECTED_KEYS = frozenset(spec.payload_key or key for key, spec in SNAPSHOT_INPUT_BASELINE.items()
                                    if spec.groups) | {"organisation", "departments", "department_ids"}


def _preauth_roles(harness):
    for role in ("admin", "approver", "coordinator", "credentialer", "staff"):
        harness.client(role)


@pytest.fixture(scope="module")
def _capture_sqlite_pool(tmp_path_factory, database_template):
    template_path, seed = database_template
    pool = SqliteScenarioPool(tmp_path_factory.mktemp("draft-full-capture"), template_path, seed,
                              base_setup=_preauth_roles)
    try:
        yield pool
    finally:
        pool.close()


@pytest.fixture(scope="module")
def _capture_pg_pool(postgres_worker_url, postgres_template):
    template_url, seed = postgres_template
    pool = PgTemplatePool(postgres_worker_url, template_url, seed, base_setup=_preauth_roles)
    try:
        yield pool
    finally:
        pool.close()


@pytest.fixture
def h(request):
    if getattr(request, "param", "sqlite") == "postgresql":
        with request.getfixturevalue("_capture_pg_pool").test_harness() as harness:
            yield harness
        return
    yield request.getfixturevalue("_capture_sqlite_pool").prepare_test()


def _rows(h, workspace_id):
    with transaction(h.app.state.engine) as db:
        return list(db.execute(select(m.WorkspaceBaseline.id, m.WorkspaceBaseline.schema_version,
                                      m.WorkspaceBaseline.payload_hash)
                               .where(m.WorkspaceBaseline.workspace_id == workspace_id)
                               .order_by(m.WorkspaceBaseline.workspace_revision, m.WorkspaceBaseline.created_at)))


def _capture_v2(h, draft, scope=None):
    """The test path for schema 2: the production writer stays on schema 1 (issue 204 ruling)."""
    with transaction(h.app.state.engine, write=True) as db:
        workspace = db.get(m.Workspace, draft["id"])
        workspace.revision += 1
        row = capture_draft_baseline(db, workspace, workspace.created_by, scope,
                                     reason="Synthetic full capture", schema_version=FULL_CAPTURE_SCHEMA_VERSION)
        return row.id


def _findings(h, draft):
    workspace = h.detail(draft)["workspace"]
    return h.lifecycle(workspace, "validate")["validation"]["findings"]


def _codes(findings):
    return sorted(row["code"] for row in findings)


def _foreign_configuration(h):
    """Another organisation's configured rows, present before any capture."""
    with transaction(h.app.state.engine, write=True) as db:
        other = m.Organisation(name="Synthetic other organisation", timezone="Etc/GMT-2")
        db.add(other)
        db.flush()
        department = m.Department(organisation_id=other.id, name="Synthetic other department")
        db.add(department)
        db.flush()
        rows = [m.Category(department_id=department.id, name="Synthetic foreign rank", starts_on=date(2020, 1, 1)),
                m.LocationType(department_id=department.id, name="Synthetic foreign place type",
                               starts_on=date(2020, 1, 1)),
                m.Tag(department_id=department.id, name="Synthetic foreign tag")]
        db.add_all(rows)
        db.flush()
        return {other.id, department.id, *(row.id for row in rows)}


# ---- Registry and the schema 2 coverage contract --------------------------------------------

def test_registry_classifies_every_family_and_keeps_leave_live():
    for key, spec in SNAPSHOT_INPUT_BASELINE.items():
        if spec.classification == "live":
            assert key in LIVE_BY_NATURE, f"{key} is live but not on the approved live-by-nature list"
        else:
            assert spec.groups or spec.fields, f"configured family {key} has no capture group"
            assert key not in LIVE_BY_NATURE
    for key in LEAVE_FAMILIES:
        spec = SNAPSHOT_INPUT_BASELINE[key]
        assert spec.classification == "live" and not spec.groups
        assert key not in CONFIGURED_KEYS and key not in EXPECTED_PROJECTED_KEYS
    assert FOLDED == {"tag_members": "tags"}
    assert not FOLDED.keys() & EXPECTED_PROJECTED_KEYS


def test_schema_two_contract_matches_todays_registry():
    """A registry change fails here first: decide whether it is a later addition or a new format."""
    assert workspace_baselines.FULL_CAPTURE_V2_CONFIGURED == EXPECTED_V2_CONFIGURED
    assert workspace_baselines.FULL_CAPTURE_V2_STORED == EXPECTED_V2_STORED
    assert workspace_baselines.PROJECTED_PAYLOAD_KEYS == EXPECTED_PROJECTED_KEYS
    assert workspace_baselines.FULL_CAPTURE_V2_LATER == EXPECTED_V2_LATER
    assert EXPECTED_V2_CONFIGURED.keys() | EXPECTED_V2_LATER.keys() == CONFIGURED_KEYS
    assert EXPECTED_V2_STORED.keys() | EXPECTED_V2_LATER.keys() == workspace_baselines.PROJECTED_PAYLOAD_KEYS
    assert not EXPECTED_V2_STORED.keys() & EXPECTED_V2_LATER.keys()


def test_writer_stays_on_schema_one_and_reader_accepts_both():
    assert BASELINE_WRITE_SCHEMA_VERSION == 1
    assert BASELINE_READ_SCHEMA_VERSIONS == {1, FULL_CAPTURE_SCHEMA_VERSION} == {1, 2}


DEPARTMENT = "synthetic-department"


def _full_payload():
    payload = {key: kind() for key, kind in EXPECTED_V2_STORED.items()}
    payload["departments"] = {DEPARTMENT: {"id": DEPARTMENT, "organisation_id": "synthetic-organisation"}}
    payload["organisation"] = {"id": "synthetic-organisation"}
    payload["department_ids"] = [DEPARTMENT]
    return payload


def _row(payload, *, version=2, mode="department", requested=SOURCE_NAMES, included=SOURCE_NAMES, omitted=()):
    # Every case is validly rehashed: integrity passes, so only the coverage contract can refuse it.
    return m.WorkspaceBaseline(department_id=DEPARTMENT, schema_version=version, canonical_payload=payload,
                               payload_hash=snapshot_hash(payload), scope_mode=mode,
                               requested_sources=list(requested) if isinstance(requested, (list, tuple)) else requested,
                               included_sources=list(included) if isinstance(included, (list, tuple)) else included,
                               omitted_sources=list(omitted) if isinstance(omitted, (list, tuple)) else omitted)


def _without(*keys):
    payload = _full_payload()
    for key in keys:
        del payload[key]
    return payload


def _with(**extra):
    return {**_full_payload(), **extra}


MALFORMED_V2 = {
    "identity only": _row({key: _full_payload()[key] for key in ("organisation", "departments", "department_ids")}),
    "missing configured family": _row(_without("policies")),
    "missing live family": _row(_without("people")),
    "leave copy": _row(_with(availability=[])),
    "request copy": _row(_with(requests=[])),
    "pattern copy": _row(_with(availability_patterns=[])),
    "unknown key": _row(_with(mystery={})),
    "tag member alias": _row(_with(tag_members=[])),
    "catalogue conversion container": _row(_with(catalogue_conversions={})),
    "wrong container": _row(_with(policies={})),
    "department absent": _row(_with(departments={})),
    "non-dict department": _row(_with(departments={DEPARTMENT: None})),
    "department id absent": _row(_with(department_ids=[])),
    "organisation id absent": _row(_with(organisation={})),
    "custom scope": _row(_full_payload(), mode="custom"),
    "partial request": _row(_full_payload(), requested=("display", "receipts")),
    "partial inclusion": _row(_full_payload(), included=("display", "receipts")),
    "omitted source": _row(_full_payload(), omitted=("people",)),
    "null requested sources": _row(_full_payload(), requested=None),
    "null omitted sources": _row(_full_payload(), omitted=None),
    "unknown schema": _row(_full_payload(), version=3),
    "bool schema": _row(_full_payload(), version=True),
}


@pytest.mark.parametrize("case", sorted(MALFORMED_V2))
def test_reader_refuses_rehashed_malformed_schema_two(case):
    with pytest.raises(Problem) as error:
        verify(deepcopy(MALFORMED_V2[case]))
    assert error.value.code == "BASELINE_INVALID"


def test_reader_accepts_full_schema_two_and_historical_schema_one():
    assert verify(_row(_full_payload())) == _full_payload()
    # Catalogue conversions joined later: a row captured before or after that reads.
    assert "catalogue_conversions" not in _full_payload()
    assert verify(_row(_with(catalogue_conversions=[])))["catalogue_conversions"] == []
    # Schema 1 keeps its historical reading: custom scopes, omitted groups and missing families follow live.
    legacy = {key: _full_payload()[key] for key in ("organisation", "departments", "department_ids")}
    assert verify(_row(legacy, version=1, mode="custom", requested=("display",), included=("display", "receipts"),
                       omitted=("people",))) == legacy


def test_later_registry_family_stays_distinct_from_a_missing_contract_family(monkeypatch):
    projected = workspace_baselines.PROJECTED_PAYLOAD_KEYS
    monkeypatch.setattr(workspace_baselines, "PROJECTED_PAYLOAD_KEYS", projected | {"later_family"})
    # Captured after the family existed, or before it: both read; the absent one follows the department.
    assert "later_family" in verify(_row(_with(later_family={})))
    assert "later_family" not in verify(_row(_full_payload()))
    # A family the format promised is still required, and an alias is still refused.
    for payload in (_without("tags"), _with(tag_members=[])):
        with pytest.raises(Problem):
            verify(_row(payload))


@BOTH
def test_full_capture_holds_every_configured_family_and_no_leave_or_other_tenant(h):
    foreign = _foreign_configuration(h)
    draft = fast_shift(h, fast_workspace(h, "Full capture"))["workspace"]
    h.command("coordinator", "availability.record", {
        "person_id": h.seed["people"][0], "kind": "recorded_leave", "start": "2026-10-04T00:00:00+02:00",
        "end": "2026-10-05T00:00:00+02:00", "private_reason": "Synthetic leave"}, hydrate_validation=False)
    # A requested custom scope still takes every source: department values are only defaults.
    _capture_v2(h, draft, {"mode": "custom", "sources": ["display"]})
    with transaction(h.app.state.engine) as db:
        row = latest(db, draft["id"])
        payload = verify(row)
        snapshot = domain_snapshot(db, db.get(m.Workspace, draft["id"]))
        assert (row.schema_version, row.scope_mode, row.requested_sources, row.included_sources,
                row.omitted_sources) == (2, "department", list(SOURCE_NAMES), list(SOURCE_NAMES), [])
    assert payload.keys() == EXPECTED_PROJECTED_KEYS == EXPECTED_V2_STORED.keys() | EXPECTED_V2_LATER.keys()
    assert not payload.keys() & {*FOLDED, *LEAVE_FAMILIES, "rotation_leave_availability"}
    assert "omitted_default_hashes" not in row.provenance
    # Tenancy: neither the capture nor the draft snapshot holds another organisation's configuration.
    assert payload["organisation"]["id"] == h.seed["organisation_id"]
    for value in (payload, {key: snapshot[key] for key in payload if key in snapshot}):
        assert not foreign & set(json.dumps(value, default=str).replace('"', " ").split())


@pytest.mark.parametrize("change,detail,keys", [
    ("missing", "missing", ["tags"]), ("leave", "unknown", ["availability"]),
    ("tag_alias", "unknown", ["tag_members"]), ("container", "malformed", ["policies"]),
    ("conversions_missing", "missing", ["catalogue_conversions"]),
    ("conversions_container", "malformed", ["catalogue_conversions"]),
])
def test_full_capture_fails_closed(h, change, detail, keys):
    draft = fast_workspace(h, "Guarded capture")
    with transaction(h.app.state.engine, write=True) as db:
        workspace = db.get(m.Workspace, draft["id"])
        current = snapshot_inputs(db, db.get(m.Organisation, h.seed["organisation_id"]))
        if change == "missing":
            del current["tags"]
        elif change == "leave":
            current["availability"] = [{"id": str(uuid.uuid4()), "person_id": h.seed["people"][0]}]
        elif change == "tag_alias":
            current["tag_members"] = []
        elif change == "conversions_missing":
            del current["catalogue_conversions"]
        elif change == "conversions_container":
            current["catalogue_conversions"] = {}
        else:
            current["policies"] = {row["id"]: row for row in current["policies"]}
        workspace.revision += 1
        with pytest.raises(Problem) as error:
            capture_draft_baseline(db, workspace, workspace.created_by, payload=current,
                                   schema_version=FULL_CAPTURE_SCHEMA_VERSION)
        assert error.value.code == "BASELINE_CAPTURE_FAILED"
        assert error.value.details == {detail: keys}


def _insert_rehashed(h, draft, payload, *, mode="department", requested=SOURCE_NAMES, included=SOURCE_NAMES,
                     omitted=()):
    """Store a schema 2 row whose hash matches its malformed payload, bypassing the capture guard."""
    with transaction(h.app.state.engine, write=True) as db:
        workspace = db.get(m.Workspace, draft["id"])
        workspace.revision += 1
        db.add(m.WorkspaceBaseline(
            department_id=workspace.department_id, workspace_id=workspace.id, workspace_revision=workspace.revision,
            schema_version=2, scope_mode=mode, requested_sources=list(requested),
            included_sources=list(included), omitted_sources=list(omitted), dependency_closure={}, source_revisions={},
            provenance={"captured_at": "2026-10-01T00:00:00+00:00"}, canonical_payload=payload,
            payload_hash=snapshot_hash(payload), actor_id=workspace.created_by))


def _source_options(h):
    from types import SimpleNamespace
    from apps.api.services import rule_catalogue

    actor = SimpleNamespace(department_id=h.seed["department_id"], permits=lambda *_roles: True)
    with transaction(h.app.state.engine) as db:
        return {row["workspace_id"]: row for row in rule_catalogue._source_options(db, actor, {})}


@BOTH
def test_rules_source_picker_reads_a_populated_schema_two_capture_cold_and_warm(h):
    from apps.api.services import rule_catalogue

    # Supported catalogue authoring (rule.propose + policy.activate) produces an active catalogue rule.
    h.cover_target(2)
    draft = fast_shift(h, fast_workspace(h, "Picker full capture"))["workspace"]
    _capture_v2(h, draft)
    with transaction(h.app.state.engine) as db:
        captured = [row for row in verify(latest(db, draft["id"]))["policies"]
                    if row["status"] == "active" and row["department_id"] == h.seed["department_id"]
                    and row["definition"]["rule"]["kind"] == "catalogue"]
    assert len(captured) >= 2
    rule_catalogue._baseline_catalogue_cache.clear()
    cold = _source_options(h)[draft["id"]]
    warm = _source_options(h)[draft["id"]]
    # Cold verifies the stored row; warm reads the cached projection. Both count the same captured rules.
    assert cold["changed"] is not None and cold["changed"] >= 2 and cold == warm
    assert rule_catalogue._baseline_catalogue_cache


@BOTH
def test_rehashed_malformed_schema_two_row_fails_closed_on_every_reader(h):
    from apps.api.services import jobs, rule_catalogue

    draft = fast_shift(h, fast_workspace(h, "Malformed full capture"))["workspace"]
    with transaction(h.app.state.engine) as db:
        clean = deepcopy(verify(latest(db, draft["id"])))
    for payload, metadata in (
        ({**clean, "tag_members": []}, {}),
        ({**clean, "catalogue_conversions": {}}, {}),
        ({**clean, "policies": {}}, {}),
        # Cold partial schema 2 row: rules are included, but omitted_sources / custom scope must still fail closed.
        (clean, {"mode": "custom", "requested": ("rules",), "included": ("rules",),
                 "omitted": tuple(source for source in SOURCE_NAMES if source != "rules")}),
    ):
        _insert_rehashed(h, draft, payload, **metadata)
        with transaction(h.app.state.engine) as db:
            with pytest.raises(Problem) as error:
                domain_snapshot(db, db.get(m.Workspace, draft["id"]))
        assert error.value.code == "BASELINE_INVALID"
        rule_catalogue._baseline_catalogue_cache.clear()
        assert _source_options(h)[draft["id"]]["changed"] is None
        with transaction(h.app.state.engine) as db:
            with pytest.raises(Problem) as error:
                rule_catalogue.rules_source(db, _Actor(h), draft["id"])
        assert error.value.code == "RULES_SNAPSHOT_UNAVAILABLE"
        preview = h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview", status=409)
        assert preview["error"]["code"] == "BASELINE_INVALID"
        with transaction(h.app.state.engine) as db:
            with pytest.raises(Problem) as error:
                jobs.baseline_generation_context(db, db.get(m.Workspace, draft["id"]))
        assert error.value.code in {"BASELINE_INVALID", "BASELINE_SCOPE_REQUIRED"}


class _Actor:
    def __init__(self, h):
        self.department_id = h.seed["department_id"]
        self.organisation_id = h.seed["organisation_id"]

    @staticmethod
    def permits(*_roles):
        return True


# ---- Parameterised change guard -------------------------------------------------------------

def _payload_keys():
    return sorted(EXPECTED_PROJECTED_KEYS)


def _build_guard_world(h):
    """A populated department: legacy rules converted via v2 catalogue conversion, a native v2
    catalogue rule authored after conversion, an approved exception, foreign tenant configuration,
    and a full v2 draft capture."""
    from .test_rule_catalogue_v2_api import proposed

    for client in list(h.clients.values()):
        client.close()
    h.clients.clear()
    workload = h.policy({"kind": "max_duties", "maximum": 3, "window": "week"}, exception=True)
    restriction = h.policy({"kind": "restriction"}, {"person_id": h.seed["people"][1]})
    rest = h.policy({"kind": "min_rest", "hours": 11})
    conversion = proposed(h)
    h.command("approver", "rule.catalogue.activate", {"reason": "Independent conversion review"},
              conversion["id"], conversion["revision"])
    # Supported v2 catalogue authoring after conversion; legacy policy.create is refused.
    spread = h.command("coordinator", "rule.propose", {
        "catalogue_id": "spread_evenly", "catalogue_version": 2,
        "settings": {"spread_evenly": {"holder": "supervisors", "within": "calendar_week", "mode": "levelled"}},
        "lines": [{"id": str(uuid.uuid4()), "numbers": {"max": {"value": 1, "level": "mandatory"}}}],
        "reason": "Supported v2 catalogue rule authored after conversion"})["record"]
    h.command("approver", "policy.activate", {"reason": "Independent v2 catalogue review"},
              spread["id"], spread["revision"])
    exc = h.command("coordinator", "exception.create", {
        "policy_id": workload["id"], "person_id": h.seed["people"][0], "starts_on": "2026-10-04",
        "ends_on": "2026-10-05", "reason": "Synthetic bounded workload review"})["record"]
    h.command("approver", "exception.approve", {"reason": "Independent exception review"}, exc["id"], exc["revision"])
    foreign = _foreign_configuration(h)
    draft = fast_shift(h, fast_workspace(h, "Change guard"))["workspace"]
    _capture_v2(h, draft)
    return draft, [workload["id"], restriction["id"], rest["id"]], sorted(foreign)


def _synthetic(row, department_id):
    ident = str(uuid.uuid4())
    if row is None:
        # An unmatched seed line names a rule that does not exist; any other row carries the common fields.
        return {"id": ident, "department_id": department_id, "name": "Synthetic later row", "revision": 1,
                "active": True, "policy_id": str(uuid.uuid4()), "policy_revision": 1, "line": {"id": ident}}
    return {**deepcopy(row), "id": ident}


def _changed(key, value, department_id):
    """Replace every row of a family: the captured rows go and a later row arrives."""
    if key == "organisation":
        return {**value, "name": "Synthetic renamed organisation"}
    if key == "department_ids":
        return [*value, str(uuid.uuid4())]
    if key == "departments":
        row = value[department_id]
        return {**value, department_id: {**row, "name": "Synthetic renamed department", "weekend_days": [2, 3],
                                         "wish_settings": {"types": {}}, "operating_calendar_id": None,
                                         "generation_defaults": {}}}
    if key == "policies":
        # Pick deterministic unbound active rules (one advisory, one mandatory v2 catalogue rule) so UUID order
        # never varies the live-safety overlay and converted source bindings stay bound once.
        active = [row for row in value if row.get("status") == "active" and row.get("active", True)
                  and row.get("department_id") == department_id]
        advisory = next(row for row in active if row["definition"]["rule"].get("id") == "fair_share")
        mandatory = next(row for row in active if row["definition"]["rule"].get("id") == "spread_evenly")
        return [_synthetic(advisory, department_id), _synthetic(mandatory, department_id)]
    if isinstance(value, dict):
        first = next(iter(value.values()), None)
        if first is None and key not in CONFIGURED_KEYS:
            return value
        row = _synthetic(first, department_id)
        return {row["id"]: row}
    first = value[0] if value else None
    if first is None and key not in CONFIGURED_KEYS:
        return value
    return [_synthetic(first, department_id)]


def _without_validity(rows):
    return {ident: {field: item for field, item in row.items() if field not in LIVE_VALIDITY_FIELDS}
            for ident, row in (rows or {}).items()}


def _json_key(value):
    return json.dumps(value, sort_keys=True, default=str)


# What a later department change may move in a draft snapshot. Live validity, live duty qualification
# definitions, the safety scope inputs and staleness evidence are the approved live safety overlay; operator
# settings and organisation identity are not draft configuration; live families move themselves and person facts.
_STALENESS = {"_live_safety_staleness", "_live_safety_departments"}
_LIVE_PERSON_FACTS = {"_person_rows", "_safety_person_tags"}
APPROVED_SIDE_EFFECTS = {
    "categories": {"_duty_categories", "_current_safety_scope_inputs"},
    "capabilities": {"_duty_capabilities", "_current_safety_scope_inputs"},
    "locations": {"_current_locations", "_duty_places", "_live_validity_changes", "_current_safety_scope_inputs"},
    "location_types": {"_live_validity_changes"},
    "services": {"_live_validity_changes", "_current_safety_scope_inputs"},
    "types": {"_live_validity_changes", "_current_safety_scope_inputs"},
    "resource_pools": {"_duty_places", "_live_validity_changes"},
    "programmes": {"_duty_programmes", "_current_safety_scope_inputs"},
    "cohorts": {"_current_safety_scope_inputs"},
    "rotation_types": {"_current_safety_scope_inputs"},
    "date_sets": {"_current_safety_scope_inputs"},
    "tags": {"_current_safety_scope_inputs", "_safety_person_tags"},
    # Current mandatory and safety rules join the draft's captured rules; exceptions to other rules are live.
    "policies": {"policies", *_STALENESS},
    "exceptions": {"exceptions", *_STALENESS},
    "source_bindings": _STALENESS,
    "policy_seed_lines": _STALENESS,
    "departments": {"departments", *_STALENESS},
}
# Validity fields of a removed row read inactive; the captured definition is kept.
_VALIDITY_FAMILIES = {"locations", "location_types", "services", "types", "resource_pools"}
# Exactly which input-manifest sources each change moves; every other family moves none.
EXPECTED_MANIFEST = {
    "categories": {"_duty_categories"},
    "eligibilities": {"eligibilities"},
    "exceptions": {"exceptions", "live_safety"},
    "grants": {"grants", "live_safety"},
    "location_types": {"location_types"},
    "locations": {"location_authority", "locations"},
    "memberships": {"eligibilities", "grants", "memberships", "people"},
    "people": {"people"},
    "policies": {"live_safety", "policies", "rule_lines"},
    "services": {"services"},
    "types": {"types"},
}


def _manifest_moves(before, after):
    sources = [{name: row["hash"] for name, row in snapshot["input_manifest"]["sources"].items()}
               for snapshot in (before, after)]
    kinds = {name.split(":")[0] for name in sources[0].keys() | sources[1].keys()
             if sources[0].get(name) != sources[1].get(name)}
    components = {name for name, value in before["input_manifest"]["components"].items()
                  if after["input_manifest"]["components"].get(name) != value}
    return kinds, components


def _converted_obligations(snapshot, bindings):
    """Active obligations of policy-bound converted rules: each binds once under its source id, never duplicated
    under its catalogue destination id."""
    from packages.domain.conditions import active_rules

    policy_bindings = [b for b in bindings if any(dest["kind"] == "policy" for dest in b["destinations"])]
    sources = {binding["source_policy_id"] for binding in policy_bindings}
    destinations = {dest["id"] for binding in policy_bindings for dest in binding["destinations"]
                    if dest["kind"] == "policy"}
    return [rule["id"] for rule in active_rules(snapshot) if rule["id"] in sources | destinations]


@pytest.mark.parametrize("key", _payload_keys())
def test_every_payload_family_change_after_capture_keeps_the_draft_on_its_capture(h, key):
    draft, authored_ids, foreign = restore_scenario(h, "full_capture_guard_world", _build_guard_world)
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, draft["id"])
        current = snapshot_inputs(db, db.get(m.Organisation, h.seed["organisation_id"]))
        captured = verify(latest(db, workspace.id))
        changed = {**current, key: _changed(key, current[key], workspace.department_id)}
        before = domain_snapshot(db, workspace, shared_inputs=deepcopy(current))
        again = domain_snapshot(db, workspace, shared_inputs=deepcopy(current))
        after = domain_snapshot(db, workspace, shared_inputs=changed)
        assert verify(latest(db, workspace.id)) == captured
    # The world is populated: every configured family had rows to change, and the read is deterministic.
    assert captured["source_bindings"] and captured["exceptions"] and captured["catalogue_conversions"]
    assert key not in CONFIGURED_KEYS or current[key] != changed[key]
    assert before == again
    assert not set(foreign) & set(_json_key({k: before[k] for k in captured if k in before}).replace('"', " ").split())
    moved = {name for name in before.keys() | after.keys() if before.get(name) != after.get(name)}
    kinds, components = _manifest_moves(before, after)
    diagnosis = f"{key}: snapshot {sorted(moved)}, manifest sources {sorted(kinds)}, components {sorted(components)}"
    # The rota content, objective (score) inputs and toolchain never move; only these mandatory inputs can.
    assert kinds == EXPECTED_MANIFEST.get(key, set()), diagnosis
    assert components == ({"mandatory_inputs"} if kinds else set()), diagnosis
    assert ({"fingerprint", "input_manifest"} <= moved) == bool(kinds), diagnosis
    moved -= {"fingerprint", "input_manifest"}
    live = key not in CONFIGURED_KEYS
    allowed = APPROVED_SIDE_EFFECTS.get(key, set()) | ({key, *_LIVE_PERSON_FACTS, *_STALENESS} if live else set())
    if key in _VALIDITY_FAMILIES:
        assert _without_validity(after[key]) == _without_validity(before[key]), diagnosis
        allowed.add(key)
    assert moved <= allowed, f"{diagnosis}; not approved {sorted(moved - allowed)}"
    # Every converted policy-bound obligation binds once under its source id before and after any change.
    policy_sources = {b["source_policy_id"] for b in captured["source_bindings"]
                      if any(dest["kind"] == "policy" for dest in b["destinations"])}
    assert set(authored_ids) & policy_sources, diagnosis
    bound = _converted_obligations(before, captured["source_bindings"])
    assert set(bound) == policy_sources and len(bound) == len(policy_sources), diagnosis
    assert sorted(_converted_obligations(after, captured["source_bindings"])) == sorted(bound), diagnosis
    if key == "policies":
        # Every captured rule stays as captured; additions are only current mandatory or safety rules.
        old = {(row["id"], _json_key(row["definition"])) for row in before["policies"]}
        new = {(row["id"], _json_key(row["definition"])): row for row in after["policies"]}
        assert old <= new.keys(), diagnosis
        assert all(row["definition"].get("severity") == "mandatory" or safety_rule(row["definition"])
                   for ident, row in new.items() if ident not in old), diagnosis
    if key == "exceptions":
        # Exceptions to safety rules stay captured, so an approved exception never waives a safety rule.
        safety_ids = {row["id"] for row in before["policies"] if safety_rule(row["definition"])}
        frozen = [row for row in before["exceptions"] if row["policy_id"] in safety_ids]
        assert all(row in after["exceptions"] for row in frozen), diagnosis


# ---- Live leave scoped to the rota window, on a schema 2 draft -------------------------------

@BOTH
def test_leave_after_creation_stays_live_in_the_window_and_never_touches_the_capture(h):
    alex = h.seed["people"][0]
    # A plain schema 2 draft without year-long fairness history reads only the +/-32-day context window.
    plain = fast_workspace(h, "Plain context window")
    _capture_v2(h, plain)
    # Year-long overtime goal extends live leave preloading back to the fairness history window (2026-01-01).
    h.policy({"kind": "balance_goal", "metric": "overtime_duties", "period": "year", "share_by": "offered"},
             severity="advisory")
    draft = fast_workspace(h, "Live scoped leave")
    for day in ("05", "06"):
        draft = fast_shift(h, draft, f"2026-10-{day}T08:00:00+02:00", f"2026-10-{day}T12:00:00+02:00",
                           people=[alex])["workspace"]
    _capture_v2(h, draft)
    draft = h.detail(draft)["workspace"]
    baseline = _rows(h, draft["id"])
    assert [row[1] for row in baseline] == [1, 2]
    clear = _findings(h, draft)
    assert "UNAVAILABLE" not in _codes(clear)

    # Approved after creation, overlapping a duty: the operational check sees it at once.
    request = h.command("staff", "request.create", {"person_id": alex, "kind": "leave",
        "start": "2026-10-05T00:00:00+02:00", "end": "2026-10-05T23:59:00+02:00",
        "private_reason": "Synthetic family matter"})["record"]
    h.command("approver", "request.decide", {"decision": "approve", "reason": "Cover arranged"},
              request["id"], request["revision"])
    assert _codes(_findings(h, draft)).count("UNAVAILABLE") == 1

    # Cancelled after creation: the stale availability is gone, with no freeze or copy.
    [leave] = [row for row in h.get("coordinator", "/api/availability?start=2026-10-01&end=2026-11-01")[
        "availability"] if row["person_id"] == alex]
    h.command("coordinator", "availability.retract", {"reason": "Synthetic leave cancelled"},
              leave["id"], leave["revision"])
    assert _findings(h, draft) == clear
    cancelled = leave["id"]
    assert cancelled not in {row["id"] for row in h.snapshot(draft)["rotation_leave_availability"]}

    # Exact half-open window boundaries: rota start (2026-10-04), +/-32-day context (2026-09-02..2026-11-12),
    # and year fairness history (2026-01-01). None overlap the duties on Oct 05/06.
    recorded = {}
    for name, start, end in (("adjacent", "2026-10-03T00:00:00+02:00", "2026-10-04T00:00:00+02:00"),
                             ("context_start_exclusive", "2026-09-01T00:00:00+02:00", "2026-09-02T00:00:00+02:00"),
                             ("context_start_inside", "2026-09-02T00:00:00+02:00", "2026-09-03T00:00:00+02:00"),
                             ("context_end_inside", "2026-11-11T00:00:00+02:00", "2026-11-12T00:00:00+02:00"),
                             ("context_end_exclusive", "2026-11-12T00:00:00+02:00", "2026-11-13T00:00:00+02:00"),
                             ("fairness_history", "2026-07-15T00:00:00+02:00", "2026-07-16T00:00:00+02:00"),
                             ("history_start_inside", "2026-01-01T00:00:00+02:00", "2026-01-02T00:00:00+02:00"),
                             ("history_start_exclusive", "2025-12-31T00:00:00+02:00", "2026-01-01T00:00:00+02:00"),
                             ("outside", "2026-12-20T00:00:00+02:00", "2026-12-21T00:00:00+02:00")):
        recorded[name] = h.command("coordinator", "availability.record", {
            "person_id": alex, "kind": "recorded_leave", "start": start, "end": end,
            "private_reason": "Synthetic leave outside the rota"}, hydrate_validation=False)["record"]["id"]
    assert _findings(h, draft) == clear
    plain_read = {row["id"] for row in h.snapshot(plain)["rotation_leave_availability"]}
    assert {recorded["adjacent"], recorded["context_start_inside"], recorded["context_end_inside"]} <= plain_read
    assert not ({recorded["context_start_exclusive"], recorded["context_end_exclusive"],
                 recorded["fairness_history"], recorded["history_start_inside"],
                 recorded["history_start_exclusive"], recorded["outside"]} & plain_read)
    read = {row["id"] for row in h.snapshot(draft)["rotation_leave_availability"]}
    # Fairness history extends the lower bound to 2026-01-01; half-open outer edges stay unread.
    assert {recorded["adjacent"], recorded["context_start_exclusive"], recorded["context_start_inside"],
            recorded["context_end_inside"], recorded["fairness_history"], recorded["history_start_inside"]} <= read
    assert not ({recorded["context_end_exclusive"], recorded["history_start_exclusive"], recorded["outside"]} & read)
    assert not any(row["code"] == "UNAVAILABLE" for row in clear)

    # None of these leave changes wrote, upgraded or altered the captured configuration.
    assert _rows(h, draft["id"]) == baseline
    with transaction(h.app.state.engine) as db:
        assert not verify(latest(db, draft["id"])).keys() & set(LEAVE_FAMILIES)

    # Reset writes schema 1 (the writer stays pinned) and, like Undo, never reinstates the cancelled leave.
    draft = h.refresh_draft_baseline(h.detail(draft)["workspace"])
    assert [row[1] for row in _rows(h, draft["id"])] == [1, 2, 1]
    assert _findings(h, draft) == clear
    edited = fast_shift(h, h.detail(draft)["workspace"], "2026-10-07T08:00:00+02:00",
                        "2026-10-07T12:00:00+02:00", people=[alex])["workspace"]
    h.command("coordinator", "workspace.undo", {"reason": "Undo"}, edited["id"], edited["revision"])
    assert _findings(h, h.detail(draft)["workspace"]) == clear
    assert cancelled not in {row["id"] for row in h.snapshot(draft)["rotation_leave_availability"]}
    with transaction(h.app.state.engine) as db:
        assert not verify(latest(db, draft["id"])).keys() & set(LEAVE_FAMILIES)
# ---- Populated schema 1 drafts beside the dual reader ---------------------------------------

@BOTH
def test_populated_schema_one_draft_reads_edits_drifts_and_resets_without_backfill(h):
    from .test_resources_calendars import pool, update

    original = pool(h, capacity=2)
    draft = fast_shift(h, fast_workspace(h, "Populated schema one"))["workspace"]
    [(first, version, digest)] = _rows(h, draft["id"])
    assert version == 1
    captured = h.snapshot(draft)
    assert captured["resource_pools"][original["id"]]["capacity"] == 2

    # Read and edit: no new, upgraded or rewritten baseline.
    draft = fast_shift(h, draft, "2026-10-05T08:00:00+02:00", "2026-10-05T12:00:00+02:00")["workspace"]
    h.lifecycle(h.detail(draft)["workspace"], "validate")
    assert _rows(h, draft["id"]) == [(first, 1, digest)]

    # Drift: the department value is a default; the draft keeps its capture until reset.
    update(h, "resource_pools", original, capacity=3)
    assert h.snapshot(draft)["resource_pools"][original["id"]]["capacity"] == 2
    preview = h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")
    assert [change["source"] for change in preview["changes"]] == ["duties"]
    assert _rows(h, draft["id"]) == [(first, 1, digest)]

    # Reset is the explicit write, and it still writes schema 1.
    reset = h.refresh_draft_baseline(h.detail(draft)["workspace"])
    rows = _rows(h, draft["id"])
    assert [row[1] for row in rows] == [1, 1] and rows[0] == (first, 1, digest)
    assert h.snapshot(reset)["resource_pools"][original["id"]]["capacity"] == 3


# ---- Explicit schema 2 read, and a rollback to the schema 1 writer ---------------------------

@BOTH
def test_schema_two_read_keeps_live_overlays_and_rolls_back_to_schema_one(h):
    from .test_resources_calendars import pool, update

    alex = h.seed["people"][0]
    original = pool(h, capacity=2)
    draft = fast_shift(h, fast_workspace(h, "Schema two read"), people=[alex])["workspace"]
    _capture_v2(h, draft)
    draft = h.detail(draft)["workspace"]
    assert [row[1] for row in _rows(h, draft["id"])] == [1, 2]
    assert "UNAVAILABLE" not in _codes(_findings(h, draft))

    # Captured configuration holds; a tightened capacity binds live (strictest of draft and department).
    update(h, "resource_pools", original, capacity=1)
    assert h.snapshot(draft)["resource_pools"][original["id"]]["capacity"] == 1
    loosened = h.get("admin", "/api/catalogues")["resource_pools"]
    update(h, "resource_pools", next(row for row in loosened if row["id"] == original["id"]), capacity=5)
    assert h.snapshot(draft)["resource_pools"][original["id"]]["capacity"] == 2

    # Live by nature: leave and a closure bind the schema 2 draft at once.
    h.command("coordinator", "availability.record", {"person_id": alex, "kind": "recorded_leave",
        "start": "2026-10-04T00:00:00+02:00", "end": "2026-10-05T00:00:00+02:00",
        "private_reason": "Synthetic leave"}, hydrate_validation=False)
    h.command("coordinator", "closure.create", {"location_id": h.seed["locations"][0],
        "start": "2026-10-04T08:00:00+02:00", "end": "2026-10-04T12:00:00+02:00",
        "reason": "Synthetic maintenance closure"})
    codes = _codes(_findings(h, draft))
    assert "UNAVAILABLE" in codes and "LOCATION_CLOSED" in codes
    with transaction(h.app.state.engine) as db:
        row = latest(db, draft["id"])
        assert row.schema_version == 2
        snapshot = domain_snapshot(db, db.get(m.Workspace, draft["id"]))
        assert snapshot["baseline"]["schema_version"] == 2
        assert verify_generation_snapshot(db, db.get(m.Workspace, draft["id"]), snapshot).id == row.id

    # Drift reads the schema 2 capture; a reset under the schema 1 writer stays readable.
    preview = h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")
    assert "duties" in [change["source"] for change in preview["changes"]]
    reset = h.refresh_draft_baseline(h.detail(draft)["workspace"])
    assert [row[1] for row in _rows(h, draft["id"])] == [1, 2, 1]
    assert h.snapshot(reset)["resource_pools"][original["id"]]["capacity"] == 5
    assert "UNAVAILABLE" in _codes(_findings(h, reset))
