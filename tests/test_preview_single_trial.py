"""A preview runs its trial once and replies only while everything that trial read still stands."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from uuid import NAMESPACE_URL, uuid4, uuid5

import pytest
from sqlalchemy import select

from apps.api import models as m, snapshots
from apps.api.db import transaction
from apps.api.services import planner_tools, planning, planning_preparation
from packages.domain.fairness import SEMANTICS
from packages.domain.input_manifest import FIELDS, PARTICIPANT_FIELDS, SHIFT_FIELDS, manifest
from tests.clock_support import freeze_clock
from tests.test_series_reconciliation import template

DATABASES = ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)]
REASON = 'Synthetic single-trial change'


def skilled_type(h):
    return h.configure('assignment_types', {'name': 'Skilled synthetic clinic', 'starts_on': '2020-01-01', 'definition': {
        'requirements': [{'minimum': 1, 'capabilities': [{'capability_id': h.seed['capability'], 'minimum': 1}]}]}})['record']['id']


def expansion(h):
    """An empty draft and two recurring sessions a day apart, each naming the same person."""
    person = h.seed['people'][0]
    series = template(h, days=(6, 0), assignment_type_id=skilled_type(h))
    definition = {**series['definition'], 'default_person_ids': [person]}
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.RecurringSeries, series['id']).definition = definition
        if not db.scalar(select(m.CapabilityGrant.id).where(m.CapabilityGrant.person_id == person,
                m.CapabilityGrant.capability_id == h.seed['capability'], m.CapabilityGrant.revoked.is_(False))):
            db.add(m.CapabilityGrant(person_id=person, department_id=h.seed['department_id'],
                capability_id=h.seed['capability'], starts_on=datetime(2020, 1, 1).date()))
    w = h.workspace()
    return w, {'kind': 'series.expand', 'expected_revision': w['revision'],
               'payload': {'workspace_id': w['id'], 'series_ids': [series['id']]}}


def add_rule(h):
    h.policy({'kind': 'min_rest', 'hours': 23})


def add_leave(h):
    h.command('coordinator', 'availability.record', {'person_id': h.seed['people'][0], 'kind': 'actual_absence',
        'start': '2026-10-05T00:00:00+02:00', 'end': '2026-10-06T00:00:00+02:00', 'private_reason': 'Synthetic absence'})


def end_skill(h):
    with transaction(h.app.state.engine, write=True) as db:
        for grant in db.scalars(select(m.CapabilityGrant).where(m.CapabilityGrant.person_id == h.seed['people'][0],
                m.CapabilityGrant.capability_id == h.seed['capability'])):
            grant.revoked = True


CHANGES = {'rule': add_rule, 'leave': add_leave, 'skill': end_skill}


def ask(h, command, status=200):
    reply = h.client('coordinator').post('/api/planner/preview', json=command, headers={'accept-encoding': 'identity'})
    assert reply.status_code in (status if isinstance(status, tuple) else (status,)), reply.text
    return reply


def save(h, command, fingerprint=None, status=200):
    reply = h.client('coordinator').post('/api/commands', headers={'idempotency-key': str(uuid4())},
                                         json={**command, 'expected_fingerprint': fingerprint})
    assert reply.status_code == status, reply.text
    return reply.json()


def same_ids(monkeypatch):
    """Name each trial's new rows alike, so replies compare byte for byte. ``scope[0]`` tells rotas apart."""
    scope = ['']

    def numbered(db):
        db.info['_test_next_id'] = db.info.get('_test_next_id', 0) + 1
        return str(uuid5(NAMESPACE_URL, 'single-trial:%s:%d' % (scope[0], db.info['_test_next_id'])))
    monkeypatch.setattr(planning, 'command_id', numbered)
    return scope


