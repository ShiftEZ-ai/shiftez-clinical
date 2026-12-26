"""Focused proof for immutable draft input baselines and refresh decisions."""
from contextlib import contextmanager
from copy import deepcopy
from datetime import date
import uuid

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DatabaseError

from .conftest import TEST_ZONE
from .governance_support import identity, retire_rule
from .unit_seed import (
    PgTemplatePool,
    SqliteScenarioPool,
    fast_publish,
    fast_shift,
    fast_workspace,
    restore_scenario,
)
from apps.api import models as m
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.snapshots import currency_hint, domain_snapshot, fingerprint, fingerprints, snapshot_hash
from apps.api.snapshots import snapshot_inputs
from apps.api.workspace_baselines import _diff, _strictest_policy, live_safety_inputs, latest, projection, verify, verify_generation_snapshot
from packages.contracts.rule_catalogue import RULE_CATALOGUE, _V2_ENTRIES
from packages.contracts.schemas import GenerationOptions, NEVER_OVERRIDDEN, PolicyDefinition, SAFETY_STRICTNESS, safety_merge_policy


def _preauth_roles(harness):
    for role in ("admin", "approver", "coordinator", "credentialer", "staff"):
        harness.client(role)


@pytest.fixture(scope="module")
def _baselines_sqlite_pool(tmp_path_factory, database_template):
    template_path, seed = database_template
    pool = SqliteScenarioPool(
        tmp_path_factory.mktemp("workspace-baselines"),
        template_path,
        seed,
        base_setup=_preauth_roles,
    )
    try:
        yield pool
    finally:
        pool.close()


@pytest.fixture(scope="module")
def _baselines_pg_pool(postgres_worker_url, postgres_template):
    template_url, seed = postgres_template
    pool = PgTemplatePool(postgres_worker_url, template_url, seed, base_setup=_preauth_roles)
    try:
        yield pool
    finally:
        pool.close()


@pytest.fixture
def h(request):
    if getattr(request, "param", "sqlite") == "postgresql":
        pool = request.getfixturevalue("_baselines_pg_pool")
        with pool.test_harness() as harness:
            yield harness
        return
    yield request.getfixturevalue("_baselines_sqlite_pool").prepare_test()


@pytest.fixture
def pg(request):
    pool = request.getfixturevalue("_baselines_pg_pool")
    with pool.test_harness() as harness:
        yield harness


def _clock_pin(instant):
    @contextmanager
    def _ctx():
        previous = m.clock_now
        m.clock_now = lambda: instant
        try:
            yield
        finally:
            m.clock_now = previous

    return _ctx


def _build_rest_rota_pair(h):
    from .test_live_safety_strictest import _rest_rota

    person = h.seed["people"][0]
    draft = _rest_rota(h, person, 20)
    ready = _rest_rota(h, person, 20)
    submitted = h.command("coordinator", "workspace.submit", {"reason": "Independent test review decision"},
                          ready["id"], ready["revision"], hydrate_validation=False)["workspace"]
    approved = h.command("approver", "workspace.approve", {"reason": "Independent test review decision"},
                         submitted["id"], submitted["revision"], hydrate_validation=False)["workspace"]
    return draft, approved


def _build_mixed_workload_rota(h):
    from .test_rule_catalogue_v2_api import proposed

    for client in list(h.clients.values()):
        client.close()
    h.clients.clear()
    conversion = proposed(h)
    h.command('approver', 'rule.catalogue.activate', {'reason': 'Independent conversion review'},
              conversion['id'], conversion['revision'])
    rota = fast_workspace(h, 'Captured mixed workload')
    for day in ('05', '06', '07'):
        rota = fast_shift(h, rota, start=f'2026-10-{day}T08:00:00+02:00', end=f'2026-10-{day}T12:00:00+02:00')['workspace']
    return rota


def _build_scoped_duty_calendar_drift(h):
    from .test_resources_calendars import calendar, update

    own = h.configure("assignment_types", {"name": "Synthetic reviewed duty", "starts_on": "2020-01-01",
        "definition": {"default_timing": {"start_time": "08:00", "end_time": "12:00"}}})["record"]
    opening = calendar(h)
    with transaction(h.app.state.engine, write=True) as db:
        sibling = m.Department(organisation_id=h.seed["organisation_id"], name="Synthetic sibling department")
        db.add(sibling)
        db.flush()
        other = m.AssignmentType(department_id=sibling.id, name="Synthetic sibling duty", starts_on=date(2020, 1, 1),
                                 definition=deepcopy(own["definition"]))
        db.add(other)
        db.flush()
        other_id = other.id
    draft = fast_shift(h, fast_workspace(h, "Review booked duty settings"), typ=own["id"])["workspace"]
    path = f"/api/workspaces/{draft['id']}/baseline/refresh-preview"
    first_edit = update(h, "assignment_types", own, definition={**own["definition"],
        "default_timing": {"start_time": "09:00", "end_time": "12:00"}})
    first = h.get("coordinator", path)
    update(h, "assignment_types", first_edit, definition={**own["definition"],
        "default_timing": {"start_time": "10:00", "end_time": "12:00"}})
    update(h, "operating_calendars", opening, definition={**opening["definition"], "week": []})
    with transaction(h.app.state.engine, write=True) as db:
        other = db.get(m.AssignmentType, other_id)
        other.definition = {**other.definition, "default_timing": {"start_time": "11:00", "end_time": "12:00"}}
        other.revision += 1
    fresh = h.get("coordinator", path)
    return own, opening, other_id, draft, first, fresh


def _build_omitted_calendar_tag(h):
    from .test_tags import members

    tag = h.configure("tags", {"name": "Original service group", "labels": ["services"]})["record"]
    service1, _ = h.seed["services"][:2]
    tag = members(h, tag, add=[("services", service1)])["record"]
    draft = h.command("coordinator", "workspace.create", {
        "name": "Display-only grouping comparison", "starts_on": "2026-10-04", "ends_on": "2026-10-11",
        "baseline": {"mode": "custom", "sources": ["display"]},
    }, hydrate_validation=False)["workspace"]
    return tag, draft


def test_workspace_create_captures_baseline_and_freezes_evaluation(h):
    created = fast_workspace(h, "Frozen baseline")
    workspace = created
    baseline = created["baseline"]
    assert created["snapshot_hash"] == baseline["snapshot_hash"]
    assert baseline["scope"] == "department"
    assert set(baseline["included_sources"]) == {
        "people", "duties", "calendars", "rules", "score", "auto", "receipts", "display"
    }

    with transaction(h.app.state.engine, write=True) as db:
        row = db.scalar(select(m.WorkspaceBaseline).where(m.WorkspaceBaseline.workspace_id == workspace["id"]))
        assert row.payload_hash == baseline["snapshot_hash"]
        old_policy = db.scalar(select(m.Policy).where(m.Policy.status == "active"))
        old_definition = deepcopy(old_policy.definition)
        new_definition = {**old_definition, "scope": {"person_ids": [h.seed["people"][0]]}}
        old_policy.definition = new_definition
        old_policy.revision += 1
        db.get(m.Organisation, h.seed["organisation_id"]).input_revision += 1
        baseline_id = row.id
        frozen = next(item for item in verify(row)["policies"] if item["id"] == old_policy.id)
        assert frozen["definition"] == old_definition

    # A draft check evaluates the current revision against its immutable capture.
    with transaction(h.app.state.engine) as db:
        snapshot = domain_snapshot(db, db.get(m.Workspace, workspace["id"]), mandatory_rules=True)
    assert [item["definition"] for item in snapshot["policies"] if item["id"] == old_policy.id] == [new_definition]

    with pytest.raises(DatabaseError, match="immutable workspace baseline"):
        with h.app.state.engine.begin() as db:
            db.execute(text("UPDATE workspace_baselines SET payload_hash = :value WHERE id = :id"),
                       {"value": "0" * 64, "id": baseline_id})


def test_draft_snapshot_overlays_live_safety_rule_after_session_capture(h):
    from packages.domain.conditions import active_rules
    from packages.domain.rule_explainer import rule_value_summary

    person = h.seed["people"][0]
    draft = fast_shift(h, fast_workspace(h, "Live safety overlay"), people=[])["workspace"]
    restriction = h.policy({"kind": "restriction"}, {"person_id": person})
    snapshot = h.snapshot(draft)
    assert any(policy["id"] == restriction["id"] and
               policy["definition"]["rule"]["kind"] == "restriction"
               for policy in snapshot["policies"])
    own = {person: {"display_name": snapshot["people"][person]["display_name"]}}
    expected = rule_value_summary([row for row in active_rules(snapshot) if row["id"] == restriction["id"]],
                                  {"people": own, "_review_rule_labels": True})
    preview = h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")
    [detail] = [item for group in preview["changes"] for item in group.get("rule_changes", [])
                if item["id"] == restriction["id"]]
    assert detail["baseline"] is None and detail["department"] == detail["draft"] == expected


def test_draft_snapshot_overlays_live_catalogue_safety_rule_after_capture(h):
    import uuid
    draft = fast_workspace(h, "Live catalogue safety")
    rule = {"kind": "catalogue", "catalogue_version": 2, "id": "people_per_session", "settings": {},
            "lines": [{"id": str(uuid.uuid4()), "numbers": {"min": {"value": 2, "level": "mandatory"}}}]}
    policy = h.command("coordinator", "rule.propose", {"catalogue_id": "people_per_session",
        "catalogue_version": 2, "lines": rule["lines"], "reason": "Catalogue safety fixture"})["record"]
    policy = h.command("approver", "policy.activate", {"reason": "Independent catalogue review"},
                       policy["id"], policy["revision"])["record"]
    snapshot = h.snapshot(draft)
    assert policy["id"] in {row["id"] for row in snapshot["policies"]}


@pytest.mark.parametrize("source", ["tag", "tag_rename", "date_set", "rank", "skill"])
def test_current_safety_rule_binds_a_definition_added_after_capture(h, source):
    from .test_resources_calendars import update
    from .test_tags import members

    person = h.seed["people"][0]
    if source == "tag_rename":
        tag = h.configure("tags", {"name": "Captured rest group", "labels": ["people"]})["record"]
        tag = members(h, tag, add=[("people", person)])["record"]
        frozen = h.policy({"kind": "max_duties", "maximum": 5, "window": "week"}, {"conditions": {
            "conditions": [{"field": "person_ids", "values": [tag["id"]]}],
        }})
    if source == "date_set":
        draft = fast_shift(h, fast_workspace(h, "Draft for new dates"))["workspace"]
        ready = fast_shift(h, fast_workspace(h, "Approval before new dates"))["workspace"]
        submitted = h.command("coordinator", "workspace.submit", {"reason": "Independent test review decision"},
                              ready["id"], ready["revision"], hydrate_validation=False)["workspace"]
        approved = h.command("approver", "workspace.approve", {"reason": "Independent test review decision"},
                             submitted["id"], submitted["revision"], hydrate_validation=False)["workspace"]
    elif source == "tag_rename":
        draft, approved = _build_rest_rota_pair(h)
    else:
        draft, approved = restore_scenario(h, "rest_rota_pair", _build_rest_rota_pair)

    rule, code = {"kind": "min_rest", "hours": 24}, "MIN_REST"
    if source in {"tag", "tag_rename"}:
        if source == "tag_rename":
            tag = update(h, "tags", tag, name="Renamed rest group")
        else:
            tag = h.configure("tags", {"name": "Synthetic rest group", "labels": ["people"]})["record"]
            members(h, tag, add=[("people", person)])
        field, ident = "person_ids", tag["id"]
    elif source == "date_set":
        row = h.configure("date_sets", {"name": "Synthetic holiday dates", "entries": [
            {"name": "Synthetic holiday", "first_day": "2026-10-04", "last_day": "2026-10-04"},
        ]})["record"]
        field, ident = "date_set_ids", row["id"]
        rule, code = {"kind": "minimum_cover", "minimum": 2}, "SCOPED_COVERAGE_GAP"
    else:
        key, field, command, role = (
            ("categories", "category_ids", "membership.create", "coordinator") if source == "rank"
            else ("capabilities", "capability_ids", "grant.create", "credentialer"))
        ident = h.configure(key, {"name": "Synthetic qualification", "starts_on": "2026-01-01"})["record"]["id"]
        evidence = {} if source == "rank" else {"evidence": "Synthetic qualification"}
        h.command(role, command, {"person_id": person, field.removesuffix("s"): ident, "starts_on": "2026-10-04",
                                  **evidence})
    policy = h.policy(rule, {"conditions": {"conditions": [{"field": field, "op": "any", "values": [ident]}]}})

    validation = h.lifecycle(draft, "validate")["validation"]
    refusal = h.lifecycle(approved, "publish", status=422)["error"]
    assert refusal["code"] == "VALIDATION_FAILED"
    for result in (validation, refusal["details"]):
        assert any(finding["code"] == code and finding["rule_id"] == policy["id"] and finding["severity"] == "error"
                   for finding in result["findings"])

    if source in {"tag", "tag_rename"}:
        explained = h.get("coordinator", f"/api/workspaces/{draft['id']}/rules-explained")
        rows = {row["rule_id"]: row for row in explained["rules"]}
        [safety] = rows[policy["id"]]["sentences"]
        assert safety["who"] == tag["name"]
        assert ident not in safety["text"]
        if source == "tag_rename":
            [captured] = rows[frozen["id"]]["sentences"]
            assert captured["who"] == "Renamed rest group"  # a mandatory limit reads today's lists and names


@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
def test_current_programme_effective_dates_bind_safety_through_an_unchanged_tag(h):
    from .test_live_safety_strictest import _rest_rota
    from .test_resources_calendars import update
    from .test_tags import members
    from packages.domain.validation import evaluate, finding_observations

    person = h.seed["people"][0]
    programme = h.configure("programmes", {"name": "Synthetic future programme", "starts_on": "2026-10-07"})["record"]
    tag = h.configure("tags", {"name": "Programme group", "labels": ["programmes"]})["record"]
    members(h, tag, add=[("programmes", programme["id"])])
    rule = h.policy({"kind": "min_rest", "hours": 24}, {"conditions": {"conditions": [
        {"field": "programme_ids", "op": "any", "values": [tag["id"]]},
    ]}})
    draft = _rest_rota(h, person, 20)
    approved = h.lifecycle(h.lifecycle(draft, "submit")["workspace"], "approve", "approver")["workspace"]
    before = h.snapshot(approved)
    assert evaluate(before)["valid"]

    update(h, "programmes", programme, starts_on="2026-10-04")
    h.configure("programme_memberships", {"person_id": person, "programme_id": programme["id"],
        "starts_on": "2026-10-04", "ends_on": "2026-10-11"}, role="coordinator")
    after = h.snapshot(approved)
    assert before["tags"][tag["id"]] == after["tags"][tag["id"]]
    assert after["programmes"][programme["id"]]["starts_on"] == "2026-10-07"
    assert after["_current_safety_scope_inputs"]["programmes"][programme["id"]]["starts_on"] == "2026-10-04"
    refusal = h.lifecycle(approved, "publish", status=422)["error"]
    assert refusal["code"] == "VALIDATION_FAILED"
    for result in (evaluate(after), refusal["details"]):
        assert any(row["code"] == "MIN_REST" and row["rule_id"] == rule["id"] and row["severity"] == "error"
                   for row in finding_observations(result))
    reopened = h.lifecycle(approved, "reopen")["workspace"]
    assert h.lifecycle(reopened, "submit", status=422)["error"]["code"] == "VALIDATION_FAILED"


