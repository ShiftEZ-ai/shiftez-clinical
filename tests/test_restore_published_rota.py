"""Restoring an archived published rota follows the rule of Publish (issue 4840). It is in force again at once, so what
changed while no check counted its duties is solved first, or excused with a reason, and never passes silently. A reason is
enough only from somebody who could approve their own rota alone: Restore is no way round the second person."""
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.domain.quotas import METRIC_VERSION
from .governance_support import identity
from .test_planning_groups_drafts import edit
from .test_archived_rota_days import archive, create, finished, kept, published, rotas  # noqa: F401

NIGHT = '2026-10-10T18:00:00+02:00', '2026-10-11T00:00:00+02:00'
DAY = '2026-10-11T06:00:00+02:00', '2026-10-11T10:00:00+02:00'


def effect(h, archived, role='coordinator', status=200):
    return h.get(role, f"/api/workspaces/{archived['id']}/restore-effect", status=status)


def restore(h, archived, status=200, reasons=(), role='coordinator'):
    return h.command(role, 'workspace.restore', {'reason': 'Needed again', 'acknowledgements': [
        {'cause_id': key, 'reason': reason} for key, reason in reasons]}, archived['id'], archived['revision'], status=status)


def with_night(h, typ=None):
    """The October rota, 4–10 October, with a night on its last day."""
    w = h.workspace('October rota')
    return h.publish(h.shift(w, *NIGHT, typ=typ)['workspace'])


def next_rota(h, people=None):
    """Published while the October rota is archived: a day duty in the morning after its last night."""
    w = h.workspace('Next rota', '2026-10-11', '2026-10-18')
    return h.publish(h.shift(w, *DAY, people=people)['workspace'])


def notices(h, publication_id):
    with transaction(h.app.state.engine) as db:
        return [row.event_key for row in db.scalars(select(m.Outbox).where(m.Outbox.kind == 'publication').order_by(m.Outbox.seq))
                if row.payload['publication_id'] == publication_id]


def archived_long_ago(h, archived):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Workspace, archived['id']).archived_at = m.now() - timedelta(hours=2)
        db.execute(m.Outbox.__table__.update().values(state='available_in_app'))


def test_undoing_an_archive_at_once_is_one_press_and_tells_nobody(rotas):  # noqa: F811
    h = rotas
    publication = with_night(h)
    archived = archive(h, publication)
    found = effect(h, archived)
    assert found['unchanged'] is True and found['conflicts'] == []
    assert restore(h, archived)['workspace']['status'] == 'published'
    assert len(notices(h, publication['publication_id'])) == 1  # its own publication, nothing since


def test_restored_later_whoever_was_told_of_the_withdrawal_is_told_once(rotas):  # noqa: F811
    h = rotas
    publication = with_night(h)
    archived = archive(h, publication)
    archived_long_ago(h, archived)
    assert effect(h, archived)['conflicts'] == []
    restore(h, archived)
    first, again = notices(h, publication['publication_id'])
    assert first == 'publication:' + publication['publication_id'] and again.startswith(first + ':restored:')


