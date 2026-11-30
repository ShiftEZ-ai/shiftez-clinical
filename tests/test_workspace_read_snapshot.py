"""A rota detail read straddling a check's commit never serves, or stores, a check older than its tag says."""
import pytest
from sqlalchemy import select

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
