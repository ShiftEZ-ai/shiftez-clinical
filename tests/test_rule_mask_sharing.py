"""Per-person rule masks are computed once and shared by an edit save, its Undo and the rule-map reads (issue 1227)."""
from collections import OrderedDict
import copy
import json
from dataclasses import replace
from types import SimpleNamespace

from apps.api import models as m
from apps.api.db import transaction
from apps.api.main import create_app
from apps.api.services import planning, rule_masks as rule_mask_store
from apps.api.services.rule_masks import rule_masks
from apps.api.snapshots import domain_snapshot
from packages.domain import rule_map as rule_map_module
from packages.domain.rule_map import mask_token
from packages.domain.validation_scope import ASSIGNMENT_FIELDS, bounded_assignment_scope, evaluate_assignments
from scripts.golden_department import load_department, seed_department


def assigned(data, shift_id, person_id):
    """`data` after an assignment-only save: one more person on a session and every stamp such a save moves."""
    edited = copy.deepcopy(data)
    row = next(row for row in edited['shifts'] if row['id'] == shift_id)
    row['participants'].append({'id': 'synthetic-assignment', 'shift_id': shift_id, 'person_id': person_id,
                                'start': row['start'], 'end': row['end'], 'participation': 'staff', 'fixed': False,
                                'overtime': False, 'supervisor_person_id': None, 'team_lead': False, 'segments': []})
    row.update(revision=row['revision'] + 1, series_modified=True)
    edited['workspace'].update(revision=edited['workspace']['revision'] + 1,
                               content_revision=edited['workspace']['content_revision'] + 1)
    edited['fingerprint'] = edited['input_manifest'] = 'after the edit'
    return edited


def test_assignment_fields_alone_keep_the_mask_token():
    data = {'organisation': {'id': 'o'}, 'workspace': {'id': 'w', 'revision': 1, 'content_revision': 1},
            'fingerprint': 'f', 'input_manifest': {'token': 'f'}, 'people': {'p': {'id': 'p', 'active': True}},
            'policies': [{'id': 'r', 'definition': {'severity': 'mandatory'}}],
            'shifts': [{'id': 's', 'start': '2026-01-01T08:00:00+00:00', 'end': '2026-01-01T12:00:00+00:00',
                        'participants': [], 'revision': 1, 'series_modified': False}]}
    token = mask_token(data)
    edited = assigned({**data, 'shifts': [{**data['shifts'][0], 'participants': []}]}, 's', 'p')
    assert mask_token(edited) == token
    assert {'participants', 'revision', 'series_modified'} == ASSIGNMENT_FIELDS
    for change in (lambda d: d['people']['p'].update(active=False),
                   lambda d: d['policies'][0]['definition'].update(severity='advisory'),
                   lambda d: d['shifts'][0].update(end='2026-01-01T13:00:00+00:00'),
                   lambda d: d['workspace'].update(ends_on='2026-02-01'),
                   lambda d: d['organisation'].update(id='other')):
        changed = copy.deepcopy(data)
        change(changed)
        assert mask_token(changed) != token
    assert data['workspace']['revision'] == 1 and data['shifts'][0]['participants'] == [], 'the caller snapshot is kept'
    assert mask_token({**data, 'people': {'p': object()}}) is None  # no canonical form: nothing is shared


def test_rule_mask_store_is_per_organisation_and_database():
    class Engine:
        pass
    engine, other_engine = Engine(), Engine()
    departments = {'d1': SimpleNamespace(organisation_id='o1'), 'd2': SimpleNamespace(organisation_id='o2')}

    def db(bound):
        return SimpleNamespace(get=lambda model, ident: departments[ident], get_bind=lambda: SimpleNamespace(engine=bound))
    first = rule_masks(db(engine), SimpleNamespace(id='w', department_id='d1'))('token')
    first['entry'] = 1
    assert rule_masks(db(engine), SimpleNamespace(id='w', department_id='d1'))('token') is first
    assert rule_masks(db(engine), SimpleNamespace(id='w', department_id='d2'))('token') == {}
    assert rule_masks(db(other_engine), SimpleNamespace(id='w', department_id='d1'))('token') == {}
    assert rule_masks(db(engine), SimpleNamespace(id='w', department_id='d1'))('other token') == {}


def test_rule_mask_store_evicts_least_recently_used_masks_over_the_cap(monkeypatch):
    class Engine:
        pass
    engine = Engine()
    monkeypatch.setattr(rule_mask_store, '_MASKS', OrderedDict())
    monkeypatch.setattr(rule_mask_store, 'MASK_LIMIT', 5)
    store = rule_masks(SimpleNamespace(get=lambda model, ident: SimpleNamespace(organisation_id='o'),
                                       get_bind=lambda: SimpleNamespace(engine=engine)),
                       SimpleNamespace(id='w', department_id='d'))
    a = store('a')
    a.update(dict.fromkeys(range(4), 1))
    b = store('b')
    b.update(dict.fromkeys(range(4), 2))  # Eight masks now: the next call evicts the least recently used entry.
    assert store('b') is b
    assert store('a') == {}  # a, the least recently used, was evicted; b stays.
    assert store('b') is b
    big = store('big')
    big.update(dict.fromkeys(range(9), 3))
    assert store('big') is big  # Over the cap alone, the entry asked for is kept and every other one goes.
    assert [key[-1] for key in rule_mask_store._MASKS] == ['big']