@pytest.mark.parametrize('nights_only', [False, True])
def test_a_short_rest_with_a_rota_published_meanwhile_is_named_and_stops_restore(rotas, nights_only):  # noqa: F811
    h = rotas
    night = h.configure('assignment_types', {'name': 'Night duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]}})['record']['id']
    h.policy({'kind': 'min_rest', 'hours': 11}, {'assignment_type_ids': [night]} if nights_only else None)
    archived = archive(h, with_night(h, night))
    later = next_rota(h)
    [row] = effect(h, archived)['conflicts']
    assert (row['kind'], row['code'], row['what'], row['person_id']) == (
        'solve', 'MIN_REST', '6 h of rest, 11 h needed', h.seed['people'][0])
    assert [(d['rota'], d['restored']) for d in row['duties']] == [('October rota', True), ('Next rota', False)]
    refused = restore(h, archived, status=409)['error']
    assert refused['code'] == 'RESTORE_CONFLICTS' and refused['details']['conflicts'] == [row]
    assert 'change the later rota, or change this one before it comes back' in refused['message']
    # A reason never excuses rest.
    assert restore(h, archived, status=409, reasons=[(row['key'], 'We need everybody')])['error']['code'] == 'RESTORE_CONFLICTS'
    assert h.detail(archived)['workspace']['archived_at']

    # Way out 1: the later rota gives the duty to somebody else.
    change = h.workspace('Next rota', '2026-10-11', '2026-10-18', base=later['publication_id'])
    [duty] = h.detail(change)['shifts']
    change = edit(h, change, duty, [{'person_id': h.seed['people'][1], 'start': duty['start'], 'end': duty['end']}])['workspace']
    h.publish(change)
    assert effect(h, archived)['conflicts'] == []
    assert restore(h, archived)['workspace']['archived_at'] is None


def test_the_rota_can_be_changed_before_it_comes_back_and_takes_the_place_of_the_archived_one(rotas):  # noqa: F811
    h = rotas
    h.policy({'kind': 'min_rest', 'hours': 11})
    publication = with_night(h)
    pid = publication['publication_id']
    archived = archive(h, publication)
    next_rota(h)
    draft = create(h, '2026-10-04', '2026-10-11', name='October rota', replaces_publication_id=pid)['workspace']
    assert kept(h, workspace_id=draft['id']) == []
    [duty] = h.detail(draft)['shifts']
    assert [p['person_id'] for p in duty['participants']] == [h.seed['people'][0]]
    # It is checked as a whole, so the short rest stops it like any other draft.
    draft = h.detail(draft)['workspace']
    assert h.lifecycle(draft, 'submit', status=422)['error']['code'] == 'VALIDATION_FAILED'
    draft = edit(h, draft, duty, [{'person_id': h.seed['people'][1], 'start': duty['start'], 'end': duty['end']}])['workspace']
    done = h.publish(draft)
    rows = {p['id']: p for p in h.get('coordinator', '/api/publications')['publications']}
    assert rows[done['publication_id']]['current'] and rows[done['publication_id']]['supersedes_id'] == pid
    assert rows[pid]['current'] is False
    # It was archived before its first day, so its people last knew of no duty: each hears of their own.
    with transaction(h.app.state.engine) as db:
        event = db.scalar(select(m.Outbox).where(m.Outbox.event_key == 'publication:' + done['publication_id']))
        assert {pid: (len(c['removed']), len(c['added'])) for pid, c in event.payload['person_changes'].items()} == {h.seed['people'][1]: (0, 1)}
    # The archived one is an earlier version now and never a second rota in force.
    held = h.detail(archived)['workspace']
    assert held['allowed_actions'] == []
    refused = restore(h, held, status=409)['error']
    assert refused['code'] == 'ARCHIVED_DAYS_TAKEN' and '“October rota” was published for all of its days' in refused['message']


def on_leave(h, person):
    h.command('coordinator', 'availability.record', {'person_id': person, 'kind': 'recorded_leave', 'private_reason': 'Private note',
              'start': '2026-10-10T00:00:00+02:00', 'end': '2026-10-11T00:00:00+02:00'})


def may_approve_own_work(h, name='planner_and_approver', roles=('coordinator', 'approver')):
    """Somebody with these roles and the permission to approve their own rotas."""
    ident = identity(h, name, list(roles))
    h.command('admin', 'self_approval.grant', {'identity_id': ident, 'actions': ['rota.approve'], 'starts_on': '2026-01-01',
              'ends_on': '2027-01-01', 'reason': 'One planner this year'})
    return name


def excused(h):
    with transaction(h.app.state.engine) as db:
        return [(row.reason, row.detail) for row in db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == 'workspace.restore'))
                if (row.detail or {}).get('excused')]