@pytest.mark.parametrize("use", ["cover", "supervision"])
def test_expired_duty_skill_with_valid_grant_blocks_publication(h, use):
    from .test_resources_calendars import update

    supervisor, trainee = h.seed["people"][1], h.seed["people"][0]
    skill = h.configure("capabilities", {"name": "Captured duty skill", "starts_on": "2026-01-01"})["record"]
    grant = h.command("credentialer", "grant.create", {"person_id": supervisor, "capability_id": skill["id"],
        "starts_on": "2026-01-01", "evidence": "Synthetic duty qualification"})["record"]
    start, end = "2026-10-04T08:00:00+02:00", "2026-10-04T12:00:00+02:00"
    if use == "cover":
        definition = {"requirements": [{"minimum": 1, "capabilities": [{"capability_id": skill["id"], "minimum": 1}]}]}
        people = [supervisor]
        code = "CAPABILITY_GAP"
    else:
        definition = {"requirements": [{"minimum": 2}], "supervision": {
            "capability_id": skill["id"], "trainee_category_ids": [h.seed["trainee_category"]],
            "trainees_per_supervisor": 1, "require_pairing": True}}
        people = [{"person_id": supervisor, "start": start, "end": end, "participation": "supervisor"},
                  {"person_id": trainee, "start": start, "end": end, "participation": "trainee",
                   "supervisor_person_id": supervisor}]
        code = "SUPERVISION_GAP"
    typ = h.configure("assignment_types", {"name": "Synthetic qualified duty", "starts_on": "2026-01-01",
                                          "definition": definition})["record"]
    placed = h.shift(fast_workspace(h), typ=typ["id"], start=start, end=end, people=people)
    assert placed["validation"]["valid"]
    submitted = h.command("coordinator", "workspace.submit", {"reason": "Independent test review decision"},
                          placed["workspace"]["id"], placed["workspace"]["revision"], hydrate_validation=False)["workspace"]
    approved = h.command("approver", "workspace.approve", {"reason": "Independent test review decision"},
                         submitted["id"], submitted["revision"], hydrate_validation=False)["workspace"]

    update(h, "capabilities", skill, name="Current duty skill", ends_on="2026-10-04")
    data = h.snapshot(approved)
    assert data["capabilities"][skill["id"]]["name"] == skill["name"]
    assert next(row for row in data["grants"] if row["id"] == grant["id"]) == grant
    from packages.domain.validation import evaluate
    refusal = h.lifecycle(approved, "publish", status=422)["error"]
    assert refusal["code"] == "VALIDATION_FAILED"
    assert refusal["details"]["stale_approval"]["code"] == "STALE_APPROVAL"
    for result in (evaluate(data), refusal["details"]):
        assert any(finding["code"] == code and finding["severity"] == "error" for finding in result["findings"])
    assert h.detail(approved)["workspace"]["status"] == "approved"


@pytest.mark.parametrize("change", ["rank-expires", "trainee-begins"])
def test_current_duty_rank_enforces_placement_and_supervision_at_publication(h, change):
    from .test_resources_calendars import update
    from packages.domain.validation import evaluate

    person = h.seed["people"][0]
    expires = change == "rank-expires"
    rank = h.configure("categories", {"name": "Synthetic duty rank",
        "starts_on": "2026-01-01" if expires else "2026-10-05"})["record"]
    membership = h.command("coordinator", "membership.create", {"person_id": person,
        "category_id": rank["id"], "starts_on": "2026-01-01"})["record"]
    definition = {"requirements": [{"minimum": 1}]}
    if expires:
        definition["allowed_category_ids"] = [rank["id"]]
    else:
        definition["supervision"] = {"capability_id": h.seed["supervisor_capability"],
            "trainee_category_ids": [rank["id"]], "trainees_per_supervisor": None, "require_pairing": True}
    duty = h.configure("assignment_types", {"name": "Synthetic rank-qualified duty",
        "starts_on": "2026-01-01", "definition": definition})["record"]
    placed = h.shift(fast_workspace(h), typ=duty["id"], people=[person])
    assert placed["validation"]["valid"]
    submitted = h.command("coordinator", "workspace.submit", {"reason": "Independent test review decision"},
                          placed["workspace"]["id"], placed["workspace"]["revision"], hydrate_validation=False)["workspace"]
    approved = h.command("approver", "workspace.approve", {"reason": "Independent test review decision"},
                         submitted["id"], submitted["revision"], hydrate_validation=False)["workspace"]

    update(h, "categories", rank, **({"ends_on": "2026-10-04"} if expires else {"starts_on": "2026-10-04"}))
    data = h.snapshot(approved)
    assert data["categories"][rank["id"]]["starts_on"] == rank["starts_on"]
    assert data["categories"][rank["id"]]["ends_on"] == rank["ends_on"]
    assert any(row["id"] == membership["id"] and row["ends_on"] is None for row in data["memberships"])
    refusal = h.lifecycle(approved, "publish", status=422)["error"]
    assert refusal["code"] == "VALIDATION_FAILED"
    assert refusal["details"]["stale_approval"]["code"] == "STALE_APPROVAL"
    code = "NOT_ELIGIBLE" if expires else "SUPERVISION_GAP"
    for result in (evaluate(data), refusal["details"]):
        assert any(finding["code"] == code and finding["severity"] == "error" for finding in result["findings"])
    assert h.detail(approved)["workspace"]["status"] == "approved"


@pytest.mark.parametrize(("blocked", "same_id"), [
    pytest.param(False, False, id="current-workload-allows"),
    pytest.param(True, False, id="captured-safety-blocks"),
    pytest.param(True, True, id="captured-safety-blocks-after-in-place-revision"),
])
def test_review_uses_the_current_workload_number_and_keeps_captured_safety(h, monkeypatch, blocked, same_id):
    from packages.domain.conditions import active_rules
    from packages.domain.time import aware
    from packages.domain.validation import evaluate, finding_observations
    from tests.clock_support import freeze_clock
    from .test_rule_catalogue_api import approve, line, person, propose

    instant = aware('2026-10-04T00:00:00+02:00')
    rota = restore_scenario(h, 'mixed_workload_rota', _build_mixed_workload_rota, clock_context=_clock_pin(instant))
    freeze_clock(monkeypatch, instant)
    cap = line(numbers={'max': {'value': 1}}, settings={'max_duties': {'window': 'week'}})
    restricted = h.seed['people'][0 if blocked else 1]
    restriction = line(who=person(restricted), numbers={'apply': {}}, weekdays=[1], settings={'restriction': {}})
    catalogue = 'workload_limit'
    old = approve(h, propose(h, catalogue, [cap, restriction], catalogue_version=2)['record'])
    rota = h.refresh_draft_baseline(h.detail(rota)['workspace'])
    revised = {**cap, 'numbers': {'max': {'value': 3}}}
    live_restriction = {**restriction, 'weekdays': [4]}
    if same_id:
        # Model a lifecycle revision that updates an active policy without replacing its row.
        with transaction(h.app.state.engine, write=True) as db:
            policy = db.get(m.Policy, old['id'])
            definition = deepcopy(policy.definition)
            lines = {item['id']: item for item in definition['rule']['lines']}
            lines[cap['id']]['numbers']['max']['value'] = revised['numbers']['max']['value']
            lines[restriction['id']]['weekdays'] = live_restriction['weekdays']
            policy.definition = definition
            policy.revision += 1
            db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
            new = {'id': policy.id}
    else:
        new = approve(h, propose(h, catalogue, [revised, live_restriction], catalogue_version=2,
                                policy_id=old['id'], revision=old['revision'])['record'])

    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, rota['id'])
        review = domain_snapshot(db, workspace, current_mandatory=True)
    rules = active_rules(review)
    assert [(rule['id'], rule['definition']['rule']['maximum']) for rule in rules if rule['kind'] == 'max_duties'] == [(new['id'], 3)]
    kept = {tuple(rule['definition']['scope']['weekdays']) for rule in rules if rule['kind'] == 'restriction'}
    assert kept == {(1,), (4,)}
    findings = list(finding_observations(evaluate(review)))
    assert any(row['code'] == 'RESTRICTION' and row['severity'] == 'error' for row in findings) is blocked
    assert not any(row['code'] == 'MAX_DUTIES' for row in findings)

    submitted = h.lifecycle(h.detail(rota)['workspace'], 'submit', status=422 if blocked else 200)
    if blocked:
        assert submitted['error']['code'] == 'VALIDATION_FAILED'
        assert any(row['code'] == 'RESTRICTION' and row['person_id'] == restricted
                   for row in submitted['error']['details']['findings'])
    else:
        assert submitted['workspace']['status'] == 'submitted'
        approved = h.lifecycle(submitted['workspace'], 'approve', role='approver')
        assert approved['workspace']['status'] == 'approved'


def test_review_keeps_stricter_cover_minimum_and_maximum_from_either_revision(h):
    from packages.domain.conditions import active_rules
    from .test_rule_catalogue_api import approve, line, propose

    catalogue = 'people_per_session'
    original = line(numbers={'min': {'value': 1}, 'max': {'value': 2},
                             'target': {'value': 2, 'level': 'medium'}})
    old = approve(h, propose(h, catalogue, [original])['record'])
    rota = fast_shift(h, fast_workspace(h, 'Mixed cover numbers'))['workspace']
    current = {**original, 'numbers': {'min': {'value': 2}, 'max': {'value': 4},
                                      'target': {'value': 3, 'level': 'medium'}}}
    approve(h, propose(h, catalogue, [current], policy_id=old['id'], revision=old['revision'])['record'])

    with transaction(h.app.state.engine) as db:
        review = domain_snapshot(db, db.get(m.Workspace, rota['id']), current_mandatory=True)
    rules = [p['definition'] for p in active_rules(review)]
    assert max(d['rule']['minimum'] for d in rules if d['rule']['kind'] == 'minimum_cover'
               and d['severity'] == 'mandatory') == 2
    assert min(d['rule']['maximum'] for d in rules if d['rule']['kind'] == 'maximum_participants') == 2
    assert [d['rule']['minimum'] for d in rules if d['rule']['kind'] == 'minimum_cover'
            and d['severity'] == 'advisory'] == [3]


def test_refresh_effective_safety_column_reflects_a_tightened_rule(h):
    from packages.domain.conditions import active_rules
    from packages.domain.rule_explainer import rule_value_summary
    from .test_publish_revised_mandatory import revise

    policy = h.policy({"kind": "min_rest", "hours": 10})
    draft = fast_workspace(h, "Review an already tightened safety rule")
    revise(h, policy, 12, field="hours")
    snapshot = h.snapshot(draft)
    effective = [row for row in active_rules(snapshot) if row.get("_source_policy_id", row["id"]) == policy["id"]]
    assert max(row["definition"]["rule"]["hours"] for row in effective) == 12
    preview = h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")
    [group] = preview["changes"]
    [detail] = group["rule_changes"]
    assert group["safety"] and detail["id"] == policy["id"]
    assert any("10 hours" in row for row in detail["baseline"])
    assert any("12 hours" in row for row in detail["department"])
    assert detail["draft"] == rule_value_summary(effective, {"people": {}})


def test_review_replaces_captured_seed_counts_with_current_counts_in_a_mixed_rule(h):
    from packages.domain.conditions import active_rules
    from .test_rule_catalogue_api import approve, line, propose
    from .test_rule_catalogue_v2_api import proposed

    conversion = proposed(h)
    h.command('approver', 'rule.catalogue.activate', {'reason': 'Independent conversion review'},
              conversion['id'], conversion['revision'])
    restricted = line(numbers={'apply': {}}, weekdays=[1], settings={'restriction': {}})
    old = approve(h, propose(h, 'workload_limit', [restricted], catalogue_version=2)['record'])
    rota = fast_workspace(h, 'Captured seed counts')
    new = approve(h, propose(h, 'workload_limit', [{**restricted, 'weekdays': [4]}], catalogue_version=2,
                            policy_id=old['id'], revision=old['revision'])['record'])

    def seed(policy, limit):
        maximum = line(numbers={'max': {'value': limit, 'level': 'critical'}},
                       settings={'block_quota': {'metric': 'lead_turns', 'starts_on': '2000-01-01',
                                                 'repeat': True, 'window_alignment': 'calendar_month'}})
        return {'id': maximum['id'], 'policy_id': policy['id'], 'policy_revision': policy['revision'],
                'line': maximum}

    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, rota['id'])
        organisation = db.get(m.Organisation, h.seed['organisation_id'])
        current = snapshot_inputs(db, organisation)
        capture = {**current, 'policies': [old], 'policy_seed_lines': [seed(old, 2)]}
        current = {**current, 'policies': [new], 'policy_seed_lines': [seed(new, 4)]}
        review = live_safety_inputs(db, workspace, capture, current=current,
                                    include_mandatory=True, current_mandatory=True)
    copies = active_rules(review)
    assert [p['definition']['rule']['amount'] for p in copies
            if p['definition']['rule'].get('metric') == 'lead_turns'] == [4]
    assert {tuple(p['definition']['scope']['weekdays']) for p in copies
            if p['definition']['rule']['kind'] == 'restriction'} == {(1,), (4,)}


def test_catalogue_safety_dedup_keeps_a_captured_rule_with_longer_dates(h):
    from apps.api.workspace_baselines import _catalogue_destination_at_least_as_strict
    from .test_rule_catalogue_api import approve, line, propose

    original = line(numbers={'min': {'value': 11}})
    saved = approve(h, propose(h, 'rest_between_duties', [original])['record'])
    earlier = {**saved, 'starts_on': '2026-10-01', 'ends_on': '2026-10-08'}
    assert _catalogue_destination_at_least_as_strict(earlier, dict(earlier))
    assert not _catalogue_destination_at_least_as_strict(earlier, {**earlier, 'starts_on': '2026-10-02'})
    assert not _catalogue_destination_at_least_as_strict(earlier, {**earlier, 'ends_on': '2026-10-07'})


def test_safety_catalogue_conversion_binds_once_before_and_after_draft_capture(h):
    from packages.domain.conditions import active_rules
    from .test_rule_catalogue_guard import world
    from .test_rule_templates import activate

    draft_before, old, _ = world(h)
    source_id = old["cover"]["id"]
    result = h.command("coordinator", "rule.migrate_to_catalogue", {"reason": "Safety conversion overlay"})
    replacement = next(record for record in result["records"] if source_id in record["definition"]["merged_ids"])
    for record in result["records"]:
        activate(h, record)

    # maintenance freeze matrix rows 425d832da/6ef713812: a SAFETY conversion must bind the
    # live catalogue destination once, while the older frozen source is removed.
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, draft_before["id"])
        organisation = db.get(m.Organisation, h.seed["organisation_id"])
        frozen = verify(latest(db, row.id))
        current = snapshot_inputs(db, organisation)
        effective_before = live_safety_inputs(db, row, frozen, current=current)
    before_policies = [policy for policy in effective_before["policies"]
                       if policy["id"] in {source_id, replacement["id"]}]
    assert [policy["id"] for policy in before_policies] == [replacement["id"]]
    assert len([rule for rule in active_rules(effective_before) if rule["id"] == replacement["id"]]) == 1

    draft_after = fast_workspace(h, "Safety conversion after", start="2026-10-04", end="2026-10-11")
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, draft_after["id"])
        organisation = db.get(m.Organisation, h.seed["organisation_id"])
        frozen = verify(latest(db, row.id))
        current = snapshot_inputs(db, organisation)
        effective_after = live_safety_inputs(db, row, frozen, current=current)
    after_policies = [policy for policy in effective_after["policies"]
                      if policy["id"] in {source_id, replacement["id"]}]
    assert [policy["id"] for policy in after_policies] == [replacement["id"]]
    assert len([rule for rule in active_rules(effective_after) if rule["id"] == replacement["id"]]) == 1


