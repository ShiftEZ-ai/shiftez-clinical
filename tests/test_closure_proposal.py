"""Proposed closures: sessions whose usual people are all away are listed for review and close only on apply."""
import json

from sqlalchemy import func, select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from tests.test_series_overlap_api import reviewed
from tests.test_series_reconciliation import materialise


REASON = 'Usual people away for the whole synthetic session'
PRIVATE = 'Confidential synthetic leave note never shown in a proposal'


def series(h, name, weekday, people, service, **flags):
    return reviewed(h, s.SeriesInput(name=name, starts_on='2026-10-01', ends_on='2026-11-01',
        assignment_type_id=h.seed['type'], location_id=h.seed['locations'][0], definition={
            'anchor': '2026-10-04', 'days': [{'weekday': weekday, 'start_time': '08:00', 'end_time': '12:00'}],
            'service_ids': [h.seed['services'][service]], 'default_person_ids': people,
            'usual_assignees_fixed': True, **flags}).model_dump(mode='json'))


def away_all_week(h, person):
    h.command('coordinator', 'availability.record', {'person_id': person, 'kind': 'recorded_leave',
        'start': '2026-10-04T00:00:00+03:00', 'end': '2026-10-11T00:00:00+03:00', 'private_reason': PRIVATE})


def leave_display(h, mode):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed['department_id']).leave_reason_display = mode


def changes(h, workspace):
    with transaction(h.app.state.engine) as db:
        return db.scalar(select(func.count()).select_from(m.ChangeSet).where(m.ChangeSet.workspace_id == workspace['id']))


def test_proposal_lists_only_all_away_sessions_keeps_cover_lines_unticked_and_closes_only_on_apply(h):
    one, two, three = h.seed['people']
    leave_display(h, 'type')
    cover = h.policy({'kind': 'minimum_cover', 'minimum': 1}, scope={'service_ids': [h.seed['services'][1]]})
    # The retired flag is set on one series: it must still close nothing by itself.
    templates = [series(h, 'Synthetic Monday list', 0, [one], 0, close_when_all_usual_unavailable=True),
                 series(h, 'Synthetic Tuesday list', 1, [two], 1),
                 series(h, 'Synthetic Wednesday list', 2, [one, three], 0)]
    away_all_week(h, one)
    away_all_week(h, two)
    w = h.workspace()
    for row in templates:
        w = materialise(h, row, w)
    url = f"/api/workspaces/{w['id']}/closure-proposal"
    before = h.detail(w)['shifts']
    assert len(before) == 3 and not any(row['cancelled'] for row in before)

    proposal = h.get('coordinator', url)
    by_day = {row['start'].split('T')[0]: row for row in proposal['sessions']}
    assert set(by_day) == {'2026-10-05', '2026-10-06'}  # Wednesday keeps one usual person
    monday, tuesday = by_day['2026-10-05'], by_day['2026-10-06']
    assert monday['selected'] and monday['required_by'] == []
    assert [row['person_id'] for row in monday['away']] == [one] and monday['away'][0]['leave']['type']
    assert not tuesday['selected']
    assert [(row['rule_id'], row['name'], row['minimum']) for row in tuesday['required_by']] == [
        (cover['id'], cover['name'], 1)]
    assert PRIVATE not in json.dumps(proposal)
    # Reading the proposal, the retired flag and the absences close nothing.
    assert h.detail(w)['shifts'] == before
    h.get('staff', url, status=403)

    leave_display(h, 'none')
    hidden = h.get('coordinator', url)
    assert [row['shift_id'] for row in hidden['sessions']] == [row['shift_id'] for row in proposal['sessions']]
    assert all('leave' not in row for session in hidden['sessions'] for row in session['away'])

    counted = changes(h, w)
    applied = h.command('coordinator', 'shift.action', {'workspace_id': w['id'], 'action': 'cancel', 'reason': REASON,
        'shift_ids': [row['shift_id'] for row in proposal['sessions']]}, revision=h.detail(w)['workspace']['revision'])
    closed = {row['id'] for row in h.detail(w)['shifts'] if row['cancelled']}
    assert closed == {monday['shift_id'], tuesday['shift_id']} and changes(h, w) == counted + 1
    assert h.get('coordinator', url)['sessions'] == []

    h.command('coordinator', 'workspace.undo', {'reason': 'Reopen the proposed closures'},
              target=w['id'], revision=applied['workspace']['revision'])
    assert not any(row['cancelled'] for row in h.detail(w)['shifts'])


def test_proposal_period_must_end_after_it_starts(h):
    w = h.workspace()
    response = h.client('coordinator').get(f"/api/workspaces/{w['id']}/closure-proposal?starts_on=2026-10-08&ends_on=2026-10-08")
    assert response.status_code == 422 and response.json()['error']['code'] == 'INVALID_PERIOD'