def test_leave_approved_meanwhile_needs_a_second_person_through_the_draft(rotas):  # noqa: F811
    h = rotas
    person = h.seed['people'][0]
    archived = archive(h, with_night(h))
    on_leave(h, person)
    found = effect(h, archived)
    [row] = found['conflicts']
    assert (row['kind'], row['code'], row['person_id'], found['alone']) == ('reason', 'UNAVAILABLE', person, False)
    assert 'Private note' not in str(found)
    # A reason alone is no way round the second person.
    for reasons in ((), [(row['key'], 'Agreed with the person')]):
        refused = restore(h, archived, status=409, reasons=reasons)['error']
        assert refused['code'] == 'RESTORE_CONFLICTS' and 'A second person has to approve this' in refused['message']
    assert excused(h) == [] and h.detail(archived)['workspace']['archived_at']
    # The draft: the same person with a reason, then somebody else's approval.
    draft = create(h, found['starts_on'], found['ends_on'], replaces_publication_id=found['publication_id'])['workspace']
    [duty] = h.detail(draft)['shifts']
    draft = edit(h, draft, duty, duty['participants'], override_reason='Agreed with the person')['workspace']
    done = h.publish(draft)
    rows = {p['id']: p for p in h.get('coordinator', '/api/publications')['publications']}
    assert rows[done['publication_id']]['current'] and not rows[found['publication_id']]['current']


def test_who_may_approve_their_own_work_restores_with_a_reason_kept_with_person_and_duty(rotas):  # noqa: F811
    h = rotas
    person, role = h.seed['people'][0], may_approve_own_work(h)
    archived = archive(h, with_night(h))
    on_leave(h, person)
    found = effect(h, archived, role)
    [row] = found['conflicts']
    assert found['alone'] is True and row['kind'] == 'reason'
    assert 'Give a reason' in restore(h, archived, status=409, role=role)['error']['message']
    restored = restore(h, archived, role=role, reasons=[(row['key'], 'Agreed with the person')])['workspace']
    assert restored['archived_at'] is None
    [(reason, detail)] = excused(h)
    assert reason == 'Agreed with the person'
    assert detail['person_id'] == person and detail['shift_ids'] == [row['duties'][0]['shift_id']]
    # Marked as their own decision, and told to approvers and auditors, as at Approve.
    with transaction(h.app.state.engine) as db:
        marks = [e.detail['self_approved'] for e in db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == 'workspace.restore'))
                 if (e.detail or {}).get('self_approved')]
        assert [[mark['action'] for mark in used] for used in marks] == [['rota.approve']]
        assert len(list(db.scalars(select(m.Outbox).where(m.Outbox.kind == 'self_approval')))) == 1


def test_the_permission_alone_never_replaces_a_seat_it_could_not_fill_at_approve(h):
    # Without an approver's role they could not approve the draft either.
    planner = may_approve_own_work(h, 'planner_only', ['coordinator'])
    both = may_approve_own_work(h)
    archived = archive(h, with_night(h))
    on_leave(h, h.seed['people'][0])
    assert (effect(h, archived, planner)['alone'], effect(h, archived, both)['alone']) == (False, True)
    # Two approvals: nobody fills both seats.
    route = h.command('admin', 'review_route.create', {'name': 'Two approvals', 'purpose': 'rota', 'starts_on': '2020-01-01',
        'definition': {'steps': [{'key': 'clinical', 'label': 'Two approvals', 'approvals_required': 2}]}, 'reason': 'Two people'})['route']
    h.command('approver', 'review_route.activate', {'reason': 'Two people'}, route['id'], route['revision'])
    found = effect(h, archived, both)
    assert found['alone'] is False
    refused = restore(h, archived, status=409, role=both, reasons=[(c['key'], 'Agreed') for c in found['conflicts']])
    assert 'A second person has to approve this' in refused['error']['message']


def test_the_permission_never_excuses_a_short_rest(h):
    h.policy({'kind': 'min_rest', 'hours': 11})
    role = may_approve_own_work(h)
    archived = archive(h, with_night(h))
    next_rota(h)
    [row] = effect(h, archived, role)['conflicts']
    assert row['kind'] == 'solve'
    refused = restore(h, archived, status=409, role=role, reasons=[(row['key'], 'We need everybody')])['error']
    assert 'Solve this first' in refused['message']


def test_advice_is_shown_and_asks_for_nothing(rotas):  # noqa: F811
    h = rotas
    h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'rolling'}, severity='advisory')
    archived = archive(h, with_night(h))
    next_rota(h)
    found = effect(h, archived)
    assert found['conflicts'] == [] and found['alone'] is False
    assert (h.seed['people'][0], 'MAX_DUTIES') in {(row['person_id'], row['code']) for row in found['advice']}
    assert restore(h, archived)['workspace']['archived_at'] is None
    assert excused(h) == []


def leaves(h, person):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Person, person).active = False


