"""Personal facts retain department authority, provenance, revisions and published inputs."""
import uuid
import copy
from datetime import date

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.snapshots import domain_snapshot
from apps.api.auth import authenticate
from apps.api.errors import Problem
from apps.api.services import scheduling_facts
from apps.worker.main import process_one
from packages.contracts import schemas as s
from packages.domain.conditions import active_rules
from tests.governance_support import identity


def workload(h, maximum=2, **more):
    return {"kind": "workload", "person_id": h.seed["people"][0], "catalogue_id": "workload_limit",
            "line": {"id": str(uuid.uuid4()), "measure": "duties", "period": {"kind": "calendar_week"},
                     "numbers": {"max": {"value": maximum, "level": "mandatory"}}},
            "reason": "Synthetic personal workload amount", **more}


def decide(h, row, action="activate", role="approver", status=200):
    family = "person.overtime" if row["kind"] == "overtime_offer" else "calendar.protection" if row["kind"] == "protected_time" else "person.workload"
    return h.command(role, family + "." + action, {"reason": "Synthetic independent decision"},
                     row["id"], row["revision"], status=status)


def replace(h, row, maximum):
    value = workload(h, maximum, replaces_id=row["id"], expected_revision=row["revision"])
    value["line"]["id"] = row["data"]["line"]["id"]
    return h.command("coordinator", "person.workload.propose", value)["fact"]


@pytest.mark.parametrize('cap', [-1, 1.5, True, "2", s.QUOTA_AMOUNT_MAX + 1, 0, 2])
def test_overtime_cap_contract_accepts_only_whole_nonnegative_counts_with_dates(cap):
    value = {"kind": "overtime_offer", "catalogue_id": "overtime_offers", "person_id": str(uuid.uuid4()),
             "line": {"id": str(uuid.uuid4()), "starts_on": "2026-10-04", "ends_on": "2026-10-11",
                      "numbers": {"apply": {"level": "medium"}}},
             "reason": "Synthetic overtime proposal", "overtime_duty_cap": cap}
    from pydantic import ValidationError

    if type(cap) is not int or not 0 <= cap <= s.QUOTA_AMOUNT_MAX:
        with pytest.raises(ValidationError, match="overtime_duty_cap"):
            s.SchedulingFactInput.model_validate(value)
        return
    assert s.SchedulingFactInput.model_validate(value).overtime_duty_cap == cap
    del value["line"]["ends_on"]
    with pytest.raises(ValidationError, match="needs a start date and a last day"):
        s.SchedulingFactInput.model_validate(value)


def test_overtime_cap_uses_only_an_approved_fact_and_can_be_cleared(h):
    from packages.domain.quotas import applicable_policies

    person = h.seed["people"][0]
    payload = {"kind": "overtime_offer", "catalogue_id": "overtime_offers", "person_id": person,
               "line": {"id": str(uuid.uuid4()), "starts_on": "2026-10-04", "ends_on": "2026-10-11",
                        "numbers": {"apply": {"level": "medium"}}},
               "reason": "Synthetic overtime proposal", "overtime_duty_cap": 0}
    draft = h.workspace()

    def caps():
        return [r for r in applicable_policies(h.snapshot(draft)) if r.get("_overtime_cap_fact_id")]

    pending = h.command("coordinator", "person.overtime.propose", payload)["fact"]
    item = h.get("approver", "/api/requests/all?id=" + pending["id"])["item"]
    assert item["overtime_duty_cap"] == 0 and item["can_decide"]
    assert caps() == []
    approved = decide(h, pending)["fact"]
    [cap] = caps()
    assert cap["_overtime_cap_fact_id"] == approved["id"]
    assert cap["definition"]["severity"] == "mandatory"
    assert cap["definition"]["scope"]["person_ids"] == [person]
    assert cap["definition"]["rule"]["amount"] == 0

    replacement = {**payload, "replaces_id": approved["id"], "expected_revision": approved["revision"]}
    del replacement["overtime_duty_cap"]
    preserved = h.command("coordinator", "person.overtime.propose", replacement)["fact"]
    assert preserved["data"]["overtime_duty_cap"] == 0
    decide(h, preserved, action="undo", role="coordinator")

    removed = h.command("coordinator", "person.overtime.propose", {**replacement, "overtime_duty_cap": None})["fact"]
    assert "overtime_duty_cap" not in removed["data"]
    assert len(caps()) == 1
    decide(h, removed)
    assert caps() == []


def test_fact_waits_for_independent_decision_then_undo_restores_predecessor(h):
    w = h.workspace()
    payload = workload(h)
    row = h.command("coordinator", "person.workload.propose", payload, key="one-personal-proposal")["fact"]
    again = h.command("coordinator", "person.workload.propose", payload, key="one-personal-proposal")["fact"]
    assert again == row
    with transaction(h.app.state.engine) as db:
        assert domain_snapshot(db, db.get(m.Workspace, w["id"]))["scheduling_facts"] == []
    h.command("coordinator", "person.workload.activate", {"reason": "Wrong authority"}, row["id"], row["revision"], status=403)
    row = decide(h, row)["fact"]
    own = h.get("staff", f"/api/people/{row['person_id']}/scheduling-facts")
    assert [r["id"] for r in own["active"]] == [row["id"]]
    assert own["active"][0]["data"]["line"]["measure"] == "duties"
    assert own["active"][0]["data"]["line"]["period"] == {"kind": "calendar_week"}
    with transaction(h.app.state.engine) as db:
        assert "measure" not in db.get(m.SchedulingFact, row["id"]).data["line"]
    assert any(r["policy_id"] == row["id"] and r["definition"]["rule"].get("maximum") == 2 for r in own["effective"])
    newer = replace(h, row, 4)
    newer = decide(h, newer)["fact"]
    decide(h, {**row, "revision": row["revision"] + 1}, "undo", status=409)
    decide(h, newer, "undo")
    own = h.get("coordinator", f"/api/people/{row['person_id']}/scheduling-facts")
    assert [r["id"] for r in own["active"]] == [row["id"]]
    assert {r["id"] for r in own["history"]} == {newer["id"]}
    with transaction(h.app.state.engine) as db:
        assert len(list(db.scalars(select(m.DefinitionHistory).where(m.DefinitionHistory.kind == "scheduling_fact")))) == 7
        assert db.scalar(select(m.AuditEvent.id).where(m.AuditEvent.action == "person.workload.activate"))


@pytest.mark.parametrize("role", s.ROLE_NAMES)
def test_person_fact_permissions_follow_authoritative_roles(h, role):
    if role not in h.seed["identities"]:
        identity(h, role, [role])
    payload = workload(h)
    h.command(role, "person.workload.propose", payload, status=200 if role in ("coordinator", "admin") else 403)
    readers = {"admin", "coordinator", "approver", "programme_lead", "auditor", "staff"}
    h.get(role, f"/api/people/{payload['person_id']}/scheduling-facts", status=200 if role in readers else 403)
    if role == "staff":
        h.get(role, f"/api/people/{h.seed['people'][1]}/scheduling-facts", status=403)


