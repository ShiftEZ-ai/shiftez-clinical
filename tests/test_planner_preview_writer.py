"""Synchronous impact previews roll back and leave the instance writer available."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import logging
from threading import Event
from time import monotonic
from uuid import NAMESPACE_URL, uuid4, uuid5

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select, text, update

from apps.api import commands, models as m
from apps.api.services import planner_tools, planning, planning_preparation
from tests.clock_support import freeze_clock
from tests.test_backend_scale import scale_department
from tests.test_be_wave4_draft_actions import command as move_command, pair
from tests.test_planner_tools import _assign_command


@pytest.mark.parametrize('database', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_preview_comparison_does_not_block_an_independent_session_save(scale_harness, database, monkeypatch):
    h = scale_harness(database)
    workspace, data, _, _ = scale_department(h)
    sid = min(data['focus_ids'])
    if database == 'pg':
        draft = h.shift(h.workspace('Independent draft', start='2026-12-06', end='2026-12-13'),
                        start='2026-12-06T08:00:00+02:00', end='2026-12-06T12:00:00+02:00',
                        people=[])['workspace']
        save = _assign_command(h, draft, h.detail(draft)['shifts'][0], h.seed['people'][0])
    preview = {'kind': 'shift.action', 'expected_revision': workspace['revision'], 'payload': {
        'workspace_id': workspace['id'], 'shift_ids': [sid], 'action': 'cancel', 'reason': 'Trial change'}}
    client = h.client('coordinator')
    before = h.detail(workspace)
    freeze_clock(monkeypatch)
    headers = {'accept-encoding': 'identity'}
    reference = client.post('/api/planner/preview', headers=headers, json=preview)
    assert reference.status_code == 200, reference.text

    if database == 'h':
        # SQLite requires its database writer for the trial mutation.
        repeated = client.post('/api/planner/preview', headers=headers, json=preview)
        assert repeated.status_code == 200, repeated.text
        assert repeated.content == reference.content
        assert h.detail(workspace) == before
        return

    comparing, resume = Event(), Event()
    difference = planner_tools.difference

    def pause_comparison(*args):
        comparing.set()
        assert resume.wait(20), 'Concurrent save did not finish'
        return difference(*args)

    retry_write = commands.retry_write

    def save_with_short_budget(engine, operation, **options):
        settings = engine.get_execution_options()['rota_write_settings']
        bounded = engine.execution_options(rota_write_settings=replace(settings, command_write_budget_ms=2_000))
        return retry_write(bounded, operation, **options)

    monkeypatch.setattr(planner_tools, 'difference', pause_comparison)
    monkeypatch.setattr(commands, 'retry_write', save_with_short_budget)
    with TestClient(h.app, base_url=h.settings.public_origin, cookies=client.cookies,
                    headers={**client.headers, **headers}) as preview_client:
        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(preview_client.post, '/api/planner/preview', json=preview)
            try:
                assert comparing.wait(20), 'Preview did not reach the comparison'
                saved = client.post('/api/commands', headers={'idempotency-key': str(uuid4())}, json=save)
            finally:
                resume.set()
            concurrent = result.result(timeout=20)
    assert concurrent.status_code == 200, concurrent.text
    assert concurrent.content == reference.content
    assert h.detail(workspace) == before
    assert saved.status_code == 200, saved.text


@pytest.mark.parametrize('hold_through_timeout', [False, True], ids=['release', 'timeout'])
def test_same_workspace_save_during_preview_trial(pg, monkeypatch, request, hold_through_timeout):
    # Before issue 98 the save waited on this trial and the 'timeout' case was refused with 503.
    # The case labels stay; 'release' holds the final comparison, 'timeout' holds the whole check.
    workspace = pg.shift(pg.workspace(), people=[])['workspace']
    workspace = pg.shift(workspace, start='2026-10-04T13:00:00+02:00', end='2026-10-04T17:00:00+02:00',
                         people=[])['workspace']
    client = pg.client('coordinator')
    freeze_clock(monkeypatch)
    before = pg.detail(workspace)
    trial_shift, save_shift = before['shifts']
    person = pg.seed['people'][0]
    save = _assign_command(pg, workspace, save_shift, person)
    preview = {'kind': 'shift.action', 'expected_revision': workspace['revision'], 'payload': {
        'workspace_id': workspace['id'], 'shift_ids': [trial_shift['id']], 'action': 'cancel', 'reason': 'Trial change'}}
    headers = {'accept-encoding': 'identity'}
    reference = client.post('/api/planner/preview', headers=headers, json=preview)
    assert reference.status_code == 200, reference.text

    engine = pg.app.state.engine
    settings = engine.get_execution_options()['rota_write_settings']
    budget_ms = 5_000
    engine.update_execution_options(rota_write_settings=replace(settings, command_write_budget_ms=budget_ms))
    comparing, resume = Event(), Event()
    run_preview, difference, evaluate = planner_tools.preview, planner_tools.difference, planning.evaluate

    def identify_trial(db, *args, **kwargs):
        trial_pids.append(db.scalar(text('SELECT pg_backend_pid()')))
        return run_preview(db, *args, **kwargs)

    def pause_comparison(*args):
        if not hold_through_timeout:
            comparing.set()
            assert resume.wait(15), 'Concurrent save did not finish'
        return difference(*args)

    def pause_check(*args, **kwargs):
        if hold_through_timeout and not comparing.is_set():
            comparing.set()
            assert resume.wait(15), 'Concurrent save did not finish'
        return evaluate(*args, **kwargs)

    def save_session():
        started = monotonic()
        reply = client.post('/api/commands', headers={'idempotency-key': str(uuid4())}, json=save)
        return reply, round((monotonic() - started) * 1000)

    trial_pids = []
    monkeypatch.setattr(planner_tools, 'preview', identify_trial)
    monkeypatch.setattr(planner_tools, 'difference', pause_comparison)
    monkeypatch.setattr(planning, 'evaluate', pause_check)
    with TestClient(pg.app, base_url=pg.settings.public_origin, cookies=client.cookies,
                    headers={**client.headers, **headers}) as preview_client, ThreadPoolExecutor(2) as pool:
        pending_preview = pool.submit(preview_client.post, '/api/planner/preview', json=preview)
        try:
            assert comparing.wait(15), 'Preview did not finish its trial writes'
            pending_save = pool.submit(save_session)
            # Ordering, not a wall clock: the save commits within its budget while the preview stays held.
            saved, elapsed_ms = pending_save.result(timeout=budget_ms / 1000)
            preview_held = not pending_preview.done()
            with engine.connect().execution_options(isolation_level='AUTOCOMMIT') as observer:
                waiting = observer.scalar(text("SELECT count(*) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND wait_event_type = 'Lock' "
                    "AND pg_blocking_pids(pid) && CAST(:trials AS integer[])"), {'trials': trial_pids})
        finally:
            resume.set()
        concurrent = pending_preview.result(timeout=15)

    request.node.user_properties.extend([('save_status', saved.status_code), ('save_elapsed_ms', elapsed_ms)])
    assert preview_held
    assert waiting == 0
    if hold_through_timeout:
        # The save landed during the check; the next pass reports the newer revision instead of waiting.
        assert concurrent.status_code == 409, concurrent.text
        assert concurrent.json()['error']['code'] == 'STALE_REVISION'
    else:
        # The comparison's snapshot predates the save, so its reply is unchanged.
        assert concurrent.status_code == 200, concurrent.text
        assert concurrent.content == reference.content
    assert saved.status_code == 200, saved.text
    detail = pg.detail(workspace)
    assert detail['workspace']['revision'] == before['workspace']['revision'] + 1
    assert detail['workspace']['content_revision'] == before['workspace']['content_revision'] + 1
    assert detail['shifts'][0] == trial_shift
    assert detail['shifts'][1]['revision'] == save_shift['revision'] + 1
    assert [row['person_id'] for row in detail['shifts'][1]['participants']] == [person]
    assert [row['id'] for row in detail['shifts']] == [trial_shift['id'], save_shift['id']]
    with engine.connect() as observer:
        assert observer.scalar(select(func.count()).select_from(m.ChangeSet).where(
            m.ChangeSet.workspace_id == workspace['id'],
            m.ChangeSet.resulting_content_revision > before['workspace']['content_revision'])) == 1


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_same_rota_shift_creation_gets_the_writer_while_preview_computes(h, monkeypatch, request, caplog):
    workspace = h.shift(h.workspace(), people=[])['workspace']
    trial_shift, = h.detail(workspace)['shifts']
    client = h.client('coordinator')
    freeze_clock(monkeypatch)
    preview = {'kind': 'shift.action', 'expected_revision': workspace['revision'], 'payload': {
        'workspace_id': workspace['id'], 'shift_ids': [trial_shift['id']], 'action': 'cancel', 'reason': 'Trial change'}}
    headers = {'accept-encoding': 'identity'}
    reference = client.post('/api/planner/preview', headers=headers, json=preview)
    assert reference.status_code == 200, reference.text
    before = h.detail(workspace)

    engine = h.app.state.engine
    settings = engine.get_execution_options()['rota_write_settings']
    # A save that waited past this budget would be refused with 503 COMMAND_WRITE_TIMEOUT.
    engine.update_execution_options(rota_write_settings=replace(settings, command_write_budget_ms=5_000))
    computing, resume = Event(), Event()
    evaluate = planning.evaluate
    open_transactions = []

    def pause_first_check(*args, **kwargs):
        if not computing.is_set():
            if engine.dialect.name == 'postgresql':
                with engine.connect() as observer:
                    open_transactions.append(observer.scalar(text(
                        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                        "AND pid <> pg_backend_pid() AND state LIKE 'idle in transaction%'")))
            computing.set()
            assert resume.wait(20), 'The concurrent save did not finish'
        return evaluate(*args, **kwargs)

    monkeypatch.setattr(planning, 'evaluate', pause_first_check)
    caplog.set_level(logging.INFO, logger='rota.db')
    with TestClient(h.app, base_url=h.settings.public_origin, cookies=client.cookies,
                    headers={**client.headers, **headers}) as preview_client, ThreadPoolExecutor(1) as pool:
        pending = pool.submit(preview_client.post, '/api/planner/preview', json=preview)
        try:
            assert computing.wait(20), 'The preview did not start its check'
            save_log_start = len(caplog.records)
            created = h.shift(workspace, start='2026-10-04T13:00:00+02:00', end='2026-10-04T17:00:00+02:00', people=[])
            # Ordering, not a wall clock: the save finished while the preview check was still paused.
            computed_after_save = not pending.done()
        finally:
            resume.set()
        stale = pending.result(timeout=20)

    assert computed_after_save
    # No preview transaction stayed open while its check computed.
    assert open_transactions == ([0] if engine.dialect.name == 'postgresql' else [])
    acquired, = [row for row in caplog.records[save_log_start:] if row.message == 'write_lock_acquired'
                 and getattr(row, 'command_kind', None) == 'shift.create']
    request.node.user_properties.append(('save_writer_wait_ms', acquired.lock_wait_ms))
    assert created['workspace']['revision'] == workspace['revision'] + 1
    # The preview was of the earlier revision; it reports that instead of saving or waiting.
    assert stale.status_code == 409, stale.text
    assert stale.json()['error']['code'] == 'STALE_REVISION', stale.text
    detail = h.detail(workspace)
    assert detail['shifts'][0] == trial_shift
    assert len(detail['shifts']) == 2
    with engine.connect() as observer:
        assert observer.scalar(select(func.count()).select_from(m.ChangeSet).where(
            m.ChangeSet.workspace_id == workspace['id'],
            m.ChangeSet.resulting_content_revision > before['workspace']['content_revision'])) == 1
    current = {**preview, 'expected_revision': detail['workspace']['revision']}
    again = client.post('/api/planner/preview', headers=headers, json=current)
    assert again.status_code == 200, again.text
    assert again.json()['impact']['changes'] == reference.json()['impact']['changes']
    assert h.detail(workspace) == detail


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_prepared_preview_matches_the_single_trial_preview(h, monkeypatch):
    workspace, source, target = pair(h)
    person = h.seed['people'][1]
    before = h.detail(workspace)
    shift_fields = ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end', 'attributes')
    previews = [
        {'kind': 'shift.action', 'expected_revision': workspace['revision'], 'payload': {
            'workspace_id': workspace['id'], 'shift_ids': [source['id']], 'action': 'cancel', 'reason': 'Trial change'}},
        _assign_command(h, workspace, target, person),
        move_command(workspace, source, target),
        {'kind': 'shift.copy', 'expected_revision': workspace['revision'], 'payload': {
            'workspace_id': workspace['id'], 'shift_ids': [source['id']], 'offset_days': 2, 'reason': 'Trial copy'}},
        {'kind': 'shift.create', 'expected_revision': workspace['revision'], 'payload': {
            'workspace_id': workspace['id'], **{key: source[key] for key in shift_fields},
            'start': '2026-10-06T08:00:00+02:00', 'end': '2026-10-06T12:00:00+02:00',
            'participants': [{'person_id': person, 'start': '2026-10-06T08:00:00+02:00',
                              'end': '2026-10-06T12:00:00+02:00'}]}},
    ]
    client = h.client('coordinator')
    freeze_clock(monkeypatch)
    headers = {'accept-encoding': 'identity'}

    def numbered_id(db):
        # Both routes then name the trial's new rows alike, so even content hashes must match.
        db.info['_test_next_id'] = db.info.get('_test_next_id', 0) + 1
        return str(uuid5(NAMESPACE_URL, 'preview-trial:%d' % db.info['_test_next_id']))

    monkeypatch.setattr(planning, 'command_id', numbered_id)
    prepared = [client.post('/api/planner/preview', headers=headers, json=value) for value in previews]
    # The earlier route: one trial whose checks compute inside the rolled-back savepoint.
    monkeypatch.setattr(planning_preparation, 'prepare_then_replay', lambda _kind, attempt: attempt(None, True))
    single = [client.post('/api/planner/preview', headers=headers, json=value) for value in previews]
    for value, new, old in zip(previews, prepared, single):
        assert (new.status_code, old.status_code) == (200, 200), (value['kind'], new.text, old.text)
        assert new.content == old.content, value['kind']
        # The after-state was kept before rollback; a read after rollback would show no change.
        assert any(new.json()['impact']['counts'].values()), value['kind']
    assert h.detail(workspace) == before


@pytest.mark.parametrize('attempts_in_conflict', [1, 3], ids=['recover', 'exhausted'])
def test_preview_returns_a_retriable_response_when_serialization_retries_are_exhausted(
        pg, monkeypatch, attempts_in_conflict):
    workspace = pg.shift(pg.workspace())['workspace']
    before = pg.detail(workspace)
    shift_id = before['shifts'][0]['id']
    preview = {'kind': 'shift.action', 'expected_revision': workspace['revision'], 'payload': {
        'workspace_id': workspace['id'], 'shift_ids': [shift_id], 'action': 'cancel', 'reason': 'Trial change'}}
    client = pg.client('coordinator')
    freeze_clock(monkeypatch)
    reference = client.post('/api/planner/preview', json=preview)
    assert reference.status_code == 200, reference.text

    engine = pg.app.state.engine
    workspace_content = planner_tools.workspace_content
    conflicts = []

    def change_row_version(db, workspace):
        content = workspace_content(db, workspace)
        if len(conflicts) < attempts_in_conflict:
            # The backend replaces the row version after the preview has read its snapshot.
            with engine.begin() as other:
                other.execute(update(m.Shift).where(m.Shift.id == shift_id).values(revision=m.Shift.revision))
        return content

    def capture_conflict(context):
        if getattr(context.original_exception, 'sqlstate', None) == '40001':
            conflicts.append(True)

    monkeypatch.setattr(planner_tools, 'workspace_content', change_row_version)
    event.listen(engine, 'handle_error', capture_conflict)
    try:
        response = client.post('/api/planner/preview', json=preview)
    finally:
        event.remove(engine, 'handle_error', capture_conflict)
    assert len(conflicts) == attempts_in_conflict
    if attempts_in_conflict == 1:
        assert response.status_code == 200, response.text
        assert response.content == reference.content
    else:
        assert response.status_code == 503, response.text
        assert response.json()['error']['code'] == 'DATABASE_READ_TIMEOUT'
    assert pg.detail(workspace) == before