def _catalogue_destination(source, *, hours=12, catalogue_id="rest_between_duties", safety=True):
    line = {"id": str(uuid.uuid4()), "numbers": {
        "min" if safety else "apply": {"value": hours if safety else None, "level": "mandatory" if safety else "medium"}}}
    if not safety:
        line["settings"] = {"balance_goal": {"metric": "duties"}}
    definition = PolicyDefinition.model_validate({
        "scope": {}, "severity": "mandatory", "merged_ids": [source["id"]],
        "rule": {"kind": "catalogue", "id": catalogue_id, "settings": {}, "lines": [line]},
    }).model_dump(mode="json")
    return {**source, "id": str(uuid.uuid4()), "kind": "catalogue", "revision": 1,
            "definition": definition}


def test_looser_live_catalogue_destination_keeps_frozen_safety_source(h):
    source = h.policy({"kind": "min_rest", "hours": 12})
    draft = fast_workspace(h, "Frozen rest before conversion")
    result = h.command("coordinator", "rule.migrate_to_catalogue", {"reason": "Amend rest conversion"})
    destination = next(record for record in result["records"] if source["id"] in record["definition"]["merged_ids"])
    assert destination.get("kind") == "catalogue"
    # Amend the reviewed proposal before the independent approver activates it.
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Policy, destination["id"])
        definition = deepcopy(row.definition)
        definition["rule"]["lines"][0]["numbers"]["min"]["value"] = 11
        row.definition = definition
    h.command("approver", "policy.activate", {"reason": "Independent review of amended conversion"},
              destination["id"], destination["revision"])
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, draft["id"])
        organisation = db.get(m.Organisation, h.seed["organisation_id"])
        frozen = verify(latest(db, row.id))
        current = snapshot_inputs(db, organisation)
        effective = live_safety_inputs(db, row, frozen, current=current)
    selected = [policy for policy in effective["policies"] if policy["id"] in {source["id"], destination["id"]}]
    assert {policy["id"] for policy in selected} == {source["id"], destination["id"]}
    assert any(policy["id"] == source["id"] and policy["definition"]["rule"]["hours"] == 12 for policy in selected)


def test_non_safety_catalogue_destination_keeps_frozen_safety_source(h):
    source = h.policy({"kind": "min_rest", "hours": 12})
    draft = fast_workspace(h, "Non-safety conversion destination")
    destination = _catalogue_destination(source, catalogue_id="fair_share", safety=False)
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, draft["id"])
        organisation = db.get(m.Organisation, h.seed["organisation_id"])
        frozen = verify(latest(db, row.id))
        current = snapshot_inputs(db, organisation)
        current["policies"] = [*current["policies"], destination]
        effective = live_safety_inputs(db, row, frozen, current=current)
    assert source["id"] in {policy["id"] for policy in effective["policies"]}


def test_missing_catalogue_destination_keeps_frozen_safety_source(h):
    source = h.policy({"kind": "min_rest", "hours": 12})
    draft = fast_workspace(h, "Missing conversion destination")
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, draft["id"])
        organisation = db.get(m.Organisation, h.seed["organisation_id"])
        frozen = verify(latest(db, row.id))
        effective = live_safety_inputs(db, row, frozen, current=snapshot_inputs(db, organisation))
    assert source["id"] in {policy["id"] for policy in effective["policies"]}


def test_draft_fingerprint_tracks_live_bound_inputs(h):
    draft = fast_shift(h, fast_workspace(h, "Live fingerprint"), people=[])["workspace"]
    with transaction(h.app.state.engine) as db:
        before = fingerprint(db, db.get(m.Workspace, draft["id"]))
    h.policy({"kind": "restriction"}, {"person_id": h.seed["people"][0]})
    with transaction(h.app.state.engine) as db:
        after_rule = fingerprint(db, db.get(m.Workspace, draft["id"]))
    assert after_rule != before
    h.command("coordinator", "availability.record", {"person_id": h.seed["people"][0], "kind": "recorded_leave",
        "start": "2026-10-04T00:00:00+02:00", "end": "2026-10-05T00:00:00+02:00", "private_reason": "test leave"})
    with transaction(h.app.state.engine) as db:
        after_leave = fingerprint(db, db.get(m.Workspace, draft["id"]))
    assert after_leave != after_rule
    h.policy({"kind": "max_hours", "hours": 80, "window": "week"})
    with transaction(h.app.state.engine) as db:
        assert fingerprint(db, db.get(m.Workspace, draft["id"])) != after_leave


@pytest.mark.parametrize("with_sessions", [False, True], ids=["empty", "with-sessions"])
def test_single_and_batch_fingerprints_share_the_live_overlay(h, with_sessions):
    """Every read path hashes the same effective frozen-plus-live draft inputs."""
    person = h.seed["people"][0]
    draft = fast_workspace(h, "Fingerprint invariant")
    if with_sessions:
        draft = fast_shift(h, draft, people=[person])["workspace"]
    unrelated = fast_workspace(h, "Unrelated fingerprint draft")

    def values(workspace):
        with transaction(h.app.state.engine) as db:
            row = db.get(m.Workspace, workspace["id"])
            single = fingerprint(db, row)
            batch = fingerprints(db, [row])[row.id]
            stored = (row.validation or {}).get("fingerprint")
            return single, batch, stored

    before = values(draft)
    assert before[0] == before[1]

    safety = h.policy({"kind": "restriction"}, {"person_id": person})
    non_safety = h.policy({"kind": "max_hours", "hours": 80, "window": "week"}, exception=True)
    exception = h.command("coordinator", "exception.create", {
        "policy_id": non_safety["id"], "person_id": person,
        "starts_on": "2026-10-04", "ends_on": "2026-10-11", "reason": "Fingerprint invariant",
    })["record"]
    approved = h.command("approver", "exception.approve", {"reason": "Independent invariant review"},
                         exception["id"], exception["revision"])["record"]
    assert approved["status"] == "approved"
    h.command("coordinator", "availability.record", {
        "person_id": person, "kind": "recorded_leave", "start": "2026-10-04T00:00:00+02:00",
        "end": "2026-10-05T00:00:00+02:00", "private_reason": "Fingerprint invariant",
    })
    checked = h.lifecycle(draft, "validate")["workspace"]
    after = values(checked)
    assert after[0] == after[1] == after[2]
    assert after[0] != before[0]
    assert safety["status"] == "active"

    coordinator = h.detail(checked)["current_fingerprint"]
    approver = h.get("approver", f"/api/workspaces/{checked['id']}")["current_fingerprint"]
    assert coordinator == approver == after[0]

    fast_shift(h, unrelated, people=[h.seed["people"][1]])
    assert values(checked) == after


def test_draft_snapshot_with_unassigned_person_is_byte_identical_from_prepared_inputs(h):
    assigned, unassigned = h.seed["people"][:2]
    draft = fast_shift(h, fast_workspace(h, "Prepared people snapshot"), people=[assigned])["workspace"]
    with transaction(h.app.state.engine) as db:
        organisation = db.get(m.Organisation, h.seed["organisation_id"])
        workspace = db.get(m.Workspace, draft["id"])
        shared = snapshot_inputs(db, organisation)
        prepared = domain_snapshot(db, workspace, shared_inputs=shared)
        fresh = domain_snapshot(db, workspace)

    assert prepared == fresh
    assert snapshot_hash(prepared) == snapshot_hash(fresh)
    assert unassigned in prepared["people"]


def test_safety_merge_contract_declares_every_kind_and_catalogue_slot():
    for kind in NEVER_OVERRIDDEN:
        assert safety_merge_policy(kind, None) in {"max", "min", "keep_both"}
    for kind, fields in SAFETY_STRICTNESS.items():
        for field in fields:
            assert safety_merge_policy(kind, field) in {"max", "min"}
    entries = [*RULE_CATALOGUE, *_V2_ENTRIES.values()]
    for entry in entries:
        for slots in entry["numbers"].values():
            for slot in slots:
                if slot["kind"] in NEVER_OVERRIDDEN:
                    assert safety_merge_policy(slot["kind"], slot.get("field")) in {"max", "min", "keep_both"}


def test_strictest_reader_keeps_differently_scoped_safety_obligations():
    frozen = {"id": "same", "revision": 1, "status": "active", "active": True,
              "definition": {"scope": {"person_id": "a"}, "rule": {"kind": "min_rest", "hours": 11}}}
    live = {"id": "same", "revision": 2, "status": "active", "active": True,
            "definition": {"scope": {"person_id": "b"}, "rule": {"kind": "min_rest", "hours": 12}}}
    merged = _strictest_policy(frozen, live, "min_rest")
    assert len(merged) == 2 and merged[0]["id"] != merged[1]["id"]


def test_retired_live_safety_revision_is_not_added_to_draft_overlay(h):
    draft = fast_workspace(h, "Retired live rule")
    policy = h.policy({"kind": "restriction"})
    retire_rule(h, policy, "Synthetic retirement")
    snapshot = h.snapshot(draft)
    assert policy["id"] not in {row["id"] for row in snapshot["policies"]}


def test_resource_pool_tightening_is_live_but_published_evidence_stays_frozen(h):
    from .test_resources_calendars import pool, typ

    resource = pool(h, capacity=2)
    duty = typ(h, resource, resources=[{"resource_pool_id": resource["id"], "units": 2}])
    draft = fast_shift(h, fast_workspace(h, "Live resource draft"), typ=duty["id"])["workspace"]
    before = h.detail(draft)
    assert before["workspace"]["validation_current"]

    published = fast_publish(h, fast_shift(h, fast_workspace(h, "Frozen resource publication"), typ=duty["id"])["workspace"])
    publication_id = published["publication_id"]
    issued = h.get("coordinator", "/api/publications/" + publication_id)
    issued_snapshot = deepcopy(issued["snapshot"])
    issued_validation = deepcopy(issued["original_validation"])
    current = h.get("admin", "/api/catalogues")["resource_pools"]
    changed = next(row for row in current if row["id"] == resource["id"])
    h.configure("resource_pools", {"name": changed["name"], "starts_on": changed["starts_on"], "capacity": 1},
                changed["id"], changed["revision"])

    after = h.detail(draft)
    assert not after["workspace"]["validation_current"]
    unchanged = h.get("coordinator", "/api/publications/" + publication_id)
    # 730ead030 / 6c34ffc9a preserve issued evidence; current-read behavior is covered by
    # test_resources_calendars::test_resource_recheck_after_approval_and_frozen_history and
    # test_postgres::test_postgres_pooled_capacity_calendar_and_frozen_history.
    assert unchanged["snapshot"] == issued_snapshot
    assert unchanged["snapshot"]["resource_pools"][resource["id"]]["capacity"] == 2
    assert unchanged["original_validation"] == issued_validation
    current = h.get("coordinator", "/api/publications/" + publication_id + "/coverage")
    finding_codes = {finding["code"] for finding in current["evaluation"]["findings"]}
    assert finding_codes & {"RESOURCE_INACTIVE", "POOLED_RESOURCE_CAPACITY"}

    with transaction(h.app.state.engine) as db:
        organisation = db.get(m.Organisation, h.seed["organisation_id"])
        current_inputs = snapshot_inputs(db, organisation)
        draft_row = db.get(m.Workspace, draft["id"])
        published_row = db.get(m.Workspace, published["workspace"]["id"])
        draft_inputs = verify(latest(db, draft_row.id))
        published_inputs = verify(latest(db, published_row.id))
        assert live_safety_inputs(db, draft_row, draft_inputs, current=current_inputs)["resource_pools"][resource["id"]]["capacity"] == 1
        assert live_safety_inputs(db, published_row, published_inputs, current=current_inputs)["resource_pools"][resource["id"]]["capacity"] == 1

    preview = h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")
    [change] = preview["changes"]
    assert change["source"] == "duties" and change["keep_available"]
    [pool_change] = change["catalogue_changes"]
    [capacity] = pool_change["fields"]
    assert (capacity["baseline"], capacity["department"], capacity["draft"]) == (2, 1, 1)
    kept = apply_preview(h, draft, preview, decisions={"duties": "keep_draft"})["workspace"]
    with transaction(h.app.state.engine) as db:
        assert verify(latest(db, draft["id"]))["resource_pools"][resource["id"]]["capacity"] == 2
    assert h.snapshot(kept)["resource_pools"][resource["id"]]["capacity"] == 1
    refused = h.lifecycle(kept, "submit", status=422)["error"]
    assert refused["code"] == "VALIDATION_FAILED"
    assert any(row["code"] == "POOLED_RESOURCE_CAPACITY" and row["severity"] == "error"
               for row in refused["details"]["findings"])


def test_qa_2027_legacy_draft_capture_unblocks_refresh_and_generation(h):
    with transaction(h.app.state.engine, write=True) as db:
        actor_id = h.seed["identities"]["coordinator"]
        workspace = m.Workspace(id=m.uid(), created_at=m.now(), department_id=h.seed["department_id"],
                                created_by=actor_id, last_edited_by=actor_id, name="QA 2027 baseline",
                                starts_on=date(2027, 10, 3), ends_on=date(2027, 10, 10),
                                status="draft", revision=1, content_revision=1)
        db.add(workspace)
        db.flush()
        created = {"id": workspace.id, "revision": workspace.revision}

    captured = h.command("coordinator", "workspace.baseline.capture",
                         {"reason": "Capture QA 2027 draft baseline"},
                         created["id"], created["revision"])
    assert captured["baseline"]["snapshot_hash"] == captured["snapshot_hash"]
    assert captured["baseline"]["scope"] == "department"
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.AuditEvent.id).where(
            m.AuditEvent.action == "workspace.baseline.capture",
            m.AuditEvent.target_id == created["id"]))

    with transaction(h.app.state.engine, write=True) as db:
        legacy = m.Workspace(id=m.uid(), created_at=m.now(), department_id=h.seed["department_id"],
                             created_by=h.seed["identities"]["coordinator"], last_edited_by=h.seed["identities"]["coordinator"],
                             name="QA 2027 refresh baseline", starts_on=date(2027, 10, 3), ends_on=date(2027, 10, 10),
                             status="draft", revision=1, content_revision=1)
        db.add(legacy)
        db.flush()
        legacy_id, legacy_revision = legacy.id, legacy.revision
    preview = h.command("coordinator", "workspace.baseline.refresh.preview", {},
                        legacy_id, legacy_revision)
    assert preview["baseline"] is None and preview["unknown_sources"]
    refreshed = apply_preview(h, {"id": legacy_id}, preview)
    assert refreshed["captured_initial"] and refreshed["revision"] == legacy_revision + 1
    job = h.command("coordinator", "job.create",
                    {"workspace_id": legacy_id, "kind": "generation"},
                    revision=refreshed["revision"])["job"]
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Job, job["id"])
        assert row.input_snapshot["baseline"]["hash"] == refreshed["snapshot_hash"]


def test_capture_missing_changes_currency_hint_baseline_identity(h):
    with transaction(h.app.state.engine, write=True) as db:
        actor_id = h.seed["identities"]["coordinator"]
        workspace = m.Workspace(id=m.uid(), created_at=m.now(), department_id=h.seed["department_id"],
                                created_by=actor_id, last_edited_by=actor_id, name="Missing baseline hint",
                                starts_on=date(2027, 10, 3), ends_on=date(2027, 10, 10),
                                status="draft", revision=1, content_revision=1)
        db.add(workspace)
        db.flush()
        workspace_id, revision = workspace.id, workspace.revision
        before = currency_hint(db, workspace)
    assert before["baseline"] == [None, None]

    captured = h.command("coordinator", "workspace.baseline.capture", {"reason": "Capture missing hint"},
                         workspace_id, revision)
    with transaction(h.app.state.engine) as db:
        after = currency_hint(db, db.get(m.Workspace, workspace_id))
    assert after["baseline"] == [captured["baseline"]["id"], captured["baseline"]["snapshot_hash"]]
    assert after != before


