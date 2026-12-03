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
