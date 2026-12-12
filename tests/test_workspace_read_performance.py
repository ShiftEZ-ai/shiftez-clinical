"""Query/work budgets are deterministic on native, traced and shared CI runners."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier, Event
import weakref

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import delete, event, select
from sqlalchemy.orm import defer
from starlette.concurrency import run_in_threadpool

from apps.api import main, models as m, snapshots
from apps.api.auth import digest
from apps.api.db import transaction
from apps.api.services import availability, rota_summary as service
from tests.test_backend_scale import measure, scale_department
from tests.test_fix_list_performance import backend
from tests.clock_support import freeze_clock


def test_department_workspace_reads_fetch_only_baseline_metadata(backend, monkeypatch):
    freeze_clock(monkeypatch, datetime(2026, 10, 15, tzinfo=timezone.utc))
    h = backend
    workspace, _, *_ = scale_department(h)
    client = h.client('coordinator')
    detail = f"/api/workspaces/{workspace['id']}"
    paths = [detail, detail + '?view=compact', '/api/workspaces?limit=100&offset=0']
    first = [client.get(path) for path in paths]
    assert all(response.status_code == 200 for response in first)
    reads = []

    def counted(_conn, _cursor, statement, _parameters, _context, _many):
        if statement.lstrip().startswith('SELECT') and 'workspace_baselines.canonical_payload' in statement:
            reads.append(path)

    engine = h.app.state.engine
    event.listen(engine, 'before_cursor_execute', counted)
    try:
        for path, before in zip(paths, first, strict=True):
            after = client.get(path)
            assert (after.status_code, after.content) == (before.status_code, before.content)
    finally:
        event.remove(engine, 'before_cursor_execute', counted)
    assert not reads, f'Selected the baseline payload {len(reads)} times in warmed workspace reads'


def test_list_checks_stream_without_loading_workspace_validation_entities(backend):
    from apps.api.services.workspace_reads import stored_checks
    from apps.api.services.planning import health
    h = backend
    workspaces = [h.shift(h.workspace('Stream ' + str(n)))['workspace'] for n in range(3)]
    engine = h.app.state.engine
    with transaction(engine) as db:
        expected = {w['id']: health(db.get(m.Workspace, w['id'])) for w in workspaces}
    with transaction(engine, write=True) as db:
        db.execute(delete(m.WorkspaceReadProjection).where(m.WorkspaceReadProjection.kind == 'stored_check'))
    queries = []

    def counted(_conn, _cursor, statement, _parameters, context, _many):
        if 'workspaces.validation' in statement:
            queries.append(context.execution_options.get('yield_per'))

    with transaction(engine) as db:
        rows = list(db.scalars(select(m.Workspace).options(defer(m.Workspace.validation)).where(
            m.Workspace.id.in_([w['id'] for w in workspaces]))))
        event.listen(engine, 'before_cursor_execute', counted)
        try:
            checks = stored_checks(db, rows)
        finally:
            event.remove(engine, 'before_cursor_execute', counted)
        assert {wid: check['health'] for wid, check in checks.items()} == expected
        assert all('validation' not in row.__dict__ for row in rows)
        assert queries == [1]  # Legacy acquisition still streams exactly once for the batch.
        queries.clear()
        assert stored_checks(db, rows) == checks
        assert queries == []
        assert snapshots.fingerprints(db, rows, checks=checks) == {
            row.id: snapshots.domain_snapshot(db, row)['fingerprint'] for row in rows}
        assert all('validation' not in row.__dict__ for row in rows)


def test_batch_fingerprints_release_each_rota_snapshot(backend, monkeypatch):
    h = backend
    workspaces = [h.shift(h.workspace('Batch ' + str(n)))['workspace'] for n in range(3)]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    original, references, retained = snapshots.domain_snapshot, [], []

    class Snapshot(dict):
        pass

    def tracked(*args, **kwargs):
        retained.append(sum(ref() is not None for ref in references))
        value = Snapshot(original(*args, **kwargs))
        references.append(weakref.ref(value))
        return value

    monkeypatch.setattr(snapshots, 'domain_snapshot', tracked)
    with transaction(h.app.state.engine) as db:
        rows = [db.get(m.Workspace, w['id']) for w in workspaces]
        expected = {w.id: original(db, w)['fingerprint'] for w in rows}
        assert snapshots.fingerprints(db, rows) == expected
        assert not db.info.get('read_snapshots')
    assert len(references) == len(workspaces)
    assert retained == [0] * len(workspaces)
    assert all(ref() is None for ref in references)


def test_collection_reads_rebuild_only_rotas_under_review(backend, monkeypatch):
    from apps.api.services.read_projection_warming import warm_all

    h = backend
    freeze_clock(monkeypatch, datetime(2026, 10, 5, tzinfo=timezone.utc))
    draft = h.shift(h.workspace('Draft'))['workspace']
    other = h.shift(h.workspace('Other draft'))['workspace']
    draft_ids = {draft['id'], other['id']}
    review = h.lifecycle(h.shift(h.workspace('Review'))['workspace'], 'submit')['workspace']
    engine = h.app.state.engine
    # Invalidate the hint and projection stamp without changing the inputs to the check.
    with transaction(engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
        saved = db.get(m.Workspace, draft['id']).validation['fingerprint']
    rebuilt, original = [], snapshots._domain_snapshot

    def counted(db, workspace, *args, **kwargs):
        rebuilt.append(workspace.id)
        return original(db, workspace, *args, **kwargs)

    # Observe builds through imported references as well as snapshots.domain_snapshot.
    monkeypatch.setattr(snapshots, '_domain_snapshot', counted)
    client = h.client('coordinator')
    strip_path = '/api/home/rotas?start=2026-10-01&end=2026-11-01'

    def collections(fresh_ids, etag=None, *, outdated=False):
        rebuilt.clear()
        response = client.get('/api/workspaces', headers={'If-None-Match': etag} if etag else {})
        assert response.status_code == 200
        listed = {w['id']: w for w in response.json()['workspaces']}
        strip = {w['id']: w for w in h.get('coordinator', strip_path)['workspaces']}
        for rows in (listed, strip):
            assert rows[review['id']]['outdated'] is outdated
            for wid in draft_ids:
                assert rows[wid]['health']['checked'] is True
                assert rows[wid]['health']['fresh'] is (wid in fresh_ids)
        assert draft_ids.isdisjoint(rebuilt)
        return response.headers['etag']

    def unchecked():
        return {item['rota_id'] for item in h.get('coordinator', '/api/home')['attention']
                if item['key'] == 'unchecked'}

    # Cold reviews still get an exact answer, even when drafts must stay unconfirmed.
    cold = collections(set())
    assert review['id'] in rebuilt
    assert review['id'] in str(h.get('approver', '/api/home'))
    assert draft_ids <= unchecked()
    assert draft_ids.isdisjoint(rebuilt)

    warm_all(engine)
    warm = collections(draft_ids, cold)
    assert draft_ids.isdisjoint(unchecked())
    assert rebuilt == []
    assert client.get('/api/workspaces', headers={'If-None-Match': warm}).status_code == 304

    # An actual input change invalidates the projection. Warming the new token cannot renew the old check.
    h.policy({'kind': 'min_rest', 'hours': 11})
    collections(set(), warm, outdated=True)
    warm_all(engine)
    with transaction(engine) as db:
        row = db.get(m.Workspace, draft['id'])
        assert row.validation['fingerprint'] == saved
        current = snapshots.fingerprints(db, [row], rebuild=lambda _: False)
        assert current[row.id] != saved
    stale = collections(set(), outdated=True)
    assert draft_ids <= unchecked()
    assert rebuilt == []

    # Automatic validation changes the saved check alone, without an audit event or job.
    goals = '/api/fairness/goals?workspace_id=' + draft['id']
    prior = client.get(goals)
    assert prior.status_code == 200 and prior.json()['schedule']['fresh'] is False
    checked = h.command('coordinator', 'workspace.validate', {'automatic': True, 'reason': 'Automatic rota check'},
                        draft['id'], draft['revision'], hydrate_validation=False)
    assert checked['workspace']['revision'] == draft['revision']
    refreshed = collections({draft['id']}, stale, outdated=True)
    assert unchecked() & draft_ids == {other['id']}
    assert rebuilt == []
    assert client.get('/api/workspaces', headers={'If-None-Match': refreshed}).status_code == 304
    changed = client.get(goals, headers={'If-None-Match': prior.headers['etag']})
    assert changed.status_code == 200 and changed.headers['etag'] != prior.headers['etag']
    with transaction(engine) as db:
        score = db.get(m.Workspace, draft['id']).validation['score']
    expected = {key: score.get(key) for key in ('score', 'publishable', 'gate', 'components', 'why')}
    assert changed.json()['schedule'] == {**expected, 'fresh': True}
    assert h.get('coordinator', goals) == changed.json()
    headers = {'If-None-Match': changed.headers['etag']}
    assert client.get(goals, headers=headers).status_code == 304
    # A legacy row without the compact projection still has the same saved check.
    with transaction(engine, write=True) as db:
        C = m.WorkspaceReadProjection
        db.execute(delete(C).where(C.workspace_id == draft['id'], C.kind == 'stored_check'))
    assert client.get(goals, headers=headers).status_code == 304
    assert client.get(goals, headers={'If-None-Match': prior.headers['etag']}).json() == changed.json()


def _projected_event(h):
    from tests.test_events import event as create_event, event_type, repeat

    create_event(h, event_type(h, blocks_duties=True, default_audience={'everyone': True}), repeat=repeat())
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(delete(m.EventOccurrence))


@pytest.mark.parametrize('instant,start,end', [
    ('2027-03-14T05:30:00+00:00', '02:30', '03:30'),  # Missing start
    ('2026-11-01T04:30:00+00:00', '00:15', '01:30'),  # Ambiguous end
])
def test_clock_change_only_blocks_the_affected_snapshot(backend, monkeypatch, instant, start, end):
    from apps.api.services.read_projection_warming import warm_one
    from tests.test_event_horizon import horizon
    from tests.test_events import event as create_event, event_type, repeat
    from tests.test_lifecycle_read_stamp import legacy_draft

    h = backend
    engine = h.app.state.engine
    freeze_clock(monkeypatch, datetime(2026, 10, 3, tzinfo=timezone.utc))
    horizon(h, 7)
    transition = datetime.fromisoformat(instant)
    # The worker orders by id. Give the first draft the invalid Sunday and
    # keep the second window clear of the transition, including its padding.
    affected, other = sorted([legacy_draft(h), legacy_draft(h)], key=lambda w: w['id'])
    with transaction(engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).timezone = 'America/New_York'
        for draft, days in ((affected, 0), (other, 63)):
            row = db.get(m.Workspace, draft['id'])
            row.starts_on = transition.date() + timedelta(days=days)
            row.ends_on = row.starts_on + timedelta(days=7)
    h.lifecycle(affected, 'validate')
    create_event(h, event_type(h, blocks_duties=True, default_audience={'everyone': True}),
        start=f'2026-10-04T{start}:00-04:00', end=f'2026-10-04T{end}:00-04:00',
        repeat=repeat(timezone='America/New_York', days=[{'weekday': 6, 'start_time': start, 'end_time': end},
            {'weekday': 2, 'start_time': '23:00', 'end_time': '01:00'}]))
    h.clients.pop('coordinator').close()
    freeze_clock(monkeypatch, transition)
    client = h.client('coordinator')
    with pytest.raises(ValueError, match='Ambiguous or nonexistent local wall time'):
        h.snapshot(affected)
    valid = h.snapshot(other)
    assert any(fact.get('event_occurrence_id') for fact in valid['scheduling_facts'])
    assert not warm_one(engine)
    assert warm_one(engine)
    assert not warm_one(engine)
    with transaction(engine) as db:
        C = m.WorkspaceReadProjection
        receipts = dict(db.execute(select(C.workspace_id, C.value).where(C.kind == 'warm')).all())
        failure = receipts[affected['id']]['failure']
        assert (failure['projection_kind'], failure['error_code']) == ('fingerprint', 'ValueError')
        assert 'failure' not in receipts[other['id']]
        rows = [db.get(m.Workspace, draft['id']) for draft in (affected, other)]
        assert snapshots.fingerprints(db, rows, rebuild=lambda _: False) == {other['id']: valid['fingerprint']}

    response = client.get('/api/workspaces')
    assert response.status_code == 200
    listed = {row['id']: row for row in response.json()['workspaces']}
    assert listed.keys() == {affected['id'], other['id']}
    assert listed[affected['id']]['health']['fresh'] is False
    assert client.get('/api/workspaces', headers={'If-None-Match': response.headers['etag']}).status_code == 304
    home = h.get('coordinator', '/api/home')
    assert affected['id'] in {item['rota_id'] for item in home['attention'] if item['key'] == 'unchecked'}
    assert h.detail(other)['current_fingerprint'] == valid['fingerprint']
    assert h.get('coordinator', '/api/fairness/goals?workspace_id=' + other['id'])['workspace']['id'] == other['id']
    if end == '01:30':
        from apps.api.services.events import projection_expiry
        first_end = transition + timedelta(hours=1)
        assert receipts[other['id']]['events_until'] == first_end.timestamp()
        freeze_clock(monkeypatch, first_end)
        with transaction(engine) as db:
            assert projection_expiry(db, h.seed['organisation_id']) == (first_end + timedelta(hours=1)).timestamp()
            row = db.get(m.Workspace, other['id'])
            assert snapshots.fingerprints(db, [row], rebuild=lambda _: False) == {}


def test_warmed_list_rolls_over_only_at_organisation_midnight(backend, monkeypatch):
    from apps.api.services import conditional_reads, search
    from apps.api.services.events import projection_expiry
    from apps.api.services.read_projection_warming import warm_all

    h = backend
    engine = h.app.state.engine
    now = datetime(2026, 10, 5, 21, 59, 59, tzinfo=timezone.utc)
    freeze_clock(monkeypatch, lambda: now)

    def draft(start, end):
        row = h.workspace('Window ' + start, start=start, end=end)
        return h.shift(row, start + 'T08:00:00+02:00', start + 'T12:00:00+02:00')['workspace']['id']

    # At local midnight the 92-day bounds move from July 5 and January 5 to July 6 and January 6.
    leaving = draft('2026-07-05', '2026-07-06')
    fifth = draft('2026-10-05', '2026-10-06')
    sixth = draft('2026-10-06', '2026-10-07')
    entering = draft('2027-01-05', '2027-01-06')
    ids = [leaving, fifth, sixth, entering]
    with transaction(engine, write=True) as db:
        org = db.get(m.Organisation, h.seed['organisation_id'])
        assert org.timezone == 'Etc/GMT-2'
        assert projection_expiry(db, org.id) is None
        org.input_revision += 1
        saved = {wid: db.get(m.Workspace, wid).validation['fingerprint'] for wid in ids}
    assert warm_all(engine) == len(ids)

    def no_build(db, workspace, *args, **kwargs):
        pytest.fail(f'Warmed draft rebuilt: {workspace.id}')

    monkeypatch.setattr(snapshots, '_domain_snapshot', no_build)
    with transaction(engine) as db:
        rows = [db.get(m.Workspace, wid) for wid in ids]
        checks = {w.id: w.validation for w in rows}
        revision = db.get(m.Organisation, h.seed['organisation_id']).input_revision
        assert all(check['input_manifest']['dirty_hint']['input_revision'] != revision for check in checks.values())
        assert snapshots.cheap_fingerprints(db, rows, checks=checks) == {}
        assert snapshots.fingerprints(db, rows, rebuild=lambda _: False) == saved

    client = h.client('coordinator')
    path = '/api/workspaces'

    def page(order, outside, first_ready):
        response = client.get(path)
        assert response.status_code == 200
        rows = response.json()['workspaces']
        assert [w['id'] for w in rows] == order
        for row in rows:
            assert row['health']['checked'] is True
            assert row['health']['fresh'] is (row['id'] != outside)
        attention = h.get('coordinator', '/api/home')['attention']
        assert [(item['rota_id'], item['count']) for item in attention
                if item['key'] == 'ready_to_submit'] == [(first_ready, 3)]
        return response.headers['etag'], response.json()

    before, body = page([fifth, sixth, leaving, entering], entering, leaving)
    assert client.get(path, headers={'If-None-Match': before}).status_code == 304

    # Cross local midnight after validation but before search, ordering and health selection.
    conditional, predicate = conditional_reads.conditional_response, search.predicate
    search_days = []

    def cross_midnight(*args, **kwargs):
        nonlocal now
        result = conditional(*args, **kwargs)
        now += timedelta(seconds=2)
        return result

    def capture_day(*args, **kwargs):
        search_days.append(kwargs.get('as_of'))
        return predicate(*args, **kwargs)

    params = {'q': 'Window', 'search_options': '{"scope":"self"}'}
    filtered = client.get(path, params=params)
    assert filtered.status_code == 200 and filtered.json() == body
    with monkeypatch.context() as patch:
        patch.setattr(conditional_reads, 'conditional_response', cross_midnight)
        patch.setattr(search, 'predicate', capture_day)
        crossing = client.get(path, params=params)
        assert crossing.status_code == 200 and crossing.json() == body
        assert crossing.headers['etag'] == filtered.headers['etag']
        assert search_days == [datetime(2026, 10, 5).date()]

    changed = client.get(path, headers={'If-None-Match': before})
    assert changed.status_code == 200 and changed.headers['etag'] != before
    order = [sixth, entering, fifth, leaving]
    after, body = page(order, leaving, fifth)
    assert (changed.headers['etag'], changed.json()) == (after, body)
    headers = {'If-None-Match': after}
    assert client.get(path, headers=headers).status_code == 304

    # UTC midnight falls within October 6 locally. Neither the body nor the validator may move.
    for now in (datetime(2026, 10, 5, 23, 59, 59, tzinfo=timezone.utc),
                datetime(2026, 10, 6, 0, 0, 1, tzinfo=timezone.utc)):
        assert client.get(path, headers=headers).status_code == 304
        assert page(order, leaving, fifth) == (after, body)


def test_collection_stamps_follow_private_and_shared_workspace_visibility(backend, monkeypatch):
    from apps.api.services.read_projection_warming import warm_all
    from apps.api.services.read_projections import CANONICAL_AUDIENCE

    h = backend
    engine = h.app.state.engine
    freeze_clock(monkeypatch, datetime(2026, 10, 5, tzinfo=timezone.utc))
    shared = h.shift(h.workspace('Shared draft'))['workspace']['id']
    private = h.command('coordinator', 'workspace.create', {
        'name': 'Private draft', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
        'visibility': 'private', 'purpose': 'sandbox'})['workspace']
    private = h.shift(private)['workspace']['id']
    owner, reader = h.client('coordinator'), h.client('approver')
    with transaction(engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    assert warm_all(engine) == 2

    def no_build(*args, **kwargs):
        pytest.fail('A collection rebuilt a draft while resolving its visibility')

    monkeypatch.setattr(snapshots, '_domain_snapshot', no_build)
    path = '/api/workspaces'
    C = m.WorkspaceReadProjection

    def listed(client, expected, previous=None):
        response = client.get(path, headers={'If-None-Match': previous} if previous else {})
        assert response.status_code == 200 and response.headers['etag'] != previous
        assert {w['id']: w['health']['fresh'] for w in response.json()['workspaces']} == expected
        return response.headers['etag']

    def home(unchecked):
        body = h.get('coordinator', '/api/home')
        assert body['rotas'] == 1 and private not in str(body)
        assert {item['rota_id'] for item in body['attention'] if item['key'] == 'unchecked'} == unchecked
        with transaction(engine) as db:
            return db.scalars(select(C.stamp).where(C.kind == 'home')).one()

    owner_tag = listed(owner, {shared: True, private: True})
    reader_tag = listed(reader, {shared: True})
    shared_stamp = home(set())
    # Losing a private projection changes only the owner's menu, never shared Home.
    with transaction(engine, write=True) as db:
        db.delete(db.get(C, (private, CANONICAL_AUDIENCE, 'fingerprint')))
    owner_tag = listed(owner, {shared: True, private: False}, owner_tag)
    assert reader.get(path, headers={'If-None-Match': reader_tag}).status_code == 304
    assert home(set()) == shared_stamp

    # A shared draft must remain visible even when both optional projections are absent.
    with transaction(engine, write=True) as db:
        for kind in ('stored_check', 'fingerprint'):
            db.delete(db.get(C, (shared, CANONICAL_AUDIENCE, kind)))
    assert home({shared}) != shared_stamp
    listed(reader, {shared: False}, reader_tag)
    listed(owner, {shared: False, private: False}, owner_tag)


def test_warm_review_collections_batch_baseline_settings(backend, monkeypatch):
    from apps.api.services.read_projection_warming import warm_all
    from apps.api.workspace_baselines import latest_many

    h = backend
    engine = h.app.state.engine
    freeze_clock(monkeypatch, datetime(2026, 10, 11, 7, 59, 59, tzinfo=timezone.utc))
    _projected_event(h)
    submitted, approved = set(), set()
    for index in range(6):
        day = f'2026-10-{12 + index}'
        draft = h.workspace(f'Review {index}', start=day, end=f'2026-10-{13 + index}')
        draft = h.shift(draft, f'{day}T08:00:00+02:00', f'{day}T12:00:00+02:00')['workspace']
        review = h.lifecycle(draft, 'submit')['workspace']
        if index % 2:
            h.lifecycle(review, 'approve', 'approver')
            approved.add(review['id'])
        else:
            submitted.add(review['id'])
    ids = submitted | approved
    with transaction(engine) as db:
        assert len({row.id for row in latest_many(db, ids).values()}) == len(ids)
    assert warm_all(engine) == len(ids)
    assert warm_all(engine) == 0
    builds, reads = [], []
    original = snapshots._domain_snapshot

    def count_build(db, workspace, *args, **kwargs):
        builds.append(workspace.id)
        return original(db, workspace, *args, **kwargs)

    def count_settings(_conn, _cursor, statement, params, _context, _many):
        if statement.lstrip().startswith('SELECT') and 'workspace_read_projections' in statement:
            if 'generation_defaults' in (params.values() if isinstance(params, dict) else params):
                reads.append(statement)

    monkeypatch.setattr(snapshots, '_domain_snapshot', count_build)
    event.listen(engine, 'before_cursor_execute', count_settings)
    try:
        for path in ('/api/workspaces', '/api/home/rotas?start=2026-10-01&end=2026-11-01', '/api/home'):
            reads.clear()
            body = h.get('coordinator', path)
            assert len(reads) == 1, (path, len(reads))
            assert builds == [], path
            if path == '/api/home':
                assert {w['id'] for w in body['review_rotas']} == submitted
                assert all(not w['outdated'] for w in body['review_rotas'])
                assert any(item['key'] == 'to_publish' and item['count'] == len(approved)
                           for item in body['attention'])
            else:
                assert {w['id'] for w in body['workspaces']} == ids
                assert all(w['health']['fresh'] and not w['outdated'] for w in body['workspaces'])
    finally:
        event.remove(engine, 'before_cursor_execute', count_settings)


def _warm_and_check_summary(engine, monkeypatch, wid, expected):
    from apps.api.services.read_projection_warming import warm_all

    observed, original = [], service.summary_check

    def observe(db, workspace, *, current_fingerprint):
        result = original(db, workspace, current_fingerprint=current_fingerprint)
        observed.append((workspace.id, current_fingerprint, result[0], result[1]['fingerprint']))
        return result

    with monkeypatch.context() as guard:
        guard.setattr(service, 'summary_check', observe)
        assert warm_all(engine) == 1
        assert warm_all(engine) == 0
    assert observed == [(wid, expected, expected, expected)]


def _check_direct_reads(client, wid, expected, previous=None):
    tags = {}
    for suffix in ('/summary', '/summary?view=causes', '/fix-list', '?view=compact', ''):
        path = f'/api/workspaces/{wid}{suffix}'
        response = client.get(path, headers={'If-None-Match': previous[path]} if previous else {})
        assert response.status_code == 200, path
        body = response.json()
        assert body['fingerprint' if suffix.startswith('/') else 'current_fingerprint'] == expected, path
        if suffix == '/summary':
            assert body['fix_list']['fingerprint'] == expected
        if suffix == '?view=compact':
            assert body['health']['fresh'] is (previous is None)
        tags[path] = response.headers['etag']
        assert client.get(path, headers={'If-None-Match': tags[path]}).status_code == 304, path
    path = f'/api/workspaces/{wid}/rule-map'
    response = client.get(path, headers={'If-None-Match': previous[path]} if previous else {})
    assert response.status_code == 200 and response.json()['fresh'] is (previous is None)
    tags[path] = response.headers['etag']
    assert client.get(path, headers={'If-None-Match': tags[path]}).status_code == 304
    return tags


@pytest.mark.parametrize('change', ['expiry', 'expiry_matching_hint', 'quota_window', 'quota_matching_hint',
                                    'first_baseline', 'toolchain'])
def test_collection_freshness_without_revision_changes(backend, monkeypatch, change):
    from tests.test_lifecycle_read_stamp import legacy_draft

    h = backend
    engine = h.app.state.engine
    now = datetime(2026, 10, 11, 7, 59, 59, tzinfo=timezone.utc)
    freeze_clock(monkeypatch, lambda: now)
    if change.startswith(('expiry', 'quota')):
        _projected_event(h)
    if change.startswith('quota'):
        # The occurrence is outside the usual padding, inside the quota period.
        h.policy({'kind': 'block_quota', 'starts_on': '2026-10-01', 'ends_on': '2027-02-01',
                  'comparison': 'maximum', 'amount': 10, 'metric': 'duties'}, {'person_id': h.seed['people'][0]})
        draft = h.workspace('Planned ahead', start='2026-12-20', end='2027-01-10')
    elif change == 'first_baseline':
        draft = legacy_draft(h)
    else:
        draft = h.shift(h.workspace('Current draft', start='2026-10-03', end='2026-10-25'))['workspace']
    wid = draft['id']
    h.lifecycle(draft, 'validate')
    with transaction(engine, write=True) as db:
        saved = db.get(m.Workspace, wid).validation['fingerprint']
        if not change.endswith('matching_hint'):
            db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    _warm_and_check_summary(engine, monkeypatch, wid, saved)
    client = h.client('coordinator')

    def check(fresh, previous=None):
        def forbidden(*args, **kwargs):
            pytest.fail('Collection rebuilt a draft')
        with monkeypatch.context() as guard:
            guard.setattr(snapshots, '_domain_snapshot', forbidden)
            with transaction(engine) as db:
                row = db.get(m.Workspace, wid)
                tokens = snapshots.fingerprints(db, [row], rebuild=lambda _: False)
                assert (tokens.get(wid) == saved) is fresh
            response = client.get('/api/workspaces', headers={'If-None-Match': previous} if previous else {})
            assert response.status_code == 200
            strip = h.get('coordinator', '/api/home/rotas?start=2026-10-01&end=2027-02-01')
            for collection in (response.json(), strip):
                row = next(w for w in collection['workspaces'] if w['id'] == wid)
                assert row['health']['checked'] and row['health']['fresh'] is fresh
            unchecked = {item['rota_id'] for item in h.get('coordinator', '/api/home')['attention']
                         if item['key'] == 'unchecked'}
            assert (wid in unchecked) == (not fresh)
            tag = response.headers['etag']
            assert client.get('/api/workspaces', headers={'If-None-Match': tag}).status_code == 304
            return tag

    warm = check(True)
    direct = _check_direct_reads(client, wid, saved)
    if change == 'first_baseline':
        h.command('coordinator', 'workspace.baseline.capture', {'reason': 'Capture the first baseline'},
                  wid, draft['revision'], hydrate_validation=False)
    elif change == 'toolchain':
        monkeypatch.setenv('ROTA_MAX_QUOTA_POLICIES', '1' if snapshots.quota_policy_limit() != 1 else '2')
    else:
        now += timedelta(seconds=1)
    check(False, warm)
    snapshot = h.snapshot(draft)
    current = snapshot['fingerprint']
    assert current != saved
    _warm_and_check_summary(engine, monkeypatch, wid, current)
    with transaction(engine) as db:
        row = db.get(m.Workspace, wid)
        assert row.revision == draft['revision'] and row.validation['fingerprint'] == saved
        if change.endswith('matching_hint'):
            assert row.validation['input_manifest']['dirty_hint'] == snapshot['input_manifest']['dirty_hint']
        assert snapshots.fingerprints(db, [row], rebuild=lambda _: False) == {wid: current}
    check(False)
    _check_direct_reads(client, wid, current, direct)


@pytest.mark.parametrize('status', ['submitted', 'approved'])
def test_review_collection_health_expires_with_the_full_fingerprint(backend, monkeypatch, status):
    h = backend
    now = datetime(2026, 10, 11, 7, 59, 59, tzinfo=timezone.utc)
    freeze_clock(monkeypatch, lambda: now)
    _projected_event(h)
    draft = h.workspace('Review a nonconflicting duty', start='2026-10-03', end='2026-10-25')
    draft = h.shift(draft, '2026-10-12T08:00:00+02:00', '2026-10-12T12:00:00+02:00')['workspace']
    rota = h.lifecycle(draft, 'submit')['workspace']
    if status == 'approved':
        rota = h.lifecycle(rota, 'approve', 'approver')['workspace']
    wid = rota['id']
    engine = h.app.state.engine
    client = h.client('coordinator')
    before = h.snapshot(rota)
    _warm_and_check_summary(engine, monkeypatch, wid, before['fingerprint'])

    def check(expired, previous=None):
        built, original = [], snapshots._domain_snapshot

        def count(db, workspace, *args, **kwargs):
            built.append(workspace.id)
            return original(db, workspace, *args, **kwargs)

        with monkeypatch.context() as guard:
            guard.setattr(snapshots, '_domain_snapshot', count)
            response = client.get('/api/workspaces', headers={'If-None-Match': previous} if previous else {})
            assert response.status_code == 200
            strip = h.get('coordinator', '/api/home/rotas?start=2026-10-01&end=2026-11-01')
            for collection in (response.json(), strip):
                row = next(w for w in collection['workspaces'] if w['id'] == wid)
                assert row['status'] == status and row['outdated'] is expired
                assert row['health']['checked'] and row['health']['fresh'] is (not expired)
            home = h.get('coordinator', '/api/home')
            if status == 'submitted':
                assert next(w for w in home['review_rotas'] if w['id'] == wid)['outdated'] is expired
            else:
                assert any(item['key'] == 'to_publish' for item in home['attention']) is (not expired)
            assert any(item['key'] == 'resubmit' and item['rota_id'] == wid for item in home['attention']) is expired
            tag = response.headers['etag']
            assert client.get('/api/workspaces', headers={'If-None-Match': tag}).status_code == 304
            assert built == ([wid] if previous else [])
            return tag

    tag = check(False)
    direct = _check_direct_reads(client, wid, before['fingerprint'])
    now += timedelta(seconds=1)
    after = h.snapshot(rota)
    assert after['fingerprint'] != before['fingerprint']
    assert after['input_manifest']['review_token'] != before['input_manifest']['review_token']
    with transaction(engine) as db:
        row = db.get(m.Workspace, wid)
        assert row.validation['input_manifest']['dirty_hint'] == after['input_manifest']['dirty_hint']
        assert row.revision == rota['revision'] and row.validation['fingerprint'] == before['fingerprint']
    check(True, tag)
    _warm_and_check_summary(engine, monkeypatch, wid, after['fingerprint'])
    check(True)
    _check_direct_reads(client, wid, after['fingerprint'], direct)


def test_department_reads_reuse_current_work_without_snapshots_or_evaluation(backend, monkeypatch):
    h = backend
    freeze_clock(monkeypatch)
    w, data, _, _ = scale_department(h)
    # The scale helper imports rows directly; model the input revision of the supported command path.
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    paths = {'/api/workspaces': 25, f'/api/workspaces/{w["id"]}/fix-list': 40,
             f'/api/workspaces/{w["id"]}': 65, '/api/home': 120,
             '/api/home/rotas?start=2026-10-01&end=2026-11-01': 25, '/api/requests/all': 120}
    before = [h.get('coordinator', path) for path in paths]
    def forbidden(*args, **kwargs):
        pytest.fail('A repeated read must not rebuild a snapshot, evaluate or score')
    monkeypatch.setattr(snapshots, 'domain_snapshot', forbidden)
    monkeypatch.setattr(service, 'domain_snapshot', forbidden)
    monkeypatch.setattr(service, 'evaluate', forbidden)
    monkeypatch.setattr(service, 'schedule_score', forbidden)
    assert len(data['people']) >= 150 and len(data['focus_ids']) >= 500
    for path, expected in zip(paths, before):
        value, work = measure(h, path, lambda: h.get('coordinator', path))
        assert value == expected
        # Measured scratch baseline: 57–365 queries, plus repeated full scheduling acquisition.
        # A generous fixed query budget is independent of CPU speed/CI tracing.
        assert work['sql'].get('SELECT', 0) <= paths[path], (path, work)


def test_read_projection_stamp_ignores_deployment_source_digest(backend, monkeypatch):
    """Revision/toolchain currency keeps durable rows valid across an API-only restart."""
    from apps.api.services import read_projections
    h = backend
    workspace = h.workspace()
    with transaction(h.app.state.engine) as db:
        first = read_projections.input_stamp(db, db.get(m.Workspace, workspace['id']))
        monkeypatch.setattr(read_projections, 'source_identity', lambda _db: 'different-deploy-source')
        second = read_projections.input_stamp(db, db.get(m.Workspace, workspace['id']))
    assert first == second


def test_home_and_requests_use_durable_department_reads_after_process_cache_reset(h, monkeypatch):
    """Department reads remain shared when another API worker has no local cache."""
    h.workspace()  # Durable department projections use a workspace as their storage anchor.
    home_client = h.client('coordinator')
    first_home = home_client.get('/api/home')
    assert first_home.status_code == 200
    from apps.api.services import home as home_service
    home_service._HOME_CACHE.clear()
    monkeypatch.setattr(home_service, '_home_uncached',
                        lambda *_args, **_kwargs: pytest.fail('durable Home miss rebuilt the page'))
    assert home_client.get('/api/home').json() == first_home.json()

    request_client = h.client('coordinator')
    first_requests = request_client.get('/api/requests/all')
    assert first_requests.status_code == 200
    original = availability.list_all
    monkeypatch.setattr(availability, 'list_all',
                        lambda *_args, **_kwargs: pytest.fail('durable Requests miss rebuilt the page'))
    assert request_client.get('/api/requests/all').json() == first_requests.json()
    monkeypatch.setattr(availability, 'list_all', original)


@pytest.mark.postgres
def test_cached_requests_check_out_one_connection_at_a_time_and_record_activity(pg, monkeypatch):
    start = datetime(2026, 10, 15, tzinfo=timezone.utc)
    clock = [start]
    freeze_clock(monkeypatch, lambda: clock[0])
    pg.workspace()
    engine = pg.app.state.engine
    with transaction(engine, write=True) as db:
        department = db.get(m.Department, pg.seed['department_id'])
        department.session_idle_minutes, department.session_max_hours = 5, 1
        department.session_idle_unlimited = department.session_max_unlimited = False
    staff = pg.client('staff')
    token_hash = digest(staff.cookies['rota_session'])
    arrived = start + timedelta(minutes=4, seconds=50)
    clock[0] = arrived

    active = peak = bodies = 0
    writes, builds = [], []
    ready, finish = Event(), Event()
    list_all = availability.list_all

    def checkout(*_args):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)

    def checkin(*_args):
        nonlocal active
        active -= 1

    def observe_sql(_conn, _cursor, statement, *_args):
        for prefix, kind in [('INSERT INTO session_activity', 'admission'), ('UPDATE sessions SET', 'activity'),
                             ('INSERT INTO workspace_read_projections', 'cache')]:
            if statement.startswith(prefix):
                writes.append((kind, bodies))

    def build(*args, **kwargs):
        assert writes == [('admission', 0)]
        builds.append(1)
        return list_all(*args, **kwargs)

    async def observe_response(scope, receive, send):
        async def record_body(message):
            nonlocal bodies
            final = message['type'] == 'http.response.body' and not message.get('more_body')
            if final and not bodies:
                ready.set()
                assert await run_in_threadpool(finish.wait, 10)
            await send(message)
            if final:
                bodies += 1
                clock[0] = arrived + timedelta(seconds=10)
        await pg.app(scope, receive, record_body)

    monkeypatch.setattr(availability, 'list_all', build)
    event.listen(engine, 'checkout', checkout)
    event.listen(engine, 'checkin', checkin)
    event.listen(engine, 'before_cursor_execute', observe_sql)
    client = TestClient(observe_response, base_url=pg.settings.public_origin)
    client.cookies.update(staff.cookies)
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(client.get, '/api/requests/all')
            try:
                assert ready.wait(10)
                assert not pending.done()
                clock[0] = start + timedelta(minutes=5)
                pulse = staff.get('/api/pulse')
            finally:
                finish.set()
            miss = pending.result(timeout=10)
        hit = client.get('/api/requests/all')
    finally:
        client.close()
        event.remove(engine, 'before_cursor_execute', observe_sql)
        event.remove(engine, 'checkin', checkin)
        event.remove(engine, 'checkout', checkout)

    assert miss.status_code == hit.status_code == 200
    assert pulse.status_code == 200, pulse.text  # the old idle deadline has passed before the first read finishes
    assert miss.json() == hit.json()
    assert builds == [1]
    assert (active, peak, bodies) == (0, 1, 2)
    assert writes == [('admission', 0), ('activity', 0), ('cache', 1)]
    with transaction(engine) as db:
        session = db.scalar(select(m.Session).where(m.Session.token_hash == token_hash))
        assert session.last_active_at == arrived
        assert session.expires_at == arrived + timedelta(minutes=5)
    clock[0] = start + timedelta(minutes=6)
    assert staff.get('/api/pulse').status_code == 200  # past the original idle deadline


def test_causes_summary_does_not_require_shift_rows(h):
    """The compact causes view deliberately omits shifts and still answers from a reusable check."""
    workspace = h.workspace('Causes without shifts')
    response = h.client('coordinator').get(f"/api/workspaces/{workspace['id']}/summary?view=causes")
    assert response.status_code == 200
    assert set(response.json()) == {'workspace_id', 'revision', 'fingerprint', 'observations',
                                    'repair_tasks', 'cause_groups'}


@pytest.mark.parametrize('status', ['draft', 'submitted', 'approved'])
def test_amendment_health_needs_current_ownership_even_with_an_equal_token(backend, monkeypatch, status):
    from apps.api.services.read_projection_warming import warm_all
    from tests.test_events import event as create_event, event_type, repeat
    from tests.test_published_operational import issue

    h = backend
    engine = h.app.state.engine
    freeze_clock(monkeypatch, datetime(2026, 10, 3, tzinfo=timezone.utc))
    rule = h.policy({'kind': 'min_rest', 'hours': 12})
    create_event(h, event_type(h, blocks_duties=True, default_audience={'everyone': True}),
                 start='2026-12-06T09:00:00+02:00', end='2026-12-06T10:00:00+02:00',
                 repeat=repeat(anchor='2026-12-06'))
    issued, publication, [issued_shift] = issue(h, days=(4,))
    amendment = h.workspace(base=publication)
    if status != 'draft':
        amendment = h.lifecycle(amendment, 'submit')['workspace']
    if status == 'approved':
        amendment = h.lifecycle(amendment, 'approve', 'approver')['workspace']
    wid = amendment['id']
    h.command('coordinator', 'workspace.validate', {'automatic': True, 'reason': 'Check amendment'},
              wid, amendment['revision'], hydrate_validation=False)
    before = h.detail(amendment)
    assert before['workspace']['validation_current']
    token = before['current_fingerprint']
    with transaction(engine, write=True) as db:
        saved = db.get(m.Workspace, wid).validation
        assert saved['scope'] == 'published_changes' and saved['fingerprint'] == token
        C = m.WorkspaceReadProjection
        db.execute(delete(C).where(C.workspace_id == wid, C.kind.in_(
            ['fingerprint', snapshots.REVIEW_CURRENCY_PROJECTION, 'warm', 'rule_map'])))
    client = h.client('coordinator')
    paths = ('/api/workspaces', f'/api/workspaces/{wid}/rule-map')
    original = snapshots._domain_snapshot

    def read(current, *, previous=None, cold=False, rebuild_map=False):
        builds, tags = [], {}
        def count(db, workspace, *args, **kwargs):
            builds.append((workspace.id, bool(kwargs.get('rule_map_bindings'))))
            return original(db, workspace, *args, **kwargs)

        with monkeypatch.context() as guard:
            guard.setattr(snapshots, '_domain_snapshot', count)
            bodies = []
            for path in paths:
                response = client.get(path, headers={'If-None-Match': previous[path]} if previous else {})
                assert response.status_code == 200
                tags[path] = response.headers['etag']
                assert not previous or tags[path] != previous[path]
                bodies.append(response.json())
                stable = client.get(path, headers={'If-None-Match': tags[path]})
                assert stable.status_code == 304 and stable.headers['etag'] == tags[path]
            listed, mapped = bodies
            strip = h.get('coordinator', '/api/home/rotas?start=2026-10-01&end=2026-11-01')
            for collection in (listed, strip):
                row = next(row for row in collection['workspaces'] if row['id'] == wid)
                assert row['status'] == status and not row['outdated']
                assert row['health']['checked'] and row['health']['fresh'] is current
            # Cold reviews resolve a separate review projection. The map needs its own full token.
            confirmed = current and not cold
            assert mapped['checked'] and mapped['fresh'] is confirmed
            states = {r['id']: r['status']['state'] for r in mapped['rules']}
            assert states[rule['id']] == ('met' if confirmed else 'unchecked')
            home = h.get('coordinator', '/api/home')
            if status == 'draft':
                unchecked = {item['rota_id'] for item in home['attention'] if item['key'] == 'unchecked'}
                assert (wid in unchecked) is (not current)
            elif status == 'submitted':
                assert not next(row for row in home['review_rotas'] if row['id'] == wid)['outdated']
            else:
                assert any(item['key'] == 'to_publish' for item in home['attention'])
            expected = [(wid, False)] if cold and status != 'draft' else []
            assert builds == expected + ([(wid, True)] if rebuild_map else [])
        return tags

    cold = read(status != 'draft', cold=True, rebuild_map=True)
    assert warm_all(engine) > 0
    warm = read(True, previous=cold)
    assert read(True) == warm
    takeover = h.command('coordinator', 'publication.change', {
        'kind': 'cancel', 'shift_id': issued_shift, 'reason': 'Cancel the issued session'},
        target=publication, hydrate_validation=False)
    assert warm_all(engine) > 0
    changed = read(False, previous=warm, rebuild_map=True)
    assert read(False) == changed
    after = h.detail(amendment)
    assert after['current_fingerprint'] == token
    assert not after['workspace']['validation_current']
    assert after['workspace']['validation'].get('scope') != 'published_changes'
    shift = before['shifts'][0]['id']
    session = h.get('coordinator', f'/api/workspaces/{wid}/shifts/{shift}/rules')
    assert session['checked'] and not session['fresh']
    assert next(r for r in session['people'][0]['rules'] if r['id'] == rule['id'])['status'] == 'unchecked'
    with transaction(engine) as db:
        row = db.get(m.Workspace, wid)
        assert row.validation == saved and row.revision == amendment['revision']
        assert snapshots.fingerprints(db, [row], rebuild=lambda _: False) == {wid: token}
        assert not service.current_check(db, row, token)

    if status == 'draft':
        def validate():
            result = h.command('coordinator', 'workspace.validate', {'reason': 'Check current duties'},
                               wid, amendment['revision'], hydrate_validation=False)
            assert result['workspace']['revision'] == amendment['revision']
            with transaction(engine) as db:
                return db.get(m.Workspace, wid).validation

        # Another workspace owns the change list. A manual check now evaluates every duty.
        whole = validate()
        assert not whole.get('scope') and whole['fingerprint'] == token
        score = whole['score']['score']
        assert score is not None
        for missing in ('_session_parts', 'score_dependencies', 'score', 'contracts', 'evaluated_at'):
            assert service.whole_amendment_evidence({k: v for k, v in whole.items() if k != missing}) is None
        for partial in ({'scope': 'command_changes'}, {'checking': True}, {'display_pending': True}):
            assert service.whole_amendment_evidence({**whole, **partial}) is None
        manual = read(True, previous=changed)
        with transaction(engine, write=True) as db:
            db.execute(delete(C).where(C.workspace_id == wid, C.kind.in_(['warm', 'fingerprint'])))
        unproven = read(False, previous=manual)
        assert warm_all(engine) > 0
        confirmed = read(True, previous=unproven)

        detail_tags = {}
        def verify_saved_score(current, previous=None):
            with transaction(engine) as db:
                row = db.get(m.Workspace, wid)
                assert row.validation == whole and not service.current_check(db, row, token)
                assert service.saved_check_fresh(db, row, token) is current
            path = f'/api/workspaces/{wid}'
            for suffix in ('', '?view=compact'):
                headers = {'If-None-Match': detail_tags[suffix]} if suffix in detail_tags else {}
                response = client.get(path + suffix, headers=headers)
                assert response.status_code == 200 and response.headers['etag'] != detail_tags.get(suffix)
                detail_tags[suffix] = response.headers['etag']
                assert client.get(path + suffix, headers={'If-None-Match': detail_tags[suffix]}).status_code == 304
                detail = response.json()
                assert detail['current_fingerprint'] == token and detail['health']['fresh']
                assert not detail['workspace']['validation_current']
                assert (detail['workspace']['validation'].get('scope') == 'published_changes') is (not current)
            session = h.get('coordinator', f'{path}/shifts/{shift}/rules')
            assert session['fresh'] is current
            label = next(r for r in session['people'][0]['rules'] if r['id'] == rule['id'])
            assert label['status'] == ('passes' if current else 'unchecked')
            comparison = h.get('coordinator', f"{path}/compare?other_id={issued['id']}")
            shown = comparison['scores']['before']
            assert shown['score'] == score and shown['fresh'] is current
            goals = '/api/fairness/goals?workspace_id=' + wid
            response = client.get(goals, headers={'If-None-Match': previous} if previous else {})
            tag = response.headers['etag']
            assert response.status_code == 200 and tag != previous
            schedule = response.json()['schedule']
            assert schedule['score'] == score and schedule['fresh'] is current
            assert client.get(goals, headers={'If-None-Match': tag}).status_code == 304
            return tag

        score_tag = verify_saved_score(True)
        assert read(True) == confirmed
        h.command('coordinator', 'publication.change.undo', {
            'change_id': takeover['change']['id'], 'reason': 'Restore the issued duty'},
            publication, takeover['workspace']['revision'], hydrate_validation=False)
        reversed_cold = read(False, previous=confirmed, rebuild_map=True)
        assert warm_all(engine) > 0
        reversed_warm = read(False, previous=reversed_cold)
        verify_saved_score(False, score_tag)
        with transaction(engine) as db:
            row = db.get(m.Workspace, wid)
            org = db.get(m.Organisation, h.seed['organisation_id'])
            # Matching counters alone cannot prove whole-rota mode after the list is withdrawn.
            proof = {**service.whole_amendment_evidence(whole), 'input': org.input_revision,
                     'availability': org.availability_revision}
            assert not service.current_amendments(db, {wid: row}, {wid: {'whole_amendment': proof}}, {wid: token})
        assert read(False) == reversed_warm
        scoped = validate()
        assert scoped['scope'] == 'published_changes' and scoped['fingerprint'] == token
        read(True, previous=reversed_warm)
        assert h.detail(amendment)['workspace']['validation_current']


def test_home_expires_amendments_on_check_version_alone(backend, monkeypatch):
    from apps.api.services import published_changes
    from tests.test_published_operational import issue

    h = backend
    engine = h.app.state.engine
    freeze_clock(monkeypatch, datetime(2026, 10, 3, tzinfo=timezone.utc))
    _, publication, _ = issue(h, days=(4,))
    amendment = h.workspace(base=publication)
    wid = amendment['id']
    h.lifecycle(amendment, 'validate')
    with transaction(engine) as db:
        row = db.get(m.Workspace, wid)
        saved = row.validation
        assert snapshots.cheap_fingerprints(db, [row], checks={wid: saved}) == {wid: saved['fingerprint']}
        assert service.current_check(db, row, saved['fingerprint'])

    def home(unchecked):
        body = h.get('coordinator', '/api/home')
        assert any(item['key'] == 'unchecked' and item['rota_id'] == wid for item in body['attention']) is unchecked
        return body

    def forbidden(*args, **kwargs):
        pytest.fail('Checking an amendment version rebuilt scheduling inputs')

    monkeypatch.setattr(snapshots, '_domain_snapshot', forbidden)
    assert home(False) == home(False)
    C = m.WorkspaceReadProjection
    with transaction(engine) as db:
        assert db.scalar(select(C.stamp).where(C.kind == 'home'))
    monkeypatch.setattr(published_changes, 'PUBLISHED_CHECK_VERSION', published_changes.PUBLISHED_CHECK_VERSION + 1)
    refreshed = home(True)
    with transaction(engine, write=True) as db:
        assert db.get(m.Workspace, wid).validation == saved
        db.execute(delete(C).where(C.kind == 'home'))
    assert home(True) == refreshed


def test_amendment_scope_reads_are_batched_and_legacy_proofs_are_recovered(backend, monkeypatch):
    from apps.api.services.read_projection_warming import warm_all
    from apps.api.services.workspace_reads import stored_checks
    from tests.test_published_operational import issue

    h = backend
    engine = h.app.state.engine
    freeze_clock(monkeypatch, datetime(2026, 10, 3, tzinfo=timezone.utc))
    _, publication, [issued_shift] = issue(h, days=(4,))
    drafts = [h.workspace(f'Amendment {i}', base=publication) for i in range(6)]
    ids = [w['id'] for w in drafts]
    for w in drafts:
        h.lifecycle(w, 'validate')
    assert warm_all(engine) > 0
    C = m.WorkspaceReadProjection
    with transaction(engine, write=True) as db:
        for row in db.scalars(select(C).where(C.workspace_id.in_(ids), C.kind == 'stored_check')):
            assert row.value['amendment']['covered']
            row.value = {k: v for k, v in row.value.items() if k != 'amendment'}

    def forbidden(*args, **kwargs):
        pytest.fail('An amendment collection rebuilt a scheduling snapshot')

    original = snapshots._domain_snapshot
    monkeypatch.setattr(snapshots, '_domain_snapshot', forbidden)
    def read(batch):
        with transaction(engine) as db:
            rows = list(db.scalars(select(m.Workspace).options(defer(m.Workspace.validation))
                                   .where(m.Workspace.id.in_(batch))))
            checks = stored_checks(db, rows)
            assert snapshots.collection_fresh_checks(db, rows, checks) == set(batch)
            assert all('validation' not in row.__dict__ for row in rows)

    read(ids)
    with transaction(engine) as db:
        values = list(db.scalars(select(C.value).where(C.workspace_id.in_(ids), C.kind == 'stored_check')))
        assert len(values) == len(ids) and all(value['amendment']['covered'] for value in values)
    _, pair = measure(h, 'amendment_pair', lambda: read(ids[:2]))
    _, batch = measure(h, 'amendment_batch', lambda: read(ids))
    assert batch['sql']['SELECT'] == pair['sql']['SELECT']

    # Even a matching full token cannot establish a check with incomplete evidence.
    with transaction(engine) as db:
        rows = list(db.scalars(select(m.Workspace).where(m.Workspace.id.in_(ids))))
        checks = stored_checks(db, rows)
        for row, change in zip(rows, [{'base': None}, {'until': '2026-10-06'}, {'covered': []},
                                      {'contract': []}, {'input': None}, {'availability': None}], strict=True):
            check = checks[row.id]
            checks[row.id] = {**check, 'amendment': {**check['amendment'], **change}}
        assert snapshots.collection_fresh_checks(db, rows, checks) == set()

    # No recurring clock here. Both hint-only and warmed reads must respect full mode.
    with monkeypatch.context() as setup:
        setup.setattr(snapshots, '_domain_snapshot', original)
        h.command('coordinator', 'publication.change', {'kind': 'cancel', 'shift_id': issued_shift,
                  'reason': 'Cancel the issued duty'}, target=publication, hydrate_validation=False)
        for w in drafts:
            h.command('coordinator', 'workspace.validate', {'reason': 'Check all amendment duties'},
                      w['id'], w['revision'], hydrate_validation=False)
    read(ids)
    with monkeypatch.context() as setup:
        setup.setattr(snapshots, '_domain_snapshot', original)
        assert warm_all(engine) > 0
    _, pair = measure(h, 'whole_amendment_pair', lambda: read(ids[:2]))
    _, batch = measure(h, 'whole_amendment_batch', lambda: read(ids))
    assert batch['sql']['SELECT'] == pair['sql']['SELECT']
    with transaction(engine) as db:
        rows = list(db.scalars(select(m.Workspace).options(defer(m.Workspace.validation)).where(m.Workspace.id.in_(ids))))
        checks = stored_checks(db, rows)
        for row, change in zip(rows, [{'dependencies': None}, {'covered': []}, {'covered': [issued_shift]},
                                      {'token': None}, {'input': None}, {'availability': None}], strict=True):
            check = checks[row.id]
            proof = check['whole_amendment']
            if change.get('covered'):
                change = {'covered': [*proof['covered'], issued_shift]}
            checks[row.id] = {**check, 'whole_amendment': {**proof, **change}}
        assert snapshots.collection_fresh_checks(db, rows, checks) == set()


def test_rule_map_reuses_warmed_check_and_expires_protected_time(backend, monkeypatch):
    from apps.api.services.published_changes import PUBLISHED_CHECK_VERSION
    from apps.api.services.read_projection_warming import warm_all

    h = backend
    engine = h.app.state.engine
    now = datetime(2026, 10, 11, 7, 59, 59, tzinfo=timezone.utc)
    freeze_clock(monkeypatch, lambda: now)
    person = h.seed['people'][0]
    broken = h.policy({'kind': 'max_hours', 'hours': 2, 'window': 'day'}, {'person_id': person})
    fine = h.policy({'kind': 'max_hours', 'hours': 100})
    draft = h.workspace('Rule map currency', start='2026-10-11', end='2026-10-18')
    draft = h.shift(draft, '2026-10-11T08:00:00+02:00', '2026-10-11T12:00:00+02:00')['workspace']
    wid = draft['id']
    _projected_event(h)
    client = h.client('coordinator')
    path = f'/api/workspaces/{wid}/rule-map'

    def validate():
        result = h.command('coordinator', 'workspace.validate', {'automatic': True, 'reason': 'Check rule map'},
                           wid, draft['revision'], hydrate_validation=False)
        assert result['workspace']['revision'] == draft['revision']

    validate()
    before = h.snapshot(draft)
    [protected] = [fact for fact in before['scheduling_facts'] if fact.get('event_occurrence_id')
                   and datetime.fromisoformat(fact['data']['interval']['end']) == now + timedelta(seconds=1)]
    original = snapshots._domain_snapshot

    def read(fresh, *, previous=None, rebuild=False):
        calls = []
        def count(db, workspace, *args, **kwargs):
            calls.append((workspace.id, kwargs.get('rule_map_bindings')))
            return original(db, workspace, *args, **kwargs)

        with monkeypatch.context() as guard:
            guard.setattr(snapshots, '_domain_snapshot', count)
            response = client.get(path, headers={'If-None-Match': previous} if previous else {})
            tag = response.headers['etag']
            assert response.status_code == 200 and tag != previous
            body = response.json()
            body.pop('elapsed_ms')
            assert body['checked'] and body['fresh'] is fresh
            rules = {rule['id']: rule for rule in body['rules']}
            if fresh:
                assert rules[broken['id']]['status'] == {'state': 'breach', 'errors': 1, 'warnings': 0}
                assert rules[fine['id']]['status'] == {'state': 'met', 'errors': 0, 'warnings': 0}
            else:
                assert all(rule['status']['state'] == 'unchecked' for rule in rules.values())
            unchanged = client.get(path, headers={'If-None-Match': tag})
            assert unchanged.status_code == 304 and unchanged.headers['etag'] == tag
            assert calls == ([(wid, True)] if rebuild else [])
            return tag, body

    cold, _ = read(False, rebuild=True)
    assert warm_all(engine) == 1
    warm, body = read(True, previous=cold)
    [block] = [rule for rule in body['rules'] if rule['id'] == protected['id']]
    assert block['catalogue_id'] == 'protected_time' and block['days'] == [0]
    assert block['sessions'] == [0] and block['people'][person] == [[0, 1]]

    now += timedelta(seconds=1)
    expired, refreshed = read(False, previous=warm, rebuild=True)
    assert protected['id'] not in {rule['id'] for rule in refreshed['rules']}
    after = h.snapshot(draft)
    assert after['input_manifest']['dirty_hint'] == before['input_manifest']['dirty_hint']
    assert after['fingerprint'] != before['fingerprint']
    assert protected['id'] not in {fact['id'] for fact in after['scheduling_facts']}
    with transaction(engine, write=True) as db:
        C = m.WorkspaceReadProjection
        db.execute(delete(C).where(C.workspace_id == wid, C.kind == 'rule_map'))
    assert read(False, rebuild=True) == (expired, refreshed)

    # Warming proves that the old check is stale. Rechecking changes only the
    # saved evidence, so the map can reuse its body and the current full token.
    assert warm_all(engine) == 1
    stale, _ = read(False, previous=expired)
    validate()
    checked, current = read(True, previous=stale)
    assert protected['id'] not in {rule['id'] for rule in current['rules']}
    assert warm_all(engine) == 1
    assert read(True) == (checked, current)
    # Neither the fingerprint nor the check time changes with this legacy scope.
    with transaction(engine, write=True) as db:
        row = db.get(m.Workspace, wid)
        row.validation = {**row.validation, 'scope': 'published_changes',
                          'published_check_version': PUBLISHED_CHECK_VERSION - 1}
    read(False, previous=checked)


def test_rule_map_projection_hit_does_not_rebuild_snapshot(backend, monkeypatch):
    h = backend
    workspace = h.shift(h.workspace('Rule map projection'))['workspace']
    path = f'/api/workspaces/{workspace["id"]}/rule-map'
    calls, original = [], main.domain_snapshot

    def counted(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(main, 'domain_snapshot', counted)
    first = h.get('coordinator', path)
    assert len(calls) == 1
    second = h.get('coordinator', path)
    assert len(calls) == 1
    assert second['rules'] == first['rules'] and second['markers'] == first['markers']


def test_rule_map_returns_uncached_data_when_projection_write_is_locked(backend, caplog):
    h = backend
    h.policy({'kind': 'minimum_cover', 'minimum': 2})
    workspace = h.shift(h.workspace('Rule map projection'))['workspace']
    path = f'/api/workspaces/{workspace["id"]}/rule-map'
    expected = h.get('coordinator', path)
    assert expected['rules']
    engine = h.app.state.engine
    projection = m.WorkspaceReadProjection
    key = (projection.workspace_id == workspace['id'], projection.kind == 'rule_map')
    with transaction(engine, write=True) as db:
        db.execute(delete(projection).where(*key))

    with engine.begin() as writer:
        if engine.dialect.name == 'sqlite':
            writer.exec_driver_sql('BEGIN IMMEDIATE')
        else:
            writer.exec_driver_sql('LOCK TABLE workspace_read_projections IN SHARE MODE')
        actual = h.get('coordinator', path)
        assert writer.scalar(select(projection.kind).where(*key)) is None

    actual.pop('elapsed_ms')
    expected.pop('elapsed_ms')
    assert actual == expected

    [warning] = [record for record in caplog.records if record.message == 'read_projection_store_skipped']
    assert warning.error_code == 'OperationalError' and warning.exc_info is None


def test_stale_summary_is_recomputed_once_without_replacing_clinical_evidence(backend, monkeypatch):
    h = backend
    freeze_clock(monkeypatch)
    w = h.shift(h.workspace(), people=[])['workspace']
    stored = h.detail(w)['workspace']['validation']
    h.policy({'kind': 'minimum_cover', 'minimum': 2})
    calls, evaluate = [], service.evaluate
    def counted(*args, **kwargs):
        calls.append(1)
        return evaluate(*args, **kwargs)
    monkeypatch.setattr(service, 'evaluate', counted)
    first = h.get('coordinator', f'/api/workspaces/{w["id"]}/summary')
    assert first['fix_list'] == h.get('coordinator', f'/api/workspaces/{w["id"]}/fix-list')
    assert first == h.get('coordinator', f'/api/workspaces/{w["id"]}/summary')
    assert calls == [1]
    assert h.detail(w)['workspace']['validation'] == stored
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    unrelated = h.get('coordinator', f'/api/workspaces/{w["id"]}/summary')
    assert unrelated == first and calls == [1]
    h.policy({'kind': 'maximum_participants', 'maximum': 0})
    changed = h.get('coordinator', f'/api/workspaces/{w["id"]}/summary')
    assert changed['fingerprint'] != first['fingerprint'] and calls == [1, 1]


@pytest.mark.postgres
def test_concurrent_stale_reads_do_not_wait_on_a_refresh_lock(pg, monkeypatch):
    h = pg
    freeze_clock(monkeypatch)
    w = h.shift(h.workspace(), people=[])['workspace']
    h.policy({'kind': 'minimum_cover', 'minimum': 2})
    # Establish scoped currency first; its lock otherwise coalesces readers before the summary barrier.
    h.get('coordinator', '/api/workspaces')
    client = h.client('coordinator')
    ready, release, together = Event(), Event(), Barrier(4)
    readers, calls, evaluate = [], [], service.evaluate
    def queried(_conn, _cursor, statement, parameters, _context, _many):
        if ('FROM workspace_read_projections' in statement and 'FOR UPDATE' not in statement
                and 'summary_check' in str(parameters)):
            readers.append(1)
            if len(readers) == 4:
                ready.set()
    def counted(*args, **kwargs):
        calls.append(1)
        assert release.wait(60), 'Test did not release the shared refresh'
        return evaluate(*args, **kwargs)
    def read(_n):
        together.wait(60)
        response = client.get(f'/api/workspaces/{w["id"]}/summary')
        assert response.status_code == 200, response.text
        return response.json()
    monkeypatch.setattr(service, 'evaluate', counted)
    event.listen(h.app.state.engine, 'before_cursor_execute', queried)
    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(read, n) for n in range(4)]
            try:
                assert ready.wait(60), 'Concurrent readers never reached the shared projection'
            finally:
                release.set()
            values = [future.result() for future in futures]
    finally:
        release.set()
        event.remove(h.app.state.engine, 'before_cursor_execute', queried)
    assert 1 <= len(calls) <= 4 and all(value == values[0] for value in values)
    with transaction(h.app.state.engine) as db:
        row = db.scalar(select(m.WorkspaceReadProjection).where(
            m.WorkspaceReadProjection.workspace_id == w['id'], m.WorkspaceReadProjection.kind == 'summary_check'))
        assert row.value['validation']['fingerprint'] == values[0]['fingerprint']


@pytest.mark.postgres
def test_a_slow_read_never_holds_a_projection_row_that_a_writer_needs(pg, monkeypatch):
    """SW3-D-21: a writer holding the global write lock queued behind a read request's projection row locks."""
    h = pg
    freeze_clock(monkeypatch)
    w = h.shift(h.workspace(), people=[])['workspace']
    h.policy({'kind': 'minimum_cover', 'minimum': 2})
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        db.execute(delete(m.WorkspaceReadProjection).where(m.WorkspaceReadProjection.workspace_id == w['id']))
    inside, release, evaluate = Event(), Event(), service.evaluate
    def slow(*args, **kwargs):
        inside.set()
        assert release.wait(60), 'Test did not release the reader'
        return evaluate(*args, **kwargs)
    monkeypatch.setattr(service, 'evaluate', slow)
    client = h.client('coordinator')
    with ThreadPoolExecutor(max_workers=1) as pool:
        reader = pool.submit(client.get, f'/api/workspaces/{w["id"]}/summary')
        try:
            # The reader has refreshed this rota's stored check and fingerprint and is now evaluating.
            assert inside.wait(60), 'The summary read never reached its evaluation'
            with transaction(engine, write=True) as db:
                workspace = db.get(m.Workspace, w['id'])
                assert workspace.validation is not None  # loaded, so the flush upserts its stored check
                workspace.name = 'Renamed while a summary is read'
        finally:
            release.set()
        assert reader.result().status_code == 200
    assert h.detail(w)['workspace']['name'] == 'Renamed while a summary is read'


