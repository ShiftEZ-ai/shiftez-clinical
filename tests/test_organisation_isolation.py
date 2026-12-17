"""Two organisations on one deployment: nothing of one reaches the other, and probing it changes nothing.

The fixture keeps the seeded organisation, adds a second department inside it through the department command, and
adds a second organisation with its own department, people, sign-ins and catalogue. On PostgreSQL the API runs as
the production-shaped non-owner role from infra/database-roles.sql; setup and the side-effect digest use the owner.
"""
from datetime import date, timedelta
import hashlib
import json
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api import models as m
from apps.api.auth import PASSWORDS
from apps.api.db import transaction
from apps.api.services.contacts import seed as seed_contacts
from apps.api.services.event_defaults import seed_department
from apps.api.services.leave_types import seed as seed_leave_types
from apps.api.services.scoring_defaults import seed as seed_scoring_defaults
from apps.api.settings import new_department_session_limits
from packages.contracts.schemas import INSTALLATION_ADMIN_ROLE, TypeDefinition
from .clock_support import freeze_clock
from .conftest import TEST_PASSWORD
from .test_department_create import name_test_administrators, payload, token
from .test_postgres_roles import runtime  # noqa: F401 (the production-shaped role harness)

# What these checks do not cover yet; each line leaves when a check for it lands.
KNOWN_GAPS = (
    "No command creates an organisation: the fixture inserts the second one as an operator tool would.",
    "Isolation rests on query filters alone: published-rota row policies (0170) stay inert until activation, and "
    "other tables have none (test_organisation_row_security.py).",
    "An identity bound in both organisations, live streams beyond one pulse, push, email and imports other than leave are not probed.",
)
ROLES = ("admin", "coordinator", "approver", "staff", "auditor", "operator")
OTHER = "b_"  # sign-in prefix of the second organisation
EXPIRING_CREDENTIALS_PATH = "/api/home/expiring-credentials"
READS = ("/api/me", "/api/home", EXPIRING_CREDENTIALS_PATH, "/api/workspaces", "/api/jobs", "/api/directory",
         "/api/content", "/api/requests", "/api/requests/all", "/api/access", "/api/audit", "/api/notifications",
         "/api/calendar", "/api/publications",
         "/api/swaps", "/api/wishes", "/api/availability?start=2026-10-01&end=2026-11-01", "/api/catalogues", "/api/policies", "/api/rotation-board",
         "/api/schedule/sessions", "/api/events?once=true")
EFFECTIVE = {"starts_on": date(2020, 1, 1), "active": True}


def second_organisation(db, password_hash):
    """A second tenant shaped like the seeded one (scripts/manage.py demo_data), with prefixed sign-ins."""
    organisation = m.Organisation(name="Second synthetic organisation", timezone="UTC", week_start=1)
    db.add(organisation); db.flush()
    department = m.Department(organisation_id=organisation.id, name="Second organisation department (test)",
                              **new_department_session_limits())
    db.add(department); db.flush()
    seed_department(db, department)
    seed_leave_types(db, department.id)
    seed_contacts(db, department.id)
    people = [m.Person(organisation_id=organisation.id, display_name=f"Fictional member B{n}") for n in (1, 2)]
    db.add_all(people); db.flush()
    identities = {}
    for role in ROLES[:5]:
        row = m.Identity(issuer="local-development", subject=OTHER + role, display_name=f"Fictional {OTHER}{role}",
                         password_hash=password_hash, person_id=people[0].id if role == "staff" else None)
        db.add(row); db.flush(); identities[OTHER + role] = row.id
        db.add(m.RoleBinding(identity_id=row.id, department_id=department.id, role=role, starts_on=date(2020, 1, 1)))
    seed_scoring_defaults(db, department.id)
    effective = {"department_id": department.id, **EFFECTIVE}
    location_type = m.LocationType(name="Second organisation room type", description="Synthetic", **effective)
    service = m.Service(name="Second organisation clinic", description="Synthetic", **effective)
    typ = m.AssignmentType(name="Second organisation session", description="Synthetic",
                           definition=TypeDefinition(maximum_duration_minutes=960).model_dump(mode="json"),
                           **effective)
    db.add_all([location_type, service, typ]); db.flush()
    location = m.Location(name="Second organisation room", location_type_id=location_type.id, capacity=2, **effective)
    db.add(location); db.flush()
    return {"organisation_id": organisation.id, "department_id": department.id, "people": [p.id for p in people],
            "identities": identities, "service": service.id, "location": location.id, "type": typ.id}


