"""Rota lifecycle changes refresh checks only when they change scheduling inputs."""
import pytest

from apps.api import models as m
from apps.api.db import transaction
from tests.governance_support import identity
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
def test_reopen_refreshes_another_coordinators_private_wish_budget(database, request):
    h = request.getfixturevalue(database)
    owner = 'private-draft-owner'
    identity(h, owner, ['coordinator'])
    configure(h, wish_period='month', wish_budget_points=16)
    standing(h, points=3)
    wish(h, '2026-10-07', points=4)
    public = month(h, 'First half', '2026-10-01', '2026-10-15', '2026-10-05')
    public = h.lifecycle(public, 'submit')['workspace']

    # The public rota reserved 3 + 3 standing points and a 4-point one-off.
    # With a 10-point budget, the private reader cannot fund any later standing days.
    configure(h, wish_period='month', wish_budget_points=10)
    private = h.command(owner, 'workspace.create', {
        'name': 'Private second half', 'starts_on': '2026-10-15', 'ends_on': '2026-11-01',
        'visibility': 'private', 'purpose': 'sandbox',
    })['workspace']
    private = h.shift(private, start='2026-10-19T08:00:00+03:00', end='2026-10-19T12:00:00+03:00',
                      role=owner)['workspace']
    h.lifecycle(private, 'validate', owner)
    path = '/api/workspaces/' + private['id']
    h.get('coordinator', path, status=404)
    before, revision = h.snapshot(private), input_revision(h)
    assert before['wishes'] == []

    h.lifecycle(public, 'reopen')

    after = h.snapshot(private)
    assert [wish['first_day'] for wish in after['wishes']] == ['2026-10-19']
    assert after['fingerprint'] != before['fingerprint']
    h.get('coordinator', path, status=404)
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
def test_status_change_considers_a_private_readers_frozen_wish_period(database, request):
    h = request.getfixturevalue(database)
    owner = 'private-draft-owner'
    identity(h, owner, ['coordinator'])
    configure(h, wish_period='quarter', wish_budget_points=10)
    h.command(owner, 'workspace.create', {
        'name': 'Private October rota', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01',
        'visibility': 'private', 'purpose': 'sandbox',
    })
    configure(h, wish_period='month', wish_budget_points=10)
    later = month(h, 'November rota', '2026-11-01', '2026-12-01', '2026-11-09')
    revision = input_revision(h)

    h.lifecycle(later, 'submit')

    assert input_revision(h) == revision + 1


@pytest.mark.parametrize('database', DATABASES)
@pytest.mark.parametrize('overlap', [False, True], ids=['different-month', 'overlapping-draft'])
def test_unrelated_draft_lifecycle_preserves_check_but_refreshes_home_and_catalogue(database, request, overlap):
    h = request.getfixturevalue(database)
    first = month(h, 'Checked draft', '2026-10-01', '2026-11-01', '2026-10-05')
    h.lifecycle(first, 'validate')
    before, revision = h.snapshot(first)['fingerprint'], input_revision(h)
    client = h.client('coordinator')
    catalogue_url = '/api/rules/catalogue'

    def check_current():
        assert input_revision(h) == revision
        assert h.snapshot(first)['fingerprint'] == before
        strip = h.get('coordinator', '/api/home/rotas?start=2026-10-01&end=2026-11-01')['workspaces']
        health = next(row['health'] for row in strip if row['id'] == first['id'])
        assert health['checked'] and health['fresh'] and health['summary']['session_count'] == 1

    check_current()
    home_before = h.get('coordinator', '/api/home')
    catalogue_before = client.get(catalogue_url)
    assert catalogue_before.status_code == 200

    other = (month(h, 'Other draft', '2026-10-01', '2026-11-01', '2026-10-12') if overlap else
             month(h, 'Other draft', '2026-11-01', '2026-12-01', '2026-11-09'))

    check_current()
    home = h.get('coordinator', '/api/home')
    assert home['rotas'] == home_before['rotas'] + 1
    assert sum(item['count'] for item in home['attention'] if item['key'] == 'overlap') == (2 if overlap else 0)
    catalogue = client.get(catalogue_url, headers={'If-None-Match': catalogue_before.headers['etag']})
    assert catalogue.status_code == 200
    assert other['id'] in {option['workspace_id'] for option in catalogue.json()['source_options']}

    h.lifecycle(other, 'archive')

    check_current()
    assert h.get('coordinator', '/api/home')['rotas'] == home_before['rotas']
    assert 'overlap' not in attention(h, 'coordinator')
    archived = client.get(catalogue_url, headers={'If-None-Match': catalogue.headers['etag']})
    assert archived.status_code == 200
    assert archived.json()['source_options'] == catalogue_before.json()['source_options']


@pytest.mark.parametrize('database', DATABASES)
def test_archiving_and_restoring_a_context_draft_invalidates_its_reader(database, request):
    h = request.getfixturevalue(database)
    earlier = month(h, 'Earlier draft', '2026-10-01', '2026-11-01', '2026-10-05')
    reader = month(h, 'Context reader', '2026-11-01', '2026-12-01', '2026-11-09')
    reader = h.command('coordinator', 'workspace.context', {
        'context_draft_id': earlier['id'], 'reason': 'Use the earlier draft as context',
    }, reader['id'], reader['revision'])['workspace']
    before, revision = h.snapshot(reader), input_revision(h)
    assert before['context_draft']['id'] == earlier['id']

    archived = h.lifecycle(earlier, 'archive')['workspace']
    after = h.snapshot(reader)
    assert input_revision(h) == revision + 1
    assert 'context_draft' not in after
    assert after['fingerprint'] != before['fingerprint']

    h.lifecycle(archived, 'restore')
    assert input_revision(h) == revision + 2
    assert h.snapshot(reader)['context_draft'] == before['context_draft']


@pytest.mark.parametrize('database', DATABASES)
def test_approval_requires_official_context_when_earlier_draft_is_restored(database, request):
    h = request.getfixturevalue(database)
    earlier = month(h, 'Earlier draft', '2026-10-01', '2026-11-01', '2026-10-05')
    reader = month(h, 'Context reader', '2026-11-01', '2026-12-01', '2026-11-09')
    reader = h.command('coordinator', 'workspace.context', {
        'context_draft_id': earlier['id'], 'reason': 'Use the earlier draft as context',
    }, reader['id'], reader['revision'])['workspace']
    earlier = h.lifecycle(earlier, 'archive')['workspace']
    submitted = h.lifecycle(reader, 'submit')['workspace']
    assert 'context_draft' not in h.snapshot(submitted)

    h.lifecycle(earlier, 'restore')

    refused = h.lifecycle(submitted, 'approve', 'approver', status=409)
    assert refused['error']['code'] == 'CONTEXT_DRAFT_UNPUBLISHED'
    assert h.detail(submitted)['workspace']['status'] == 'submitted'