def test_home_reads_use_worker_fingerprints_without_building_snapshots(backend, monkeypatch):
    from apps.api.services import planning
    from apps.api.services.read_projection_warming import warm_all

    h = backend
    engine = h.app.state.engine
    workspace = h.lifecycle(h.shift(h.workspace())['workspace'], 'submit')['workspace']
    warm_all(engine)
    # An input revision can invalidate the hint while leaving the resolved token unchanged.
    with transaction(engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1

    def forbidden(*args, **kwargs):
        pytest.fail('Home attempted scheduling work')

    def review_ids():
        with monkeypatch.context() as guard:
            guard.setattr(snapshots, 'domain_snapshot', forbidden)
            guard.setattr(planning, 'domain_snapshot', forbidden)
            guard.setattr(planning, 'evaluate', forbidden)
            guard.setattr(service, 'domain_snapshot', forbidden)
            guard.setattr(service, 'evaluate', forbidden)
            guard.setattr(main, 'evaluate', forbidden)
            return [item['rota_id'] for item in h.get('approver', '/api/home')['attention'] if item['key'] == 'reviews']

    # A cold Home read reaches the same verdict as the workspace list and detail.
    assert [item['rota_id'] for item in h.get('approver', '/api/home')['attention'] if item['key'] == 'reviews'] == [workspace['id']]
    with transaction(engine, write=True) as db:
        db.execute(delete(m.WorkspaceReadProjection).where(
            m.WorkspaceReadProjection.kind.in_(('home', 'review_currency', 'fingerprint'))))
    warm_all(engine)
    with transaction(engine, write=True) as db:
        db.execute(delete(m.WorkspaceReadProjection).where(m.WorkspaceReadProjection.kind == 'home'))
    assert review_ids() == [workspace['id']]


def test_review_reads_reuse_resolved_currency_without_changing_command_checks(backend, monkeypatch):
    from apps.api.services import reviews
    h = backend
    freeze_clock(monkeypatch)
    w = h.lifecycle(h.shift(h.workspace())['workspace'], 'submit')['workspace']
    paths = ['/api/home', f'/api/workspaces/{w["id"]}']
    before = [h.get('approver', path) for path in paths]
    with transaction(h.app.state.engine) as db:
        # The API adds the viewer's decision access to the shared progress.
        assert reviews.progress(db, db.get(m.Workspace, w['id'])).items() <= before[1]['review_progress'].items()
    assert before[1]['review_progress']['stale_inputs'] is False
    monkeypatch.setattr(snapshots, 'domain_snapshot', lambda *a, **kw: pytest.fail('Repeated review snapshot'))
    assert [h.get('approver', path) for path in paths] == before


def test_generation_job_reads_reuse_resolved_currency(backend, monkeypatch):
    h = backend
    freeze_clock(monkeypatch)
    w = h.shift(h.workspace())['workspace']
    job = h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'generation'},
                    revision=w['revision'])['job']
    paths = ['/api/jobs', '/api/jobs/' + job['id']]
    before = [h.get('coordinator', path) for path in paths]
    monkeypatch.setattr(snapshots, 'domain_snapshot', lambda *a, **kw: pytest.fail('Repeated job snapshot'))
    for path, expected in zip(paths, before):
        value, work = measure(h, 'job read', lambda: h.get('coordinator', path))
        assert value == expected and work['sql'].get('SELECT', 0) <= 30, work