def digest(engine, organisation_id, department_ids):
    """Every row the organisation owns directly or through its departments, as one hash per table."""
    out = {}
    with engine.connect() as db:
        for name, table in sorted(m.Base.metadata.tables.items()):
            columns = table.columns
            if "department_id" in columns:
                where = columns.department_id.in_(department_ids)
            elif "organisation_id" in columns:
                where = columns.organisation_id == organisation_id
            elif name == "organisations":
                where = columns.id == organisation_id
            else:
                continue
            rows = db.execute(select(table).where(where).order_by(*table.primary_key.columns)).all()
            out[name] = hashlib.sha256(repr(rows).encode()).hexdigest()
    return out


def body(response):
    return response.text if response.headers.get("content-type", "").startswith(("application/json", "text/")) else ""


def leaks(h, roles, markers, paths=READS):
    """Each response that carries one of the other organisation's ids or texts, as (role, path, marker)."""
    found = []
    for role in roles:
        client = h.client(role)
        for path in paths:
            text = body(client.get(path))
            found += [(role, path, marker) for marker in markers if marker in text]
    return found


def create_sibling_department(h):
    name_test_administrators(h)
    value = payload(h, name="Second department (test)", reason="A sibling department inside the seeded organisation")
    return h.command("operator", "department.create", value, expected_fingerprint=token(h, value))["department"]


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=pytest.mark.postgres)])
def tenants(request):
    if request.param == "sqlite":
        h = request.getfixturevalue("h")
        owner = h.app.state.engine
    else:
        h = request.getfixturevalue("runtime")
        owner = request.getfixturevalue("pg").app.state.engine
    with transaction(owner, write=True) as db:
        password_hash = PASSWORDS.hash(TEST_PASSWORD)
        other = second_organisation(db, password_hash)
    h.seed["identities"].update(other["identities"])
    return h, owner, other, create_sibling_department(h)


def test_organisation_settings_require_a_grant_in_the_active_organisation(tenants):
    h, owner, other, _ = tenants
    with transaction(owner, write=True) as db:
        # A synthetic identity with access in both tenants exercises the scope of the installation role.
        db.add(m.RoleBinding(identity_id=h.seed['identities']['admin'], department_id=other['department_id'],
                             role=INSTALLATION_ADMIN_ROLE, starts_on=EFFECTIVE['starts_on']))
    me = h.get('admin', '/api/me')
    organisation, department = me['organisation'], me['department']
    assert INSTALLATION_ADMIN_ROLE in me['roles']
    assert me['can_edit_organisation_settings'] is False
    payload = {'department_name': department['name'], 'department_revision': department['revision'],
        'organisation_name': 'Renamed test organisation', 'timezone': organisation['timezone'],
        'week_start': organisation['week_start'], 'reason': 'Exercise the scope of organisation settings'}
    denied = h.command('admin', 'department.settings', payload, department['id'], organisation['revision'], status=403)
    assert denied['error']['code'] == 'ORGANISATION_ADMIN_REQUIRED'
    assert h.get('admin', '/api/me')['organisation'] == organisation


def test_another_organisations_grant_cannot_replace_the_last_scoped_holder(tenants):
    h, owner, other, _ = tenants
    with transaction(owner, write=True) as db:
        db.add(m.RoleBinding(identity_id=other['identities'][OTHER + 'admin'], department_id=other['department_id'],
                             role=INSTALLATION_ADMIN_ROLE, starts_on=EFFECTIVE['starts_on']))
    reason = {'reason': 'Exercise the last organisation settings holder guard'}
    grant = h.command('operator', 'role.grant', {'identity_id': h.seed['identities']['admin'],
        'role': INSTALLATION_ADMIN_ROLE, 'starts_on': EFFECTIVE['starts_on'].isoformat(), **reason})['record']
    denied = h.command('operator', 'role.revoke', reason, grant['id'], grant['revision'], status=409)
    assert denied['error']['code'] == 'LAST_INSTALLATION_ADMIN'
    assert h.get('admin', '/api/me')['can_edit_organisation_settings'] is True