def test_alternate_account_for_proposer_cannot_activate(h):
    person = h.seed["people"][0]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Identity, h.seed["identities"]["coordinator"]).person_id = person
    identity(h, "alternate_approver", ["approver"], person=person)
    row = h.command("coordinator", "person.workload.propose", workload(h))["fact"]
    assert decide(h, row, role="alternate_approver", status=403)["error"]["code"] == "SELF_APPROVAL"


def test_stale_replacements_and_duplicate_proposals_do_not_change_active_fact(h):
    row = decide(h, h.command("coordinator", "person.workload.propose", workload(h))["fact"])["fact"]
    newer = replace(h, row, 4)
    value = workload(h, 7, replaces_id=row["id"], expected_revision=row["revision"])
    value["line"]["id"] = row["data"]["line"]["id"]
    h.command("coordinator", "person.workload.propose", value, status=409)
    decide(h, row, "retire")
    assert decide(h, newer, status=409)["error"]["code"] == "STALE_REVISION"
    decide(h, newer, "decline")
    own = h.get("coordinator", f"/api/people/{row['person_id']}/scheduling-facts")
    assert own["active"] == own["proposed"] == []


def test_unreviewed_people_update_and_binding_injection_are_rejected(h):
    person = h.configure("people", {"display_name": "Synthetic personal record"})["record"]
    h.command("coordinator", "catalogue.update", {"catalogue": "people",
        "value": {"display_name": person["display_name"], "workload_facts": []}, "reason": "Attempted unsafe direct write"},
        person["id"], person["revision"], status=422)
    value = workload(h)
    value["line"]["source_bindings"] = {"max": {"policy_id": str(uuid.uuid4()), "revision": 1,
        "number_key": "max", "primitive_kind": "max_duties", "precedence_partition": "forged"}}
    h.command("coordinator", "person.workload.propose", value, status=422)
    value = workload(h)
    value["line"]["source_default"] = workload(h, 7)["line"]
    h.command("coordinator", "person.workload.propose", value, status=422)


def test_overtime_offer_keeps_pattern_and_authority(h):
    payload = {"kind": "overtime_offer", "person_id": h.seed["people"][0], "catalogue_id": "overtime_offers",
        "line": {"id": str(uuid.uuid4()), "weekdays": [0, 2], "start_time": "17:00", "end_time": "21:00",
                 "where": {"match": "all", "conditions": [{"field": "assignment_type_ids", "op": "any", "values": [h.seed["type"]]}]},
                 "numbers": {"apply": {"value": None, "level": "medium"}}},
        "reason": "Synthetic day and duty overtime offer"}
    h.command("staff", "person.overtime.propose", payload, status=403)
    row = h.command("coordinator", "person.overtime.propose", payload)["fact"]
    row = decide(h, row)["fact"]
    assert row["data"]["line"]["weekdays"] == [0, 2]
    assert row["data"]["line"]["where"] == payload["line"]["where"]
    assert row["data"]["catalogue_version"] == 1
    newer = {**payload, "on": False, "replaces_id": row["id"], "expected_revision": row["revision"]}
    row = decide(h, h.command("coordinator", "person.overtime.propose", newer)["fact"])["fact"]
    assert row["on"] is False and row["status"] == "active"


def test_calendar_description_cannot_change_protection_scope(h):
    programme = h.configure("programmes", {"name": "Synthetic teaching programme", "starts_on": "2026-01-01"})["record"]
    value = {"programme_id": programme["id"], "name": "Synthetic teaching block", "kind": "academic_block",
             "starts_on": "2026-10-04", "ends_on": "2026-10-11"}
    entry = h.configure("programme_calendar_entries", value)["record"]
    payload = {"kind": "protected_time", "calendar_entry_id": entry["id"], "catalogue_id": "protected_time",
        "line": {"id": str(uuid.uuid4()), "weekdays": [1], "start_time": "09:00", "end_time": "11:00",
                 "starts_on": value["starts_on"], "ends_on": value["ends_on"], "numbers": {"apply": {"value": None, "level": "mandatory"}}},
        "reason": "Synthetic exact academic protection"}
    row = decide(h, h.command("coordinator", "calendar.protection.propose", payload)["fact"])["fact"]
    h.get("staff", f"/api/programme-calendar-entries/{entry['id']}/protections", status=403)
    assert [r["id"] for r in h.get("auditor", f"/api/programme-calendar-entries/{entry['id']}/protections")["protections"]] == [row["id"]]
    entry = h.command("coordinator", "catalogue.update", {"catalogue": "programme_calendar_entries", "value": {**value, "name": "Updated label"},
        "reason": "Descriptive label correction"}, entry["id"], entry["revision"])["record"]
    h.command("coordinator", "catalogue.update", {"catalogue": "programme_calendar_entries", "value": {**value, "ends_on": "2026-10-12"},
        "reason": "Unreviewed clinical change"}, entry["id"], entry["revision"], status=409)
    assert row["data"]["programme_id"] == programme["id"]


def test_published_snapshot_keeps_fact_version_approved_at_publication(h):
    original = decide(h, h.command("coordinator", "person.workload.propose", workload(h, 9))["fact"])["fact"]
    w = h.publish(h.shift(h.workspace())["workspace"])["workspace"]
    decide(h, replace(h, original, 1))
    with transaction(h.app.state.engine) as db:
        data = domain_snapshot(db, db.get(m.Workspace, w["id"]))
        assert [r["id"] for r in data["scheduling_facts"] if r["status"] == "active"] == [original["id"]]


def test_other_department_fact_is_never_read_or_decided(h):
    row = h.command("coordinator", "person.workload.propose", workload(h))["fact"]
    with transaction(h.app.state.engine, write=True) as db:
        department = m.Department(organisation_id=h.seed["organisation_id"], name="Other synthetic department")
        db.add(department)
        db.flush()
        db.get(m.SchedulingFact, row["id"]).department_id = department.id
    h.command("approver", "person.workload.activate", {"reason": "Wrong department"}, row["id"], row["revision"], status=404)
    own = h.get("coordinator", f"/api/people/{row['person_id']}/scheduling-facts")
    assert own["active"] == own["proposed"] == own["history"] == []


def activate_checked(h, row, job_id=None, *, kind='person.workload.activate'):
    client = h.client("approver")
    with transaction(h.app.state.engine, write=True) as db:
        actor = authenticate(db, client.cookies["rota_session"], client.cookies["rota_csrf"], write=True)
        return scheduling_facts.command(db, actor, s.Command(kind=kind, target_id=row["id"],
            expected_revision=row["revision"], payload={"reason": "Independent contextual personal review",
                "check_job_ids": [job_id] if job_id else []}), require_checks=True)