def test_refresh_baseline_refuses_old_activation_receipt(h):
    from apps.worker.main import process_one
    from .test_contextual_feasibility import activate

    draft = fast_shift(h, fast_workspace(h, "Refresh receipt"))["workspace"]
    policy = h.command("coordinator", "policy.create", {
        "name": "Refresh receipt rule", "owner": "FM coordinator", "source": "Baseline stamp regression",
        "starts_on": "2026-01-01", "definition": {"rule": {"kind": "restriction"}},
    })["record"]
    job = h.command("approver", "job.create", {
        "workspace_id": draft["id"], "kind": "feasibility",
        "rule_changes": [{"policy_id": policy["id"], "expected_revision": policy["revision"]}],
    }, revision=draft["revision"])["job"]
    assert process_one(h.app.state.engine)
    with transaction(h.app.state.engine) as db:
        before_hint = currency_hint(db, db.get(m.Workspace, draft["id"]))

    with transaction(h.app.state.engine, write=True) as db:
        active = db.scalar(select(m.Policy).where(m.Policy.status == "active"))
        active.definition = {**active.definition, "scope": {"person_ids": ["refresh-change"]}}
        active.revision += 1
    preview = h.command("coordinator", "workspace.baseline.refresh.preview", {}, draft["id"], draft["revision"])
    applied = h.command("coordinator", "workspace.baseline.refresh.apply", {
        "expected_baseline_hash": preview["baseline"]["snapshot_hash"],
        "expected_comparison_hash": preview["comparison_hash"],
        "decisions": {source: "use_department" for source in preview["conflicts"]},
        "reason": "Refresh the draft baseline after reviewed rules",
    }, draft["id"], draft["revision"])
    with transaction(h.app.state.engine) as db:
        after_hint = currency_hint(db, db.get(m.Workspace, draft["id"]))
    assert applied["snapshot_hash"] != before_hint["baseline"][1]
    assert applied["workspace"]["content_revision"] == draft["content_revision"]
    assert before_hint["baseline"] != after_hint["baseline"]
    with pytest.raises(Problem) as error:
        activate(h, policy, job["id"], acknowledge=True)
    assert error.value.code == "RULE_CHECK_REQUIRED"


@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_refresh_preview_keeps_unchanged_receipt_accepted(request, backend):
    from apps.worker.main import process_one
    from .test_contextual_feasibility import activate
    h = request.getfixturevalue(backend)

    draft = fast_shift(h, fast_workspace(h, "Refresh preview receipt"))["workspace"]
    policy = h.command("coordinator", "policy.create", {
        "name": "Refresh preview receipt rule", "owner": "FM coordinator", "source": "Baseline stamp regression",
        "starts_on": "2026-01-01", "definition": {"rule": {"kind": "restriction", "weekdays": [0]}},  # The duty is on a Sunday.
    })["record"]
    job = h.command("approver", "job.create", {
        "workspace_id": draft["id"], "kind": "feasibility",
        "rule_changes": [{"policy_id": policy["id"], "expected_revision": policy["revision"]}],
    }, revision=draft["revision"])["job"]
    assert process_one(h.app.state.engine)
    preview = h.command("coordinator", "workspace.baseline.refresh.preview", {}, draft["id"], draft["revision"])
    with transaction(h.app.state.engine) as db:
        current = currency_hint(db, db.get(m.Workspace, draft["id"]))
    assert current["baseline"][1] == preview["baseline"]["snapshot_hash"]
    decision = activate(h, policy, job["id"], acknowledge=True)
    assert decision["records"][0]["status"] == "active"


def test_custom_baseline_expands_dependencies_and_reports_omissions(h):
    result = h.command("coordinator", "workspace.create", {
        "name": "Custom baseline", "starts_on": "2026-10-04", "ends_on": "2026-10-11",
        "baseline": {"mode": "custom", "sources": ["score"]},
    })
    baseline = result["baseline"]
    assert baseline["scope"] == "custom"
    assert set(("score", "rules", "people", "receipts")) <= set(baseline["included_sources"])
    assert set(("auto", "display")) <= set(baseline["omitted_sources"])
    assert baseline["dependency_closure"]["score"] == ["rules", "people"]


def test_display_only_capture_follows_omitted_defaults_and_reports_changes(h):
    from .test_resources_calendars import calendar, pool

    draft = h.command("coordinator", "workspace.create", {
        "name": "Display only", "starts_on": "2026-10-04", "ends_on": "2026-10-11",
        "baseline": {"mode": "custom", "sources": ["display"]},
    }, hydrate_validation=False)["workspace"]
    path = f"/api/workspaces/{draft['id']}/baseline/refresh-preview"
    assert not h.get("coordinator", path)["changes"]

    dated = {"name": "Synthetic additional default", "starts_on": "2026-01-01"}
    records = {
        "operating_calendars": calendar(h), "resource_pools": pool(h),
        "tags": h.configure("tags", {"name": "Synthetic default tag", "labels": ["people"]})["record"],
        "date_sets": h.configure("date_sets", {"name": "Synthetic default dates", "entries": []})["record"],
        **{key: h.configure(key, dated)["record"]
           for key in ("categories", "capabilities", "programmes", "rotation_types")},
    }
    records["cohorts"] = h.configure("cohorts", {**dated, "programme_id": records["programmes"]["id"],
                                                "ends_on": "2027-01-01"})["record"]
    snapshot = h.snapshot(draft)
    for key, row in records.items():
        assert snapshot[key][row["id"]]["name"] == row["name"]
    assert {(change["source"], change["status"]) for change in h.get("coordinator", path)["changes"]} == {
        ("calendars", "department"), ("duties", "department"),
    }
    h.refresh_draft_baseline(draft)
    assert not h.get("coordinator", path)["changes"]


@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
def test_recurring_creation_uses_live_inputs_omitted_by_display_capture(h):
    from packages.contracts.schemas import SeriesDefinition

    with transaction(h.app.state.engine, write=True) as db:
        series = m.RecurringSeries(department_id=h.seed["department_id"], name="Synthetic display-only series",
            assignment_type_id=h.seed["type"], location_id=h.seed["locations"][0], starts_on=date(2026, 10, 4),
            definition=SeriesDefinition(timezone=TEST_ZONE, anchor=date(2026, 10, 4), service_ids=[h.seed["services"][0]],
                days=[{"weekday": 6, "start_time": "08:00", "end_time": "12:00"}],
                default_person_ids=[h.seed["people"][0]]).model_dump(mode="json"))
        db.add(series)
        db.flush()
        series_id = series.id

    created = h.command("coordinator", "workspace.create", {
        "name": "Recurring display capture", "starts_on": "2026-10-04", "ends_on": "2026-10-11",
        "baseline": {"mode": "custom", "sources": ["display"]}, "series_ids": [series_id],
    })
    assert created["setup"]["created"] == 1
    assert {"people", "rules"} <= set(created["baseline"]["omitted_sources"])
    detail = h.detail(created["workspace"])
    assert [row["person_id"] for row in detail["shifts"][0]["participants"]] == [h.seed["people"][0]]
    assert detail["workspace"]["validation"]["fingerprint"] == h.snapshot(created["workspace"])["fingerprint"]


def legacy_display_draft(h):
    """An older custom capture made before omitted department values had comparison hashes."""
    draft = h.command("coordinator", "workspace.create", {
        "name": "Legacy display baseline", "starts_on": "2026-10-04", "ends_on": "2026-10-11",
        "baseline": {"mode": "custom", "sources": ["display"]},
    }, hydrate_validation=False)["workspace"]
    with transaction(h.app.state.engine, write=True) as db:
        workspace = db.get(m.Workspace, draft["id"])
        captured = latest(db, workspace.id)
        fields = ("department_id", "workspace_id", "schema_version", "scope_mode", "requested_sources",
                  "included_sources", "omitted_sources", "dependency_closure", "source_revisions",
                  "canonical_payload", "payload_hash", "actor_id")
        provenance = {key: value for key, value in captured.provenance.items() if key != "omitted_default_hashes"}
        workspace.revision += 1
        db.add(m.WorkspaceBaseline(**{key: getattr(captured, key) for key in fields},
                                   workspace_revision=workspace.revision, provenance=provenance))
    return h.detail(draft)["workspace"]


def test_legacy_omitted_defaults_are_unknown_until_refreshed(h):
    draft = legacy_display_draft(h)
    assert h.seed["type"] in h.snapshot(draft)["types"]
    path = f"/api/workspaces/{draft['id']}/baseline/refresh-preview"
    preview = h.get("coordinator", path)
    assert preview["changes"] == [] and preview["conflicts"] == []
    assert preview["unknown_omitted_sources"] == preview["baseline"]["omitted_sources"]
    assert "duties" in preview["unknown_omitted_sources"]

    refreshed = h.refresh_draft_baseline(draft)
    preview = h.get("coordinator", path)
    assert preview["changes"] == [] and preview["unknown_omitted_sources"] == []
    h.configure("capabilities", {"name": "New duty qualification", "starts_on": "2026-01-01"})
    assert_department_drift(h, refreshed, "duties")


def test_missing_key_in_older_capture_follows_live(h):
    from apps.api.workspace_baselines import capture_draft_baseline
    from .test_resources_calendars import calendar

    draft = fast_workspace(h, "Older capture")
    with transaction(h.app.state.engine, write=True) as db:
        workspace = db.get(m.Workspace, draft["id"])
        saved = {**verify(latest(db, workspace.id))}
        del saved["date_sets"]
        workspace.revision += 1
        capture_draft_baseline(db, workspace, workspace.created_by, payload=saved)

    path = f"/api/workspaces/{draft['id']}/baseline/refresh-preview"
    first = h.get("coordinator", path)
    assert first["changes"] == [] and first["unknown_sources"] == ["calendars"]
    row = h.configure("date_sets", {"name": "Synthetic uncaptured dates", "entries": []})["record"]
    assert row["id"] in h.snapshot(draft)["date_sets"]
    assert h.get("coordinator", path)["changes"] == []
    calendar(h)
    assert_department_drift(h, draft, "calendars")
    preview = h.get("coordinator", path)
    assert preview["unknown_sources"] == ["calendars"]
    assert apply_preview(h, draft, preview, status=409,
                         decisions={"calendars": "keep_draft"})["error"]["code"] == "REFRESH_DECISION_CONFLICT"
    with transaction(h.app.state.engine) as db:
        assert "date_sets" not in verify(latest(db, draft["id"]))

    h.refresh_draft_baseline(draft)
    refreshed = h.get("coordinator", path)
    assert refreshed["changes"] == refreshed["unknown_sources"] == []


def apply_preview(h, draft, preview, *, status=200, decisions=None, revision=None, role="coordinator",
                  reason="Use the comparison reviewed for this draft"):
    return h.command(role, "workspace.baseline.refresh.apply", {
        "expected_baseline_hash": (preview["baseline"] or {}).get("snapshot_hash"),
        "expected_comparison_hash": preview["comparison_hash"],
        "decisions": decisions or {},
        "reason": reason,
    }, draft["id"], preview["revision"] if revision is None else revision, status=status)


def refresh_state(h, draft):
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, draft["id"])
        rows = db.execute(select(m.WorkspaceBaseline.id, m.WorkspaceBaseline.payload_hash)
                          .where(m.WorkspaceBaseline.workspace_id == workspace.id)
                          .order_by(m.WorkspaceBaseline.workspace_revision)).all()
        events = db.execute(select(m.AuditEvent.detail, m.AuditEvent.reason)
                            .where(m.AuditEvent.target_id == workspace.id,
                                   m.AuditEvent.action == "workspace.baseline.refresh.apply")
                            .order_by(m.AuditEvent.created_at)).all()
        return {"revision": workspace.revision, "rule_adjustments": workspace.rule_adjustments}, rows, events


def test_refresh_rechecks_a_changed_value_inside_the_same_department_group(h):
    draft = legacy_display_draft(h)
    path = f"/api/workspaces/{draft['id']}/baseline/refresh-preview"
    before = h.get("coordinator", path)
    assert before["changes"] == [] and before["unknown_sources"]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed["department_id"]).display_settings = {"autoschedule_animation": {"mode": "fly"}}

    error = apply_preview(h, draft, before, status=409)["error"]
    assert error["code"] == "STALE_BASELINE"
    current = h.get("coordinator", path)
    assert current["baseline"]["id"] == before["baseline"]["id"]
    assert current["revision"] == before["revision"]
    assert current["comparison_hash"] != before["comparison_hash"]
    assert [(row["source"], row["status"]) for row in current["changes"]] == [("display", "department")]
    refreshed = apply_preview(h, draft, current)["workspace"]
    assert h.snapshot(refreshed)["department"]["display_settings"]["autoschedule_animation"]["mode"] == "fly"


def test_second_refresh_dialog_cannot_apply_after_an_equal_hash_replacement(h):
    draft = legacy_display_draft(h)
    path = f"/api/workspaces/{draft['id']}/baseline/refresh-preview"
    first, second = h.get("coordinator", path), h.get("coordinator", path)
    assert first["comparison_hash"] == second["comparison_hash"]
    applied = apply_preview(h, draft, first)
    assert applied["baseline"]["id"] != first["baseline"]["id"]
    assert applied["snapshot_hash"] == first["baseline"]["snapshot_hash"]

    stale = apply_preview(h, draft, second, status=409)
    assert stale["error"]["code"] == "STALE_REVISION"
    stale = apply_preview(h, draft, second, status=409, revision=applied["workspace"]["revision"])
    assert stale["error"]["code"] == "STALE_BASELINE"
    current = h.get("coordinator", path)
    assert current["baseline"]["id"] == applied["baseline"]["id"]
    assert current["revision"] == applied["workspace"]["revision"]
    assert current["unknown_sources"] == []


@pytest.mark.parametrize("custom", [False, True], ids=["included", "omitted"])
def test_refresh_compares_real_same_group_rule_edits_and_keeps_the_rota_adjustment(h, custom):
    rule = h.policy({"kind": "max_hours", "hours": 60, "window": "week"}, severity="advisory")
    draft = h.command("coordinator", "workspace.create", {
        "name": "Local rule decision", "starts_on": "2026-10-04", "ends_on": "2026-10-11",
        **({"baseline": {"mode": "custom", "sources": ["display"]}} if custom else {}),
    }, hydrate_validation=False)["workspace"]
    draft = h.command("coordinator", "workspace.rule_adjust", {
        "policy_id": rule["id"], "mode": "set", "amount": 55, "reason": "Choose the local workload limit",
    }, draft["id"], draft["revision"])["workspace"]
    [adjustment] = draft["rule_adjustments"]
    path = f"/api/workspaces/{draft['id']}/baseline/refresh-preview"
    preview = h.get("coordinator", path)
    assert [(row["source"], row["status"]) for row in preview["changes"]] == [("rules", "draft")]

    department_rule = h.policy({"kind": "max_duties", "maximum": 4, "window": "week"}, severity="advisory")
    preview = h.get("coordinator", path)
    assert preview["conflicts"] == ["rules"]
    [change] = preview["changes"]
    assert not change["safety"] and not change["mandatory"]
    detail = next(row for row in change["rule_changes"] if row["id"] == department_rule["id"])
    assert detail["name"] == department_rule["name"]
    assert any("4 duties" in value for value in detail["department"])
    error = apply_preview(h, draft, preview, status=409)["error"]
    assert error["code"] == "REFRESH_DECISION_REQUIRED"
    kept = apply_preview(h, draft, preview, decisions={"rules": "keep_draft"})["workspace"]
    assert kept["rule_adjustments"] == [adjustment]
    with transaction(h.app.state.engine) as db:
        stored = {row["id"]: row["definition"]["rule"] for row in verify(latest(db, draft["id"]))["policies"]}
        if not custom:
            assert stored[rule["id"]]["hours"] == 60
        assert department_rule["id"] not in stored
    effective = {row["id"]: row["definition"]["rule"] for row in h.snapshot(kept)["policies"]}
    assert effective[rule["id"]]["hours"] == 55
    assert (department_rule["id"] in effective) is custom  # Omitted defaults remain live.
    preview = h.get("coordinator", path)
    refreshed = apply_preview(h, kept, preview, decisions={"rules": "use_department"})["workspace"]
    assert refreshed["rule_adjustments"] == [adjustment]
    policies = {row["id"]: row["definition"]["rule"] for row in h.snapshot(refreshed)["policies"]}
    assert policies[rule["id"]]["hours"] == 55
    assert policies[department_rule["id"]]["maximum"] == 4