def test_anonymising_a_leaver_keeps_another_organisations_last_holder(tenants):
    h, owner, other, _ = tenants
    person_id = h.seed['people'][0]  # linked to the synthetic staff sign-in
    staff = h.seed['identities']['staff']
    grant = {'role': INSTALLATION_ADMIN_ROLE, 'starts_on': EFFECTIVE['starts_on'].isoformat(),
             'reason': 'Synthetic installation grant'}
    for identity_id in (staff, h.seed['identities']['admin']):
        h.command('operator', 'role.grant', {**grant, 'identity_id': identity_id})
    with transaction(owner, write=True) as db:
        # The same synthetic sign-in is the second organisation's only holder.
        db.add(m.RoleBinding(identity_id=staff, department_id=other['department_id'],
                             role=INSTALLATION_ADMIN_ROLE, starts_on=EFFECTIVE['starts_on']))
    person = next(p for p in h.get('admin', '/api/catalogues')['people'] if p['id'] == person_id)
    person = h.configure('people', {'display_name': person['display_name'], 'active': False},
                         person_id, person['revision'])['record']
    refused = h.command('admin', 'person.anonymise', {'reason': 'Remove synthetic leaver details'},
                        person_id, person['revision'], status=409)
    assert refused['error']['code'] == 'LAST_INSTALLATION_ADMIN'
    with transaction(owner) as db:
        assert not db.get(m.Identity, staff).disabled


def test_home_expiring_credentials_is_bounded_and_department_scoped(tenants, monkeypatch):
    h, owner, other, sibling = tenants
    now = freeze_clock(monkeypatch)
    dept, people = h.seed['department_id'], h.seed['people']
    clinic, skill = h.seed['services'][0], h.seed['capability']
    with transaction(owner, write=True) as db:
        org = db.get(m.Organisation, h.seed['organisation_id'])
        today = now.astimezone(ZoneInfo(org.timezone)).date()
        dates = {'starts_on': today - timedelta(days=5), 'department_id': dept}
        for n in range(1, 7):
            db.add(m.Eligibility(**dates, person_id=people[0], service_id=clinic, ends_on=today + timedelta(days=n)))
        db.add(m.Eligibility(**dates, person_id=people[1], service_id=clinic, ends_on=today + timedelta(days=1)))
        db.add(m.Eligibility(**dates, person_id=people[2], service_id=clinic, ends_on=today + timedelta(days=1),
                             withdrawn=True))
        for n, revoked in ((0, False), (2, False), (3, True), (31, False), (32, False)):
            db.add(m.CapabilityGrant(**dates, person_id=people[0], capability_id=skill,
                                     granted_by=h.seed['identities']['credentialer'], evidence='Synthetic evidence',
                                     ends_on=today + timedelta(days=n), revoked=revoked))
        other_org = db.get(m.Organisation, other['organisation_id'])
        other_today = now.astimezone(ZoneInfo(other_org.timezone)).date()
        db.add(m.Eligibility(department_id=other['department_id'], person_id=other['people'][0],
                             service_id=other['service'], starts_on=other_today - timedelta(days=1),
                             ends_on=other_today + timedelta(days=1)))
    path = EXPIRING_CREDENTIALS_PATH
    h.get('staff', path, status=403)
    h.get('coordinator', path, status=403)
    result = h.get('credentialer', path)
    assert h.get('admin', path) == result
    assert result['count'] == 9
    assert result['groups'] == [
        {'kind': kind, 'item_id': item_id, 'last_day': (today + timedelta(days=n)).isoformat(),
         'count': count, 'person_id': person_id}
        for kind, item_id, n, count, person_id in (
            ('clinic', clinic, 0, 2, None),
            ('clinic', clinic, 1, 1, people[0]),
            ('skill', skill, 1, 1, people[0]),
            ('clinic', clinic, 2, 1, people[0]),
            ('clinic', clinic, 3, 1, people[0]),
            ('clinic', clinic, 4, 1, people[0]),
        )
    ]
    assert h.get(OTHER + 'admin', path) == {'count': 1, 'groups': [
        {'kind': 'clinic', 'item_id': other['service'], 'last_day': other_today.isoformat(),
         'count': 1, 'person_id': other['people'][0]},
    ]}
    with TestClient(h.app, base_url=h.settings.public_origin) as sibling_admin:
        login = sibling_admin.post('/auth/login', headers={'origin': h.settings.public_origin},
                                   json={'username': 'admin', 'password': TEST_PASSWORD, 'department_id': sibling['id']})
        assert login.status_code == 200, login.text
        response = sibling_admin.get(path)
        assert response.status_code == 200, response.text
        assert response.json() == {'count': 0, 'groups': []}