def test_department_edit_and_undo_share_masks_with_identical_outputs(scale_harness, monkeypatch):
    h = scale_harness()
    # About 400 seed commands in one window: the command rate limit has its own tests (test_rate_limits.py).
    h.app.state.engine.dispose()
    h.settings = replace(h.settings, rate_commands_per_minute=10_000)
    h.app, h.clients = create_app(h.settings), {}
    zone = h.get('coordinator', '/api/me')['organisation']['timezone']
    receipt = seed_department(load_department('department', zone), h.command, h.get, h.committed)
    wid = receipt['workspace']['id']
    # A live worker: assignment saves defer the whole-rota check and close the edit over the rule-map reach.
    monkeypatch.setattr(planning, 'background_checks_available', lambda db: True)

    real, segments = rule_map_module.rule_map, rule_map_module.scope_segments
    calls, computing = [], [0, False]

    def counted_segments(*args, **kwargs):
        computing[0] += computing[1]
        return segments(*args, **kwargs)

    def checked(data, originals=None, *, reach_only=False, masks=None):
        """Each shared-store call against the same call computing every mask itself."""
        pristine = copy.deepcopy(data)
        expected = real(copy.deepcopy(data), copy.deepcopy(originals), reach_only=reach_only)
        computing[:] = [0, True]
        try:
            result = real(data, originals, reach_only=reach_only, masks=masks)
        finally:
            computing[1] = False
        assert result == expected
        if not reach_only:
            assert json.dumps(result) == json.dumps(expected)
        assert data == pristine
        calls.append({'reach_only': reach_only, 'computed': computing[0],
                      'held': len(masks(mask_token(data))) if masks else None})
        return result
    monkeypatch.setattr(rule_map_module, 'scope_segments', counted_segments)
    monkeypatch.setattr(rule_map_module, 'rule_map', checked)

    c = h.client('coordinator')

    def ok(response):
        assert response.status_code == 200, response.text
        return response.json()

    def read_map():
        return ok(c.get(f'/api/workspaces/{wid}/rule-map'))

    def edit(shift, rev):
        options = ok(c.post('/api/planner/fill-options', json={'workspace_id': wid, 'shift_id': shift['id'],
                                                               'expected_revision': rev}))
        person = next(row for row in options['candidates'] if row.get('status') == 'ok')
        payload = {'workspace_id': wid, 'shift_id': shift['id'], 'assignment_type_id': shift['assignment_type_id'],
                   'location_id': shift['location_id'], 'service_ids': shift['service_ids'], 'start': shift['start'],
                   'end': shift['end'], 'attributes': shift.get('attributes') or {}, 'participants': [{
                       'person_id': person['person_id'], 'start': shift['start'], 'end': shift['end'], 'fixed': False,
                       'participation': 'staff', 'overtime': False, 'supervisor_person_id': None, 'team_lead': False,
                       'segments': []}]}
        saved = h.command('coordinator', 'shift.update', payload, revision=rev, hydrate_validation=False,
                          expected_fingerprint=person.get('assignment_stamp') or options.get('source_fingerprint'))
        assert saved['validation']['scope'] == 'command_changes'
        return saved['workspace']['revision']

    def undo(rev):
        return h.command('coordinator', 'workspace.undo', {'reason': 'Synthetic undo'}, target=wid, revision=rev,
                         hydrate_validation=False)['workspace']['revision']

    detail = h.detail(wid)
    rev = detail['workspace']['revision']
    open_shifts = [row for row in detail['shifts'] if not row['participants']]
    assert len(detail['shifts']) > 800 and len(open_shifts) > 20

    def step():
        done = list(calls)
        calls.clear()
        return done
    read_map()
    [cold] = step()
    assert cold['computed'] == cold['held'] > 1000, 'a first map computes each person mask exactly once'
    rev = edit(open_shifts[7], rev)
    save, *again = step()  # A write retry closes the same edit again.
    assert save['reach_only'] and save['computed'] == save['held'] > 1000  # The save reads other snapshot options.
    assert [(row['reach_only'], row['computed']) for row in again] == [(True, 0)] * len(again)
    read_map()
    assert [(row['reach_only'], row['computed']) for row in step()] == [(False, 0)]
    rev = undo(rev)
    read_map()
    assert [(row['reach_only'], row['computed']) for row in step()] == [(False, 0)]
    rev = edit(open_shifts[14], rev)
    read_map()
    *saves, after = step()
    assert saves and [(row['reach_only'], row['computed']) for row in [*saves, after]] == [(True, 0)] * len(saves) + [(False, 0)]

    # The masks depend on no assignment; the save's closure and checks are those of a fresh computation.
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, wid)
        data = domain_snapshot(db, workspace, include_fairness=False, include_objectives=False)
    monkeypatch.setattr(rule_map_module, 'rule_map', real)
    shift = next(row for row in data['shifts'] if row['id'] == open_shifts[21]['id'])
    edited = assigned(data, shift['id'], next(iter(data['people'])))
    assert mask_token(edited) == mask_token(data)
    held, empty = {}, {}
    rule_map_module.rule_map(data, reach_only=True, masks=lambda token: empty)
    before = [row for row in data['shifts'] if row['id'] == shift['id']]
    after = [row for row in edited['shifts'] if row['id'] == shift['id']]
    scope = bounded_assignment_scope(edited, before, after, masks=lambda token: held)
    assert held == empty
    fresh = bounded_assignment_scope(copy.deepcopy(edited), before, after)
    assert scope is not None and scope == fresh
    computing[:] = [0, True]
    assert bounded_assignment_scope(edited, before, after, masks=lambda token: held) == fresh
    assert computing[0] == 0

    def encoded(check):
        return json.dumps(check, sort_keys=True, default=lambda v: sorted(v) if isinstance(v, set) else str(v))
    assert encoded(evaluate_assignments(edited, scope)) == encoded(evaluate_assignments(copy.deepcopy(edited), fresh))