def test_rule_review_polls_reuse_each_drafts_feasibility_inputs(backend, monkeypatch):
    """maintenance/SW3-B-19: every review poll rebuilt a full snapshot per overlapping draft."""
    from tests.test_rule_catalogue_api import line, propose, approve
    h = backend
    current = approve(h, propose(h, 'duties_per_week', [line(numbers={'max': {'value': 4}})])['record'])
    drafts = [h.shift(h.workspace(f'Review {n}'))['workspace'] for n in range(2)]
    pending = propose(h, 'duties_per_week', [line(numbers={'max': {'value': 3}})],
                      policy_id=current['id'], revision=current['revision'])['record']
    path = '/api/policies/' + pending['id'] + '/review'
    first = h.get('approver', path)
    assert {d['id'] for d in drafts} <= {e['workspace_id'] for e in first['effect']}
    built, original = [], snapshots.domain_snapshot
    def counted(db, workspace, *args, **kwargs):
        built.append(workspace.id)
        return original(db, workspace, *args, **kwargs)
    monkeypatch.setattr(snapshots, 'domain_snapshot', counted)
    assert h.get('approver', path) == first and built == []
    h.shift(drafts[0], '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00')
    built.clear()
    review = h.get('approver', path)
    assert built == []
    assert {effect['workspace_id']: effect['status'] for effect in review['effect']} == {
        draft['id']: 'not_checked' for draft in drafts}