def record_passes(monkeypatch):
    """The transactions one request binds, whether each trial stood, and the snapshots built."""
    seen = {'bound': [], 'stood': [], 'snapshots': 0}
    bind, stands, gather = planning_preparation.bind, planner_tools.trial_stands, snapshots._gather_snapshot

    def bound(db, plan, *, replay=False):
        seen['bound'].append(replay)
        return bind(db, plan, replay=replay)

    def stood(*args):
        seen['stood'].append(stands(*args))
        return seen['stood'][-1]

    def gathered(*args, **kwargs):
        seen['snapshots'] += 1
        return gather(*args, **kwargs)
    monkeypatch.setattr(planning_preparation, 'bind', bound)
    monkeypatch.setattr(planner_tools, 'trial_stands', stood)
    monkeypatch.setattr(snapshots, '_gather_snapshot', gathered)
    return seen


def after_the_check(monkeypatch, change):
    """Run ``change`` once, as another request would, when a whole-rota check has computed between two passes."""
    evaluate, changed = planning.evaluate_complete, []

    def checked(*args, **kwargs):
        result = evaluate(*args, **kwargs)
        if not changed:
            changed.append(True)
            change()
        return result
    monkeypatch.setattr(planning, 'evaluate_complete', checked)
    return changed


def mandatory(check):
    return sorted((f for f in check['findings'] if f['severity'] == 'error'), key=snapshots.snapshot_hash)