def test_a_person_who_has_left_stops_restore_until_the_duty_is_solved(rotas):  # noqa: F811
    h = rotas
    archived = archive(h, with_night(h))
    leaves(h, h.seed['people'][0])
    row = next(c for c in effect(h, archived)['conflicts'] if c['code'] == 'PERSON_INACTIVE')
    assert row['kind'] == 'solve' and row['what'] == 'No longer active here'
    assert restore(h, archived, status=409)['error']['code'] == 'RESTORE_CONFLICTS'
    # The way out works for a person no edit could add any more: the draft opens with them on it, to be replaced.
    found = effect(h, archived)
    draft = create(h, found['starts_on'], found['ends_on'], replaces_publication_id=found['publication_id'])['workspace']
    assert len(h.detail(draft)['shifts'][0]['participants']) == 1


def test_a_rota_that_is_over_shows_its_conflicts_and_comes_back(rotas):  # noqa: F811
    h = rotas
    publication = finished(h)
    archived = archive(h, publication)
    archived_long_ago(h, archived)
    leaves(h, h.seed['people'][0])
    assert {c['kind'] for c in effect(h, archived)['conflicts']} == {'over'}
    assert restore(h, archived)['workspace']['archived_at'] is None
    assert len(notices(h, publication['publication_id'])) == 1  # nobody is told of duties that are over


def test_a_double_booking_with_another_department_is_found_without_naming_it(rotas):  # noqa: F811
    h = rotas
    archived = archive(h, with_night(h))
    foreign = h.shift(h.workspace('Rota over there', '2026-10-11', '2026-10-18'), *DAY)['workspace']
    [duty] = h.detail(foreign)['shifts']
    coordinator = h.seed['identities']['coordinator']
    start, end = (datetime.fromisoformat(value) for value in NIGHT)
    with transaction(h.app.state.engine, write=True) as db:
        other = m.Department(organisation_id=h.seed['organisation_id'], name='Department over there')
        db.add(other)
        db.flush()
        workspace = db.get(m.Workspace, foreign['id'])
        for row in (db.get(m.Shift, duty['id']), *db.scalars(select(m.Assignment).where(m.Assignment.shift_id == duty['id']))):
            row.start, row.end = start, end
        workspace.starts_on = start.date()
        db.flush()
        workspace.department_id, workspace.status = other.id, 'published'
        db.flush()
        db.add(m.Publication(department_id=other.id, workspace_id=workspace.id, sequence=1, starts_on=workspace.starts_on,
            ends_on=workspace.ends_on, published_by=coordinator, snapshot={'shifts': []}, validation={'contracts': {'block_quota': METRIC_VERSION, 'programmes': 'programmes-v1'}}, fingerprint='0' * 64))
    found = effect(h, archived)
    row = next(c for c in found['conflicts'] if c['code'] == 'TIME_OVERLAP')
    assert row['kind'] == 'solve' and row['what'] == 'Double booking'
    assert sorted(d.get('outside', False) for d in row['duties']) == [False, True]
    assert 'over there' not in str(found)
    refused = restore(h, archived, status=409)
    assert 'over there' not in str(refused)


def test_a_rota_published_between_the_preview_and_the_press_is_still_found(rotas):  # noqa: F811
    h = rotas
    h.policy({'kind': 'min_rest', 'hours': 11})
    archived = archive(h, with_night(h))
    assert effect(h, archived)['conflicts'] == []
    next_rota(h)
    refused = restore(h, archived, status=409)['error']
    assert [c['code'] for c in refused['details']['conflicts']] == ['MIN_REST']


def test_after_restore_checks_cover_alerts_and_drafts_know_the_rota_again(rotas):  # noqa: F811
    from apps.worker.cover_alerts import due_checks
    h = rotas
    h.policy({'kind': 'min_rest', 'hours': 11})
    publication = with_night(h)
    archived = archive(h, publication)
    draft = h.shift(create(h, '2026-10-11', '2026-10-18')['workspace'], *DAY)['workspace']
    before = datetime.fromisoformat(NIGHT[0]) - timedelta(hours=1)

    def known():
        w = h.detail(draft)['workspace']
        checked = h.command('coordinator', 'workspace.validate', {'reason': 'Check again'}, w['id'], w['revision'])
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Department, h.seed['department_id']).cover_alert_lead_hours = [2]
            db.flush()
            alerts = {check['publication_id'] for check in due_checks(db, before, 100)}
        return 'MIN_REST' in {f['code'] for f in checked['validation']['findings']}, publication['publication_id'] in alerts
    assert known() == (False, False)
    found = effect(h, archived)
    # A draft never stops Restore: its own check finds the short rest. It is named.
    assert found['conflicts'] == [] and [row['name'] for row in found['drafts']] == ['Planned again']
    restore(h, archived)
    assert known() == (True, True)
    assert h.get('coordinator', f"/api/workspaces/{draft['id']}/fix-list")['summary']['must'] >= 1


