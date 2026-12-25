"""An archived published rota keeps the days it was worked (issue 4840), up to the day it was archived; its other days are
free (tests/test_archived_days_are_free.py). A new rota over worked days is refused when it is made; a draft that exists
already at Submit, Approve and Publish. The refusal names the archived rota, its days, the first free day and the way to
correct the worked ones: change that rota first. The tests' today is 3 October."""
from datetime import date

import pytest
from sqlalchemy import func, select

from apps.api import models as m
from apps.api.db import transaction
from .governance_support import identity

CODE = 'ARCHIVED_ROTA_KEEPS_DAYS'


@pytest.fixture(params=['h', pytest.param('pg', marks=pytest.mark.postgres)])
def rotas(request):
    return request.getfixturevalue(request.param)


def published(h, name='October rota', start='2026-09-28', end='2026-10-07', **extra):
    """A published rota with one session, in the morning of its first day."""
    w = h.command('coordinator', 'workspace.create', {'name': name, 'starts_on': start, 'ends_on': end, **extra})['workspace']
    w = h.shift(w, f'{start}T08:00:00+02:00', f'{start}T12:00:00+02:00')['workspace']
    return h.publish(w)


def archive(h, publication):
    return h.lifecycle(h.detail(publication['workspace'])['workspace'], 'archive')['workspace']


def create(h, start, end, status=200, role='coordinator', name='Planned again', **extra):
    return h.command(role, 'workspace.create', {'name': name, 'starts_on': start, 'ends_on': end, **extra},
                     status=status)


def kept(h, role='coordinator', **query):
    return h.get(role, '/api/schedule/overlaps?' + '&'.join(f'{k}={v}' for k, v in query.items()))['archived']


def draft_beside(h):
    """A draft for 3–14 October with a session on the 12th, made while the published rota (28 Sep – 6 Oct) is in force."""
    return h.shift(create(h, '2026-10-03', '2026-10-15')['workspace'], '2026-10-12T08:00:00+02:00',
                   '2026-10-12T12:00:00+02:00')['workspace']


@pytest.mark.parametrize('start, end, days', [
    ('2026-09-28', '2026-10-07', '28 Sep 2026 – 3 Oct 2026'),
    ('2026-10-03', '2026-10-15', '3 Oct 2026'),
    ('2026-09-21', '2026-09-29', '28 Sep 2026'),
])
def test_a_new_rota_over_worked_days_is_refused_where_it_is_made(rotas, start, end, days):
    h = rotas
    publication = published(h)
    archived = archive(h, publication)
    with transaction(h.app.state.engine) as db:
        before = db.scalar(select(func.count()).select_from(m.Workspace))
    refused = create(h, start, end, status=409)['error']
    assert refused['code'] == CODE
    assert refused['message'] == (f'“October rota” is archived and keeps {days}, which were worked. '
                                  'Start on 4 Oct 2026, or change the archived rota first.')
    [row] = refused['details']['archived']
    assert (row['id'], row['workspace_id'], row['revision'], row['can_restore'], row['free_from'], row['change']) == (
        publication['publication_id'], archived['id'], archived['revision'], True, '2026-10-04',
        {'starts_on': '2026-09-28', 'ends_on': '2026-10-07'})
    # The same answer before the press, and nothing was stored.
    assert kept(h, starts_on=start, ends_on=end) == [row]
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(func.count()).select_from(m.Workspace)) == before


def test_the_days_beside_the_worked_ones_are_free(rotas):
    h = rotas
    archive(h, published(h))
    for start, end in (('2026-09-21', '2026-09-28'), ('2026-10-04', '2026-10-11')):
        assert kept(h, starts_on=start, ends_on=end) == []
        w = create(h, start, end)['workspace']
        w = h.shift(w, f'{start}T08:00:00+02:00', f'{start}T12:00:00+02:00')['workspace']
        assert h.publish(w)['publication_id']


def test_an_archived_draft_keeps_no_days(rotas):
    h = rotas
    h.lifecycle(create(h, '2026-10-04', '2026-10-11')['workspace'], 'archive')
    assert kept(h, starts_on='2026-10-04', ends_on='2026-10-11') == []
    assert create(h, '2026-10-04', '2026-10-11')['workspace']['id']


def test_a_rota_made_from_the_archived_one_waits_for_its_restore(rotas):
    h = rotas
    publication = published(h)
    pid = publication['publication_id']
    archive(h, publication)
    for start, end, extra in (
            ('2026-09-28', '2026-10-07', {'base_publication_id': pid}),
            ('2026-10-05', '2026-10-18', {'replaces_publication_id': pid})):
        refused = create(h, start, end, status=409, **extra)['error']
        assert (refused['code'], refused['message']) == (CODE, '“October rota” is archived. Restore it first.')
    assert create(h, '2026-09-28', '2026-10-07', status=409, visibility='private', purpose='sandbox')['error']['code'] == CODE
    assert h.command('coordinator', 'publication.changes.prepare', {'reason': 'Change the published rota'}, target=pid,
                     status=409)['error']['code'] == CODE


