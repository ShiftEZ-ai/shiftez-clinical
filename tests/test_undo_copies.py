"""An edit's copy for Undo gives the same rota, byte for byte, from both stored forms; an unknown form is refused."""
import json

import pytest
from sqlalchemy import select, update

from apps.api import models as m, undo_copies
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.snapshots import workspace_content
from packages.contracts import schemas
from tests.test_be18_command_latency import optional_type
from tests.test_planner_redo import move_to, people, redo, undo

BOTH = pytest.mark.parametrize('database', ['h', pytest.param('pg', marks=pytest.mark.postgres)], ids=['sqlite', 'postgresql'])


@pytest.fixture
def writing(monkeypatch):
    monkeypatch.setattr(schemas, 'UNDO_SHARED_PARTS_WRITES', True)


def content():
    kinds = [{'name': 'Ward', 'places': 1}, {'places': 1, 'name': 'Ward'}, {'name': 'Ward', 'places': 1.0},
             {'name': 'Ward', 'places': True}, None, {'name': 'Ward', 'places': 1}]
    return {'workspace': {'id': 'w', 'revision': 3}, 'shifts': [
        {'id': str(n), 'workspace_id': 'w', 'lineage_id': f'lineage-{n}', 'assignment_type_id': 'type',
         'type_revision': 2, 'type_snapshot': kind, 'location_id': 'location', 'start': '2026-10-05T08:00:00+00:00',
         'end': '2026-10-05T12:00:00+00:00', 'cancelled': False, 'cancellation_reason': None,
         'closure_source_absences': [], 'closure_policy_id': None, 'auto_closed': False,
         'locked': False, 'attributes': {'room': 'one'}, 'series_id': f'series-{n}', 'series_revision': 3,
         'series_snapshot': kinds[-n], 'occurrence_on': '2026-10-05', 'series_modified': False,
         'template_skipped': [], 'service_ids': ['service'],
         'participants': [{'id': f'assignment-{n}', 'shift_id': str(n), 'person_id': 'p',
                           'start': '2026-10-05T08:00:00+00:00', 'end': '2026-10-05T12:00:00+00:00',
                           'participation': 'supervisor', 'overtime': True, 'fixed': True,
                           'source': 'manual', 'source_run_id': 'run', 'source_actor_id': 'actor',
                           'source_at': '2026-10-04T12:00:00+00:00', 'override_reason': 'Synthetic reason',
                           'supervisor_person_id': 'supervisor', 'team_lead': True,
                           'segments': [{'start': '2026-10-05T08:00:00+00:00', 'end': '2026-10-05T10:00:00+00:00'},
                                        {'start': '2026-10-05T11:00:00+00:00', 'end': '2026-10-05T12:00:00+00:00'}],
                           'revision': 4, 'created_at': '2026-10-04T12:00:00+00:00'}]}
        for n, kind in enumerate(kinds)], '_undo_of': 'c'}


def test_the_shared_form_gives_back_every_value_type_and_order(writing):
    before = content()
    text = json.dumps(before)
    stored = json.loads(json.dumps(undo_copies.stored(before)))
    # Equal text only: the same keys in another order, 1.0 and true stay apart from 1.
    assert len(stored['_shared']['type_snapshot']) == 5
    assert json.dumps(undo_copies.content(stored)) == text
    assert json.dumps(before) == text, 'the content an edit still works with is not changed'
    # Queries read these without asking for the form.
    assert (stored['workspace'], stored['_undo_of']) == (before['workspace'], before['_undo_of'])


def test_nothing_writes_the_shared_form_yet():
    before = content()
    assert undo_copies.stored(before) is before and undo_copies.content(before) is before


def damaged(change):
    copy = json.loads(json.dumps(undo_copies.stored(content())))
    change(copy)
    return copy


@pytest.mark.parametrize('change', [
    lambda copy: copy.update(_form='shared-parts-2'),
    lambda copy: copy.pop('_form'),
    lambda copy: copy.pop('_shared'),
    lambda copy: copy.pop('shifts'),
    lambda copy: copy['shifts'].append(7),
    lambda copy: copy['_shared'].pop('series_snapshot'),
    lambda copy: copy['_shared'].update(location=[]),
    lambda copy: copy['shifts'][2].update(type_snapshot=99),
    lambda copy: copy['shifts'][2].update(type_snapshot=-1),
    lambda copy: copy['shifts'][2].update(type_snapshot=True),
    lambda copy: copy['shifts'][2].update(type_snapshot={'name': 'Ward'}),
], ids=['newer form', 'no form', 'no parts', 'no sessions', 'session not an object', 'part missing', 'part unknown', 'position too high',
        'position negative', 'position not a number', 'part in place'])
def test_a_copy_that_does_not_fit_a_known_form_is_refused(writing, change):
    with pytest.raises(Problem) as refused:
        undo_copies.content(damaged(change))
    assert (refused.value.code, refused.value.status) == ('UNDO_COPY_UNKNOWN', 409)


def rota(h):
    typ = optional_type(h)
    first = h.seed['people'][0]
    w = h.shift(h.workspace(), people=[first], typ=typ)['workspace']
    return h.shift(w, '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00', people=[], typ=typ)['workspace']