@pytest.mark.parametrize("custom", [False, True], ids=["included", "omitted"])
def test_refresh_requires_department_values_for_mandatory_rule_changes(h, custom):
    draft = h.command("coordinator", "workspace.create", {
        "name": "Mandatory department decision", "starts_on": "2026-10-04", "ends_on": "2026-10-11",
        **({"baseline": {"mode": "custom", "sources": ["display"]}} if custom else {}),
    }, hydrate_validation=False)["workspace"]
    rule = h.policy({"kind": "max_duties", "maximum": 4, "window": "week"})
    preview = h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")
    [change] = preview["changes"]
    assert change["source"] == "rules" and change["status"] == "department"
    assert change["mandatory"] and change["safety"]
    refused = apply_preview(h, draft, preview, decisions={"rules": "keep_draft"}, status=409)
    assert refused["error"]["code"] == "SAFETY_RULE"
    with transaction(h.app.state.engine) as db:
        assert latest(db, draft["id"]).id == draft["baseline"]["id"]
    refreshed = apply_preview(h, draft, preview)["workspace"]
    with transaction(h.app.state.engine) as db:
        baseline = verify(latest(db, refreshed["id"]))
        assert any(row["id"] == rule["id"] for row in baseline["policies"]) is not custom
    assert any(row["id"] == rule["id"] for row in h.snapshot(refreshed)["policies"])


def test_refresh_distinguishes_either_tag_from_both_tags(h):
    first = h.configure("tags", {"name": "First review tag", "labels": ["people"]})["record"]
    second = h.configure("tags", {"name": "Second review tag", "labels": ["people"]})["record"]

    def definition(op):
        return {"rule": {"kind": "restriction"}, "severity": "mandatory", "scope": {"conditions": {
            "conditions": [{"field": "tags", "op": op, "values": [first["id"], second["id"]]}],
        }}}

    opening = definition("any")
    policy = h.policy(opening["rule"], opening["scope"])
    draft = fast_workspace(h, "Review distinct tag scopes")
    replacement = h.command("coordinator", "policy.create", {
        "name": policy["name"], "owner": "Rule reviewer", "source": "Synthetic comparison",
        "starts_on": "2020-01-01", "definition": {**definition("all"), "replaces_id": policy["id"]},
    })["record"]
    h.command("approver", "policy.activate", {"reason": "Independent review of both tags"},
              replacement["id"], replacement["revision"])
    preview = h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")
    rules = next(row for row in preview["changes"] if row["source"] == "rules")
    assert rules["safety"]
    rows = {row["id"]: row for row in rules["rule_changes"]}
    assert any("tags include any of First review tag, Second review tag" in text for text in rows[policy["id"]]["baseline"])
    assert any("tags include all of First review tag, Second review tag" in text
               for text in rows[replacement["id"]]["department"])


def test_refresh_ignores_rules_scoped_to_another_draft(h):
    draft, other = fast_workspace(h, "Reviewed rota"), fast_workspace(h, "Separate rota")
    rule = h.policy({"kind": "max_hours", "hours": 60, "window": "week"}, severity="advisory", workspace_id=other["id"])
    assert not h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")["changes"]
    preview = h.get("coordinator", f"/api/workspaces/{other['id']}/baseline/refresh-preview")
    [change] = preview["changes"]
    assert change["source"] == "rules"
    assert [row["id"] for row in change["rule_changes"]] == [rule["id"]]


def test_refresh_settings_marks_uncaptured_values_as_unknown_and_draft_as_current(h):
    draft = h.command("coordinator", "workspace.create", {
        "name": "Synthetic uncaptured display", "starts_on": "2026-10-04", "ends_on": "2026-10-11",
        "baseline": {"mode": "custom", "sources": ["duties"]},
    }, hydrate_validation=False)["workspace"]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed["department_id"]).display_settings = {"autoschedule_animation": {"mode": "fly"}}
    preview = h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")
    [change] = preview["changes"]
    assert change["source"] == "display" and change["status"] == "department"
    assert change["settings_changes"] == [{
        "field": "display_settings.autoschedule_animation.mode", "label": "Auto-schedule animation mode",
        "baseline": None, "department": "fly", "draft": "fly", "baseline_known": False,
    }]
    refused = apply_preview(h, draft, preview, status=409, decisions={"display": "keep_draft"})
    assert refused["error"]["code"] == "REFRESH_DECISION_CONFLICT"


@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
def test_refresh_rejects_contradictory_shared_defaults_and_audits_the_reviewed_choice(h):
    old = {"mode": "fill_gaps", "scoring": {"wish_debt_cap": 2}}
    new = {"mode": "rebalance", "scoring": {"wish_debt_cap": 7}}
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed["department_id"])
        department.generation_defaults = old
        department.display_settings = {"autoschedule_animation": {"mode": "off"}}
        sibling = m.Department(organisation_id=h.seed["organisation_id"], name="Synthetic comparison sibling")
        db.add(sibling)
        db.flush()
        sibling_id = sibling.id
    draft = fast_workspace(h, "Shared score and auto-schedule defaults")
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed["department_id"])
        department.generation_defaults = new
        department.display_settings = {"autoschedule_animation": {"mode": "fly"}}
        db.get(m.Department, sibling_id).generation_defaults = {"scoring": {"wish_debt_cap": 93}}
    path = f"/api/workspaces/{draft['id']}/baseline/refresh-preview"
    preview = h.get("coordinator", path)
    groups = {row["source"]: row for row in preview["changes"]}
    assert groups.keys() == {"score", "auto", "display"}
    assert groups["score"]["decision_group"] == groups["auto"]["decision_group"] == "generation_defaults"
    assert "decision_group" not in groups["display"]
    for source, field, label, baseline, current in (
        ("score", "generation_defaults.scoring.wish_debt_cap", "Preference Debt Cap", 2, 7),
        ("auto", "generation_defaults.mode", "Scheduling mode", "fill_gaps", "rebalance"),
        ("display", "display_settings.autoschedule_animation.mode", "Auto-schedule animation mode", "off", "fly"),
    ):
        assert groups[source]["settings_changes"] == [{"field": field, "label": label, "baseline": baseline,
            "department": current, "draft": baseline, "baseline_known": True}]
    refused = apply_preview(h, draft, preview, status=409,
                            decisions={"score": "keep_draft", "auto": "use_department"})
    assert refused["error"]["code"] == "REFRESH_DECISION_CONFLICT"
    assert h.get("coordinator", path) == preview

    choices = {"score": "keep_draft", "auto": "keep_draft", "display": "use_department"}
    reason = "Keep both settings after reviewing the department change"
    applied = apply_preview(h, draft, preview, decisions={"auto": "keep_draft", "display": "use_department"},
                            reason=" " * 501 + reason + " ")
    assert applied["decisions"] == choices
    with transaction(h.app.state.engine) as db:
        row = latest(db, draft["id"])
        saved = verify(row)["departments"][h.seed["department_id"]]
        assert saved["generation_defaults"] == old
        assert saved["display_settings"]["autoschedule_animation"]["mode"] == "fly"
        event = db.scalar(select(m.AuditEvent).where(m.AuditEvent.action == "workspace.baseline.refresh.apply",
                                                     m.AuditEvent.target_id == draft["id"]))
        assert event.reason == reason
        assert event.detail["baseline_refresh"] == {"comparison_hash": preview["comparison_hash"],
            "snapshot_hash": row.payload_hash, "conflicts": [], "decisions": choices}
    after = h.get("coordinator", path)
    assert applied["revision"] == after["revision"] and applied["baseline"] == after["baseline"]
    assert {change["source"] for change in after["changes"]} == {"score", "auto"}
    assert after["current_hash"] != applied["snapshot_hash"]


@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize("choice", ["keep_draft", "use_department"])
def test_review_and_keep_scoped_duty_and_calendar_values(h, choice):
    own, opening, other_id, draft, first, fresh = restore_scenario(
        h, "scoped_duty_calendar_drift", _build_scoped_duty_calendar_drift
    )
    groups = {row["source"]: row for row in fresh["changes"]}
    assert groups.keys() == {"duties", "calendars"}
    assert all(group["keep_available"] for group in groups.values())
    [duty] = groups["duties"]["catalogue_changes"]
    [timing] = duty["fields"]
    assert duty["id"] == own["id"] and duty["name"] == own["name"]
    assert timing["field"] == "definition.default_timing.start_time"
    assert [timing[side] for side in ("baseline", "department", "draft")] == ["08:00", "10:00", "10:00"]
    [record] = groups["calendars"]["catalogue_changes"]
    assert record["id"] == opening["id"]
    [week] = record["fields"]
    assert week["field"] == "definition.week" and week["baseline"] == opening["definition"]["week"]
    assert week["draft"] == week["baseline"] and week["department"] == []
    assert "Synthetic sibling duty" not in str(fresh)
    decisions = {"duties": choice, "calendars": choice}
    state = refresh_state(h, draft)
    assert apply_preview(h, draft, first, status=409, decisions=decisions)["error"]["code"] == "STALE_BASELINE"
    assert refresh_state(h, draft) == state
    result = apply_preview(h, draft, fresh, decisions=decisions)
    with transaction(h.app.state.engine) as db:
        stored = verify(latest(db, draft["id"]))
        old = verify(db.get(m.WorkspaceBaseline, first["baseline"]["id"]))
        assert result["decisions"] == decisions
        start = lambda payload, ident: payload["types"][ident]["definition"]["default_timing"]["start_time"]
        keep = choice == "keep_draft"
        assert start(old, own["id"]) == start(old, other_id) == "08:00"
        assert start(stored, own["id"]) == ("08:00" if keep else "10:00")
        assert start(stored, other_id) == "11:00"
        assert stored["operating_calendars"][opening["id"]]["definition"]["week"] == (week["baseline"] if keep else [])


def test_review_projects_only_typed_settings_and_keeps_historical_contents_out_of_responses(h):
    from packages.contracts.schemas import VIEW_PROPERTIES

    def display(mode, marker):
        return {"names_default": mode, "historical_field": marker,
                "properties": [{"key": VIEW_PROPERTIES[0], "historical_detail": marker}]}

    with transaction(h.app.state.engine, write=True) as db:
        own = db.get(m.Department, h.seed["department_id"])
        own.display_settings = display("short", "Synthetic old hidden value")
        own.wish_settings = {"types": {"prefer_off": {"may_repeat": True}}}
        sibling = m.Department(organisation_id=own.organisation_id, name="Synthetic settings sibling")
        db.add(sibling)
        db.flush()
        sibling_id = sibling.id
    draft = fast_workspace(h, "Historical display settings review")
    with transaction(h.app.state.engine, write=True) as db:
        own = db.get(m.Department, h.seed["department_id"])
        own.display_settings = display("full", "Synthetic current hidden value")
        own.wish_settings = {"types": {"prefer_off": {"may_repeat": False}}}
        db.get(m.Department, sibling_id).display_settings = display("number", "Synthetic sibling hidden value")

    path = f"/api/workspaces/{draft['id']}/baseline/refresh-preview"
    preview = h.get("coordinator", path)
    command = h.command("coordinator", "workspace.baseline.refresh.preview", {}, draft["id"], draft["revision"])
    assert command["comparison_hash"] == preview["comparison_hash"]
    for response in (preview, command):
        for marker in ("historical_field", "historical_detail", "hidden value", "Synthetic settings sibling"):
            assert marker not in str(response)
        groups = {group["source"]: group for group in response["changes"]}
        assert response["unknown_sources"] == ["display"]
        assert groups["display"]["keep_available"] is False
        [setting] = groups["display"]["settings_changes"]
        assert setting["field"] == "display_settings.names_default"
        assert (setting["baseline"], setting["department"]) == ("short", "full")
        [wish] = groups["score"]["settings_changes"]
        assert wish["field"] == "wish_settings.types.prefer_off.may_repeat"
        assert (wish["baseline"], wish["department"]) == (True, False)
    before = refresh_state(h, draft)
    blocked = apply_preview(h, draft, preview, status=409, decisions={"display": "keep_draft"})
    assert blocked["error"]["code"] == "REFRESH_DECISION_CONFLICT" and refresh_state(h, draft) == before
    apply_preview(h, draft, preview, decisions={"display": "use_department"})
    assert h.get("coordinator", path)["unknown_sources"] == []


def test_keep_preserves_opaque_data_on_an_unchanged_keyed_display_property(h):
    own_id = h.seed["department_id"]
    old = {"key": "time", "on": True, "historical_detail": "Synthetic opaque value"}
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, own_id).display_settings = {"properties": [old]}
    draft = fast_workspace(h, "Keep the reviewed property")
    path = f"/api/workspaces/{draft['id']}/baseline/refresh-preview"
    updated = {**old, "on": False}
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, own_id).display_settings = {"properties": [updated]}
    preview = h.get("coordinator", path)
    [change] = preview["changes"]
    [property_change] = change["settings_changes"]
    assert "historical_detail" not in str(preview) and old["historical_detail"] not in str(preview)
    assert "display" not in preview["unknown_sources"] and change.get("keep_available") is not False
    assert property_change["baseline"] == [{"key": "time", "on": True}]
    assert property_change["department"] == [{"key": "time", "on": False}]
    apply_preview(h, draft, preview, decisions={"display": "keep_draft"})
    with transaction(h.app.state.engine) as db:
        frozen = verify(latest(db, draft["id"]))
        assert frozen["departments"][own_id]["display_settings"]["properties"] == [old]
        assert db.get(m.Department, own_id).display_settings["properties"] == [updated]


def test_supervision_review_explains_rank_and_overflow_changes_at_the_same_maximum(h):
    ranks = [h.configure("categories", {"name": name, "starts_on": "2020-01-01"})["record"]
             for name in ("Synthetic junior rank", "Synthetic senior rank")]
    junior, senior = ranks
    old = {"kind": "supervision_limit", "mode": "capacity", "maximum": 2,
           "trainee_category_ids": [junior["id"]], "overflow_maximum": 1, "overflow_category_ids": [junior["id"]]}
    policy = h.policy(old)
    draft = fast_workspace(h, "Compare supervision operands")
    new = {**old, "trainee_category_ids": [senior["id"]], "overflow_maximum": 2, "overflow_category_ids": [senior["id"]]}
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Policy, policy["id"])
        row.definition = {**row.definition, "rule": new}
        row.revision += 1
    preview = h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")
    [group] = preview["changes"]
    [rule] = group["rule_changes"]
    assert group["safety"]
    [before], [after] = rule["baseline"], rule["department"]
    assert before.startswith(f'at most 2 trainees per supervisor, counting {junior["name"]} with up to 1 extra for {junior["name"]}')
    assert after.startswith(f'at most 2 trainees per supervisor, counting {senior["name"]} with up to 2 extra for {senior["name"]}')
    assert apply_preview(h, draft, preview, status=409, decisions={"rules": "keep_draft"})["error"]["code"] == "SAFETY_RULE"