def test_native_fact_requires_exact_context_receipt_without_changing_inputs(h):
    w = h.shift(h.workspace())["workspace"]
    row = h.command("coordinator", "person.workload.propose", workload(h, 2))["fact"]
    before = h.snapshot(w)
    with pytest.raises(Problem) as error:
        activate_checked(h, row)
    assert error.value.code == "RULE_CHECK_REQUIRED"
    job = h.command("approver", "job.create", {"workspace_id": w["id"], "kind": "feasibility",
        "fact_changes": [{"fact_id": row["id"], "expected_revision": row["revision"]}]}, revision=w["revision"])["job"]
    assert process_one(h.app.state.engine)
    checked = h.get("approver", "/api/jobs/" + job["id"])["job"]
    assert checked["result"]["full_feasibility_established"], checked["result"]
    assert checked["result"]["bindings"][0]["fact_id"] == row["id"]
    assert h.snapshot(w) == before
    assert activate_checked(h, row, job["id"])["fact"]["status"] == "active"


@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
def test_native_fact_checked_activation_api_accepts_non_orm_policy_adapter(h):
    """The checked HTTP activation path must project its lightweight policy adapter without ORM inspection."""
    from dataclasses import replace
    from apps.api.main import create_app

    h.settings = replace(h.settings, generation_engine="cp_sat")
    h.app = create_app(h.settings, engine=h.app.state.engine)
    w = h.shift(h.workspace("Checked personal fact API"))["workspace"]
    row = h.command("coordinator", "person.workload.propose", workload(h, 2))["fact"]
    job = h.command("approver", "job.create", {"workspace_id": w["id"], "kind": "feasibility",
        "fact_changes": [{"fact_id": row["id"], "expected_revision": row["revision"]}]}, revision=w["revision"])["job"]
    assert process_one(h.app.state.engine)
    checked = h.get("approver", "/api/jobs/" + job["id"])["job"]
    activated = h.command("approver", "person.workload.activate", {"reason": "Independent checked API review",
        "check_job_ids": [checked["id"]]}, row["id"], row["revision"])
    assert activated["fact"]["status"] == "active"


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('proposed_solver_status', ['INFEASIBLE', 'UNKNOWN'])
def test_infeasible_rota_fact_review_returns_new_mandatory_findings(h, monkeypatch, proposed_solver_status):
    from dataclasses import replace
    from apps.api.main import create_app
    from packages.domain import feasibility

    h.settings = replace(h.settings, generation_engine='cp_sat')
    h.app = create_app(h.settings, engine=h.app.state.engine)
    duty_type = h.configure('assignment_types', {'name': 'Existing staffing shortage', 'starts_on': '2026-01-01',
        'definition': {'requirements': [{'minimum': 20, 'maximum': 20}]}})['record']
    workspace = h.shift(h.workspace(), typ=duty_type['id'], people=[])['workspace']
    assigned = h.shift(workspace, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00')
    workspace = assigned['workspace']
    fact = h.command('coordinator', 'calendar.protection.propose', {
        'kind': 'protected_time', 'catalogue_id': 'protected_time', 'person_id': h.seed['people'][0],
        'line': {'id': str(uuid.uuid4()), 'numbers': {'apply': {'value': None, 'level': 'mandatory'}}},
        'reason': 'Synthetic protection for an assigned person',
    })['fact']

    if proposed_solver_status == 'UNKNOWN':
        generate = feasibility.generate

        def proposed_timeout(data, *args, **kwargs):
            if any(row['id'] == fact['id'] for row in data['scheduling_facts']):
                return {'status': 'unknown_time_limit', 'solver_status': 'UNKNOWN'}
            return generate(data, *args, **kwargs)

        monkeypatch.setattr(feasibility, 'generate', proposed_timeout)

    before = h.snapshot(workspace)
    job = h.command('approver', 'job.create', {'workspace_id': workspace['id'], 'kind': 'feasibility',
        'fact_changes': [{'fact_id': fact['id'], 'expected_revision': fact['revision']}]},
        revision=workspace['revision'])['job']
    assert process_one(h.app.state.engine)
    checked = h.get('approver', '/api/jobs/' + job['id'])['job']
    assert checked['status'] == 'succeeded' and not checked['check_stale']
    result = checked['result']
    assert result['saved_assignments_compared'] is True
    assert 'findings' not in result['checks']['baseline'] and 'findings' not in result['checks']['proposed']
    with transaction(h.app.state.engine) as db:
        stored_job = db.get(m.Job, job['id'])
        assert (stored_job.result_summary or {}).get('result', {}).get('saved_assignments_compared') is True
    assert result['checks']['baseline']['solver_status'] == 'INFEASIBLE'
    assert result['checks']['proposed']['solver_status'] == proposed_solver_status
    assert result['pre_existing_conflict'] and not result['newly_introduced_contradiction']
    assert not result['full_feasibility_established'] and not result['comparison_complete'] and not result['no_new_problems']
    findings = result['new_or_worse_findings']
    assert {(f['code'], f['severity'], f['change'], f['shift_id']) for f in findings} == {
        ('RESTRICTION', 'error', 'new', assigned['shift_id']),
        ('COVERAGE_GAP', 'error', 'new', assigned['shift_id']),
    }
    restriction = next(f for f in findings if f['code'] == 'RESTRICTION')
    assert restriction['rule_id'] == fact['id'] and restriction['person_id'] == fact['person_id']

    decision = {'reason': 'Independent review of the unresolved rota', 'check_job_ids': [job['id']]}
    refused = h.command('approver', 'calendar.protection.activate', decision, fact['id'], fact['revision'], status=409)['error']
    assert refused['code'] == 'RULE_CHECK_UNRESOLVED'
    assert refused['details']['findings'] == [{key: finding[key] for key in
        ('code', 'key', 'rule_id', 'shift_id', 'person_id', 'severity') if key in finding} for finding in findings]
    assert h.snapshot(workspace) == before
    approval = h.command('approver', 'calendar.protection.activate', {**decision, 'acknowledge_unresolved': True},
        fact['id'], fact['revision'])
    assert approval['fact']['status'] == 'active'
    assert approval['context_check_evidence'] == [{'workspace_id': workspace['id'], 'check_job_id': job['id'],
        'full_feasibility_established': False}]

    # A second proposed fact for an unassigned person produces an authoritative empty saved-assignment
    # comparison on the same unresolved rota, still surviving default detail projection without findings arrays.
    unassigned_fact = h.command('coordinator', 'calendar.protection.propose', {
        'kind': 'protected_time', 'catalogue_id': 'protected_time', 'person_id': h.seed['people'][1],
        'line': {'id': str(uuid.uuid4()), 'numbers': {'apply': {'value': None, 'level': 'mandatory'}}},
        'reason': 'Synthetic protection for an unassigned person on an infeasible rota',
    })['fact']
    if proposed_solver_status == 'UNKNOWN':
        def proposed_timeout_unassigned(data, *args, **kwargs):
            if any(row['id'] == unassigned_fact['id'] for row in data['scheduling_facts']):
                return {'status': 'unknown_time_limit', 'solver_status': 'UNKNOWN'}
            return generate(data, *args, **kwargs)
        monkeypatch.setattr(feasibility, 'generate', proposed_timeout_unassigned)
    zero_job = h.command('approver', 'job.create', {'workspace_id': workspace['id'], 'kind': 'feasibility',
        'fact_changes': [{'fact_id': unassigned_fact['id'], 'expected_revision': unassigned_fact['revision']}]},
        revision=workspace['revision'])['job']
    assert process_one(h.app.state.engine)
    zero_checked = h.get('approver', '/api/jobs/' + zero_job['id'])['job']
    zero_result = zero_checked['result']
    assert zero_result['saved_assignments_compared'] is True
    assert zero_result['new_or_worse_findings'] == []
    assert 'findings' not in zero_result['checks']['baseline'] and 'findings' not in zero_result['checks']['proposed']
    assert zero_result['checks']['proposed']['solver_status'] == proposed_solver_status
    assert not zero_result['full_feasibility_established'] and not zero_result['comparison_complete'] and not zero_result['no_new_problems']
    zero_refused = h.command('approver', 'calendar.protection.activate', {
        'reason': 'Independent review of unresolved rota with zero saved findings',
        'check_job_ids': [zero_job['id']],
    }, unassigned_fact['id'], unassigned_fact['revision'], status=409)['error']
    assert zero_refused['code'] == 'RULE_CHECK_UNRESOLVED'


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_infeasible_rota_fact_review_keeps_distinct_mandatory_findings_across_sessions(h):
    from dataclasses import replace
    from apps.api.main import create_app

    h.settings = replace(h.settings, generation_engine='cp_sat')
    h.app = create_app(h.settings, engine=h.app.state.engine)
    duty_type = h.configure('assignment_types', {'name': 'Existing staffing shortage', 'starts_on': '2026-01-01',
        'definition': {'requirements': [{'minimum': 20, 'maximum': 20}]}})['record']
    workspace = h.shift(h.workspace(), typ=duty_type['id'], people=[])['workspace']
    first = h.shift(workspace, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00')
    second = h.shift(first['workspace'], start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00')
    workspace = second['workspace']

    protection = h.command('coordinator', 'calendar.protection.propose', {
        'kind': 'protected_time', 'catalogue_id': 'protected_time', 'person_id': h.seed['people'][0],
        'line': {'id': str(uuid.uuid4()), 'numbers': {'apply': {'value': None, 'level': 'mandatory'}}},
        'reason': 'Synthetic protection across two assigned sessions',
    })['fact']
    job = h.command('approver', 'job.create', {'workspace_id': workspace['id'], 'kind': 'feasibility',
        'fact_changes': [{'fact_id': protection['id'], 'expected_revision': protection['revision']}]},
        revision=workspace['revision'])['job']
    assert process_one(h.app.state.engine)
    findings = h.get('approver', '/api/jobs/' + job['id'])['job']['result']['new_or_worse_findings']
    assert {(f['code'], f['severity'], f['change'], f['shift_id']) for f in findings} == {
        ('RESTRICTION', 'error', 'new', first['shift_id']),
        ('COVERAGE_GAP', 'error', 'new', first['shift_id']),
        ('RESTRICTION', 'error', 'new', second['shift_id']),
        ('COVERAGE_GAP', 'error', 'new', second['shift_id']),
    }

    quota = h.command('coordinator', 'person.workload.propose', workload(h, 1, person_id=h.seed['people'][0]))['fact']
    quota_job = h.command('approver', 'job.create', {'workspace_id': workspace['id'], 'kind': 'feasibility',
        'fact_changes': [{'fact_id': quota['id'], 'expected_revision': quota['revision']}]},
        revision=workspace['revision'])['job']
    assert process_one(h.app.state.engine)
    quota_findings = h.get('approver', '/api/jobs/' + quota_job['id'])['job']['result']['new_or_worse_findings']
    assert any(f['code'] == 'MAX_DUTIES' and f['severity'] == 'error' and f['change'] == 'new'
               and f['person_id'] == h.seed['people'][0] for f in quota_findings)


def test_fact_feasibility_check_handles_missing_shifts_and_locks_published_copy(monkeypatch):
    import copy
    from packages.domain import feasibility

    monkeypatch.setattr(feasibility, 'generate', lambda data, *a, **kw: {
        'status': 'requirements_conflict', 'solver_status': 'INFEASIBLE', 'diagnostics': []})

    minimal = {
        'check_seconds': 5,
        'fingerprint': 'synthetic-fp',
        'bindings': [{'policy_id': 'fact-1', 'fact_id': 'fact-1', 'temporary_change': False}],
        'baseline': {'workspace': {'status': 'draft'}, 'policies': []},
        'proposed': {'workspace': {'status': 'draft'}, 'policies': []},
    }
    minimal_before = copy.deepcopy(minimal)
    missing_shifts_result = feasibility.check(minimal)
    assert missing_shifts_result['new_or_worse_findings'] == []
    assert missing_shifts_result['saved_assignments_compared'] is False
    assert 'findings' not in missing_shifts_result['checks']['baseline']
    assert 'findings' not in missing_shifts_result['checks']['proposed']
    assert minimal == minimal_before

    seen = []
    def fake_evaluate(data):
        seen.append([s.get('locked') for s in data['shifts']])
        return {'findings': []}

    monkeypatch.setattr(feasibility, 'evaluate', fake_evaluate)
    published = {
        'check_seconds': 5,
        'fingerprint': 'synthetic-fp',
        'bindings': [{'policy_id': 'fact-1', 'fact_id': 'fact-1', 'temporary_change': False}],
        'baseline': {'workspace': {'status': 'published'}, 'policies': [], 'shifts': [{'id': 's1', 'locked': False}]},
        'proposed': {'workspace': {'status': 'published'}, 'policies': [], 'shifts': [{'id': 's1', 'locked': False}]},
    }
    published_before = copy.deepcopy(published)
    published_result = feasibility.check(published)
    assert seen == [[True], [True]]
    assert published == published_before
    assert published_result['saved_assignments_compared'] is True
    assert published_result['checks']['baseline']['findings'] == []
    assert published_result['checks']['proposed']['findings'] == []


@pytest.mark.parametrize('changed_before_check', [False, True])
def test_proposed_protection_checks_current_scope_and_binds_selector_currency(h, changed_before_check):
    from packages.domain.validation import evaluate, finding_observations
    from .test_resources_calendars import update

    person = h.seed['people'][0]
    rank = h.configure('categories', {'name': 'Synthetic future teaching rank',
        'starts_on': '2026-10-06'})['record']
    h.command('coordinator', 'membership.create', {'person_id': person,
        'category_id': rank['id'], 'starts_on': '2026-10-04'})
    w = h.shift(h.workspace('Check teaching protection'), people=[person])['workspace']
    row = h.command('coordinator', 'calendar.protection.propose', {
        'kind': 'protected_time', 'catalogue_id': 'protected_time', 'person_id': person,
        'line': {'id': str(uuid.uuid4()), 'who': {'conditions': [{'field': 'category_ids', 'values': [rank['id']]}]},
                 'numbers': {'apply': {'value': None, 'level': 'mandatory'}}},
        'reason': 'Independent calendar protection fixture',
    })['fact']
    if changed_before_check:
        update(h, 'categories', rank, starts_on='2026-10-04')
    job = h.command('approver', 'job.create', {'workspace_id': w['id'], 'kind': 'feasibility',
        'fact_changes': [{'fact_id': row['id'], 'expected_revision': row['revision']}]}, revision=w['revision'])['job']
    with transaction(h.app.state.engine) as db:
        snapshot = db.get(m.Job, job['id']).input_snapshot
        assert any(f['code'] == 'RESTRICTION' and f['rule_id'] == row['id']
                   for f in finding_observations(evaluate(snapshot['proposed']))) is changed_before_check
        [binding] = snapshot['bindings']
        assert binding['fact_id'] == row['id'] and binding['safety_selector_currency']
    if not changed_before_check:
        assert process_one(h.app.state.engine)
        checked = h.get('approver', '/api/jobs/' + job['id'])['job']
        assert checked['result']['full_feasibility_established']
        update(h, 'categories', rank, starts_on='2026-10-05')
        with pytest.raises(Problem) as error:
            activate_checked(h, row, job['id'], kind='calendar.protection.activate')
        assert error.value.code == 'RULE_CHECK_REQUIRED'


def test_fact_replacement_preview_retires_predecessor_and_stale_receipt_blocks(h):
    w = h.shift(h.workspace())["workspace"]
    original = decide(h, h.command("coordinator", "person.workload.propose", workload(h, 1))["fact"])["fact"]
    replacement = replace(h, original, 2)
    job = h.command("approver", "job.create", {"workspace_id": w["id"], "kind": "feasibility",
        "fact_changes": [{"fact_id": replacement["id"], "expected_revision": replacement["revision"]}]}, revision=w["revision"])["job"]
    with transaction(h.app.state.engine) as db:
        proposed = db.get(m.Job, job["id"]).input_snapshot["proposed"]
        assert {r["id"]: r["status"] for r in proposed["scheduling_facts"]} == {
            original["id"]: "retired", replacement["id"]: "active"}
    assert process_one(h.app.state.engine)
    h.shift(w, start="2026-10-05T08:00:00+02:00", end="2026-10-05T12:00:00+02:00")
    with pytest.raises(Problem) as error:
        activate_checked(h, replacement, job["id"])
    assert error.value.code == "RULE_CHECK_REQUIRED"


def test_personal_fair_target_updates_only_its_exact_goal(h):
    spec = {"kind": "balance_goal", "metric": "hours", "aim": "target", "amount": 10,
            "period": "custom", "starts_on": "2026-01-01", "ends_on": "2027-12-31"}
    goal = h.policy(spec, severity="advisory")
    payload = {"kind": "target", "person_id": h.seed["people"][0], "catalogue_id": "fair_share",
        "goal_ref": {"policy_id": goal["id"], "revision": goal["revision"]},
        "line": {"id": str(uuid.uuid4()), "numbers": {"target": {"value": 7, "level": "medium"}},
                 "settings": {"balance_goal": {key: value for key, value in spec.items() if key not in ("kind", "amount")}}},
        "reason": "Synthetic personal share of the exact historical goal"}
    conflicting = copy.deepcopy(payload)
    conflicting["line"]["settings"]["balance_goal"]["metric"] = "duties"
    assert h.command("coordinator", "person.workload.propose", conflicting, status=422)["error"]["code"] == "TARGET_GOAL_SETTINGS"
    conflicting = copy.deepcopy(payload)
    conflicting["line"]["numbers"]["target"]["level"] = "high"
    assert h.command("coordinator", "person.workload.propose", conflicting, status=422)["error"]["code"] == "TARGET_GOAL_STRENGTH"
    row = decide(h, h.command("coordinator", "person.workload.propose", payload)["fact"])["fact"]
    data = h.snapshot(h.workspace())
    all_goals = [r for r in active_rules(data["policies"], context=data) if r["definition"]["rule"]["kind"] == "balance_goal"]
    [seeded] = [r for r in all_goals if r['id'] != goal['id']]
    assert seeded['definition']['rule']['metric'] == 'workload'
    assert not seeded['definition']['rule'].get('person_amounts')
    goals = [r for r in all_goals if r['id'] == goal['id']]
    assert len(goals) == 1
    assert goals[0]["id"] == goal["id"]
    assert goals[0]["definition"]["rule"]["person_amounts"] == {row["person_id"]: 7}
    assert goals[0]["definition"]["rule"]["period"] == "custom"
    assert h.command("approver", "policy.retire", {"reason": "Goal still owns a personal amount"},
        goal["id"], goal["revision"], status=409)["error"]["code"] == "GOAL_HAS_PERSONAL_TARGETS"
    retired = decide(h, row, "retire")["fact"]
    h.command("approver", "policy.retire", {"reason": "The personal amount ended first"}, goal["id"], goal["revision"])
    assert decide(h, retired, "undo", status=409)["error"]["code"] == "STALE_GOAL"


def test_personal_amount_cannot_attach_to_a_relative_fairness_goal(h):
    goal = h.policy({"kind": "balance_goal", "metric": "hours", "aim": "equal_share"}, severity="advisory")
    payload = {"kind": "target", "person_id": h.seed["people"][0], "catalogue_id": "fair_share",
        "goal_ref": {"policy_id": goal["id"], "revision": goal["revision"]},
        "line": {"id": str(uuid.uuid4()), "numbers": {"target": {"value": 7, "level": "medium"}},
                 "settings": {"balance_goal": {"metric": "hours", "aim": "target"}}},
        "reason": "A relative share cannot become a copied absolute target"}
    assert h.command("coordinator", "person.workload.propose", payload, status=422)["error"]["code"] == "TARGET_GOAL_AIM"


def test_staff_reads_only_their_own_shared_goal_amount_and_no_source_evidence(h):
    own, other = h.seed["people"][:2]
    goal = h.policy({"kind": "balance_goal", "metric": "hours", "aim": "target", "amount": 10,
        "person_amounts": {own: 7, other: 19}, "period": "rota"}, severity="advisory")
    staff = h.get("staff", f"/api/people/{own}/scheduling-facts")
    operator = h.get("coordinator", f"/api/people/{own}/scheduling-facts")
    staff_goal = next(p for p in staff["effective"] if p["policy_id"] == goal["id"])
    operator_goal = next(p for p in operator["effective"] if p["policy_id"] == goal["id"])
    assert staff_goal["definition"]["rule"]["person_amounts"] == {own: 7}
    assert operator_goal["definition"]["rule"]["person_amounts"] == {own: 7, other: 19}
    nested = {"data": {"line": {"source_bindings": {"target": {"policy_id": goal["id"]}},
        "source_default": {"settings": {"balance_goal": {"person_amounts": {own: 7, other: 19}}}},
        "settings": {"balance_goal": {"person_amounts": {own: 7, other: 19}}}}}}
    projected = scheduling_facts._personal_projection(nested, own)
    assert set(projected["data"]["line"]) == {"settings"}
    assert projected["data"]["line"]["settings"]["balance_goal"]["person_amounts"] == {own: 7}


@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize("choice,paused", [("keep_draft", False), ("use_department", False), ("use_department", True)])
def test_old_draft_reviews_a_restored_goal_with_a_new_personal_amount(h, choice, paused):
    from apps.api.workspace_baselines import latest, verify
    from packages.domain.rule_lines import bound_policies
    from .test_workspace_baselines import apply_preview, refresh_state

    rule = h.policy({"kind": "balance_goal", "metric": "hours", "aim": "target", "amount": 10}, severity="advisory")
    draft = h.shift(h.workspace("Goal before retirement"))["workspace"]
    if paused:
        draft = h.command("coordinator", "workspace.rule_adjust", {"policy_id": rule["id"], "mode": "off",
            "reason": "Pause this advisory goal"}, draft["id"], draft["revision"])["workspace"]
    retired = h.command("approver", "policy.retire", {"reason": "Retire the advisory goal"},
                        rule["id"], rule["revision"])["record"]
    restored = h.command("approver", "policy.restore", {"reason": "Restore the approved goal"},
                         rule["id"], retired["revision"])["record"]
    path = f"/api/workspaces/{draft['id']}/baseline/refresh-preview"
    earlier = h.get("coordinator", path)
    person = h.seed["people"][0]
    target = decide(h, h.command("coordinator", "person.workload.propose", {
        "kind": "target", "person_id": person, "catalogue_id": "fair_share",
        "goal_ref": {"policy_id": rule["id"], "revision": restored["revision"]},
        "line": {"id": str(uuid.uuid4()), "numbers": {"target": {"value": 7, "level": "medium"}},
                 "settings": {"balance_goal": {"metric": "hours", "aim": "target"}}},
        "reason": "Set the personal amount on the restored goal"})["fact"])["fact"]

    preview = h.get("coordinator", path)
    cmd = h.command("coordinator", "workspace.baseline.refresh.preview", {}, draft["id"], draft["revision"])
    assert earlier["comparison_hash"] != preview["comparison_hash"] == cmd["comparison_hash"]
    [change] = [item for group in preview["changes"] for item in group.get("rule_changes", ()) if item["id"] == rule["id"]]
    [saved], [department] = change["baseline"], change["department"]
    assert "aim for 10 hours" in saved and ": aim for 7 hours" not in saved
    assert "aim for 10 hours" in department and ": aim for 7 hours" in department
    assert change["draft"] == (None if paused else [saved])
    state = refresh_state(h, draft)
    assert apply_preview(h, draft, earlier, status=409, decisions={"rules": choice})["error"]["code"] == "STALE_BASELINE"
    assert refresh_state(h, draft) == state

    result = apply_preview(h, draft, preview, decisions={"rules": choice})
    revision = restored["revision"] if choice == "use_department" else rule["revision"]
    with transaction(h.app.state.engine) as db:
        frozen = verify(latest(db, draft["id"]))
        [stored] = [row for row in frozen["policies"] if row["id"] == rule["id"]]
        [fact] = [row for row in frozen["scheduling_facts"] if row["id"] == target["id"]]
        assert stored["revision"] == revision and fact["data"]["goal_ref"]["revision"] == restored["revision"]
        assert fact["data"]["line"]["numbers"]["target"]["value"] == 7
        with pytest.raises(ValueError, match="source revision is stale"):
            bound_policies([rule], {"scheduling_facts": [fact]})
    effective = [row for row in h.snapshot(result["workspace"])["policies"] if row["id"] == rule["id"]]
    if paused:
        assert not effective
    else:
        [goal] = effective
        expected = {person: 7} if choice == "use_department" else {}
        assert goal["revision"] == revision and (goal["definition"]["rule"].get("person_amounts") or {}) == expected
    workspace, rows, events = refresh_state(h, draft)
    assert workspace["rule_adjustments"] == state[0]["rule_adjustments"] and rows[:-1] == state[1]
    assert rows[-1][1] == result["snapshot_hash"]
    assert events[-1].detail["baseline_refresh"]["comparison_hash"] == preview["comparison_hash"]
    assert h.get("coordinator", path)["baseline"]["id"] == result["baseline"]["id"]
    if choice == "keep_draft":
        kept = result["workspace"]
        proposal = h.command("coordinator", "policy.create", {
            "name": "Synthetic unrelated restriction", "owner": "Rule reviewer", "source": "Synthetic feasibility fixture",
            "starts_on": "2020-01-01", "definition": {"rule": {"kind": "restriction"}, "severity": "mandatory",
                "scope": {"person_ids": [h.seed["people"][1]]}},
        })["record"]
        job_request = {"workspace_id": draft["id"], "kind": "feasibility"}
        job = h.command("approver", "job.create", {**job_request,
            "rule_changes": [{"policy_id": proposal["id"], "expected_revision": proposal["revision"]}]},
            revision=kept["revision"])["job"]
        with transaction(h.app.state.engine) as db:
            proposed = db.get(m.Job, job["id"]).input_snapshot["proposed"]
            assert proposal["id"] in {row["id"] for row in proposed["policies"]}
            [goal] = [row for row in proposed["policies"] if row["id"] == rule["id"]]
            assert goal["revision"] == rule["revision"] and not goal["definition"]["rule"].get("person_amounts")
        assert process_one(h.app.state.engine)
        receipt = h.get("approver", "/api/jobs/" + job["id"])["job"]
        assert receipt["status"] == "succeeded" and receipt["result"]["bindings"][0]["policy_id"] == proposal["id"]
        refused = h.command("approver", "job.create", {**job_request,
            "fact_changes": [{"fact_id": target["id"], "expected_revision": target["revision"]}]},
            revision=kept["revision"], status=422)["error"]
        assert refused["code"] == "VALUE_INVALID" and "source revision is stale" in refused["message"]


@pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)
def test_native_personal_target_protects_converted_goal_destination_chain(h):
    from tests.test_rule_catalogue_v2_api import proposed

    goal = h.policy({"kind": "balance_goal", "metric": "hours", "aim": "target", "amount": 10}, severity="advisory")
    w = h.workspace()
    conversion = proposed(h)
    h.command("approver", "rule.catalogue.activate", {"reason": "Reviewed full department conversion"},
        conversion["id"], conversion["revision"])
    w = h.refresh_draft_baseline(w)
    with transaction(h.app.state.engine) as db:
        current = next(r for r in db.scalars(select(m.Policy).where(m.Policy.status == "active"))
                       if r.definition["rule"].get("id") == "fair_share")
        current_id, current_revision = current.id, current.revision
        lines = copy.deepcopy(current.definition["rule"]["lines"])
    payload = {"kind": "target", "person_id": h.seed["people"][0], "catalogue_id": "fair_share",
        "goal_ref": {"policy_id": goal["id"], "revision": goal["revision"]},
        "line": {"id": str(uuid.uuid4()), "numbers": {"target": {"value": 7, "level": "medium"}},
                 "settings": {"balance_goal": {"metric": "hours", "aim": "target"}}},
        "reason": "Personal amount for the current converted source"}
    target = decide(h, h.command("coordinator", "person.workload.propose", payload)["fact"])["fact"]
    assert h.command("approver", "policy.retire", {"reason": "Would orphan its personal target"},
        current_id, current_revision, status=409)["error"]["code"] == "GOAL_HAS_PERSONAL_TARGETS"
    next(line for line in lines if any(pin['policy_id'] == goal['id']
        for pin in line.get('source_bindings', {}).values()))["numbers"]["target"]["value"] = 20
    changed = h.command("coordinator", "rule.propose", {"catalogue_id": "fair_share", "catalogue_version": 2,
        "expected_policy_id": current_id, "expected_revision": current_revision, "lines": lines,
        "reason": "Reviewed change to the converted source goal"})["record"]
    assert h.command("approver", "policy.activate", {"reason": "A linked target still pins this source"},
        changed["id"], changed["revision"], status=409)["error"]["code"] == "GOAL_HAS_PERSONAL_TARGETS"
    decide(h, target, "retire")
    older = h.workspace("Converted goal before replacement")
    changed = h.command("approver", "policy.activate", {"reason": "The personal amount ended before the source change"},
        changed["id"], changed["revision"])["record"]
    assert h.command("coordinator", "person.workload.propose", payload, status=409)["error"]["code"] == "STALE_GOAL"
    w = h.refresh_draft_baseline(w)
    current_source = next(p for p in h.snapshot(w)["policies"] if p["id"] == goal["id"])
    payload["goal_ref"]["revision"] = current_source["revision"]
    target = decide(h, h.command("coordinator", "person.workload.propose", payload)["fact"])["fact"]
    preview = h.get("coordinator", f"/api/workspaces/{older['id']}/baseline/refresh-preview")
    [change] = [item for row in preview["changes"] for item in row.get("rule_changes", ()) if item["id"] == goal["id"]]
    assert ": aim for 7 hours" in " ".join(change["department"])
    assert all(": aim for 7 hours" not in " ".join(change[side]) for side in ("baseline", "draft"))
    [captured] = [p for p in h.snapshot(older)["policies"] if p["id"] == goal["id"]]
    assert captured["revision"] < current_source["revision"] and not captured["definition"]["rule"].get("person_amounts")
    for role in ("staff", "coordinator"):
        own = h.get(role, f"/api/people/{target['person_id']}/scheduling-facts")
        resolved = next(p for p in own["effective"] if p["policy_id"] == goal["id"])
        assert resolved["revision"] == current_source["revision"]
        assert resolved["definition"]["rule"]["person_amounts"] == {target["person_id"]: 7}
    applied = h.get("coordinator", f"/api/policies/applies?person_id={target['person_id']}")
    assert next(p for p in applied["rules"] if p["policy_id"] == goal["id"])["rule"]["person_amounts"] == {
        target["person_id"]: 7}
    assert h.get("coordinator", f"/api/policies/reach?policy_id={goal['id']}")["reach"][goal["id"]] >= 1
    assert h.command("approver", "policy.retire", {"reason": "A later destination remains linked to the original source"},
        changed["id"], changed["revision"], status=409)["error"]["code"] == "GOAL_HAS_PERSONAL_TARGETS"
    assert next(p for p in h.snapshot(w)["policies"] if p["id"] == goal["id"])["definition"]["rule"]["person_amounts"] == {
        target["person_id"]: 7}


def test_captured_goals_apply_personal_amounts_only_to_their_exact_source_line():
    from packages.domain.rule_lines import _native_facts

    policy_id, source_line, destination_line, person = (str(uuid.uuid4()) for _ in range(4))
    line = {"id": destination_line, "_source_identity": source_line, "numbers": {"target": {"level": "medium"}}}
    policy = {"id": policy_id, "revision": 2, "definition": {"rule": {"kind": "catalogue", "lines": [line]}}}
    fact = {"kind": "target", "person_id": person, "data": {
        "catalogue_id": "fair_share", "goal_ref": {"policy_id": policy_id, "revision": 2, "line_id": destination_line},
        "line": {"numbers": {"target": {"value": 7, "level": "medium"}}}}}
    assert _native_facts([policy], [fact], match_goal_sources=True) == [policy]
    with pytest.raises(ValueError, match="one exact source line"):
        _native_facts([policy], [fact], match_goal_sources=False)
    fact["data"]["goal_ref"]["line_id"] = source_line
    [bound] = _native_facts([policy], [fact], match_goal_sources=True)
    [resolved] = bound["definition"]["rule"]["lines"]
    assert resolved["settings"]["balance_goal"]["person_amounts"] == {person: 7}
    assert "settings" not in line


def test_one_personal_amount_per_exact_goal_can_be_replaced_or_ended(h):
    goal = h.policy({"kind": "balance_goal", "metric": "hours", "aim": "target", "amount": 10}, severity="advisory")
    payload = {"kind": "target", "person_id": h.seed["people"][0], "catalogue_id": "fair_share",
        "goal_ref": {"policy_id": goal["id"], "revision": goal["revision"]},
        "line": {"id": str(uuid.uuid4()), "numbers": {"target": {"value": 7, "level": "medium"}},
                 "settings": {"balance_goal": {"metric": "hours", "aim": "target"}}},
        "reason": "A single personal amount for one exact goal"}
    first = h.command("coordinator", "person.workload.propose", payload)["fact"]
    duplicate = copy.deepcopy(payload)
    duplicate["line"]["id"] = str(uuid.uuid4())
    duplicate["goal_ref"]["slot"] = "target"
    assert h.command("coordinator", "person.workload.propose", duplicate, status=409)["error"]["code"] == "PROPOSAL_WAITING"
    first = decide(h, first)["fact"]
    h.command("coordinator", "person.workload.propose", duplicate, status=409)
    replacement = {**payload, "replaces_id": first["id"], "expected_revision": first["revision"]}
    replacement["line"]["numbers"]["target"]["value"] = 8
    newer = decide(h, h.command("coordinator", "person.workload.propose", replacement)["fact"])["fact"]
    decide(h, newer, "retire")
    waiting = h.command("coordinator", "person.workload.propose", duplicate)["fact"]
    decide(h, waiting, "decline")
    assert h.command("coordinator", "person.workload.propose", duplicate)["fact"]["id"] != waiting["id"]


def test_converted_workload_replacement_cannot_add_an_unbound_numeric_obligation(h):
    from tests.test_rule_catalogue_v2_api import proposed

    h.policy({"kind": "max_duties", "maximum": 4, "window": "week"}, {"person_id": h.seed["people"][0]})
    conversion = proposed(h)
    h.command("approver", "rule.catalogue.activate", {"reason": "Reviewed full department conversion"},
        conversion["id"], conversion["revision"])
    with transaction(h.app.state.engine) as db:
        previous = db.scalar(select(m.SchedulingFact).where(m.SchedulingFact.kind == "workload"))
        payload = {"kind": previous.kind, "person_id": previous.person_id, "replaces_id": previous.id,
            "expected_revision": previous.revision, "reason": "An added minimum needs its own reviewed source", **copy.deepcopy(previous.data)}
    payload.pop("exception_allowed", None)
    payload["line"]["numbers"]["min"] = {"value": 1, "level": "mandatory"}
    assert h.command("coordinator", "person.workload.propose", payload, status=409)["error"]["code"] == "SOURCE_NUMBER_IMMUTABLE"


def test_published_converted_source_preserves_approved_destination_lineage_and_revision(h):
    from tests.test_rule_catalogue_v2_api import proposed

    source = h.policy({"kind": "max_duties", "maximum": 9, "window": "week"})
    conversion = proposed(h)
    h.command("approver", "rule.catalogue.activate", {"reason": "Reviewed full department conversion"},
        conversion["id"], conversion["revision"])
    with transaction(h.app.state.engine) as db:
        current = next(r for r in db.scalars(select(m.Policy).where(m.Policy.status == "active"))
                       if r.definition["rule"].get("id") == "workload_limit")
        current_id, current_revision = current.id, current.revision

    def change(maximum, ident, revision):
        with transaction(h.app.state.engine) as db:
            lines = copy.deepcopy(db.get(m.Policy, ident).definition["rule"]["lines"])
        lines[0]["numbers"]["max"]["value"] = maximum
        replacement = h.command("coordinator", "rule.propose", {"catalogue_id": "workload_limit", "catalogue_version": 2,
            "expected_policy_id": ident, "expected_revision": revision, "lines": lines,
            "reason": "A reviewed limit destination replacement"})["record"]
        return h.command("approver", "policy.activate", {"reason": "Independent destination decision"},
            replacement["id"], replacement["revision"])["record"]

    current = change(8, current_id, current_revision)
    w = h.shift(h.workspace())["workspace"]
    before = h.snapshot(w)
    original_revision = next(p for p in before["policies"] if p["id"] == source["id"])["revision"]
    assert original_revision == source["revision"] + 2
    expected = [{key: p[key] for key in ("id", "revision", "definition")}
                for p in active_rules(before["policies"], context=before)]
    published = h.publish(w)["workspace"]
    assert [{key: p[key] for key in ("id", "revision", "definition")}
            for p in active_rules(h.snapshot(published))] == expected
    change(7, current["id"], current["revision"])
    replay = h.snapshot(published)
    assert [{key: p[key] for key in ("id", "revision", "definition")}
            for p in active_rules(replay)] == expected
    assert next(p for p in replay["policies"] if p["id"] == source["id"])["revision"] == original_revision
    later = h.snapshot(h.workspace("A later draft uses the new approved destination"))
    assert next(p for p in later["policies"] if p["id"] == source["id"])["revision"] > original_revision


def test_tag_preview_resolves_complete_converted_sources_before_selecting_affected_rules(h):
    from tests.test_rule_catalogue_v2_api import proposed
    from tests.test_tags import members

    own, other = h.seed["people"][:2]
    tag = h.configure("tags", {"name": "Synthetic selected team", "labels": ["people"]})["record"]
    tag = members(h, tag, add=[("people", own)])["record"]
    tagged = h.policy({"kind": "min_rest", "hours": 11}, {"conditions": {"match": "all", "conditions": [
        {"field": "person_ids", "op": "any", "values": [tag["id"]]}]}})
    goal = h.policy({"kind": "balance_goal", "metric": "hours", "aim": "target", "amount": 10}, severity="advisory")
    conversion = proposed(h)
    h.command("approver", "rule.catalogue.activate", {"reason": "Reviewed full department conversion"},
        conversion["id"], conversion["revision"])
    target = {"kind": "target", "person_id": own, "catalogue_id": "fair_share",
        "goal_ref": {"policy_id": goal["id"], "revision": goal["revision"]},
        "line": {"id": str(uuid.uuid4()), "numbers": {"target": {"value": 7, "level": "medium"}},
                 "settings": {"balance_goal": {"metric": "hours", "aim": "target"}}},
        "reason": "A personal target whose goal does not name the changed tag"}
    decide(h, h.command("coordinator", "person.workload.propose", target)["fact"])
    response = h.client("coordinator").post(f"/api/tags/{tag['id']}/preview", json={
        "add": [{"kind": "people", "id": other}]})
    assert response.status_code == 200, response.text
    affected = next(row for row in response.json()["rules"] if row["policy_id"] == tagged["id"])
    assert (affected["people_before"], affected["people_after"]) == (1, 2)
    with transaction(h.app.state.engine) as db:
        assert list(db.scalars(select(m.TagMember.member_id).where(m.TagMember.tag_id == tag["id"]))) == [own]


def test_eligibility_gaps_reads_converted_cover_with_unrelated_native_target(h):
    from apps.api.services.catalogue import eligibility_gaps
    from tests.test_rule_catalogue_v2_api import proposed

    clinic = h.seed["services"][0]
    with transaction(h.app.state.engine, write=True) as db:
        rows = list(db.scalars(select(m.Eligibility).where(m.Eligibility.service_id == clinic)))
        expected_ids = {row.id for row in rows}
        for row in rows:
            row.ends_on = date(2026, 10, 20)
    h.policy({"kind": "minimum_cover", "minimum": 1}, {"service_ids": [clinic]})
    goal = h.policy({"kind": "balance_goal", "metric": "hours", "aim": "target", "amount": 10}, severity="advisory")
    conversion = proposed(h)
    h.command("approver", "rule.catalogue.activate", {"reason": "Reviewed full department conversion"},
        conversion["id"], conversion["revision"])
    payload = {"kind": "target", "person_id": h.seed["people"][0], "catalogue_id": "fair_share",
        "goal_ref": {"policy_id": goal["id"], "revision": goal["revision"]},
        "line": {"id": str(uuid.uuid4()), "numbers": {"target": {"value": 7, "level": "medium"}},
                 "settings": {"balance_goal": {"metric": "hours", "aim": "target"}}},
        "reason": "A personal amount beside a converted cover source"}
    decide(h, h.command("coordinator", "person.workload.propose", payload)["fact"])
    with transaction(h.app.state.engine) as db:
        assert {row["id"] for row in eligibility_gaps(db, h.seed["department_id"])} == expected_ids