def content(h, prefix, service, location, typ, person, marker):
    """A private draft with a shift, a leave request, an announcement, a calendar feed and a finished job."""
    w = h.command(prefix + "coordinator", "workspace.create", {"name": marker + " draft", "starts_on": "2026-10-04",
                                                                "ends_on": "2026-10-11"})["workspace"]
    w = h.command(prefix + "coordinator", "shift.create", {
        "workspace_id": w["id"], "assignment_type_id": typ, "location_id": location, "service_ids": [service],
        "start": "2026-10-05T08:00:00+00:00", "end": "2026-10-05T12:00:00+00:00", "attributes": {},
        "participants": [{"person_id": person, "start": "2026-10-05T08:00:00+00:00",
                          "end": "2026-10-05T12:00:00+00:00"}],
        "override_reason": "Synthetic assignment"}, revision=w["revision"])["workspace"]
    request = h.command(prefix + "staff", "request.create", {
        "person_id": person, "kind": "leave", "start": "2026-10-06T00:00:00+00:00", "end": "2026-10-06T23:59:00+00:00",
        "private_reason": marker + " reason"})["record"]
    notice = h.configure("department_content", {"name": marker + " notice", "description": marker + " text",
                                                "starts_on": "2020-01-01", "audience": {"roles": ["staff"]},
                                                "notify": False}, role=prefix + "coordinator")["record"]
    feed = h.command(prefix + "staff", "calendar_feed.create", {})["path"]
    detail = h.get(prefix + "coordinator", "/api/workspaces/" + w["id"])
    w, shift = detail["workspace"], detail["shifts"][0]["id"]
    job = h.command(prefix + "coordinator", "job.create", {"workspace_id": w["id"], "kind": "generation"},
                    revision=w["revision"])["job"]
    h.process_jobs()
    return {"workspace": w["id"], "shift": shift, "request": request["id"], "notice": notice["id"], "feed": feed,
            "job": job["id"]}


def test_staffing_proposal_access_is_department_scoped(tenants):
    from .test_duty_staffing_approval import PENDING, decide, duty_type, edit, save

    h, _, _, _ = tenants
    duty = duty_type(h)
    proposal = save(h, duty, edit(duty))['staffing_proposal']
    assert h.get(OTHER + 'approver', PENDING)['proposals'] == []
    assert h.get(OTHER + 'admin', f"{PENDING}?duty_type_id={duty['id']}", status=404)['error']['code'] == 'NOT_FOUND'
    assert decide(h, proposal, OTHER + 'approver', status=404)['error']['code'] == 'NOT_FOUND'
    assert save(h, duty, edit(duty), kind='rule.propose', role=OTHER + 'admin', status=404)['error']['code'] == 'NOT_FOUND'
    assert h.get('staff', PENDING, status=403)['error']['code'] == 'FORBIDDEN'
    assert h.get('approver', PENDING)['proposals'][0]['proposal'] == proposal


def test_service_free_overtime_observations_stay_in_their_department(tenants):
    from apps.api.services.overtime_availability import overtime_observations

    h, owner, other, sibling = tenants
    with transaction(owner, write=True) as db:
        typ = db.get(m.AssignmentType, h.seed["type"])
        typ.definition = {**typ.definition, "purpose": "group"}
    draft = h.workspace()
    h.command("coordinator", "shift.create", {"workspace_id": draft["id"], "assignment_type_id": h.seed["type"],
              "location_id": h.seed["locations"][0], "service_ids": [], "start": "2026-10-05T08:00:00+02:00",
              "end": "2026-10-05T12:00:00+02:00", "participants": []}, revision=draft["revision"])
    # No service identifier can distinguish the tenants for this duty.
    with transaction(h.app.state.engine) as db:
        def observed(department):
            return overtime_observations(db, department, {"organisation": {"timezone": "UTC"}, "services": {}},
                                         date(2026, 10, 5), date(2026, 10, 6))

        assert observed(h.seed["department_id"]) == [["2026-10-05", []]]
        assert observed(sibling["id"]) == observed(other["department_id"]) == []


