"""A review never stamps a concurrent input-counter write as already checked."""
from concurrent.futures import Future, ThreadPoolExecutor
import sqlite3
from threading import Event
from time import monotonic

import pytest
from sqlalchemy import text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from apps.api import models as m, snapshots
from apps.api.auth import authenticate
from apps.api.services import planning
from packages.contracts.schemas import Command

# This test's budget for each cross-thread wait. The counter writer waits on the review's commit within it,
# never within the product's shorter command lock budget, which a loaded runner's review can outlast.
WAIT_SECONDS = 10


@pytest.mark.parametrize('h', ['sqlite', 'postgresql'], indirect=True)
@pytest.mark.parametrize('action', ['submit', 'approve'])
def test_review_serializes_counter_writer_before_stamping(h, action, monkeypatch):
    workspace = h.shift(h.workspace())['workspace']
    if action == 'approve':
        workspace = h.lifecycle(workspace, 'submit')['workspace']
    role = 'coordinator' if action == 'submit' else 'approver'
    cookies = h.client(role).cookies
    engine = h.app.state.engine
    postgres = engine.dialect.name == 'postgresql'
    organisation_id = h.seed['organisation_id']
    org = m.Organisation.__table__
    bump = update(org).where(org.c.id == organisation_id).values(
        input_revision=org.c.input_revision + 1, availability_revision=org.c.availability_revision + 1
    ).returning(org.c.input_revision, org.c.availability_revision)
    command = Command(kind=f'workspace.{action}', target_id=workspace['id'],
                      expected_revision=workspace['revision'], payload={'reason': 'Synthetic review'})
    writer_pid, sqlite_busy = Future(), Event()
    lock_review_inputs = planning._lock_review_check_inputs

    def write_counters():
        with Session(engine) as db:
            if postgres:
                db.execute(text("SELECT set_config('lock_timeout', :wait, true)"), {'wait': f'{WAIT_SECONDS}s'})
                writer_pid.set_result(db.scalar(text('SELECT pg_backend_pid()')))
            else:
                # SQLite exposes write contention as SQLITE_BUSY with a zero wait budget.
                wait_budget = db.scalar(text('PRAGMA busy_timeout'))
                db.execute(text('PRAGMA busy_timeout=0'))
                try:
                    with pytest.raises(OperationalError) as caught:
                        db.execute(bump)
                    assert caught.value.orig.sqlite_errorcode == sqlite3.SQLITE_BUSY
                finally:
                    db.execute(text(f'PRAGMA busy_timeout={WAIT_SECONDS * 1000}'))
                db.rollback()
                sqlite_busy.set()
            try:
                revisions = db.execute(bump).one()
                db.commit()
            finally:
                if not postgres:
                    db.rollback()
                    db.execute(text(f'PRAGMA busy_timeout={wait_budget}'))
            return tuple(revisions)

    def pause_after_lock(db, actor, data):
        nonlocal writer
        organisation = lock_review_inputs(db, actor, data)
        writer = pool.submit(write_counters)
        if postgres:
            pid = writer_pid.result(timeout=WAIT_SECONDS)
            deadline = monotonic() + WAIT_SECONDS
            blocked_by_review = False
            while not blocked_by_review and not writer.done() and monotonic() < deadline:
                blocked_by_review = db.scalar(
                    text('SELECT pg_backend_pid() = ANY(pg_blocking_pids(:pid))'), {'pid': pid})
            assert blocked_by_review, 'PostgreSQL did not report the review transaction blocking the counter writer'
            # A loaded runner can keep the review open past the product's command lock budget. Hold it there so the
            # writer's wait provably ends on this commit, never on how fast the review finishes.
            outlasted = False
            while not outlasted and not writer.done() and monotonic() < deadline:
                outlasted = db.scalar(text(
                    'SELECT coalesce(bool_or(clock_timestamp() - waitstart > make_interval(secs => :budget)), false)'
                    ' FROM pg_locks WHERE pid = :pid AND NOT granted'),
                    {'pid': pid, 'budget': h.settings.command_lock_timeout_ms / 1000})
            assert outlasted, 'The counter writer stopped waiting before the review outlasted the command lock budget'
        else:
            assert sqlite_busy.wait(WAIT_SECONDS), 'Counter writer did not report SQLite contention'
        assert not writer.done(), 'The counter writer finished while the review still held the input lock'
        return organisation

    writer = None
    monkeypatch.setattr(planning, '_lock_review_check_inputs', pause_after_lock)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with Session(engine) as db:
            if not postgres:
                # Match the SQLite write transaction without using the shared writer wrapper.
                db.execute(text('BEGIN IMMEDIATE'))
            actor = authenticate(db, cookies['rota_session'], cookies['rota_csrf'], write=True, settings=h.settings)
            result = planning.lifecycle(db, actor, command)
            db.commit()
        assert writer is not None
        written_input, written_availability = writer.result(timeout=WAIT_SECONDS)

    assert result['workspace']['status'] == ('submitted' if action == 'submit' else 'approved')
    with Session(engine) as db:
        row = db.get(m.Workspace, workspace['id'])
        hint = row.validation['input_manifest']['dirty_hint']
        assert (hint['input_revision'], hint['availability_revision']) == (written_input - 1, written_availability - 1)
        assert row.id not in snapshots.cheap_fingerprints(db, [row], checks={row.id: row.validation})
