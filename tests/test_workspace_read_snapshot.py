"""A rota detail read straddling a check's commit never serves, or stores, a check older than its tag says."""
import pytest
from sqlalchemy import event, select

from apps.api import models as m, snapshots
from apps.api.db import transaction
from apps.api.services.read_projections import CANONICAL_AUDIENCE, _store

C = m.WorkspaceReadProjection


def stored_row(engine, workspace_id):
    with transaction(engine) as db:
        return db.execute(select(C.stamp, C.value).where(
            C.workspace_id == workspace_id, C.audience == CANONICAL_AUDIENCE, C.kind == 'stored_check')).one()


def check_at(engine, workspace_id, evaluated_at):
    with transaction(engine, write=True) as db:
        row = db.get(m.Workspace, workspace_id)
        row.validation = {**row.validation, 'evaluated_at': evaluated_at}


@pytest.mark.postgres
def test_a_read_racing_a_check_keeps_the_check_and_a_later_read_sees_it_postgres(pg, monkeypatch):
    h = pg
    engine = h.app.state.engine
    w = h.shift(h.workspace())['workspace']
    check_at(engine, w['id'], '2026-10-05T01:00:00Z')
    original, raced = snapshots.fingerprints, []

    def check_commits_mid_read(*args, **kwargs):
        # The automatic check commits after the read loaded its rota and before it reads the stored projection.
        if not raced:
            raced.append(True)
            check_at(engine, w['id'], '2026-10-05T02:00:00Z')
        return original(*args, **kwargs)

    monkeypatch.setattr(snapshots, 'fingerprints', check_commits_mid_read)
    client = h.client('coordinator')
    first = client.get('/api/workspaces/' + w['id'])
    assert first.status_code == 200 and raced
    assert first.json()['workspace']['validation']['evaluated_at'] == '2026-10-05T01:00:00Z'
    assert stored_row(engine, w['id']).value['evaluated_at'] == '2026-10-05T02:00:00Z'
    again = client.get('/api/workspaces/' + w['id'], headers={'If-None-Match': first.headers['etag']})
    assert again.status_code == 200
    assert again.json()['workspace']['validation']['evaluated_at'] == '2026-10-05T02:00:00Z'


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_workspace_list_cannot_restore_the_etag_from_before_a_check(h):
    engine = h.app.state.engine
    wid = h.shift(h.workspace())['workspace']['id']
    with transaction(engine, write=True) as db:
        workspace = db.get(m.Workspace, wid)
        validation = workspace.validation
        workspace.validation = None

    client = h.client('coordinator')
    path = f'/api/workspaces/{wid}?view=compact'
    before = client.get(path)
    assert before.status_code == 200
    assert before.json()['workspace']['validation_current'] is False
    old = stored_row(engine, wid)
    raced = False

    def commit_check_before_reading_projection_value(_conn, _cursor, statement, _parameters, _context, _many):
        nonlocal raced
        columns = statement.split('FROM', 1)[0]
        if raced or not columns.startswith('SELECT') or 'workspace_read_projections.value' not in columns:
            return
        # The old list reader had already fetched the old stamp. A check can commit here with the same rota revision.
        raced = True
        with transaction(engine, write=True) as db:
            db.get(m.Workspace, wid).validation = validation

    event.listen(engine, 'before_cursor_execute', commit_check_before_reading_projection_value)
    try:
        assert client.get('/api/workspaces').status_code == 200
    finally:
        event.remove(engine, 'before_cursor_execute', commit_check_before_reading_projection_value)
    assert raced
    after = client.get(path, headers={'If-None-Match': before.headers['etag']})
    assert after.status_code == 200
    assert after.json()['workspace']['validation_current'] is True
    assert after.json()['workspace']['revision'] == before.json()['workspace']['revision']
    assert stored_row(engine, wid).stamp != old.stamp