@pytest.mark.parametrize('step', ['submit', 'approve', 'publish'])
def test_a_draft_made_before_the_archive_is_refused_at_its_next_step_until_the_rota_is_restored(rotas, step):
    h = rotas
    publication = published(h)
    w = draft_beside(h)
    for action, role in (('submit', 'coordinator'), ('approve', 'approver')):
        if action == step:
            break
        w = h.lifecycle(w, action, role)['workspace']
    archived = archive(h, publication)
    role = 'approver' if step == 'approve' else 'coordinator'
    refused = h.lifecycle(w, step, role, status=409)['error']
    assert refused['code'] == CODE
    way_out = 'ask a coordinator to change the archived rota first.' if step == 'approve' else 'change the archived rota first.'
    assert refused['message'] == '“October rota” is archived and keeps 3 Oct 2026, which were worked. Start on 4 Oct 2026, or ' + way_out
    [row] = refused['details']['archived']
    assert row['overlap'] == {'starts_on': '2026-10-03', 'ends_on': '2026-10-04'}
    assert h.detail(w)['workspace']['status'] == w['status']  # nothing moved

    h.lifecycle(archived, 'restore')
    assert kept(h, workspace_id=w['id']) == []
    if step == 'submit':
        assert h.lifecycle(w, step)['workspace']['status'] == 'submitted'
    if step == 'publish':  # as before the archive: the planner chooses how it fits beside the published rota
        assert h.lifecycle(w, step, status=409)['error']['code'] == 'OVERLAPPING_PUBLICATION'


def test_a_reviewer_can_still_return_a_rota_for_archived_days(rotas):
    h = rotas
    publication = published(h)
    w = h.lifecycle(draft_beside(h), 'submit')['workspace']
    archive(h, publication)
    assert h.lifecycle(w, 'reopen', 'approver')['workspace']['status'] == 'draft'


def test_restored_the_days_are_planned_anew_by_replacing_from_a_date(rotas):
    h = rotas
    publication = published(h)
    pid = publication['publication_id']
    archived = archive(h, publication)
    again = {'replaces_publication_id': pid}
    assert create(h, '2026-10-05', '2026-10-15', status=409, **again)['error']['code'] == CODE
    h.lifecycle(archived, 'restore')
    done = published(h, 'New plan', '2026-10-05', '2026-10-15', **again)
    assert done['replaced'] == {'publication_id': pid, 'effective_until': '2026-10-05'}


def test_a_partly_replaced_rota_keeps_only_its_own_days(rotas):
    h = rotas
    first = published(h)
    second = published(h, 'Second half', '2026-10-01', '2026-10-08', replaces_publication_id=first['publication_id'])
    archive(h, first)
    # Its last days belong to the rota that replaced it.
    assert [(r['name'], r['overlap']['ends_on']) for r in kept(h, starts_on='2026-09-28', ends_on='2026-10-15')] == [
        ('October rota', '2026-10-01')]
    assert kept(h, starts_on='2026-10-01', ends_on='2026-10-15') == []
    archive(h, second)
    refused = create(h, '2026-09-28', '2026-10-15', status=409)['error']
    assert refused['message'] == ('“October rota” is archived and keeps 28–30 Sep 2026; “Second half” is archived and keeps '
                                  '1–3 Oct 2026, which were worked. Start on 4 Oct 2026, or change the archived rota first.')


def test_the_refusal_says_who_may_change_it(h):
    archive(h, published(h))
    query = {'starts_on': '2026-09-28', 'ends_on': '2026-10-07'}
    assert {role: (kept(h, role, **query)[0]['can_restore'], kept(h, role, **query)[0]['ask'])
            for role in ('coordinator', 'approver', 'auditor')} == {
        'coordinator': (True, 'coordinator'), 'approver': (False, 'coordinator'), 'auditor': (False, 'coordinator')}


def test_a_draft_on_worked_days_is_marked_in_the_list_and_on_home(h):
    publication = published(h)
    w = draft_beside(h)

    def marks():
        row = next(r for r in h.get('coordinator', '/api/workspaces')['workspaces'] if r['id'] == w['id'])
        home = [i['count'] for i in h.get('coordinator', '/api/home')['attention'] if i['key'] == 'overlap']
        return row['overlap'], home
    pid = publication['publication_id']
    assert marks() == ({'drafts': [], 'publications': [pid]}, [1])
    archived = archive(h, publication)
    assert marks() == ({'drafts': [], 'publications': [], 'archived': [pid]}, [1])
    h.lifecycle(archived, 'restore')
    assert marks() == ({'drafts': [], 'publications': [pid]}, [1])


def readers(h, publication, role='coordinator'):
    reply = h.get(role, f"/api/workspaces/{publication['workspace']['id']}/archive-effect")
    return {key: reply[key] for key in ('rotas', 'unread')}


def finished(h):
    """A rota worked until yesterday (the tests' today is 3 October), with a night on its last day."""
    w = h.workspace('September rota', '2026-09-26', '2026-10-03')
    return h.publish(h.shift(w, '2026-10-02T18:00:00+02:00', '2026-10-03T00:00:00+02:00')['workspace'])


