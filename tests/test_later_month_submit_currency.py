"""A rota's lifecycle affects a saved check when the reader consumes its scheduling inputs."""
from datetime import date

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services.fairness import rebuild
from tests.test_block_quotas import quota
from tests.test_fairness import ledger
from tests.test_staff_wishes import wish
from tests.test_standing_wishes import configure, override, standing

DATABASES = ['h', pytest.param('pg', marks=pytest.mark.postgres)]


def input_revision(h):
    with transaction(h.app.state.engine) as db:
        return db.get(m.Organisation, h.seed['organisation_id']).input_revision


def month(h, name, start, end, day):
    return h.shift(h.workspace(name, start, end), start=f'{day}T08:00:00+03:00', end=f'{day}T12:00:00+03:00')['workspace']


def attention(h, role):
    return {item['key']: item for item in h.get(role, '/api/home')['attention']}


def home_check_current(h, workspace):
    rows = h.get('coordinator', f"/api/home/rotas?start={workspace['starts_on']}&end={workspace['ends_on']}")['workspaces']
    [reader] = [row for row in rows if row['id'] == workspace['id']]
    return reader['health']['checked'] and reader['health']['fresh']


@pytest.mark.parametrize('database', DATABASES)
def test_later_month_submit_keeps_an_earlier_submitted_rota_current(database, request):
    h = request.getfixturevalue(database)
    first = month(h, 'Month A', '2026-10-01', '2026-11-01', '2026-10-05')
    later = month(h, 'Month B', '2026-11-01', '2026-12-01', '2026-11-09')
    first = h.lifecycle(first, 'submit')['workspace']
    before, revision = h.snapshot(first)['fingerprint'], input_revision(h)
    assert attention(h, 'approver')['reviews']['count'] == 1

    later = h.lifecycle(later, 'submit')['workspace']

    # Month A's wish-budget window ends where month B starts: nothing month A reads changed.
    assert input_revision(h) == revision
    detail = h.detail(first)
    assert h.snapshot(first)['fingerprint'] == before == detail['workspace']['submitted_fingerprint'] == detail['current_fingerprint']
    assert attention(h, 'approver')['reviews']['count'] == 2
    assert 'resubmit' not in attention(h, 'coordinator')
    h.lifecycle(later, 'approve', 'approver')
    assert input_revision(h) == revision
    assert 'resubmit' not in attention(h, 'coordinator')


@pytest.mark.parametrize('database', DATABASES)
def test_submit_inside_a_reader_window_still_marks_the_reader_out_of_date(database, request):
    """Budget 10 a month. Submitting the first half reserves 3 + 3 standing points and a 4-point one-off, so the
    amendment of the published second half no longer funds 19 Oct: a real input change of that draft."""
    h = request.getfixturevalue(database)
    configure(h, wish_period='month', wish_budget_points=10)
    other = h.seed['people'][1]
    wish(h, '2026-10-07', points=4)
    saved = standing(h, points=3)['wish']
    base = h.shift(h.workspace('Published second half', '2026-10-15', '2026-11-01'), people=[other],
                   start='2026-10-19T08:00:00+03:00', end='2026-10-19T12:00:00+03:00')['workspace']
    override(h, saved, workspace_id=base['id'], skip=True)
    draft = h.workspace('Amend second half', '2026-10-15', '2026-11-01', base=h.publish(base)['publication_id'])
    first = h.shift(h.workspace('First half', '2026-10-01', '2026-10-15'), people=[other],
                    start='2026-10-05T08:00:00+03:00', end='2026-10-05T12:00:00+03:00')['workspace']
    before, revision = h.snapshot(draft), input_revision(h)
    assert [w['first_day'] for w in before['wishes'] if w.get('standing_wish_id')] == ['2026-10-19']

    h.lifecycle(first, 'submit')

    after = h.snapshot(draft)
    assert [w['first_day'] for w in after['wishes'] if w.get('standing_wish_id')] == []
    assert after['fingerprint'] != before['fingerprint']
    assert input_revision(h) == revision + 1


@pytest.mark.parametrize('database', DATABASES)
def test_a_frozen_longer_wish_period_still_reads_the_later_month(database, request):
    """Month A's baseline freezes quarter budgets, so its window reaches into month B after the department
    switches to monthly budgets."""
    h = request.getfixturevalue(database)
    configure(h, wish_period='quarter', wish_budget_points=10)
    first = month(h, 'Month A', '2026-10-01', '2026-11-01', '2026-10-05')
    later = month(h, 'Month B', '2026-11-01', '2026-12-01', '2026-11-09')
    configure(h, wish_period='month', wish_budget_points=10)
    h.lifecycle(h.detail(first)['workspace'], 'submit')
    revision = input_revision(h)

    h.lifecycle(h.detail(later)['workspace'], 'submit')

    assert input_revision(h) == revision + 1