def test_department_workspace_list_batches_stored_check_stamps(backend):
    h = backend
    workspace, _, *_ = scale_department(h)
    extra = [h.workspace(f'Scale draft {index}')['id'] for index in range(4)]
    client = h.client('coordinator')
    path = '/api/workspaces?limit=100&offset=0'
    first = client.get(path)
    assert first.status_code == 200
    assert {workspace['id'], *extra} <= {row['id'] for row in first.json()['workspaces']}
    stamp_reads = 0

    def count(_conn, _cursor, statement, _parameters, _context, _many):
        nonlocal stamp_reads
        columns = statement.split('FROM', 1)[0]
        if 'workspace_read_projections.stamp' in columns and 'workspace_read_projections.value' not in columns:
            stamp_reads += 1

    engine = h.app.state.engine
    event.listen(engine, 'before_cursor_execute', count)
    try:
        after = client.get(path)
    finally:
        event.remove(engine, 'before_cursor_execute', count)
    assert (after.status_code, after.content) == (first.status_code, first.content)
    assert stamp_reads <= 2, stamp_reads


def test_department_amendment_reads_its_shift_links_once(backend):
    h = backend
    original, *_ = scale_department(h)
    issued = h.publish(h.detail(original)['workspace'])['published_view']['publication_id']
    amendment = h.workspace('Synthetic amendment', start=original['starts_on'], end=original['ends_on'], base=issued)
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        shift = db.scalar(select(m.Shift).where(m.Shift.workspace_id == amendment['id'])
                          .order_by(m.Shift.start, m.Shift.id).limit(1))
        shift.locked = True
        changed_id = shift.id
    h.command('coordinator', 'workspace.validate', {'reason': 'Check amended rota'},
              amendment['id'], amendment['revision'])
    assert h.detail(amendment)['workspace']['validation_current']
    links = []

    def count_links(_conn, _cursor, sql, _args, _context, _many):
        if 'FROM shift_services' in sql and 'UNION ALL' in sql:
            links.append(sql)

    event.listen(engine, 'before_cursor_execute', count_links)
    try:
        detail = h.detail(amendment)
    finally:
        event.remove(engine, 'before_cursor_execute', count_links)

    assert len(detail['shifts']) >= 500
    [change] = detail['change_diff']['sessions']
    assert change['after']['id'] == changed_id and change['after']['locked'] and not change['before']['locked']
    assert all('wish_effects' not in participant for participant in change['after']['participants'])
    assert len(links) == 1, 'The review and full rota share the current session links'