def test_supervision_review_lists_an_extra_rank_when_both_limits_are_unchanged(h):
    names = ("Fellow synthetic rank", "Consultant synthetic rank", "Synthetic additional rank")
    ranks = [h.configure("categories", {"name": name, "starts_on": "2020-01-01"})["record"]["id"] for name in names]
    first = ranks[:2]
    rule = {"kind": "supervision_limit", "mode": "capacity", "maximum": 2,
            "trainee_category_ids": first, "overflow_maximum": 1, "overflow_category_ids": first}
    policy = h.policy(rule)
    draft = fast_workspace(h, "Review all supervision ranks")
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Policy, policy["id"])
        row.definition = {**row.definition, "rule": {**rule, "trainee_category_ids": ranks, "overflow_category_ids": ranks}}
        row.revision += 1
    preview = h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")
    [group] = preview["changes"]
    [detail] = group["rule_changes"]
    before, after = (" ".join(detail[side]) for side in ("baseline", "department"))
    assert group["safety"] and all(name in before and name in after for name in names[:2])
    assert names[-1] not in before and after.count(names[-1]) == 2
    assert all("at most 2 trainees" in value and "up to 1 extra" in value for value in (before, after))


def test_recurring_series_comparison_ignores_outer_order_and_rejects_a_real_edit(h, monkeypatch):
    from apps.api import workspace_baselines as baselines
    from .test_resources_calendars import update

    def series(name, weekday):
        return h.configure("recurring_series", {"name": name, "starts_on": "2026-10-04",
            "assignment_type_id": h.seed["type"], "location_id": h.seed["locations"][0],
            "definition": {"timezone": TEST_ZONE, "anchor": "2026-10-04", "days": [
                {"weekday": weekday, "start_time": "08:00", "end_time": "10:00"},
                {"weekday": weekday - 1, "start_time": "13:00", "end_time": "15:00"},
            ]}})["record"]

    first = series("Synthetic first series", 2)
    series("Synthetic second series", 5)
    draft = fast_workspace(h, "Historical recurring series ordering")
    path = f"/api/workspaces/{draft['id']}/baseline/refresh-preview"
    # Historical snapshots can differ from the database's current stable order.
    with transaction(h.app.state.engine, write=True) as db:
        workspace = db.get(m.Workspace, draft["id"])
        payload = deepcopy(verify(latest(db, draft["id"])))
        payload["recurring_series"].reverse()
        workspace.revision += 1
        baselines.capture_draft_baseline(db, workspace, workspace.created_by, payload=payload)

    raw_inputs = baselines.snapshot_inputs
    reverse = False

    def inputs(db, org):
        current = raw_inputs(db, org)
        if reverse:
            current["recurring_series"].reverse()
        return current

    monkeypatch.setattr(baselines, "snapshot_inputs", inputs)
    first_read = h.get("coordinator", path)
    reverse = True
    other_order = h.get("coordinator", path)
    assert first_read["changes"] == other_order["changes"] == []
    assert first_read["comparison_hash"] == other_order["comparison_hash"]

    days = deepcopy(first["definition"]["days"])
    days[0]["start_time"] = "09:00"
    update(h, "recurring_series", first, definition={**first["definition"], "days": days})
    fresh = h.get("coordinator", path)
    assert fresh["comparison_hash"] != first_read["comparison_hash"]
    [change] = fresh["changes"]
    [record] = change["catalogue_changes"]
    [details] = record["fields"]
    assert record["id"] == first["id"] and details["department"] == days
    assert apply_preview(h, draft, first_read, status=409)["error"]["code"] == "STALE_BASELINE"
    reverse = False
    assert apply_preview(h, draft, fresh)["applied"]
    with transaction(h.app.state.engine) as db:
        stored = verify(latest(db, draft["id"]))
        [row] = [row for row in stored["recurring_series"] if row["id"] == first["id"]]
        assert row["definition"]["days"] == days


def test_review_uses_the_authorized_labels_for_recurring_assignees(h):
    from .test_resources_calendars import update

    first, second = h.seed["people"][:2]
    people = {row["id"]: row["display_name"] for row in h.get("coordinator", "/api/catalogues")["people"]}
    with transaction(h.app.state.engine, write=True) as db:
        unavailable = m.Person(organisation_id=h.seed["organisation_id"], display_name="Separate synthetic person")
        db.add(unavailable)
        db.flush()
        unavailable_id = unavailable.id
    series = h.configure("recurring_series", {"name": "Synthetic assignee review", "starts_on": "2026-10-04",
        "assignment_type_id": h.seed["type"], "location_id": h.seed["locations"][0],
        "definition": {"timezone": TEST_ZONE, "anchor": "2026-10-04",
                       "days": [{"weekday": 1, "start_time": "08:00", "end_time": "10:00"}],
                       "default_person_ids": [first], "usual_assignees_fixed": False}})["record"]
    draft = fast_workspace(h, "Review usual assignees")
    changed = update(h, "recurring_series", series, definition={**series["definition"], "default_person_ids": [second]})
    path = f"/api/workspaces/{draft['id']}/baseline/refresh-preview"
    preview = h.get("coordinator", path)
    [group] = preview["changes"]
    [record] = group["catalogue_changes"]
    [assignees] = record["fields"]
    assert group["keep_available"] and assignees["field"] == "definition.default_person_ids"
    assert [assignees[side] for side in ("baseline", "department", "draft")] == [[people[first]], [people[second]], [people[first]]]
    assert first not in str(preview) and second not in str(preview)
    kept = apply_preview(h, draft, preview, decisions={"duties": "keep_draft"})["workspace"]
    with transaction(h.app.state.engine, write=True) as db:
        raw = verify(latest(db, kept["id"]))
        [stored] = [row for row in raw["recurring_series"] if row["id"] == series["id"]]
        assert stored["definition"]["default_person_ids"] == [first]
        row = db.get(m.RecurringSeries, changed["id"])
        row.definition = {**row.definition, "default_person_ids": [unavailable_id]}
        row.revision += 1
    preview = h.get("coordinator", path)
    [group] = preview["changes"]
    [record] = group["catalogue_changes"]
    assert record["fields"][0]["department"] == ["Unavailable"]
    assert not group["keep_available"] and "duties" in preview["unknown_sources"]
    assert unavailable_id not in str(preview) and "Separate synthetic person" not in str(preview)


def test_series_review_shows_both_valid_versions_and_the_mixed_draft_incompatibility(h):
    from .test_resources_calendars import update

    field = {"key": "choice", "label": "Synthetic duty choice", "kind": "choice", "options": ["Option A", "Option B"]}
    duty = h.configure("assignment_types", {"name": "Synthetic custom duty", "starts_on": "2020-01-01",
                                          "definition": {"fields": [field]}})["record"]
    series = h.configure("recurring_series", {"name": "Synthetic choice series", "starts_on": "2026-10-04",
        "assignment_type_id": duty["id"], "location_id": h.seed["locations"][0],
        "definition": {"timezone": TEST_ZONE, "anchor": "2026-10-04",
                       "days": [{"weekday": 2, "start_time": "08:00", "end_time": "10:00"}],
                       "attributes": {"choice": "Option A"}}})["record"]
    draft = fast_shift(h, fast_workspace(h, "Review changing duty choices"), typ=duty["id"])["workspace"]
    update(h, "recurring_series", series, definition={**series["definition"], "attributes": {"choice": "Option B"}})
    path = f"/api/workspaces/{draft['id']}/baseline/refresh-preview"
    first = h.get("coordinator", path)
    update(h, "assignment_types", duty, definition={**duty["definition"], "fields": [{**field, "options": ["Option B"]}]})
    fresh = h.get("coordinator", path)
    command = h.command("coordinator", "workspace.baseline.refresh.preview", {}, draft["id"], draft["revision"])
    assert first["comparison_hash"] != fresh["comparison_hash"] == command["comparison_hash"]
    [change] = fresh["changes"]
    [detail] = [record for record in change["catalogue_changes"] if record["id"] == series["id"]]
    [attribute] = detail["fields"]
    assert (attribute["baseline"], attribute["department"], attribute["draft"]) == (
        "Option A", "Option B", "Unavailable for this draft's duty type")
    assert not change["keep_available"]
    assert apply_preview(h, draft, first, status=409)["error"]["code"] == "STALE_BASELINE"
    assert apply_preview(h, draft, fresh, status=409,
                         decisions={"duties": "keep_draft"})["error"]["code"] == "REFRESH_DECISION_CONFLICT"
    result = apply_preview(h, draft, fresh, decisions={"duties": "use_department"})
    with transaction(h.app.state.engine) as db:
        stored = verify(latest(db, draft["id"]))
        [item] = [row for row in stored["recurring_series"] if row["id"] == series["id"]]
        assert item["definition"]["attributes"] == {"choice": "Option B"}
        assert stored["types"][duty["id"]]["definition"]["fields"][0]["options"] == ["Option B"]
    assert h.get("coordinator", path)["baseline"]["id"] == result["baseline"]["id"]


def test_historical_safety_exception_order_keeps_currency_but_a_real_edit_does_not(h, monkeypatch):
    from apps.api import workspace_baselines as baselines

    rule = h.policy({"kind": "restriction"})
    with transaction(h.app.state.engine, write=True) as db:
        [identity_id] = db.execute(select(m.Policy.created_by).where(m.Policy.id == rule["id"])).one()
        rows = [m.PolicyException(department_id=h.seed["department_id"], policy_id=rule["id"],
            policy_revision=rule["revision"], person_id=person, starts_on=date(2026, 10, 4), ends_on=date(2026, 10, 6),
            reason="Synthetic historical exception", created_by=identity_id) for person in h.seed["people"][:2]]
        db.add_all(rows)
        db.flush()
        changed_id = rows[0].id
    draft = fast_workspace(h, "Historical exception ordering")
    with transaction(h.app.state.engine, write=True) as db:
        workspace = db.get(m.Workspace, draft["id"])
        historical = deepcopy(verify(latest(db, workspace.id)))
        historical["exceptions"].reverse()
        workspace.revision += 1
        baselines.capture_draft_baseline(db, workspace, workspace.created_by, payload=historical)
    path = f"/api/workspaces/{draft['id']}/baseline/refresh-preview"
    raw_inputs = baselines.snapshot_inputs
    reverse = False

    def inputs(db, org):
        current = raw_inputs(db, org)
        if reverse:
            current["exceptions"].reverse()
        return current

    monkeypatch.setattr(baselines, "snapshot_inputs", inputs)
    original = h.get("coordinator", path)
    reverse = True
    permuted = h.get("coordinator", path)
    assert original["changes"] == permuted["changes"] == []
    assert original["comparison_hash"] == permuted["comparison_hash"]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.PolicyException, changed_id).ends_on = date(2026, 10, 7)
    fresh = h.get("coordinator", path)
    [change] = fresh["changes"]
    assert change["source"] == "rules" and change["safety"]
    assert fresh["comparison_hash"] != original["comparison_hash"]
    assert apply_preview(h, draft, original, status=409)["error"]["code"] == "STALE_BASELINE"
    reverse = False
    assert apply_preview(h, draft, fresh)["applied"]
    with transaction(h.app.state.engine) as db:
        stored = verify(latest(db, draft["id"]))
        assert next(row["ends_on"] for row in stored["exceptions"] if row["id"] == changed_id) == "2026-10-07"


@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
def test_shared_legacy_sandbox_preview_is_read_only_and_only_creator_can_write_baseline(h):
    identity(h, "other_coordinator", ["coordinator"])
    from apps.api.auth import authenticate
    from apps.api.services.workspace_access import append_access

    cookie = h.client("coordinator").cookies.get("rota_session")
    with transaction(h.app.state.engine, write=True) as db:
        actor = authenticate(db, cookie, settings=h.settings)
        workspace = m.Workspace(department_id=actor.department_id, created_by=actor.identity_id,
            last_edited_by=actor.identity_id, name="Synthetic shared legacy sandbox", starts_on=date(2027, 10, 3),
            ends_on=date(2027, 10, 10), status="draft", revision=1, content_revision=1,
            validation={"fingerprint": "retained legacy check"})
        db.add(workspace)
        db.flush()
        append_access(db, actor, workspace, "shared", "sandbox", "Synthetic initial sharing")
        draft = {"id": workspace.id, "revision": workspace.revision}

    def persisted():
        with transaction(h.app.state.engine) as db:
            workspace = db.get(m.Workspace, draft["id"])
            baselines = db.scalar(select(func.count()).select_from(m.WorkspaceBaseline)
                                  .where(m.WorkspaceBaseline.workspace_id == workspace.id))
            previews = db.scalar(select(func.count()).select_from(m.CommandReceipt)
                                 .where(m.CommandReceipt.command_kind == "workspace.baseline.refresh.preview"))
            # The command handler separately records expected authorization refusals.
            events = db.execute(select(m.AuditEvent.id, m.AuditEvent.action, m.AuditEvent.actor_id,
                                       m.AuditEvent.reason, m.AuditEvent.detail)
                                .where(m.AuditEvent.target_id == workspace.id, m.AuditEvent.action != "command.refused")
                                .order_by(m.AuditEvent.created_at, m.AuditEvent.id)).all()
            return (baselines, workspace.revision, workspace.last_edited_by, workspace.validation, previews), events

    before, before_audit = persisted()
    path = f"/api/workspaces/{draft['id']}"
    assert h.get("other_coordinator", path)["workspace"]["id"] == draft["id"]
    preview = h.get("other_coordinator", f"{path}/baseline/refresh-preview")
    assert preview["baseline"] is None and preview["unknown_sources"]
    assert h.command("other_coordinator", "workspace.baseline.refresh.preview", {}, draft["id"]) == preview
    assert persisted() == (before, before_audit)
    denied = h.command("other_coordinator", "workspace.baseline.capture", {"reason": "Synthetic capture"},
                       draft["id"], draft["revision"], status=403)
    assert denied["error"]["code"] == "DRAFT_OWNER_ONLY"
    assert persisted() == (before, before_audit)
    denied = apply_preview(h, draft, preview, status=403, role="other_coordinator")
    assert denied["error"]["code"] == "DRAFT_OWNER_ONLY"
    assert persisted() == (before, before_audit)

    capture_reason = "Synthetic creator capture"
    captured = h.command("coordinator", "workspace.baseline.capture", {"reason": capture_reason},
                         draft["id"], draft["revision"])
    captured_state, captured_audit = persisted()
    assert captured_state == (1, *before[1:])
    *previous, event = captured_audit
    assert previous == before_audit
    assert (event.action, event.actor_id, event.reason) == ("workspace.baseline.capture", actor.identity_id, capture_reason)
    preview = h.get("other_coordinator", f"{path}/baseline/refresh-preview")
    assert preview["baseline"]["id"] == captured["baseline"]["id"]
    assert persisted() == (captured_state, captured_audit)
    denied = apply_preview(h, draft, preview, status=403, role="other_coordinator")
    assert denied["error"]["code"] == "DRAFT_OWNER_ONLY"
    assert persisted() == (captured_state, captured_audit)

    refresh_reason = "Synthetic creator refresh"
    refreshed = apply_preview(h, draft, preview, reason=refresh_reason)
    refreshed_state, refreshed_audit = persisted()
    assert refreshed_state == (2, refreshed["revision"], before[2], None, before[4])
    *previous, event = refreshed_audit
    assert previous == captured_audit
    assert (event.action, event.actor_id, event.reason) == ("workspace.baseline.refresh.apply", actor.identity_id, refresh_reason)
    assert event.detail["baseline_refresh"] == {
        "comparison_hash": preview["comparison_hash"], "snapshot_hash": refreshed["snapshot_hash"],
        "conflicts": preview["conflicts"], "decisions": {},
    }