def test_only_who_may_restore_sees_what_would_come_into_conflict(h):
    archived = archive(h, with_night(h))
    effect(h, archived, 'staff', status=403)
    effect(h, archived, 'approver', status=403)


def duties(h, name, start, end, *rows):
    """A published rota of one person: (day, from, to, type)."""
    w = h.workspace(name, start, end)
    for day, a, b, *typ in rows:
        w = h.shift(w, f'2026-{day}T{a}:00+02:00', f'2026-{day}T{b}:00+02:00', typ=typ[0] if typ else None)['workspace']
    return h.publish(w)


def not_worked(h, publication):
    w = h.detail(publication['workspace'])['workspace']
    return h.command('coordinator', 'workspace.archive', {'reason': 'Only a trial', 'worked': False}, w['id'], w['revision'])['workspace']


WEEK = [pytest.param({'kind': 'max_hours', 'hours': 20, 'window': 'week'}, 'MAX_HOURS', id='hours'),
        pytest.param({'kind': 'max_consecutive_days', 'maximum': 5}, 'CONSECUTIVE_DAYS', id='days')]
RUNNING = [(day, '08:00', '12:00') for day in ('09-30', '10-01', '10-02', '10-03', '10-04')]  # it is 3 October, 09:00


@pytest.mark.parametrize('earlier_one', [False, True], ids=['running rota restored', 'earlier rota restored'])
@pytest.mark.parametrize('rule, code', WEEK)
def test_a_limit_broken_by_duties_still_to_come_is_never_over(rotas, rule, code, earlier_one):  # noqa: F811
    """The check hangs a limit on the first duty in the rota, which has long ended: what counts is what is still to come."""
    h = rotas
    h.policy(rule)
    if earlier_one:  # the later duties are in the other rota
        archived = not_worked(h, duties(h, 'Earlier rota', '2026-09-28', '2026-09-30', ('09-29', '08:00', '12:00')))
        duties(h, 'Running rota', '2026-09-30', '2026-10-11', *RUNNING)
    else:
        archived = archive(h, duties(h, 'Running rota', '2026-09-30', '2026-10-11', *RUNNING))
        duties(h, 'Earlier rota', '2026-09-28', '2026-09-30', ('09-29', '08:00', '12:00'))
    [row] = effect(h, archived)['conflicts']
    assert row['code'] == code and row['kind'] in ('solve', 'reason')
    # Named are the duties that can still be changed: the running one and the next.
    assert [(d['start'][:10], d['rota']) for d in row['duties']] == [('2026-10-03', 'Running rota'), ('2026-10-04', 'Running rota')]
    assert restore(h, archived, status=409)['error']['code'] == 'RESTORE_CONFLICTS'
    assert h.detail(archived)['workspace']['archived_at']