@pytest.mark.postgres
def test_a_reader_store_never_replaces_a_projection_changed_since_it_read_postgres(pg):
    h = pg
    engine = h.app.state.engine
    wid = h.shift(h.workspace())['workspace']['id']
    check_at(engine, wid, '2026-10-05T01:00:00Z')
    seen, old = stored_row(engine, wid)
    check_at(engine, wid, '2026-10-05T02:00:00Z')
    newer = stored_row(engine, wid)
    assert newer.stamp != seen
    with transaction(engine) as db:
        _store(db, CANONICAL_AUDIENCE, 'stored_check', {wid: old}, {wid: seen}, {wid: seen})
    assert stored_row(engine, wid) == newer
    # A row unchanged since the read is still refreshed.
    with transaction(engine) as db:
        _store(db, CANONICAL_AUDIENCE, 'stored_check', {wid: old}, {wid: 'refreshed'}, {wid: newer.stamp})
    assert stored_row(engine, wid) == ('refreshed', old)


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_legacy_amendment_recovery_cannot_overwrite_a_newer_validation(h, monkeypatch):
    from datetime import datetime, timezone
    from sqlalchemy.orm import defer
    from apps.api.services import published_changes, workspace_reads
    from tests.clock_support import freeze_clock
    from tests.test_published_operational import issue

    freeze_clock(monkeypatch, datetime(2026, 10, 3, tzinfo=timezone.utc))
    engine = h.app.state.engine
    _, publication, _ = issue(h, days=(4,))
    amendment = h.workspace(base=publication)
    wid = amendment['id']
    with transaction(engine, write=True) as db:
        workspace = db.get(m.Workspace, wid)
        workspace.validation = {**workspace.validation,
                                'published_check_version': published_changes.PUBLISHED_CHECK_VERSION - 1}
    client = h.client('coordinator')
    path = '/api/workspaces'

    def health(response):
        assert response.status_code == 200
        return next(row['health'] for row in response.json()['workspaces'] if row['id'] == wid)

    before = client.get(path)
    assert health(before)['fresh'] is False
    with transaction(engine, write=True) as db:
        projection = db.get(C, (wid, CANONICAL_AUDIENCE, 'stored_check'))
        observed = projection.stamp
        projection.value = {k: v for k, v in projection.value.items() if k != 'amendment'}

    writer_rows = []
    def finish_validation(db, audience, kind, values, stamps, seen):
        if db is reader and kind == 'stored_check':
            assert seen == {wid: observed} and values[wid]['amendment']
            raw = db.connection().connection.driver_connection
            if engine.dialect.name == 'sqlite':
                assert engine.url.database and engine.url.database != ':memory:'
                assert not raw.in_transaction
            # The old validation has been streamed, but the reader has not written yet.
            connections = []
            def checkout(connection, *_):
                connections.append(connection)
            event.listen(engine, 'checkout', checkout)
            try:
                result = h.command('coordinator', 'workspace.validate', {'reason': 'Refresh the saved check'},
                                   wid, amendment['revision'], hydrate_validation=False)
            finally:
                event.remove(engine, 'checkout', checkout)
            assert connections and all(connection is not raw for connection in connections)
            assert result['workspace']['revision'] == amendment['revision']
            newer = stored_row(engine, wid)
            assert newer.stamp != observed and newer.value != values[wid]
            assert newer.value['published_check_version'] == published_changes.PUBLISHED_CHECK_VERSION
            writer_rows.append(newer)
        return _store(db, audience, kind, values, stamps, seen)

    with transaction(engine) as reader, monkeypatch.context() as guard:
        guard.setattr(workspace_reads, '_store', finish_validation)
        row = reader.scalar(select(m.Workspace).options(defer(m.Workspace.validation)).where(m.Workspace.id == wid))
        workspace_reads.stored_checks(reader, [row])
        assert 'validation' not in row.__dict__
    [writer] = writer_rows
    assert stored_row(engine, wid) == writer
    after = client.get(path, headers={'If-None-Match': before.headers['etag']})
    assert health(after) == {**writer.value['health'], 'fresh': True}
    assert after.headers['etag'] != before.headers['etag']
    assert client.get(path, headers={'If-None-Match': after.headers['etag']}).status_code == 304
    assert stored_row(engine, wid) == writer