def test_baseline_scope_and_refresh_contracts_fail_closed_and_permissions_are_explicit(h):
    h.command("coordinator", "workspace.create", {
        "name": "Invalid baseline", "starts_on": "2026-10-04", "ends_on": "2026-10-11",
        "baseline": {"mode": "custom", "sources": ["unknown"]},
    }, status=422)
    created = fast_workspace(h, "Refresh permissions")
    h.command("approver", "workspace.baseline.refresh.preview", {}, created["id"], created["revision"], status=403)
    h.command("staff", "workspace.baseline.refresh.preview", {}, created["id"], created["revision"], status=403)
    preview = h.get("coordinator", f"/api/workspaces/{created['id']}/baseline/refresh-preview")
    h.command("coordinator", "workspace.baseline.refresh.apply", {
        "expected_comparison_hash": preview["comparison_hash"],
        "decisions": {"rules": "invalid"}, "reason": "Reject malformed decision"
    }, created["id"], created["revision"], status=422)
    h.command("coordinator", "workspace.baseline.refresh.apply", {
        "expected_baseline_hash": preview["baseline"]["snapshot_hash"], "reason": "A baseline hash is insufficient",
    }, created["id"], created["revision"], status=422)


def test_generation_reference_fails_closed_when_baseline_hash_is_tampered(h):
    created = fast_workspace(h, "Manifest integrity")
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, created["id"])
        baseline = db.scalar(select(m.WorkspaceBaseline).where(m.WorkspaceBaseline.workspace_id == workspace.id))
        reference = projection(baseline)
        reference["hash"] = "0" * 64
        with pytest.raises(Problem) as rejected:
            verify_generation_snapshot(db, workspace, {"baseline": reference})
        assert rejected.value.code == "BASELINE_INVALID"


def test_baseline_migration_is_additive_and_forward_only():
    import importlib
    migration = importlib.import_module("migrations.versions.0142_workspace_baselines")
    assert migration.SAFETY_CLASS == "additive"
    with pytest.raises(RuntimeError, match="Forward-only"):
        migration.downgrade()


def test_refresh_preview_apply_and_conflict_decision(h):
    created = fast_workspace(h, "Refresh baseline")
    with transaction(h.app.state.engine, write=True) as db:
        policy = db.scalar(select(m.Policy).where(m.Policy.status == "active"))
        policy.definition = {**policy.definition, "scope": {"person_ids": ["department-change"]}}
        policy.revision += 1
        db.get(m.Organisation, h.seed["organisation_id"]).input_revision += 1

    preview = h.command("coordinator", "workspace.baseline.refresh.preview", {}, created["id"], created["revision"])
    read_preview = h.get("coordinator", f"/api/workspaces/{created['id']}/baseline/refresh-preview")
    assert read_preview["changes"] == preview["changes"] and read_preview["conflicts"] == preview["conflicts"]
    assert "rules" in preview["conflicts"] or any(item["source"] == "rules" for item in preview["changes"])
    # A department-only change is accepted without a conflict choice.
    applied = h.command("coordinator", "workspace.baseline.refresh.apply", {
        "expected_baseline_hash": created["snapshot_hash"],
        "expected_comparison_hash": preview["comparison_hash"],
        "decisions": {source: "use_department" for source in preview["conflicts"]},
        "reason": "Refresh the draft baseline after reviewed department changes",
    }, created["id"], created["revision"])
    assert applied["applied"] is True
    assert applied["snapshot_hash"] != created["snapshot_hash"]
    assert applied["workspace"]["revision"] == created["revision"] + 1


def assert_department_drift(h, draft, source):
    preview = h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")
    assert [(change["source"], change["status"]) for change in preview["changes"]] == [(source, "department")]


@pytest.mark.parametrize("key,group", [
    ("operating_calendars", "calendars"), ("date_sets", "calendars"),
    ("categories", "duties"), ("capabilities", "duties"), ("programmes", "calendars"),
    ("rotation_types", "calendars"), ("cohorts", "calendars"), ("tags", "calendars"),
    ("resource_pools", "duties"),
])
def test_draft_configuration_rows_keep_their_values_until_refresh(h, key, group):
    from .test_resources_calendars import calendar, pool, update

    if key == "operating_calendars":
        original = calendar(h)
        changes = {"definition": {**original["definition"], "week": []}}
        field = "definition"
    elif key == "date_sets":
        original = h.configure(key, {"name": "Synthetic dates", "entries": []})["record"]
        changes = {"entries": [{"name": "Synthetic closed day", "first_day": "2026-10-04", "last_day": "2026-10-04"}]}
        field = "entries"
    elif key == "resource_pools":
        original = pool(h, capacity=2)
        changes = {"capacity": 3}
        field = "capacity"
    else:
        value = {"name": "Synthetic captured definition", "starts_on": "2026-01-01"}
        if key == "tags":
            value = {"name": "Captured service group", "labels": ["services"]}
        if key == "cohorts":
            programme = h.configure("programmes", value)["record"]
            value.update(programme_id=programme["id"], ends_on="2027-01-01")
        original = h.configure(key, value)["record"]
        changes = {"name": "Revised service group" if key == "tags" else "Synthetic revised definition"}
        field = "name"

    draft = fast_workspace(h, "Captured catalogue")
    ident = original["id"]
    before = h.snapshot(draft)[key][ident][field]
    changed = update(h, key, original, **changes)
    assert changed[field] != before
    assert h.snapshot(draft)[key][ident][field] == before
    assert_department_drift(h, draft, group)
    refreshed = h.refresh_draft_baseline(draft)
    assert h.snapshot(refreshed)[key][ident][field] == changed[field]


@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
def test_draft_keeps_booked_places_and_services_until_refresh(h):
    from apps.api.snapshots import publication_snapshot
    from .test_resources_calendars import update

    catalogues = h.get("admin", "/api/catalogues")
    place = next(row for row in catalogues["locations"] if row["id"] == h.seed["locations"][0])
    service = next(row for row in catalogues["services"] if row["id"] == h.seed["services"][0])
    draft = fast_shift(h, fast_workspace(h, "Captured booked catalogue"))["workspace"]
    captured = h.snapshot(draft)
    later_type = h.configure("location_types", {"name": "Later place type", "starts_on": "2026-01-01"})["record"]
    changed = {
        "locations": update(h, "locations", place, name="Renamed place", short_code="RNP",
                            location_type_id=later_type["id"]),
        "services": update(h, "services", service, name="Renamed clinic", short_code="RNC", colour="coral",
                           mode="virtual"),
    }
    added = h.configure("locations", {"name": "Added place", "starts_on": "2026-01-01",
                                      "location_type_id": place["location_type_id"], "capacity": 2})["record"]
    start, end = "2026-10-05T08:00:00+02:00", "2026-10-05T12:00:00+02:00"
    draft = h.command("coordinator", "shift.create", {
        "workspace_id": draft["id"], "assignment_type_id": h.seed["type"], "location_id": added["id"],
        "service_ids": [service["id"]], "start": start, "end": end,
        "participants": [{"person_id": h.seed["people"][0], "start": start, "end": end}],
    }, revision=draft["revision"])["workspace"]

    checked = h.snapshot(draft)
    for key, row in changed.items():
        assert checked[key][row["id"]] == captured[key][row["id"]]
    assert checked["locations"][added["id"]]["name"] == added["name"]
    with transaction(h.app.state.engine) as db:
        evidence = publication_snapshot(db, db.get(m.Workspace, draft["id"]))
    for key, row in changed.items():
        assert evidence[key][row["id"]] == checked[key][row["id"]]

    preview = h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")
    [group] = preview["changes"]
    fields = {item["id"]: {field["field"]: field for field in item["fields"]} for item in group["catalogue_changes"]}
    for key, row in changed.items():
        name = fields[row["id"]]["name"]
        assert name["baseline"] == name["draft"] == captured[key][row["id"]]["name"]
        assert name["department"] == row["name"]
    refreshed = h.snapshot(h.refresh_draft_baseline(draft))
    for key, row in changed.items():
        assert refreshed[key][row["id"]]["name"] == row["name"]


@pytest.mark.parametrize("field,group", [
    ("weekend_days", "calendars"), ("operating_calendar_id", "calendars"), ("wish_settings", "score"),
])
def test_draft_department_defaults_keep_their_values_until_refresh(h, field, group):
    from .test_resources_calendars import calendar
    from .test_staff_wishes import department_settings

    value = {"weekend_days": [0, 1], "wish_settings": {"types": {"prefer_off": {"may_repeat": False}}}}
    if field == "operating_calendar_id":
        value[field] = calendar(h)["id"]
    draft = fast_workspace(h, "Captured department settings")
    before = h.snapshot(draft)["department"][field]
    changed = h.command("admin", "department.settings", {**department_settings(h), field: value[field]},
                        h.seed["department_id"], h.get("admin", "/api/me")["organisation"]["revision"])["department"][field]
    assert changed != before
    assert h.snapshot(draft)["department"][field] == before
    assert_department_drift(h, draft, group)
    assert h.snapshot(h.refresh_draft_baseline(draft))["department"][field] == changed


@pytest.mark.parametrize("edit", ["rename", "members"])
def test_omitted_calendar_group_detects_an_isolated_own_tag_edit(h, edit):
    from .test_tags import members

    service1, service2 = h.seed["services"][:2]
    tag, draft = restore_scenario(h, "omitted_calendar_tag", _build_omitted_calendar_tag)
    path = f"/api/workspaces/{draft['id']}/baseline/refresh-preview"
    assert h.get("coordinator", path)["changes"] == []
    if edit == "rename":
        h.configure("tags", {"name": "Renamed service group", "labels": ["services"]},
                    tag["id"], tag["revision"])
    else:
        members(h, tag, add=[("services", service2)], remove=[("services", service1)])
    assert_department_drift(h, draft, "calendars")


def test_legacy_captured_tag_without_owner_uses_current_ownership(h):
    from apps.api.workspace_baselines import capture_draft_baseline
    from .test_tags import members

    tag = h.configure("tags", {"name": "Legacy service group", "labels": ["services"]})["record"]
    service1, service2 = h.seed["services"][:2]
    tag = members(h, tag, add=[("services", service1)])["record"]
    policy = h.policy({"kind": "max_duties", "maximum": 5, "window": "week"}, {"service_ids": [tag["id"]]})
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Department(organisation_id=h.seed["organisation_id"], name="Separate synthetic tag department"))
    draft = fast_workspace(h, "Legacy tag comparison")
    with transaction(h.app.state.engine, write=True) as db:
        workspace = db.get(m.Workspace, draft["id"])
        payload = deepcopy(verify(latest(db, workspace.id)))
        del payload["tags"][tag["id"]]["department_id"]
        workspace.revision += 1
        capture_draft_baseline(db, workspace, workspace.created_by, payload=payload)
    path = f"/api/workspaces/{draft['id']}/baseline/refresh-preview"
    assert h.get("coordinator", path)["changes"] == []
    explained = h.get("coordinator", f"/api/workspaces/{draft['id']}/rules-explained")
    [sentence] = next(row["sentences"] for row in explained["rules"] if row["rule_id"] == policy["id"])
    assert sentence["where"] == tag["name"]
    members(h, tag, add=[("services", service2)], remove=[("services", service1)])
    assert_department_drift(h, draft, "calendars")


def test_draft_tag_members_keep_captured_services_and_follow_people(h):
    from .test_resources_calendars import calendar, update
    from .test_tags import members

    opening = calendar(h)
    tag = h.configure("tags", {"name": "Synthetic mixed tag", "labels": ["people", "services", "locations"]})["record"]
    person1, person2 = h.seed["people"][:2]
    service1, service2 = h.seed["services"][:2]
    place1, place2 = h.seed["locations"][:2]
    tag = members(h, tag, add=[("people", person1), ("services", service1), ("locations", place1)])["record"]
    draft = fast_workspace(h, "Captured service tags")
    tag = members(h, tag, add=[("people", person2)], remove=[("people", person1)])["record"]
    preview = h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")
    assert not preview["changes"]
    members(h, tag, add=[("services", service2), ("locations", place2)], remove=[("services", service1), ("locations", place1)])
    update(h, "operating_calendars", opening, definition={**opening["definition"], "week": []})
    assert h.snapshot(draft)["tags"][tag["id"]]["members"] == {
        "people": [person2], "services": [service1], "locations": [place1]}
    assert_department_drift(h, draft, "calendars")
    preview = h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")
    [group] = preview["changes"]
    assert group["keep_available"] and "calendars" not in preview["unknown_sources"]
    [tag_change] = [item for item in group["catalogue_changes"] if item["id"] == tag["id"]]
    [calendar_change] = [item for item in group["catalogue_changes"] if item["id"] == opening["id"]]
    assert calendar_change["fields"][0]["department"] == []
    fields = {field["field"]: field for field in tag_change["fields"]}
    assert set(fields) == {"members.services", "members.locations"}
    labels = {row["id"]: row["name"] for row in h.get("coordinator", "/api/catalogues")["locations"]}
    assert fields["members.locations"]["baseline"] == fields["members.locations"]["draft"] == [labels[place1]]
    assert fields["members.locations"]["department"] == [labels[place2]]
    kept = apply_preview(h, draft, preview, decisions={"calendars": "keep_draft"})["workspace"]
    with transaction(h.app.state.engine) as db:
        captured = verify(latest(db, draft["id"]))
        assert captured["tags"][tag["id"]]["members"] == {"people": [person2], "services": [service1], "locations": [place1]}
        assert captured["operating_calendars"][opening["id"]]["definition"]["week"] == opening["definition"]["week"]
    refreshed = h.refresh_draft_baseline(kept)
    assert h.snapshot(refreshed)["tags"][tag["id"]]["members"] == {
        "people": [person2], "services": [service2], "locations": [place2]}
    assert h.snapshot(refreshed)["operating_calendars"][opening["id"]]["definition"]["week"] == []


def test_draft_follows_live_rank_memberships_without_drift(h):
    rank = h.configure("categories", {"name": "Synthetic additional rank", "starts_on": "2026-01-01"})["record"]
    draft = fast_workspace(h, "Live person facts")
    person = h.seed["people"][0]
    assert not any(row["category_id"] == rank["id"] for row in h.snapshot(draft)["memberships"])
    h.command("coordinator", "membership.create", {
        "person_id": person, "category_id": rank["id"], "starts_on": "2026-10-04",
    })
    assert any(row["person_id"] == person and row["category_id"] == rank["id"]
               for row in h.snapshot(draft)["memberships"])
    assert not h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")["changes"]


def test_draft_follows_live_leave_without_drift(h):
    draft = fast_shift(h, fast_workspace(h, "Live leave"))["workspace"]
    person = h.seed["people"][0]
    assert not any(row["person_id"] == person for row in h.snapshot(draft)["availability"])
    leave = h.command("coordinator", "availability.record", {
        "person_id": person, "kind": "recorded_leave", "start": "2026-10-04T08:00:00+02:00",
        "end": "2026-10-04T12:00:00+02:00", "private_reason": "Synthetic leave",
    })["record"]
    assert leave["id"] in {row["id"] for row in h.snapshot(draft)["availability"]}
    assert not h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")["changes"]


