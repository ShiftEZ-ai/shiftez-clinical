"""Fictional identities and deterministic expected-result governance fixtures."""
from datetime import date
from apps.api import models as m
from apps.api.db import transaction
from apps.api.serialization import record

# Every parent outbox row records the delivery switches at enqueue (issue 2499); the seed has all delivery off.
DELIVERY_OFF = {'smtp': False, 'microsoft': False, 'push': False}


def identity(h, username, roles, person=None, department=None):
    with transaction(h.app.state.engine, write=True) as db:
        row = m.Identity(issuer="local-development", subject=username, display_name="Fictional " + username,
                         password_hash=db.get(m.Identity, h.seed["identities"]["staff"]).password_hash, person_id=person)
        db.add(row); db.flush()
        for role in roles:
            db.add(m.RoleBinding(identity_id=row.id, department_id=department or h.seed["department_id"],
                                role=role, starts_on=date(2020, 1, 1)))
        h.seed["identities"][username] = row.id
    return row.id


def without_current_duty_revisions(h, role, read):
    """Verify live duty stamps before comparing issued or windowed evidence."""
    current = h.get(role, '/api/me')['organisation']
    evidence = read.copy()
    assert evidence.pop('current_input_revision') == current['input_revision']
    assert evidence.pop('current_availability_revision') == current['availability_revision']
    return evidence


def second_department(h):
    from apps.api.services import contacts

    with transaction(h.app.state.engine, write=True) as db:
        row = m.Department(organisation_id=h.seed["organisation_id"], name="Synthetic separate department")
        db.add(row)
        db.flush()
        contacts.seed(db, row.id)
        department_id = row.id
    identity(h, "separate-admin", ["admin"], department=department_id)
    identity(h, "separate-staff", ["staff"], department=department_id)
    return department_id


def add_department_people(h, db, people):
    """Insert synthetic people with the same affiliation as a catalogue create."""
    rows = list(people)
    db.add_all(rows)
    db.flush()
    db.add_all(m.DefinitionHistory(department_id=h.seed["department_id"], kind="people", object_id=row.id,
        object_revision=row.revision, snapshot=record(row), actor_id=h.seed["identities"]["admin"],
        reason="Synthetic fixture affiliation") for row in rows)


def add_current_rank(h, *person_ids):
    for person_id in person_ids:
        h.command("coordinator", "membership.create", {
            "person_id": person_id, "category_id": h.seed["category"], "starts_on": "2020-01-01"})


def retirement_vote(h, row, reason, *, department=None):
    role = "retirement_approver"
    if role not in h.seed["identities"]:
        identity(h, role, ["approver"], department=department)
    return h.command(role, "policy.retire", {"reason": reason}, row["id"], row["revision"])


def retire_rule(h, row, reason, *, role="approver", department=None):
    """Complete ordinary retirement or its two-person safety decision in test setup."""
    first = h.command(role, "policy.retire", {"reason": reason}, row["id"], row["revision"])
    if first.get("approval", {}).get("complete", True):
        return first
    return retirement_vote(h, row, reason, department=department)


def developer(h):
    """The owner's set-up: department Admin plus Developer (system work: feedback triage, audit log, Operations)."""
    if 'developer' not in h.seed['identities']:
        identity(h, 'developer', ['admin', 'operator'])
    return 'developer'


def route(h, steps=None, urgent=None, start="2026-10-01", end=None, activate=True):
    definition = {"steps": steps or [{"key": "clinical", "label": "Clinical review", "role": "approver"}]}
    if urgent is not None:
        definition["urgent_steps"] = urgent
    row = h.command("admin", "review_route.create", {"name": "Constructed review route", "starts_on": start,
        "ends_on": end, "definition": definition, "reason": "Synthetic configuration, not hospital policy"})["route"]
    if activate:
        row = h.command("approver", "review_route.activate", {"reason": "Independent activation"}, row["id"], row["revision"])["route"]
    return row


def transition(h, row, action, role="staff", payload=None, status=200, key=None):
    return h.command(role, "swap." + action, payload or {"reason": "Explicit synthetic consent decision"},
                     row["id"], row["revision"], status=status, key=key)


def swap_automation(h, prepare, publish):
    """Switch the department's automatic swap preparation and publication (both on by default)."""
    me = h.get("admin", "/api/me")
    org, dept = me["organisation"], me["department"]
    h.command("admin", "department.settings", {"department_name": dept["name"], "department_revision": dept["revision"],
              "organisation_name": org["name"], "timezone": org["timezone"], "week_start": org["week_start"],
              "swap_auto_prepare": prepare, "swap_auto_publish": publish, "reason": "Synthetic swap automation"},
              dept["id"], org["revision"])