@pytest.mark.parametrize('rule, code', WEEK)
def test_a_limit_broken_by_worked_duties_alone_is_over_while_its_week_still_runs(rotas, rule, code):  # noqa: F811
    h = rotas
    other = h.configure('assignment_types', {'name': 'Other duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]}})['record']['id']
    h.policy(rule, {'assignment_type_ids': [h.seed['type']]})
    worked = [*RUNNING[:3], ('10-03', '04:00', '08:00')]
    # Tomorrow's duty is of a type this limit does not count.
    archived = not_worked(h, duties(h, 'Running rota', '2026-09-30', '2026-10-11', *worked, ('10-04', '08:00', '12:00', other)))
    duties(h, 'Earlier rota', '2026-09-28', '2026-09-30', ('09-28', '08:00', '12:00'), ('09-29', '08:00', '12:00'))
    assert {(c['code'], c['kind']) for c in effect(h, archived)['conflicts']} == {(code, 'over')}
    assert restore(h, archived)['workspace']['archived_at'] is None


def test_a_limit_added_meanwhile_leaves_the_rota_as_published_and_a_safety_rule_does_not(rotas):  # noqa: F811
    """A published rota keeps the limits it was published with; only safety rules reach it later. Restored, it is the same."""
    h = rotas
    archived = archive(h, duties(h, 'October rota', '2026-10-04', '2026-10-11', ('10-05', '08:00', '12:00'), ('10-06', '08:00', '12:00')))
    h.policy({'kind': 'max_consecutive_days', 'maximum': 1})
    found = effect(h, archived)
    assert (found['unchanged'], found['conflicts'], found['advice']) == (False, [], [])
    archived = archive(h, restore(h, archived))
    h.policy({'kind': 'max_consecutive_duty_days', 'assignment_type_ids': [h.seed['type']], 'maximum': 1})
    assert {(c['code'], c['kind']) for c in effect(h, archived)['conflicts']} == {('CONSECUTIVE_DUTY_DAYS', 'solve')}
    assert restore(h, archived, status=409)['error']['code'] == 'RESTORE_CONFLICTS'


def test_a_rota_comes_back_where_a_goal_a_quota_and_a_sharing_rule_find_something(rotas):  # noqa: F811
    """Their findings can lack a session, a person or an end. None of them is a reason to fail."""
    h = rotas
    a, b = h.seed['people'][:2]
    h.policy({'kind': 'balance_goal', 'metric': 'duties', 'period': 'month'}, severity='advisory')
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01', 'metric': 'duties', 'comparison': 'target',
              'amount': 9}, {'person_id': a}, severity='advisory')
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01', 'metric': 'duties', 'comparison': 'maximum',
              'amount': 1}, {'person_id': b}, severity='advisory')
    h.policy({'kind': 'spread_evenly', 'holder': 'supervisors', 'within': 'calendar_week', 'mode': 'levelled', 'maximum_gap': 1},
             severity='advisory')
    archived = archive(h, duties(h, 'October rota', '2026-10-04', '2026-10-11', *((f'10-0{n}', '08:00', '12:00') for n in (4, 5, 6))))
    duties(h, 'Next rota', '2026-10-11', '2026-10-18', *((f'10-{n}', '08:00', '12:00') for n in (11, 12, 13)))
    found = effect(h, archived)
    assert found['unchanged'] is False and found['conflicts'] == []
    assert restore(h, archived)['workspace']['archived_at'] is None


@pytest.mark.parametrize('without', [('shift_id',), ('shift_id', 'end'), ('shift_id', 'start', 'end'), ('shift_id', 'person_id'),
                                     ('shift_id', 'person_id', 'start', 'end'), ('person_id', 'end'), ('detail',), ('start',)])
@pytest.mark.parametrize('kind', ['solve', 'reason', 'advice'])
def test_every_shape_of_finding_is_answered(h, monkeypatch, without, kind):
    """Whatever a rule leaves out, Restore answers, and a finding with no end in sight is never called over."""
    from apps.api.services import restore_check
    archived = archive(h, with_night(h))
    h.policy({'kind': 'max_consecutive_days', 'maximum': 9})  # something changed, so it is looked at
    own = restore_check.own_findings

    def one(db, workspace, publication):
        *_, data = own(db, workspace, publication)
        [duty] = [s for s in data['shifts'] if s['workspace_id'] == workspace.id]
        finding = {'code': 'SYNTHETIC', 'severity': 'error', 'message': 'Synthetic finding', 'rule_id': None, 'shift_id': duty['id'],
                   'person_id': duty['participants'][0]['person_id'], 'start': duty['start'], 'end': duty['end'], 'detail': {}}
        finding.update(dict.fromkeys(without))
        return *([finding] if kind == name else [] for name in ('solve', 'reason', 'advice')), data
    monkeypatch.setattr(restore_check, 'own_findings', one)
    found = effect(h, archived)
    [row] = found['advice'] if kind == 'advice' else found['conflicts']
    assert row['kind'] == kind and row['what'] == 'Synthetic finding'