def saved(h, w):
    """The rota's stored content as text, without what every save moves."""
    with transaction(h.app.state.engine) as db:
        held = workspace_content(db, db.get(m.Workspace, w['id']))
    for key in ('revision', 'content_revision'):
        held['workspace'].pop(key)
    return json.dumps(held)


def copies(h, w):
    with transaction(h.app.state.engine) as db:
        return list(db.scalars(select(m.ChangeSet.before_snapshot).where(m.ChangeSet.workspace_id == w['id'])
                               .order_by(m.ChangeSet.created_at, m.ChangeSet.seq)))


def history(h, w, shift, **expected):
    return h.get('coordinator', f"/api/workspaces/{w['id']}/shifts/{shift}/history", **expected)


@BOTH
@pytest.mark.parametrize('form', ['whole', 'shared'])
def test_undo_and_redo_walk_a_chain_of_edits_alike_in_both_forms(request, monkeypatch, database, form):
    h = request.getfixturevalue(database)
    monkeypatch.setattr(schemas, 'UNDO_SHARED_PARTS_WRITES', form == 'shared')
    first, second, third = h.seed['people'][:3]
    start = rota(h)
    one = move_to(h, start, second)
    two = move_to(h, one, third)
    shift = h.detail(two)['shifts'][0]['id']
    seen = [people(h, two)]
    back = undo(h, two)['workspace']
    seen.append(people(h, back))
    seen.append(people(h, redone := redo(h, back)['workspace']))
    back = undo(h, redone)['workspace']
    seen.append(people(h, back))
    seen.append(people(h, undo(h, back)['workspace']))
    assert seen == [[[third], []], [[second], []], [[third], []], [[second], []], [[first], []]]
    assert [('_form' in copy) for copy in copies(h, two)] == [form == 'shared'] * 8
    assert history(h, two, shift)['entries']


@BOTH
def test_a_stored_copy_gives_the_same_answers_after_it_changed_its_form(request, writing, database):
    """Undo, session history and day history give the same answers from either stored copy form."""
    h = request.getfixturevalue(database)
    schemas.UNDO_SHARED_PARTS_WRITES = False
    second = h.seed['people'][1]
    start = rota(h)
    before = saved(h, start)
    edited = move_to(h, start, second)
    shift = h.detail(edited)['shifts'][0]['id']
    day = h.detail(edited)['shifts'][0]['start'][:10]
    whole = copies(h, edited)
    answers = (h.detail(edited)['workspace']['undo_edit'], history(h, edited, shift),
               h.get('coordinator', f"/api/workspaces/{edited['id']}/days/{day}/history"))
    schemas.UNDO_SHARED_PARTS_WRITES = True
    with transaction(h.app.state.engine, write=True) as db:
        for change in db.scalars(select(m.ChangeSet).where(m.ChangeSet.workspace_id == edited['id'])):
            db.execute(update(m.ChangeSet).where(m.ChangeSet.id == change.id).values(
                before_snapshot=undo_copies.stored(change.before_snapshot)))
    shared = copies(h, edited)
    assert all('_form' in copy for copy in shared)
    assert [json.dumps(undo_copies.content(copy)) for copy in shared] == [json.dumps(copy) for copy in whole]
    assert (h.detail(edited)['workspace']['undo_edit'], history(h, edited, shift),
            h.get('coordinator', f"/api/workspaces/{edited['id']}/days/{day}/history")) == answers
    undone = undo(h, edited)['workspace']
    after = json.loads(saved(h, undone))
    expected = json.loads(before)
    for held in (after, expected):  # a booking put back is written anew, whichever form its copy had
        for row in held['shifts']:
            row.pop('revision', None)
            for p in row['participants']:
                for key in ('id', 'created_at', 'revision'):
                    p.pop(key, None)
    assert after['shifts'] == expected['shifts']


@BOTH
@pytest.mark.parametrize('mark', [{'_form': 'from-a-newer-version'}, {'_form': undo_copies.FORM}, {'_shared': {}}],
                         ids=['newer form', 'our form without its parts', 'parts without a form'])
def test_a_whole_copy_with_a_mark_of_another_form_is_refused_and_nothing_moves(request, database, mark):
    h = request.getfixturevalue(database)
    edited = move_to(h, rota(h), h.seed['people'][1])
    shift = h.detail(edited)['shifts'][0]['id']
    with transaction(h.app.state.engine, write=True) as db:
        for change in db.scalars(select(m.ChangeSet).where(m.ChangeSet.workspace_id == edited['id'])):
            damaged_copy = {**change.before_snapshot, **mark}
            if mark == {'_form': undo_copies.FORM}:
                damaged_copy.pop('_shared', None)
            db.execute(update(m.ChangeSet).where(m.ChangeSet.id == change.id).values(before_snapshot=damaged_copy))
    held = saved(h, edited)
    refused = undo(h, edited, status=409)['error']
    assert refused['code'] == 'UNDO_COPY_UNKNOWN' and 'Nothing was changed' in refused['message']
    assert saved(h, edited) == held and h.detail(edited)['workspace']['revision'] == edited['revision']
    assert history(h, edited, shift, status=409)['error']['code'] == 'UNDO_COPY_UNKNOWN'
    # The rota itself is not affected: it can be edited, and that edit undone.
    later = move_to(h, edited, h.seed['people'][2])
    assert people(h, undo(h, later)['workspace']) == people(h, edited)