def test_a_finished_rota_names_the_draft_that_reads_its_last_night_which_goes_on_counting(rotas):
    h = rotas
    h.policy({'kind': 'min_rest', 'hours': 11})
    publication = finished(h)
    draft = h.shift(create(h, '2026-10-03', '2026-10-10')['workspace'], '2026-10-03T06:00:00+02:00',
                    '2026-10-03T10:00:00+02:00')['workspace']

    def short_rest():
        w = h.detail(draft)['workspace']
        checked = h.command('coordinator', 'workspace.validate', {'reason': 'Check again'}, w['id'], w['revision'])
        return [f['person_id'] for f in checked['validation']['findings'] if f['code'] == 'MIN_REST']
    assert short_rest() == [h.seed['people'][0]]
    assert readers(h, publication) == {'rotas': [{'workspace_id': draft['id'], 'name': 'Planned again', 'status': 'draft',
                                                  'starts_on': '2026-10-03', 'ends_on': '2026-10-10'}], 'unread': 0}
    archived = archive(h, publication)
    assert short_rest() == [h.seed['people'][0]]  # it was worked (tests/test_archived_rota_counts.py)
    assert readers(h, publication) == {'rotas': [], 'unread': 0}
    h.lifecycle(archived, 'restore')
    assert short_rest() == [h.seed['people'][0]]


def test_the_rotas_named_are_open_or_coming_ones_that_read_these_days(rotas):
    h = rotas
    identity(h, 'other_coordinator', ['coordinator'])
    publication = finished(h)
    published(h, 'Over as well', '2026-09-10', '2026-09-17')
    coming = published(h, 'Coming rota', '2026-10-05', '2026-10-12')
    h.command('other_coordinator', 'workspace.create', {'name': 'Not shared', 'starts_on': '2026-10-12',
              'ends_on': '2026-10-19', 'visibility': 'private', 'purpose': 'sandbox'})
    far = create(h, '2026-12-01', '2026-12-08', name='Far draft')['workspace']
    h.workspace('Change to it', '2026-09-26', '2026-10-03', base=publication['publication_id'])
    assert [r['name'] for r in readers(h, publication)['rotas']] == ['Coming rota']
    assert [r['name'] for r in readers(h, publication, 'other_coordinator')['rotas']] == ['Coming rota', 'Not shared']
    # A goal over the year looks back further than the days every check reads. The draft before it keeps its own rules.
    h.policy({'kind': 'balance_goal', 'metric': 'duties', 'aim': 'equal_share', 'period': 'year'}, severity='advisory')
    create(h, '2026-12-08', '2026-12-15', name='Reads the year')
    assert [r['name'] for r in readers(h, publication)['rotas']] == ['Coming rota', 'Reads the year']
    assert readers(h, {'workspace': far}) == {'rotas': [], 'unread': 0}  # never published: nobody reads a draft's duties
    assert coming['publication_id']


def test_only_worked_days_are_kept_from_the_suggestions_and_the_archived_version_is_labelled(rotas):
    h = rotas
    running, coming = published(h), published(h, 'Coming rota', '2026-10-07', '2026-10-14')
    listed = lambda: h.get('coordinator', '/api/workspaces')['archived_days']
    labels = lambda: {p['name']: p['archived'] for p in h.get('coordinator', '/api/publications')['publications']}
    assert listed() == [] and labels() == {'October rota': False, 'Coming rota': False}
    archived = archive(h, running)
    archive(h, coming)
    assert listed() == [{'starts_on': '2026-09-28', 'ends_on': '2026-10-04'}]  # nobody worked the coming one
    assert labels() == {'October rota': True, 'Coming rota': True}
    h.lifecycle(archived, 'restore')
    assert listed() == [] and labels()['October rota'] is False


def test_the_reply_never_tells_that_somebody_on_the_rota_works_in_another_department(rotas):
    """One department, two of them, and somebody on this rota in both: the same reply each time."""
    h = rotas
    publication = finished(h)
    create(h, '2026-10-03', '2026-10-10')
    alone = readers(h, publication)
    assert [r['name'] for r in alone['rotas']] == ['Planned again']
    with transaction(h.app.state.engine, write=True) as db:
        other = m.Department(organisation_id=h.seed['organisation_id'], name='Other synthetic department')
        db.add(other)
        db.flush()
        category = m.Category(department_id=other.id, name='Synthetic rank', starts_on=date(2020, 1, 1))
        db.add_all([category, m.Workspace(department_id=other.id, name='Rota over there', starts_on=date(2026, 10, 3),
                    ends_on=date(2026, 10, 10), created_by=h.seed['identities']['coordinator'],
                    last_edited_by=h.seed['identities']['coordinator'])])
        db.flush()
        ids = other.id, category.id
    assert readers(h, publication) == alone
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Membership(department_id=ids[0], person_id=h.seed['people'][0], category_id=ids[1], starts_on=date(2020, 1, 1)))
    assert readers(h, publication) == alone