def test_shared_rule_map_body_stays_with_its_rota(tenants):
    h, _, other, _ = tenants
    a = h.seed['people'][0]
    h.policy({'kind': 'max_hours', 'hours': 40, 'window_days': 7}, {'person_id': a})
    w = h.workspace('Shared rule map (test)')
    w = h.shift(w, people=[a])['workspace']
    path = f"/api/workspaces/{w['id']}/rule-map"
    shared = h.client('coordinator').get(path)
    assert shared.status_code == 200 and a in shared.text
    for role in ('admin', 'coordinator', 'approver', 'auditor'):
        response = h.client(OTHER + role).get(path)
        assert response.status_code == 404 and a not in body(response) and w['id'] not in body(response)
    for role in ('staff', 'operator'):
        assert h.client(role).get(path).status_code == 403


def test_historical_rule_audit_does_not_resolve_out_of_department(tenants):
    h, owner, other, sibling = tenants
    name = 'Synthetic rule in another department'
    seed = h.seed
    with transaction(owner, write=True) as db:
        for department_id in (other['department_id'], sibling['id']):
            actor_id = other['identities'][OTHER + 'coordinator'] if department_id == other['department_id'] else seed['identities']['coordinator']
            policy = m.Policy(department_id=department_id, name=name, kind='min_rest', definition={},
                owner='Test owner', source='Synthetic policy', starts_on=date(2026, 10, 1), created_by=actor_id)
            db.add(policy)
            db.flush()
            saved = {'id': policy.id, 'name': name, 'revision': policy.revision}
            receipt = m.CommandReceipt(department_id=department_id, actor_id=actor_id, command_kind='policy.create',
                required_roles=['coordinator'], key=str(uuid4()), payload_hash='synthetic', result={'record': saved})
            db.add(receipt)
            db.add(m.DefinitionHistory(department_id=department_id, kind='policy', object_id=policy.id,
                object_revision=policy.revision, snapshot=saved, actor_id=actor_id, reason='Synthetic policy'))
            db.flush()
            db.add(m.AuditEvent(department_id=seed['department_id'], actor_id=seed['identities']['coordinator'],
                action='policy.create', target_id=policy.id, detail={'receipt_id': receipt.id},
                reason='Unresolved audit reference', correlation_id='synthetic-unresolved-audit'))
    rows = h.get('auditor', '/api/audit?people=false&action=policy')['events']
    assert len(rows) == 2
    assert all(row['summary'] == 'added a rule' and row['target_label'] is None for row in rows)
    assert name not in h.client('auditor').get('/api/audit.csv?action=policy').text


def test_leave_import_treats_foreign_people_and_types_as_unknown(tenants):
    h, owner, other, _ = tenants
    person = h.seed['people'][0]
    foreign_person = other['people'][0]
    leave_type = h.get('admin', '/api/catalogues')['leave_types'][0]['id']
    foreign_type = h.get(OTHER + 'admin', '/api/catalogues')['leave_types'][0]['id']
    line = {'person_id': person, 'leave_type_id': leave_type,
            'start': '2027-01-12T00:00:00Z', 'end': '2027-01-14T00:00:00Z'}
    private_note = 'Synthetic second organisation leave note'
    foreign_leave = h.command(OTHER + 'coordinator', 'availability.record', {
        **line, 'person_id': foreign_person, 'leave_type_id': foreign_type,
        'kind': 'recorded_leave', 'private_reason': private_note,
    })['record']

    def rows():
        with transaction(owner) as db:
            return set(db.execute(select(m.Availability.id, m.Availability.revision, m.Availability.retracted)))

    def bulk_body(candidate):
        return {'item_kind': 'availability.record', 'leave_import_retractions': {}, 'reason': 'Synthetic import',
                'items': [{'payload': {**candidate, 'kind': 'recorded_leave', 'private_reason': 'Synthetic import'}}]}

    def no_foreign_data(response):
        assert all(value not in response for value in (foreign_person, foreign_type, foreign_leave['id'], private_note))

    before = rows()
    role = 'coordinator'
    client = h.client(role)
    preview = client.post('/api/commands/preview', json={'kind': 'bulk.apply', 'payload': bulk_body(line)})
    assert preview.status_code == 200, preview.text
    fingerprint = preview.json()['source_fingerprint']

    for field, foreign, problem in [
        ('person_id', foreign_person, 'No person with this name or number.'),
        ('leave_type_id', foreign_type, 'No leave type named like this.'),
    ]:
        candidates = [{**line, field: value} for value in (foreign, str(uuid4()))]
        checked = client.post('/api/bulk/leave-file/check', json=candidates)
        assert checked.status_code == 200, checked.text
        assert checked.json() == [{'problem': problem}] * 2
        no_foreign_data(checked.text)
        refused = [h.command(role, 'bulk.apply', bulk_body(candidate), status=409,
                             expected_fingerprint=fingerprint) for candidate in candidates]
        assert refused[0]['error'] == refused[1]['error']
        assert refused[0]['error']['code'] == 'STALE_PREVIEW'
        assert refused[0]['error']['details']['failed_index'] == 0
        no_foreign_data(json.dumps(refused))
    assert rows() == before