@pytest.mark.parametrize('database', DATABASES)
def test_an_unrelated_publication_keeps_a_review_current_and_writes_its_ledger(database, request):
    h = request.getfixturevalue(database)
    assert any(p['definition']['rule'].get('id') == 'fair_share' and p['status'] == 'active'
               for p in h.get('coordinator', '/api/catalogues')['policies'])
    first = month(h, 'First month', '2026-10-01', '2026-11-01', '2026-10-05')
    later = month(h, 'Later month', '2027-02-01', '2027-03-01', '2027-02-09')
    later = h.lifecycle(h.lifecycle(later, 'submit')['workspace'], 'approve', 'approver')['workspace']
    first = h.lifecycle(first, 'submit')['workspace']
    before, revision = h.snapshot(first)['fingerprint'], input_revision(h)
    assert home_check_current(h, first)

    publication_id = h.lifecycle(later, 'publish')['publication_id']

    assert input_revision(h) == revision
    assert home_check_current(h, first)
    assert h.snapshot(first)['fingerprint'] == before == first['submitted_fingerprint']
    assert 'resubmit' not in attention(h, 'coordinator')
    assert h.lifecycle(first, 'approve', 'approver')['workspace']['status'] == 'approved'
    rows = ledger(h, publication_id=publication_id)
    assert (h.seed['people'][0], None, 'duties', date(2027, 2, 9), 1.0, None) in rows

    revision = input_revision(h)
    with transaction(h.app.state.engine, write=True) as db:
        assert rebuild(db, db.get(m.Publication, publication_id)) == len(rows)
    assert input_revision(h) == revision + 1


@pytest.mark.parametrize('database', DATABASES)
def test_a_publication_inside_the_snapshot_window_invalidates_its_reader(database, request):
    h = request.getfixturevalue(database)
    first = month(h, 'First month', '2026-10-01', '2026-11-01', '2026-10-05')
    later = month(h, 'Next month', '2026-11-01', '2026-12-01', '2026-11-09')
    later = h.lifecycle(h.lifecycle(later, 'submit')['workspace'], 'approve', 'approver')['workspace']
    first = h.lifecycle(first, 'submit')['workspace']
    before, revision = h.snapshot(first)['fingerprint'], input_revision(h)
    assert home_check_current(h, first)

    h.lifecycle(later, 'publish')

    assert input_revision(h) == revision + 1
    assert not home_check_current(h, first)
    assert h.snapshot(first)['fingerprint'] != before
    assert 'resubmit' in attention(h, 'coordinator')
    refused = h.lifecycle(first, 'approve', 'approver', status=409)
    assert refused['error']['code'] == 'STALE_INPUTS'


@pytest.mark.parametrize('database', DATABASES)
def test_a_publication_outside_the_schedule_window_can_change_a_quota(database, request):
    h = request.getfixturevalue(database)
    quota(h, starts_on='2026-10-01', ends_on='2027-03-01')
    first = month(h, 'First month', '2026-10-01', '2026-11-01', '2026-10-05')
    later = month(h, 'Later month', '2027-02-01', '2027-03-01', '2027-02-09')
    later = h.lifecycle(h.lifecycle(later, 'submit')['workspace'], 'approve', 'approver')['workspace']
    first = h.lifecycle(first, 'submit')['workspace']
    before, revision = h.snapshot(first), input_revision(h)
    assert home_check_current(h, first)

    h.lifecycle(later, 'publish')

    after = h.snapshot(first)
    assert input_revision(h) == revision + 1
    assert not home_check_current(h, first)
    assert after['fingerprint'] != before['fingerprint']
    assert {row['workspace_id'] for row in before['shifts']} == {first['id']}
    assert {row['workspace_id'] for row in after['shifts']} == {first['id'], later['id']}


@pytest.mark.parametrize('database', DATABASES)
@pytest.mark.parametrize('wishes', [False, True], ids=['fairness-history', 'wish-debt'])
def test_an_earlier_publication_invalidates_a_later_check_that_reads_history(database, request, wishes):
    h = request.getfixturevalue(database)
    if wishes:
        wish(h, '2026-10-05', points=4)
        wish(h, '2027-02-09', points=2)
    first = month(h, 'First month', '2026-10-01', '2026-11-01', '2026-10-05')
    later = month(h, 'Later month', '2027-02-01', '2027-03-01', '2027-02-09')
    first = h.lifecycle(h.lifecycle(first, 'submit')['workspace'], 'approve', 'approver')['workspace']
    later = h.lifecycle(later, 'submit')['workspace']
    before, revision = h.snapshot(later), input_revision(h)
    assert home_check_current(h, later)

    h.lifecycle(first, 'publish')

    after = h.snapshot(later)
    assert input_revision(h) == revision + 1
    assert not home_check_current(h, later)
    assert after['fingerprint'] != before['fingerprint']
    assert {row['workspace_id'] for row in after['shifts']} == {later['id']}
    if wishes:
        assert [w['multiplier'] for w in before['wishes']] == [1.0]
        assert [w['multiplier'] for w in after['wishes']] == [1.4]
    else:
        assert before['fairness_history_start'] == '2027-02-01'
        assert after['fairness_history_start'] == '2026-10-01'