def commands(h):
    """One preview of each kind that needs a single trial, over a rota with staffed and recurring sessions."""
    person, other = h.seed['people'][:2]
    w, expand = expansion(h)
    empty = h.workspace('Synthetic empty draft')
    yield 'series.expand', {**expand, 'expected_revision': empty['revision'],
                            'payload': {**expand['payload'], 'workspace_id': empty['id']}}
    w = save(h, expand)['workspace']
    w = h.shift(w, start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00', people=[person])['workspace']
    shifts = h.detail(w)['shifts']
    staffed = shifts[-1]
    base = {'workspace_id': w['id']}
    fields = {key: staffed[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end', 'attributes')}
    place = lambda who: {'person_id': who, 'start': staffed['start'], 'end': staffed['end']}

    def command(kind, payload, target=None, revision=w['revision']):
        return {'kind': kind, 'payload': payload, 'expected_revision': revision, 'target_id': target}
    yield 'shift.create', command('shift.create', {**base, **fields, 'participants': []})
    # The new session double-books its person, so its finding offers to cancel a session only the trial has.
    yield 'double-booked', command('shift.create', {**base, **fields, 'participants': [place(person)],
                                                    'start': '2026-10-06T08:00:00+02:00'})
    yield 'shift.update', command('shift.update', {**base, **fields, 'shift_id': staffed['id'], 'override_reason': REASON,
                                                   'participants': [place(other)]})
    yield 'cancel', command('shift.action', {**base, 'shift_ids': [shifts[0]['id']], 'action': 'cancel', 'reason': REASON})
    yield 'unassign', command('shift.action', {**base, 'shift_ids': [staffed['id']], 'action': 'unassign', 'reason': REASON})
    yield 'copy', command('shift.copy', {**base, 'shift_ids': [staffed['id']], 'offset_days': 1, 'reason': REASON})
    with transaction(h.app.state.engine) as db:
        series = db.get(m.RecurringSeries, expand['payload']['series_ids'][0])
        reconcile = {**base, 'series_id': series.id, 'expected_series_revision': series.revision, 'from_on': '2026-10-04',
                     'replace_modified': True, 'participant_policy': 'preserve_offsets', 'reason': REASON}
    yield 'series.reconcile', command('series.reconcile', reconcile)
    yield 'undo', command('workspace.undo', {'reason': REASON}, w['id'])
    undone = save(h, command('workspace.undo', {'reason': REASON}, w['id']))['workspace']
    yield 'redo', command('workspace.redo', {'reason': REASON}, w['id'], undone['revision'])


@pytest.mark.parametrize('h', DATABASES, indirect=True)
def test_one_trial_gives_the_reply_a_replay_gives(h, monkeypatch):
    freeze_clock(monkeypatch)
    scope = same_ids(monkeypatch)
    seen, compared = record_passes(monkeypatch), {}
    for name, command in commands(h):
        scope[0] = name
        before = h.detail(command['payload'].get('workspace_id') or command['target_id'])
        seen.update(bound=[], stood=[], snapshots=0)
        once = h.client('coordinator').post('/api/planner/preview', json=command, headers={'accept-encoding': 'identity'})
        single = deepcopy(seen)
        with monkeypatch.context() as patch:
            patch.setattr(planning_preparation, 'SINGLE_TRIAL_KINDS', frozenset())
            seen.update(bound=[], stood=[], snapshots=0)
            replayed = h.client('coordinator').post('/api/planner/preview', json=command,
                                                    headers={'accept-encoding': 'identity'})
        assert once.status_code == replayed.status_code, (name, once.text, replayed.text)
        if once.status_code == 200:
            assert once.content == replayed.content, name
            assert single['stood'] == [True] and True not in single['bound'], (name, single)
            assert single['snapshots'] < seen['snapshots'] or len(single['bound']) < len(seen['bound']), (name, single, seen)
        else:
            assert once.json()['error'] == replayed.json()['error'], name
        compared[name] = once.status_code
        assert h.detail(before['workspace']['id']) == before, name
        scope[0] = 'saved after ' + name
    assert {kind for kind in compared if compared[kind] == 200} >= {
        'series.expand', 'shift.create', 'shift.update', 'cancel', 'unassign', 'copy', 'series.reconcile', 'undo', 'redo'}, compared


@pytest.mark.parametrize('h', DATABASES, indirect=True)
def test_an_expansion_preview_binds_once_and_builds_one_snapshot_per_side(h, monkeypatch):
    _, command = expansion(h)
    seen = record_passes(monkeypatch)
    ask(h, command)
    # The rota before (its fingerprint and the template inputs share it) and the rota after; then a short confirmation.
    assert seen == {'bound': [False], 'stood': [True], 'snapshots': 2}


@pytest.mark.parametrize('h', DATABASES, indirect=True)
@pytest.mark.parametrize('change', CHANGES)
def test_an_input_that_moves_while_the_check_computes_refuses_the_preview(h, monkeypatch, change):
    w, command = expansion(h)
    for role in ('admin', 'approver'):
        h.client(role)
    seen = record_passes(monkeypatch)
    # No lock is held while a check computes: the other writer commits at once.
    changed = after_the_check(monkeypatch, lambda: CHANGES[change](h))
    refused = ask(h, command, status=409).json()['error']
    assert changed and refused['code'] == 'STALE_INPUTS' and refused['details']['recoverable'] is True
    assert seen['stood'] == [False] and seen['bound'][-1] is True, 'A trial that no longer stands is replayed, never used'
    assert not h.detail(w)['shifts']
    ask(h, command)  # previewing again answers from the changed input


@pytest.mark.parametrize('h', DATABASES, indirect=True)
def test_a_revision_that_moved_without_an_input_replays_to_the_same_reply(h, monkeypatch):
    freeze_clock(monkeypatch)
    same_ids(monkeypatch)
    _, command = expansion(h)

    def touch():
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Department, h.seed['department_id']).revision += 1
    seen = record_passes(monkeypatch)
    after_the_check(monkeypatch, touch)
    replayed = ask(h, command).content
    assert seen['stood'] == [False] and seen['bound'] == [False, True]
    assert replayed == ask(h, command).content, 'The reply of a trial that stands'
    assert seen['stood'] == [False, True]


@pytest.mark.parametrize('h', DATABASES, indirect=True)
@pytest.mark.parametrize('change', CHANGES)
def test_mandatory_findings_are_the_same_when_an_input_changes_between_preview_and_save(h, monkeypatch, change):
    """A changed rule, leave or skill ends the preview's fingerprint; the save then finds exactly what a fresh preview,
    and a check of the stored rota from nothing, find."""
    freeze_clock(monkeypatch)
    same_ids(monkeypatch)
    w, command = expansion(h)
    held = ask(h, command).json()
    CHANGES[change](h)
    stale = save(h, command, held['source_fingerprint'], status=409)
    assert stale['error']['code'] == 'STALE_PREVIEW' and not h.detail(w)['shifts']
    fresh = ask(h, command).json()
    assert fresh['source_fingerprint'] != held['source_fingerprint']
    assert mandatory(fresh['validation']) != mandatory(held['validation']), 'The change is one mandatory findings show'
    saved = save(h, command, fresh['source_fingerprint'])
    stored = h.detail(saved['workspace'])['workspace']['validation']
    assert mandatory(stored) == mandatory(fresh['validation'])
    with transaction(h.app.state.engine) as db:
        cold = planning.evaluate(snapshots._gather_snapshot(db, db.get(m.Workspace, w['id'])))
    # Naming what an overlap can cancel is the reader's; the check itself is the rota's.
    bare = lambda check: sorted((f['code'], f['severity'], f.get('person_id'), f.get('shift_id'), f.get('start'),
                                 f.get('end'), f['message']) for f in mandatory(check))
    assert bare(stored) == bare(cold)


@pytest.mark.parametrize('h', DATABASES, indirect=True)
@pytest.mark.parametrize('change', CHANGES)
def test_an_input_that_moves_during_a_save_refuses_it(h, monkeypatch, change):
    """The save reuses its preparation's snapshots only while nothing moved: here something did, so nothing is written."""
    w, command = expansion(h)
    fingerprint = ask(h, command).json()['source_fingerprint']
    for role in ('admin', 'approver'):
        h.client(role)
    changed = after_the_check(monkeypatch, lambda: CHANGES[change](h))
    refused = save(h, command, fingerprint, status=409)
    assert changed and refused['error']['code'] in {'STALE_PREVIEW', 'STALE_INPUTS'}
    detail = h.detail(w)
    assert not detail['shifts'] and detail['workspace']['revision'] == w['revision']


@pytest.mark.parametrize('h', DATABASES, indirect=True)
def test_an_undisturbed_save_reads_its_inputs_once_and_stores_its_own_sessions(h, monkeypatch):
    w, command = expansion(h)
    fingerprint = ask(h, command).json()['source_fingerprint']
    seen = record_passes(monkeypatch)
    saved = save(h, command, fingerprint)
    assert seen['bound'] == [False, True] and seen['snapshots'] == 2
    detail = h.detail(w)
    with transaction(h.app.state.engine) as db:
        cold = snapshots._gather_snapshot(db, db.get(m.Workspace, w['id']))
    assert detail['workspace']['validation']['fingerprint'] == cold['fingerprint'] == detail['current_fingerprint']
    rows = {row['id']: row for row in detail['shifts']}
    assert saved['created_count'] == len(rows) == 2
    for row in saved['shifts']:
        # The reply carries the saved rows, not the rolled-back preparation's.
        assert row['created_at'] == rows[row['id']]['created_at']
        assert [p['created_at'] for p in row['participants']] == [p['created_at'] for p in rows[row['id']]['participants']]


EVIDENCE = {
    # Every scheduling input moves one of these two (test_snapshot_input_stamp, test_snapshot_acquisition_tracking).
    'input revision': lambda db, h, w: setattr(o := db.get(m.Organisation, h.seed['organisation_id']), 'input_revision',
                                               o.input_revision + 1),
    'availability revision': lambda db, h, w: setattr(o := db.get(m.Organisation, h.seed['organisation_id']),
                                                      'availability_revision', o.availability_revision + 1),
    'organisation revision': lambda db, h, w: setattr(o := db.get(m.Organisation, h.seed['organisation_id']), 'revision',
                                                      o.revision + 1),
    'department revision': lambda db, h, w: setattr(d := db.get(m.Department, h.seed['department_id']), 'revision',
                                                    d.revision + 1),
    'catalogue revision': lambda db, h, w: setattr(d := db.get(m.Department, h.seed['department_id']),
                                                   'catalogue_revision', d.catalogue_revision + 1),
    'rota revision': lambda db, h, w: setattr(r := db.get(m.Workspace, w['id']), 'revision', r.revision + 1),
    'rota content': lambda db, h, w: setattr(r := db.get(m.Workspace, w['id']), 'content_revision', r.content_revision + 1),
    'rota status': lambda db, h, w: setattr(db.get(m.Workspace, w['id']), 'status', 'submitted'),
    'rota archived': lambda db, h, w: setattr(db.get(m.Workspace, w['id']), 'archived_at', m.now()),
}


@pytest.mark.parametrize('h', DATABASES, indirect=True)
def test_each_part_of_the_evidence_ends_a_trial(h, monkeypatch):
    w, command = expansion(h)
    identity = h.seed['identities']['coordinator']

    def actor(**changes):
        from apps.api.auth import Actor
        return Actor(**{'identity_id': identity, 'department_id': h.seed['department_id'],
                        'organisation_id': h.seed['organisation_id'], 'display_name': 'Synthetic coordinator',
                        'roles': frozenset({'coordinator'}), 'person_id': None, 'session_id': 'synthetic', **changes})

    def stands(change=None, reader=None, patch=lambda: None):
        """Whether a trial recorded before ``change`` still stands in the next transaction; the change is undone."""
        with transaction(h.app.state.engine) as db:
            trial = planning_preparation.PreviewTrial(
                planner_tools.trial_evidence(db, actor(), db.get(m.Workspace, w['id'])), [])
        with h.app.state.engine.connect() as connection:
            from sqlalchemy.orm import Session
            with Session(connection) as db:
                if change is not None:
                    change(db, h, w)
                    db.flush()
                    db.info.clear()
                patch()
                result = planner_tools.trial_stands(db, reader or actor(), db.get(m.Workspace, w['id']), trial)
                db.rollback()
        return result

    assert stands() is True
    for name, change in EVIDENCE.items():
        assert stands(change) is False, name
    assert stands(reader=actor(roles=frozenset({'coordinator', 'admin'}))) is False
    assert stands(reader=actor(identity_id=h.seed['identities']['admin'])) is False

    def settings(db, h, w):
        db.add(m.PlanningSettingsVersion(id=m.uid(), department_id=h.seed['department_id'], revision=99,
            definition={'coordinator_identity_ids': [identity]}, actor_id=identity, reason=REASON))
    assert stands(settings) is False, 'who may change every group'

    def access(db, h, w):
        from apps.api.services.workspace_access import append_access
        append_access(db, actor(), db.get(m.Workspace, w['id']), 'shared', 'alternative', REASON)
        db.get(m.Workspace, w['id']).revision = w['revision']
    assert stands(access) is False, 'who may see and change the rota'
    with monkeypatch.context() as patch:
        # An older draft's first baseline moves no revision.
        assert stands(patch=lambda: patch.setattr(snapshots, '_baseline_hint', lambda *_: ['another', 'hash'])) is False
    from packages.domain import validation
    with monkeypatch.context() as patch:
        assert stands(patch=lambda: patch.setattr(validation, 'ENGINE_VERSION', 'another')) is False, 'the check itself'


@pytest.mark.parametrize('h', DATABASES, indirect=True)
def test_every_table_a_trial_reads_is_covered_by_its_evidence(h, monkeypatch):
    """A new read inside a previewed command must move a revision the evidence compares, or be compared by itself."""
    from apps.api.db import snapshot_input_listener_classes
    from tests.test_snapshot_acquisition_tracking import acquired_tables, untracked_acquisitions
    seen, preview = {}, planner_tools.preview

    def watched(*args, **kwargs):
        with acquired_tables(h.app.state.engine) as tables:
            try:
                return preview(*args, **kwargs)
            finally:
                seen[kwargs['replay']] = seen.get(kwargs['replay'], set()) | tables
    monkeypatch.setattr(planner_tools, 'preview', watched)
    for _, command in commands(h):
        ask(h, command, status=(200, 422))
    trial = seen[False]
    assert {m.Shift.__tablename__, m.Policy.__tablename__, m.ChangeSet.__tablename__} <= trial
    untracked = untracked_acquisitions(trial, snapshot_input_listener_classes())
    assert untracked == {
        m.PlanningSettingsVersion.__tablename__,  # trial_evidence compares it by itself
        # auth.department_person: a person may be named through any link to the department. History is append-only, and
        # memberships and roles move an input revision; a sign-in is only the last of those links.
        m.DefinitionHistory.__tablename__, m.Session.__tablename__}


@pytest.mark.parametrize('h', DATABASES, indirect=True)
def test_an_occurrence_that_lapses_with_the_clock_ends_a_trial(h, monkeypatch):
    from tests.test_events import event, event_type, repeat
    start = datetime(2026, 10, 4, 3, 58, tzinfo=timezone.utc)
    freeze_clock(monkeypatch, start - timedelta(days=30))
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed['department_id']).event_horizon_days = 7
    event(h, event_type(h, blocks_duties=True, default_audience={'everyone': True}),
          start='2026-10-04T06:00:00+02:00', end='2026-10-04T06:05:00+02:00',
          repeat=repeat(days=[{'weekday': 6, 'start_time': '06:00', 'end_time': '06:05'}]))
    for role in list(h.clients):
        h.clients.pop(role).close()  # signed in a month before
    now = [start]
    freeze_clock(monkeypatch, lambda: now[0])
    _, command = expansion(h)
    seen = record_passes(monkeypatch)
    ask(h, command)
    assert seen['stood'] == [True]
    seen['stood'].clear()

    def wait():
        now[0] = start + timedelta(minutes=8)  # no revision moves: only the clock ends it
    after_the_check(monkeypatch, wait)
    assert ask(h, command, status=409).json()['error']['code'] == 'STALE_INPUTS'
    assert seen['stood'] == [False]


def other(value, field):
    """A different value of the same kind."""
    if isinstance(value, bool):
        return not value
    if isinstance(value, int):
        return value + 1
    if isinstance(value, list):
        return [*value, 'another']
    if isinstance(value, dict):
        return {**value, 'another': 1}
    if value is None and field in ('ends_on', 'inactive_from'):
        return '2026-10-27'
    if field in ('start', 'first_day', 'starts_on', 'effective_on'):
        return value[:8] + '02' + value[10:]
    if field in ('end', 'last_day', 'ends_on', 'inactive_from'):
        return value[:8] + '27' + value[10:]
    return 'another' if value is None else str(value) + '-another'


# How each covered record names a period, a person and flags; every other field of FIELDS is an opaque value.
PLAIN = {'start': '2026-10-01T00:00:00+00:00', 'end': '2026-10-28T00:00:00+00:00', 'starts_on': '2026-10-01', 'ends_on': '2026-10-28',
         'first_day': '2026-10-01', 'last_day': '2026-10-28', 'effective_on': '2026-10-01', 'active': True, 'revoked': False, 'retracted': False,
         'inactive_from': None, 'tags': [], 'labels': [], 'members': {}, 'entries': [], 'assignment_type_ids': [], 'service_ids': [],
         'counts_as_unavailable': True, 'department_available': True, 'external': False, 'capacity': 3, 'policy_revision': 1,
         'source_type_revision': 1, 'replaces_revision': 1, 'data': {}, 'leave_policy': {}, 'draft_safety': {}, 'retired_at': None,
         'points': 1, 'limit': 1, 'weight': 1, 'multiplier': 1, 'weekend_days': [5, 6], 'repeat': 1, 'parent_id': None, 'calendar_id': None}


@pytest.fixture
def covered(h):
    """A real snapshot of a saved rota, its fingerprint, and the manifest of a changed copy."""
    w, command = expansion(h)
    w = save(h, command)['workspace']
    with transaction(h.app.state.engine) as db:
        data = snapshots._gather_snapshot(db, db.get(m.Workspace, w['id']))
        # The preview binds exactly this token: nothing it covers is left to a cheaper stand-in.
        fingerprint = snapshots.precondition_snapshot(db, db.get(m.Workspace, w['id']))['fingerprint']
    assert manifest(data)['token'] == data['fingerprint'] == fingerprint
    return h, data


def token(data, **changes):
    return manifest(snapshots.DomainSnapshot({**data, **changes}, read_quality=data.read_quality))['token']


def test_the_fingerprint_changes_with_every_field_of_every_record_it_covers(covered):
    h, data = covered
    person, missed, checked = h.seed['people'][0], [], 0
    for kind in ('organisation', 'department', 'workspace'):
        for field in FIELDS[kind]:
            if kind == 'department' and field == 'weekend_days' and data[kind].get('operating_calendar_id'):
                continue  # an explicit calendar owns the working days
            if (kind, field) in {('organisation', 'timezone'), ('workspace', 'id'), ('workspace', 'department_id'),
                                 ('workspace', 'rule_adjustments'), ('workspace', 'target_overrides'),
                                 ('workspace', 'base_publication_id'), ('department', 'id')}:
                continue  # typed values, below
            checked += 1
            if token(data, **{kind: {**data[kind], field: other(data[kind].get(field), field)}}) == data['fingerprint']:
                missed.append((kind, field))
    typed = {('organisation', 'timezone'): 'Etc/GMT-3', ('workspace', 'base_publication_id'): 'another'}
    for (kind, field), value in typed.items():
        checked += 1
        if token(data, **{kind: {**data[kind], field: value}}) == data['fingerprint']:
            missed.append((kind, field))
    for kind, fields in FIELDS.items():
        if kind in ('organisation', 'department', 'workspace', '_duty_programmes'):
            continue  # a programme counts where a duty type asks for it: tests/test_duty_type_reads_today.py
        held = data.get(kind)
        rows = list(held.values()) if isinstance(held, dict) else list(held or [])
        # A stored record where the rota has one the manifest keeps, else a synthetic one of this kind.
        row = next((r for r in rows if r.get('person_id') == person), None) or (rows[0] if rows and kind not in {
            'capabilities', '_duty_capabilities', '_duty_categories', 'people', 'exceptions', 'tags'} else None)
        if kind == 'people':
            row = data['people'][person]
        if row is None:
            row = {field: PLAIN.get(field, 'synthetic-' + field) for field in fields}
            row.update({'id': 'synthetic'} if kind not in ('capabilities', '_duty_capabilities', '_duty_categories') else {
                'id': data['memberships'][0]['category_id'] if kind == '_duty_categories' else h.seed['capability']})
            if 'department_id' in fields:
                row['department_id'] = h.seed['department_id']
            if 'person_id' in fields:
                row['person_id'] = person
            if 'status' in fields:
                row['status'] = 'approved' if kind == 'exceptions' else 'active'

        def with_row(value, kind=kind, held=held, row=row):
            if isinstance(held, dict):
                return {**{k: v for k, v in held.items() if k != row['id']}, value['id']: value}
            return [*(r for r in held or [] if r['id'] != row['id']), value]
        base = token(data, **{kind: with_row(row)})
        for field in fields:
            value = other(row.get(field), field)
            if field == 'department_id' or kind == 'people' and field == 'id':
                value = 'another'
            checked += 1
            try:
                changed = token(data, **{kind: with_row({**row, field: value})})
            except (KeyError, ValueError, TypeError, AttributeError):
                continue  # refused outright: such a record can never pass for the old one
            if changed == base:
                missed.append((kind, field))
    # Rules name a date set by its id: a new name alone changes no check (it still moves the input revision).
    assert missed == [('date_sets', 'name')], missed
    assert checked > 200


def test_the_fingerprint_changes_with_every_field_of_a_session_and_a_booking(covered):
    h, data = covered
    first = next(row for row in data['shifts'] if row['participants'])
    booking = first['participants'][0]
    typed = {'person_id': h.seed['people'][1], 'start': '2026-10-04T05:00:00+00:00', 'end': '2026-10-04T11:00:00+00:00', 'attributes': {'another': 1},
             'service_ids': [], 'series_snapshot': None, 'template_skipped': [{'person_id': 'another'}],
             'usual_assignee_unavailability': [{'person_id': 'another'}], 'occurrence_on': '2026-10-09',
             'segments': [{'start': '2026-10-04T06:00:00+00:00', 'end': '2026-10-04T07:00:00+00:00'}]}

    def with_session(row):
        return token(data, shifts=[row if r is first else r for r in data['shifts']])
    for field in SHIFT_FIELDS:
        if field in ('id', 'assignment_type_id'):
            continue  # a session of another id or duty type, below
        assert with_session({**first, field: typed.get(field, other(first.get(field), field))}) != data['fingerprint'], field
    for field in PARTICIPANT_FIELDS:
        value = {**booking, field: typed.get(field, other(booking.get(field), field))}
        assert with_session({**first, 'participants': [value]}) != data['fingerprint'], field
    assert with_session({**first, 'type_snapshot': {**first['type_snapshot'], 'definition': {
        **first['type_snapshot']['definition'], 'requirements': []}}}) != data['fingerprint']
    types = {**data['types'], 'another': {**data['types'][first['assignment_type_id']], 'id': 'another'}}
    assert token(data, types=types, shifts=[{**r, 'assignment_type_id': 'another'} if r is first else r for r in data['shifts']]
                 ) != token(data, types=types)
    assert token(data, shifts=data['shifts'][1:], focus_ids=[i for i in data['focus_ids'] if i != data['shifts'][0]['id']]
                 ) != data['fingerprint']


def test_the_fingerprint_changes_with_every_derived_input(covered):
    h, data = covered
    derived = {
        'quota_context': {'start': '2026-08-01T00:00:00+00:00', 'end': '2026-12-01T00:00:00+00:00'}, 'score_baseline': {'publication_id': 'another'},
        'fairness_history': {'another': 1}, 'fairness_strengths': {'another': 1}, 'fairness_semantics': SEMANTICS + 1,
        'fairness_history_start': '2026-01-01', 'score_context': {'wishes': []},
        '_overtime_observations': [{'another': 1}], 'applied_planning_population': {'another': 1},
        'staffing_role_bindings': {h.seed['people'][0]: [{'role': 'another'}]}, 'quota_policy_limit': 1,
        'context_draft': {'id': 'another', 'starts_on': '2026-09-01', 'ends_on': '2026-10-01'},
        'generation_options': {**data['generation_options'], 'scoring': {'wish_debt_cap': 7}},
    }
    for key, value in derived.items():
        assert data.get(key) != value
        assert token(data, **{key: value}) != data['fingerprint'], key
    rule = {'id': 'another', 'kind': 'min_rest', 'department_id': h.seed['department_id'], 'active': True, 'status': 'active',
            'revision': 1, 'name': 'Synthetic rule', 'starts_on': '2020-01-01', 'ends_on': None, 'definition': {
                'rule': {'kind': 'min_rest', 'hours': 11}, 'scope': {}, 'severity': 'mandatory', 'exception_allowed': False}}
    with_rule = token(data, policies=[*data['policies'], rule])
    stricter = {**rule, 'definition': {**rule['definition'], 'rule': {'kind': 'min_rest', 'hours': 12}}}
    assert len({data['fingerprint'], with_rule, token(data, policies=[*data['policies'], stricter])}) == 3
    live = data['_live_safety_staleness']
    assert token(data, _live_safety_staleness={**live, 'policies': [*(live.get('policies') or []), rule]}) != data['fingerprint']
