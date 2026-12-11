"""A 150-staff department whose colleagues all hold a return duty at one time: the swap picker's scale fixture."""
from datetime import date, timedelta

from sqlalchemy import insert, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.snapshots import domain_snapshot, snapshot_hash
from packages.domain.time import now as clock_now
from packages.domain.validation import evaluate
from .governance_support import identity

SOON = clock_now().date() + timedelta(days=5)  # duties stay in the future whenever the suite runs
ZOE = 'Fictional Zo\u00eb Vance'
DUTY_ONE_BLOCKED = 'Fictional Duty-One Blocked'
ALWAYS_BLOCKED = 'Fictional Always Blocked'


def day(n=0):
    return (SOON + timedelta(days=n)).isoformat()


def seed_department_swap_fixture(h):
    """Build a 150-staff department with two proposer duties and known eligible and ineligible colleagues."""
    identity(h, 'staff_two', ['staff'], h.seed['people'][1])
    identity(h, 'staff_three', ['staff'], h.seed['people'][2])
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Location, h.seed['locations'][0]).capacity = 1000
    w = h.workspace('Department swap picker rota', day(0), day(7))
    w = h.shift(w, f'{day(0)}T08:00:00+02:00', f'{day(0)}T12:00:00+02:00', people=[h.seed['people'][0]])['workspace']
    with transaction(h.app.state.engine, write=True) as db:
        names = [f'Fictional colleague {i}' for i in range(1, 145)] + [ZOE, DUTY_ONE_BLOCKED, ALWAYS_BLOCKED]
        extra = [m.Person(organisation_id=h.seed['organisation_id'], display_name=name) for name in names]
        db.add_all(extra)
        db.flush()
        by_name = {person.display_name: person.id for person in extra}
        proposer = h.seed['people'][0]
        all_people = list(h.seed['people']) + [person.id for person in extra]
        assert len(all_people) == 150
        accounts = [m.Identity(issuer='local-development', subject=f'swap-picker-{idx}', person_id=person.id,
                               display_name=person.display_name) for idx, person in enumerate(extra)]
        db.add_all(accounts)
        db.flush()
        db.add_all(m.RoleBinding(identity_id=account.id, department_id=h.seed['department_id'],
                                 role='staff', starts_on=date(2020, 1, 1)) for account in accounts)
        for model in (m.Membership, m.Eligibility, m.CapabilityGrant):
            originals = list(db.execute(select(model.__table__).where(model.person_id == proposer)).mappings())
            db.execute(insert(model), [{**dict(row), 'id': m.uid(), 'person_id': person.id}
                                       for person in extra for row in originals])

        template = db.scalar(select(m.Shift).where(m.Shift.workspace_id == w['id']))
        duty1_id = db.scalar(select(m.Assignment.id).where(m.Assignment.shift_id == template.id))

        duty2_start = template.start + timedelta(days=3)
        duty2_end = template.end + timedelta(days=3)
        duty2_shift = m.Shift(
            workspace_id=w['id'], assignment_type_id=template.assignment_type_id,
            type_revision=template.type_revision, type_snapshot=template.type_snapshot,
            location_id=template.location_id, start=duty2_start, end=duty2_end,
        )
        db.add(duty2_shift)
        db.flush()
        db.add(m.ShiftService(shift_id=duty2_shift.id, service_id=h.seed['services'][0]))
        duty2_assignment = m.Assignment(shift_id=duty2_shift.id, person_id=proposer, start=duty2_start, end=duty2_end)
        db.add(duty2_assignment)
        db.flush()
        duty2_id = duty2_assignment.id

        return_start = template.start + timedelta(days=5)
        return_end = template.end + timedelta(days=5)
        shifts, assignments, services = [], [], []
        for person_id in all_people:
            if person_id in (proposer, by_name[ALWAYS_BLOCKED]):
                continue
            shift_id = m.uid()
            shifts.append({
                'id': shift_id, 'workspace_id': w['id'],
                'assignment_type_id': template.assignment_type_id,
                'type_revision': template.type_revision,
                'type_snapshot': template.type_snapshot,
                'location_id': template.location_id,
                'start': return_start, 'end': return_end,
            })
            assignments.append({'shift_id': shift_id, 'person_id': person_id, 'start': return_start, 'end': return_end})
            services.append({'shift_id': shift_id, 'service_id': h.seed['services'][0]})
        db.execute(insert(m.Shift), shifts)
        db.execute(insert(m.Assignment), assignments)
        db.execute(insert(m.ShiftService), services)

        db.flush()

        stored = db.get(m.Workspace, w['id'])
        snapshot = domain_snapshot(db, stored, include_fairness=False)
        validation = evaluate(snapshot)
        assert validation['error_count'] == 0, validation['findings']
        stored.status = 'published'
        publication = m.Publication(
            workspace_id=stored.id, department_id=stored.department_id, sequence=1,
            starts_on=stored.starts_on, ends_on=stored.ends_on, current=True,
            published_by=stored.created_by, snapshot=snapshot, validation=validation,
            fingerprint=snapshot_hash(snapshot),
        )
        db.add(publication)
        db.flush()
        db.add_all(m.PublicationPerson(publication_id=publication.id, person_id=pid) for pid in all_people)

    # Duty-One Blocked is unavailable on day(0) (Duty 1), but free and eligible for day(3) (Duty 2).
    h.command('coordinator', 'availability.record', {
        'person_id': by_name[DUTY_ONE_BLOCKED], 'kind': 'recorded_leave', 'leave_type': 'Annual leave',
        'start': f'{day(0)}T00:00:00+02:00', 'end': f'{day(0)}T23:59:00+02:00',
        'private_reason': 'Synthetic leave blocking duty one',
    })
    return {'duty1_id': duty1_id, 'duty2_id': duty2_id, 'by_name': by_name}