def test_two_organisations_see_nothing_of_each_other_and_probes_change_nothing(tenants):
    h, owner, other, sibling = tenants
    seed = h.seed
    mine = content(h, "", seed["services"][0], seed["locations"][0], seed["type"], seed["people"][0], "First-org")
    theirs = content(h, OTHER, other["service"], other["location"], other["type"], other["people"][0], "Second-org")
    first_ids = {seed["organisation_id"], seed["department_id"], sibling["id"], *seed["people"],
                 *(v for v in mine.values() if not v.startswith("/"))}
    second_ids = {other["organisation_id"], other["department_id"], *other["people"], *other["identities"].values(),
                  *(v for v in theirs.values() if not v.startswith("/"))}

    # Lists, search, counts, history and feeds read from each side carry nothing of the other. The second
    # organisation reads first: its own sign-ins and reads are its activity, not a side effect of the probes.
    assert leaks(h, [OTHER + r for r in ROLES[:5]], first_ids | {"First-org"},
                 READS + ("/api/requests/all?q=First-org",)) == []
    job = h.get(OTHER + "coordinator", "/api/jobs/" + theirs["job"])["job"]
    assert job["status"] in ("succeeded", "completed", "failed") and not any(i in json.dumps(job) for i in first_ids)
    before = digest(owner, other["organisation_id"], [other["department_id"]])
    searches = ("/api/requests/all?q=Second-org", "/api/search/references?collection=people&kind=people&q=Fictional")
    assert leaks(h, ROLES, second_ids | {"Second-org", "Fictional member B"}, READS + searches) == []
    feed = TestClient(h.app, base_url=h.settings.public_origin)
    assert not any(marker in feed.get(mine["feed"]).text for marker in second_ids | {"Second-org"})

    # Direct fetches of the other organisation's records find nothing, whoever asks.
    direct = ["/api/workspaces/" + theirs["workspace"], "/api/workspaces/" + theirs["workspace"] + "/summary",
              "/api/workspaces/" + theirs["workspace"] + "/review", "/api/jobs/" + theirs["job"],
              "/api/jobs/" + theirs["job"] + "/evidence", "/api/content/" + theirs["notice"] + "/receipts",
              "/api/people/" + other["people"][0] + "/rotations?start=2026-10-01&end=2026-10-31",
              "/api/people/" + other["people"][0] + "/scheduling-facts",
              f"/api/workspaces/{theirs['workspace']}/shifts/{theirs['shift']}/history"]
    for role in ROLES:
        for path in direct:
            response = h.client(role).get(path)
            assert response.status_code in (403, 404), (role, path, response.status_code)

    # Writes aimed at the other organisation are refused and leave every row it owns as it was.
    refused = (403, 404, 409, 422)
    h.command("coordinator", "workspace.archive", {"reason": "Cross-organisation attempt"}, theirs["workspace"], 1,
              status=refused)
    h.command("coordinator", "job.cancel", {}, theirs["job"], 1, status=refused)
    h.command("approver", "request.decide", {"decision": "approve", "reason": "Cross-organisation attempt"},
              theirs["request"], 1, status=refused)
    h.command("admin", "role.grant", {"identity_id": other["identities"][OTHER + "staff"], "role": "staff",
                                      "starts_on": "2020-01-01", "reason": "Cross-organisation attempt"},
              status=refused)
    after = digest(owner, other["organisation_id"], [other["department_id"]])
    assert [name for name in before if after[name] != before[name]] == []