def test_draft_follows_live_closures_without_drift(h):
    draft = fast_shift(h, fast_workspace(h, "Live place closure"))["workspace"]
    closure = h.command("coordinator", "closure.create", {
        "location_id": h.seed["locations"][0], "start": "2026-10-04T08:00:00+02:00",
        "end": "2026-10-04T12:00:00+02:00", "reason": "Synthetic maintenance closure",
    })["record"]
    assert closure["id"] in {row["id"] for row in h.snapshot(draft)["closures"]}
    validation = h.lifecycle(draft, "validate")["validation"]
    assert any(row["code"] == "LOCATION_CLOSED" for row in validation["findings"])
    assert not h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")["changes"]


@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
def test_baseline_freezes_settings_but_keeps_department_metadata_live(h):
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed["department_id"])
        department.generation_defaults = {"scoring": {"wish_debt_cap": 2, "wish_budget_points": 10}}
        department.display_settings = {"autoschedule_animation": {"mode": "off"}}
    h.command("staff", "wish.create", {"person_id": h.seed["people"][0], "kind": "prefer_off",
        "first_day": "2026-10-05", "last_day": "2026-10-05", "points": 1})
    draft = fast_workspace(h, "Captured settings and calendar")
    before = h.snapshot(draft)
    frozen = before["generation_options"]
    assert before["wishes"]
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed["department_id"])
        department.generation_defaults = {"scoring": {"wish_debt_cap": 7, "wish_budget_points": 0}}
        department.weekend_days = [0, 1]
        department.name = "Live department name"
        calendar = m.OperatingCalendar(department_id=department.id, name="Live operating calendar",
                                       starts_on=date(2026, 1, 1), definition={})
        db.add(calendar)
        db.flush()
        department.operating_calendar_id = calendar.id
        department.revision += 1
        calendar_id = calendar.id
    snapshot = h.snapshot(draft)
    assert snapshot["generation_options"] == frozen
    assert snapshot["wishes"] == before["wishes"]
    assert snapshot["fairness_strengths"] == before["fairness_strengths"]
    assert snapshot["department"]["weekend_days"] == before["department"]["weekend_days"]
    assert snapshot["department"]["operating_calendar_id"] == before["department"]["operating_calendar_id"]
    assert snapshot["department"]["name"] == "Live department name"
    # Captured generation defaults are exposed alongside the captured display settings.
    assert snapshot["department"]["generation_defaults"] == frozen
    assert snapshot["department"]["generation_defaults"]["scoring"]["wish_debt_cap"] == 2
    with transaction(h.app.state.engine) as db:
        from apps.api.serialization import record
        from apps.api.services.jobs import baseline_generation_context
        workspace = db.get(m.Workspace, draft["id"])
        assert snapshot["department"] == {**record(db.get(m.Department, workspace.department_id)),
            **{field: before["department"][field] for field in (
                "generation_defaults", "display_settings", "weekend_days", "operating_calendar_id")}}
        defaults, _ = baseline_generation_context(db, workspace)
        assert defaults.scoring.wish_debt_cap == frozen["scoring"]["wish_debt_cap"]
        assert domain_snapshot(db, workspace, operational=True)["generation_options"] == frozen
        current = domain_snapshot(db, workspace, current_scheduling=True)
        assert current["generation_options"]["scoring"]["wish_debt_cap"] == 7
        assert current["department"]["generation_defaults"] == current["generation_options"]
        assert current["department"]["weekend_days"] == [0, 1]
        assert current["department"]["operating_calendar_id"] == calendar_id
        goals = domain_snapshot(db, workspace, current_goals=True)
        assert goals["department"]["generation_defaults"] == goals["generation_options"] == frozen
        assert goals["fairness_strengths"] == snapshot["fairness_strengths"]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Workspace, draft["id"]).status = "submitted"
    assert h.snapshot(draft)["department"]["generation_defaults"] == frozen


@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
def test_legacy_draft_settings_follow_live_department(h):
    with transaction(h.app.state.engine, write=True) as db:
        actor_id = db.scalar(select(m.Identity.id).limit(1))
        workspace = m.Workspace(created_by=actor_id, last_edited_by=actor_id, department_id=h.seed["department_id"],
            name="Legacy settings control",
            starts_on=date(2026, 10, 4), ends_on=date(2026, 10, 11), status="draft")
        db.add(workspace)
        db.flush()
        draft = {"id": workspace.id}
        db.get(m.Department, h.seed["department_id"]).generation_defaults = {"scoring": {"wish_debt_cap": 7}}
    options = h.snapshot(draft)["generation_options"]
    assert options["scoring"]["wish_debt_cap"] == 7
    assert h.get("coordinator", f"/api/jobs?workspace_id={draft['id']}")["generation_defaults"] == options
    with transaction(h.app.state.engine) as db:
        assert domain_snapshot(db, db.get(m.Workspace, draft["id"]), current_goals=True)["generation_options"] == options


@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
def test_calendar_setting_changes_only_drift_the_calendars_group(h):
    draft = fast_workspace(h, "Calendar settings drift")
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed["department_id"])
        department.weekend_days = [0, 1]
        department.revision += 1
        workspace = db.get(m.Workspace, draft["id"])
        baseline = latest(db, workspace.id)
        current = snapshot_inputs(db, db.get(m.Organisation, h.seed["organisation_id"]))
        _, changes, _, _ = _diff(baseline, workspace, current)
        assert {item["source"] for item in changes} == {"calendars"}


@pytest.mark.parametrize("custom", [False, True], ids=["captured", "omitted"])
def test_calendar_setting_drift_ignores_sibling_department(h, custom):
    with transaction(h.app.state.engine, write=True) as db:
        sibling = m.Department(organisation_id=h.seed["organisation_id"], name="Separate synthetic department")
        db.add(sibling)
        db.flush()
        sibling_id = sibling.id

    draft = h.command("coordinator", "workspace.create", {
        "name": "Scoped calendar comparison", "starts_on": "2026-10-04", "ends_on": "2026-10-11",
        **({"baseline": {"mode": "custom", "sources": ["display"]}} if custom else {}),
    }, hydrate_validation=False)["workspace"]
    path = f"/api/workspaces/{draft['id']}/baseline/refresh-preview"
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, sibling_id).weekend_days = [0, 1]
    preview = h.get("coordinator", path)
    assert preview["changes"] == []
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.OperatingCalendar(department_id=sibling_id, name="Separate synthetic opening",
            starts_on=date(2026, 1, 1), definition={"timezone": "UTC", "week": [], "overrides": []}))
    after = h.get("coordinator", path)
    assert after["changes"] == []
    assert after["comparison_hash"] == preview["comparison_hash"]

    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed["department_id"]).weekend_days = [2, 3]
    assert_department_drift(h, draft, "calendars")


def test_rules_change_says_whether_a_mandatory_rule_is_in_it(h):
    # Issue 1030: a rules change on advisory rules only is not called mandatory; one with a mandatory rule is.
    advisory = h.policy({"kind": "max_hours", "hours": 80, "window": "week"}, severity="advisory")
    mandatory = h.policy({"kind": "max_hours", "hours": 70, "window": "week"})
    draft = fast_workspace(h, "Advisory conflict label")

    def change(policy_id):
        with transaction(h.app.state.engine, write=True) as db:
            row = db.get(m.Policy, policy_id)
            row.definition = {**row.definition, "scope": {"person_ids": ["label-change"]}}
            row.revision += 1
            db.flush()
            workspace = db.get(m.Workspace, draft["id"])
            current = snapshot_inputs(db, db.get(m.Organisation, h.seed["organisation_id"]))
            _, changes, _, _ = _diff(latest(db, workspace.id), workspace, current)
        return next(item for item in changes if item["source"] == "rules")

    assert change(advisory["id"])["mandatory"] is False
    assert change(mandatory["id"])["mandatory"] is True


def test_rules_change_label_reads_catalogue_strengths_safety_and_other_rule_inputs():
    from apps.api.workspace_baselines import _changes_mandatory_rule

    def catalogue(level, catalogue_id="fair_share"):
        line = {"id": "line", "numbers": {"apply": {"value": None, "level": level}}}
        return {"id": "rule", "definition": {"severity": "mandatory", "rule": {"kind": "catalogue", "id": catalogue_id,
                                                                               "settings": {}, "lines": [line]}}}

    def legacy(kind, severity):
        return {"id": "rule", "definition": {"severity": severity, "rule": {"kind": kind}}}

    def changed(before, after, **extra):
        return _changes_mandatory_rule({"policies": [before]}, {"policies": [after], **extra}, {"policies": [before]})

    medium = catalogue("medium")
    assert changed(medium, {**medium, "revision": 2}) is False
    assert changed(medium, catalogue("mandatory")) is True
    assert changed(medium, catalogue(None)) is True  # an inherited strength is not known to be advisory
    advisory = legacy("max_hours", "advisory")
    assert changed(advisory, {**advisory, "revision": 2}) is False
    assert changed(advisory, legacy("max_hours", "mandatory")) is True
    assert changed(advisory, legacy("restriction", "advisory")) is True  # a safety kind binds whatever it stores
    # Other captured rules input changes are treated as mandatory. Live changes do not cause drift.
    assert changed(advisory, advisory, policy_seed_lines=[{"id": "new seed"}]) is True
    assert changed(advisory, advisory, type_lead_ownership={"type": "lead"}) is False
    exception = {"id": "exception", "policy_id": "rule"}
    assert changed(advisory, advisory, exceptions=[exception]) is False
    safety = legacy("restriction", "mandatory")
    assert changed(safety, safety, exceptions=[exception]) is True


def test_department_frozen_fields_and_live_complement_are_exhaustive():
    from apps.api import workspace_baselines as baselines
    frozen = set().union(*baselines.DEPARTMENT_SETTING_FIELDS.values())
    fields = set(m.Department.__mapper__.column_attrs.keys())
    assert frozen <= fields

    def assert_partition(columns):
        row = {field: "live:" + field for field in columns}
        captured = {field: "captured:" + field for field in columns}
        owned = baselines.frozen_department_settings({"departments": {"department": captured}}, "department")
        live = baselines.live_department_settings(row)
        assert set(owned) == frozen
        assert not set(owned) & set(live)
        assert set(owned) | set(live) == columns
        assert {**owned, **live} == {field: ("captured:" if field in frozen else "live:") + field
                                   for field in columns}

    assert_partition(fields)
    assert baselines.live_department_settings({"future_department_setting": "unclassified"}) == {}


@pytest.mark.parametrize("field,groups", [
    ("generation_defaults", {"score", "auto"}), ("display_settings", {"display"}), ("wish_settings", {"score"}),
    ("weekend_days", {"calendars"}), ("operating_calendar_id", {"calendars"}),
])
def test_department_setting_drift_is_limited_to_its_groups(field, groups):
    from apps.api.workspace_baselines import DEPARTMENT_SETTING_FIELDS, _drift_group_hash
    before = {"departments": {"department": {"generation_defaults": {}, "display_settings": {}}}}
    after = deepcopy(before)
    after["departments"]["department"][field] = {"changed": True}
    assert {source for source in DEPARTMENT_SETTING_FIELDS
            if _drift_group_hash(before, source) != _drift_group_hash(after, source)} == groups


@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
def test_refresh_keeps_only_the_chosen_department_setting_group(h):
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed["department_id"])
        department.display_settings = {"autoschedule_animation": {"mode": "off"}}
    draft = fast_workspace(h, "Independent setting refresh")
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed["department_id"])
        department.generation_defaults = {"scoring": {"wish_debt_cap": 7}}
        department.display_settings = {"autoschedule_animation": {"mode": "fly"}}
        department.weekend_days = [0, 1]
        department.revision += 1
    preview = h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")
    refreshed = h.command("coordinator", "workspace.baseline.refresh.apply", {
        "expected_baseline_hash": draft["snapshot_hash"], "expected_comparison_hash": preview["comparison_hash"],
        "decisions": {"display": "keep_draft"},
        "reason": "Keep captured animation and accept changed score settings",
    }, draft["id"], draft["revision"])
    snapshot = h.snapshot(refreshed["workspace"])
    assert snapshot["generation_options"]["scoring"]["wish_debt_cap"] == 7
    assert snapshot["departments"][h.seed["department_id"]]["display_settings"]["autoschedule_animation"]["mode"] == "off"
    assert snapshot["department"]["weekend_days"] == [0, 1]
    after = h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/refresh-preview")
    assert refreshed["revision"] == after["revision"] and refreshed["baseline"] == after["baseline"]
    assert [(row["source"], row["status"]) for row in after["changes"]] == [("display", "department")]


@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
def test_deferred_generation_keeps_frozen_display_and_score_settings(h):
    from apps.worker.main import claim_job, prepare_deferred_generation
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed["department_id"])
        department.generation_defaults = {"scoring": {"wish_debt_cap": 2}}
        department.display_settings = {"autoschedule_animation": {"mode": "off"}}
    draft = fast_shift(h, fast_workspace(h, "Frozen run settings"), people=[])["workspace"]
    weekend_days = h.snapshot(draft)["department"]["weekend_days"]
    job = h.command("coordinator", "job.create", {"workspace_id": draft["id"], "kind": "generation"},
                    revision=draft["revision"])["job"]
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed["department_id"])
        department.generation_defaults = {"scoring": {"wish_debt_cap": 7}}
        department.display_settings = {"autoschedule_animation": {"mode": "fly"}}
        department.weekend_days = [0, 1]
        department.revision += 1
        claim = claim_job(db)
    prepare_deferred_generation(h.app.state.engine, claim, h.settings)
    with transaction(h.app.state.engine) as db:
        snapshot = db.get(m.Job, job["id"]).input_snapshot
        assert snapshot["autoschedule_animation"]["mode"] == "off"
        assert snapshot["generation_options"]["scoring"]["wish_debt_cap"] == 2
        assert snapshot["generation_defaults"]["scoring"]["wish_debt_cap"] == 2
        assert GenerationOptions.model_validate(snapshot["department"]["generation_defaults"]).model_dump(mode="json") == snapshot["generation_options"]
        assert snapshot["department"]["weekend_days"] == weekend_days


def test_capture_writes_row_level_manifest_evidence(h):
    """A captured baseline has a deterministic, pagable dependency index."""
    from apps.api.auth import Actor
    from apps.api.baseline_manifest import dependencies_page

    workspace = fast_workspace(h, "Manifest evidence")
    with transaction(h.app.state.engine) as db:
        baseline = db.scalar(select(m.WorkspaceBaseline).where(
            m.WorkspaceBaseline.workspace_id == workspace["id"]))
        manifest = db.scalar(select(m.WorkspaceBaselineManifest).where(
            m.WorkspaceBaselineManifest.baseline_id == baseline.id))
        assert manifest is not None
        assert manifest.workspace_id == workspace["id"]
        assert manifest.dependency_count > 0
        assert len(manifest.manifest_hash) == 64
        coordinator = Actor(h.seed["identities"]["coordinator"], h.seed["department_id"], h.seed["organisation_id"],
                            "Synthetic coordinator", frozenset({"coordinator"}), None, "synthetic")
        first = dependencies_page(db, coordinator, baseline.id, limit=1)
        assert first["total"] == manifest.dependency_count
        assert first["items"]
        assert first["has_more"] == (manifest.dependency_count > 1)
