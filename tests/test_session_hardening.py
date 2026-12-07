"""Idle session timeout, pruning of expired security state, fail-safe ROTA_ENV, no echoed values in errors, proxy trust."""
from .clock_support import freeze_clock
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, timedelta
from http.cookies import SimpleCookie
from pathlib import Path
from threading import Event
from uuid import uuid4
from fastapi.testclient import TestClient
from pydantic import BaseModel, field_validator
import pytest
from sqlalchemy import delete, event, func, select, text
from apps.api import models as m
from apps.api.auth import digest, SESSION_COOKIE_MAX_AGE_SECONDS
from apps.api.db import make_engine, transaction
from apps.api.main import create_app
from apps.api.settings import Settings, new_department_session_limits
from packages.contracts.schemas import SESSION_DURATION_MAX_HOURS, SESSION_LIMITS
from packages.domain.time import aware
from apps.worker import main as worker

ROOT = Path(__file__).resolve().parents[1]


def session_of(h, role):
    return digest(h.client(role).cookies["rota_session"])


def expiry(h, token_hash):
    with transaction(h.app.state.engine) as db:
        return aware(db.scalar(select(m.Session.expires_at).where(m.Session.token_hash == token_hash)))


def shift_session(h, token_hash, *, expires_in, created_ago=timedelta(0)):
    with transaction(h.app.state.engine, write=True) as db:
        row = db.scalar(select(m.Session).where(m.Session.token_hash == token_hash))
        row.expires_at, row.created_at = m.now() + expires_in, m.now() - created_ago


def near(value, target, slack=timedelta(seconds=30)):
    return abs(value - target) < slack


def cookie_ages(response):
    cookies = SimpleCookie()
    for header in response.headers.get_list("set-cookie"):
        cookies.load(header)
    return {name: int(cookie["max-age"]) for name, cookie in cookies.items()
            if name in {"rota_session", "__Host-rota", "rota_csrf"}}


def test_sign_in_lasts_the_idle_limit_and_activity_slides_it_at_most_once_a_minute(h):
    key = session_of(h, "staff")
    assert near(expiry(h, key), m.now() + timedelta(minutes=480))
    shift_session(h, key, expires_in=timedelta(minutes=5))
    assert h.client("staff").get("/api/me").status_code == 200
    assert near(expiry(h, key), m.now() + timedelta(minutes=480))
    shift_session(h, key, expires_in=timedelta(minutes=479, seconds=30))  # touched under a minute ago: no write
    before = expiry(h, key)
    h.client("staff").get("/api/me")
    assert expiry(h, key) == before


def test_background_checks_do_not_count_as_activity(h):
    key = session_of(h, "staff")
    shift_session(h, key, expires_in=timedelta(minutes=5))
    before = expiry(h, key)
    assert h.client("staff").get("/api/pulse").status_code == 200
    assert expiry(h, key) == before


@pytest.mark.parametrize('database', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_session_proof_and_refused_bound_read_do_not_record_activity(request, database, monkeypatch):
    h = request.getfixturevalue(database)
    clock = [m.now()]
    start = freeze_clock(monkeypatch, lambda: clock[0])
    set_session_policy(h, idle_minutes=5, max_hours=1)
    staff = h.client('staff')
    binding = staff.get('/api/me').headers['x-session-id']

    clock[0] = start + timedelta(minutes=4)
    proof = staff.head('/auth/session', headers={'x-session-id': binding})
    assert proof.status_code == 204 and proof.headers['x-session-id'] == binding
    assert 'set-cookie' not in proof.headers
    refused = staff.get('/api/me', headers={'x-session-id': 'previous-session'})
    assert refused.status_code == 401 and refused.json()['error']['code'] == 'SESSION_EXPIRED'
    clock[0] = start + timedelta(minutes=5)
    assert staff.get('/api/pulse').status_code == 401


@pytest.mark.parametrize('read_kind', ['properties', 'readiness'])
def test_foreground_post_read_counts_without_csrf_but_a_refused_save_does_not(h, monkeypatch, read_kind):
    clock = [m.now()]
    start = freeze_clock(monkeypatch, lambda: clock[0])
    set_session_policy(h, idle_minutes=5, max_hours=1)
    client = h.client('coordinator')
    if read_kind == 'properties':
        path = '/api/people/properties'
        payload = {'person_ids': [h.seed['people'][0]], 'keys': ['person.away']}
    else:
        workspace = h.workspace()
        path = f"/api/workspaces/{workspace['id']}/readiness"
        payload = {'expected_fingerprint': h.detail(workspace)['current_fingerprint']}
    key = digest(client.cookies['rota_session'])
    del client.headers['x-csrf-token']
    clock[0] = start + timedelta(minutes=4)
    refused = client.post('/api/commands', headers={'idempotency-key': 'refused-save'},
                          json={'kind': 'notification.ack_all', 'payload': {}})
    assert refused.status_code == 403
    assert refused.json()['error']['code'] == 'CSRF_FAILED'
    assert expiry(h, key) == start + timedelta(minutes=5)

    read = client.post(path, json=payload)
    assert read.status_code == 200, read.text
    assert expiry(h, key) == start + timedelta(minutes=9)
    clock[0] = start + timedelta(minutes=5)
    assert client.get('/api/pulse').status_code == 200


@pytest.mark.parametrize('database', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
@pytest.mark.parametrize('change', ['refresh', 'logout'])
def test_foreground_activity_at_idle_expiry_during_session_change(request, database, change, monkeypatch):
    from apps.api.auth import session_activity_state, session_deadline
    from apps.api.services import availability

    h = request.getfixturevalue(database)
    clock = [m.now()]
    start = freeze_clock(monkeypatch, lambda: clock[0])
    set_session_policy(h, idle_minutes=5, max_hours=1)
    staff = h.client('staff')
    old_key = digest(staff.cookies['rota_session'])
    arrived = start + timedelta(minutes=4)
    clock[0] = arrived
    read_settings = replace(h.settings, db_pool_size=1, db_max_overflow=0, db_pool_timeout_seconds=1)
    engine = make_engine(read_settings.database_url, settings=read_settings)
    observer_engine = make_engine(h.settings.database_url, settings=h.settings)
    session_locked, in_handler, finish_read, release = Event(), Event(), Event(), Event()
    field = 'token_hash=' if change == 'refresh' else 'revoked='

    def hold_session_change(_conn, _cursor, statement, *_args):
        if statement.startswith('UPDATE sessions SET') and field in statement:
            session_locked.set()
            assert release.wait(20), 'Foreground read did not finish while the writer held the lock'

    list_all = availability.list_all

    def pause_handler(*args, **kwargs):
        in_handler.set()
        assert finish_read.wait(10), 'The concurrent pulse did not finish'
        return list_all(*args, **kwargs)

    monkeypatch.setattr(availability, 'list_all', pause_handler)
    reader = TestClient(create_app(read_settings, engine), base_url=h.settings.public_origin, cookies=staff.cookies)
    observer = TestClient(create_app(h.settings, observer_engine), base_url=h.settings.public_origin, cookies=staff.cookies)
    event.listen(h.app.state.engine, 'after_cursor_execute', hold_session_change)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            mutation = pool.submit(staff.post, f'/auth/{change}')
            try:
                assert session_locked.wait(10), 'The session change did not reach its row update'
                read = pool.submit(reader.get, '/api/requests/all')
                assert in_handler.wait(10), 'Requests did not reach the handler after admission'
                clock[0] = start + timedelta(minutes=5)
                assert observer.get('/api/pulse').status_code == 200
                assert not read.done() and not mutation.done()
                finish_read.set()
                foreground = read.result(timeout=10)
                assert not mutation.done(), 'The writer was released before the response'
            finally:
                finish_read.set()
                release.set()
            changed = mutation.result(timeout=10)
        assert changed.status_code == foreground.status_code == 200
        assert not foreground.headers.get_list('set-cookie')
        assert observer.get('/api/pulse').status_code == 401
        if change == 'logout':
            with transaction(engine) as db:
                ended = db.scalar(select(m.Session).where(m.Session.token_hash == old_key))
                assert ended.revoked
                assert aware(ended.last_active_at) == start
                assert aware(ended.expires_at) == start + timedelta(minutes=5)
            return
        new_key = digest(staff.cookies['rota_session'])
        assert new_key != old_key
        with transaction(observer_engine) as db:
            session = db.scalar(select(m.Session).where(m.Session.token_hash == new_key))
            assert aware(session.expires_at) == start + timedelta(minutes=5)
            session_id = session.id
            state = session_activity_state(db, session)
            assert aware(state.last_active_at) == arrived
            assert session_deadline(state) == arrived + timedelta(minutes=5)
        # A second refresh at the stored deadline must use the pending activity mark.
        renewed = staff.post('/auth/refresh', headers={'x-csrf-token': staff.cookies['rota_csrf'],
                                                     'x-session-id': session_id})
        assert renewed.status_code == 200 and renewed.headers['x-session-id'] == session_id
        assert aware(renewed.json()['expires_at']) == arrived + timedelta(minutes=5)
        new_key = digest(staff.cookies['rota_session'])
        observer.cookies.update(staff.cookies)
        assert observer.get('/api/pulse').status_code == 200
        clock[0] = arrived + timedelta(minutes=5)
        assert observer.get('/api/pulse').status_code == 401  # pulse never extends the deadline
        absolute = start + timedelta(hours=1)
        clock[0] = absolute - timedelta(minutes=2)
        with transaction(engine, write=True) as db:
            session = db.scalar(select(m.Session).where(m.Session.token_hash == new_key))
            session.last_active_at = clock[0] - timedelta(minutes=2)
            session.expires_at = absolute - timedelta(minutes=1)
        assert staff.get('/api/me').status_code == 200
        assert expiry(h, new_key) == absolute
        clock[0] = absolute
        assert staff.get('/api/pulse').status_code == 401
    finally:
        event.remove(h.app.state.engine, 'after_cursor_execute', hold_session_change)
        observer.close()
        reader.close()
        observer_engine.dispose()
        engine.dispose()


@pytest.mark.parametrize('database', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
@pytest.mark.parametrize('edit', ['display', 'session', 'session-undo'])
def test_requests_activity_overlapping_a_department_edit(request, database, edit, monkeypatch):
    from apps.api import session_activity
    from apps.api.services import availability

    h = request.getfixturevalue(database)
    clock = [m.now()]
    start = freeze_clock(monkeypatch, lambda: clock[0])
    set_session_policy(h, idle_minutes=5, max_hours=1)
    staff = h.client('staff')
    key = digest(staff.cookies['rota_session'])
    with transaction(h.app.state.engine) as db:
        session_id = db.scalar(select(m.Session.id).where(m.Session.token_hash == key))
    department = h.get('admin', '/api/me')['department']
    clock[0] = start + timedelta(minutes=4)
    admitted, finish = Event(), Event()
    list_all = availability.list_all
    lock_admission = session_activity.lock_admission

    def hold_after_authorization(*args, **kwargs):
        admitted.set()
        assert finish.wait(10), 'The department edit did not finish'
        return list_all(*args, **kwargs)

    def hold_before_registration(connection, department_id, session):
        if session == session_id:
            admitted.set()
            assert finish.wait(10), 'The department edit did not finish'
        return lock_admission(connection, department_id, session)

    if edit == 'session':
        monkeypatch.setattr(availability, 'list_all', hold_after_authorization)
    else:
        monkeypatch.setattr(session_activity, 'lock_admission', hold_before_registration)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(staff.get, '/api/requests/all')
        try:
            assert admitted.wait(10), 'Requests did not reach the expected admission boundary'
            if edit == 'display':
                h.command('admin', 'department.display', {'reason': 'Change display settings'},
                          department['id'], department['revision'])
                deadline = start + timedelta(minutes=9)
            else:
                policy = set_session_policy(h, idle_minutes=6, max_hours=1)
                deadline = start + timedelta(minutes=10)  # new policy starts from registered activity
                if edit == 'session-undo':
                    set_session_policy(h, **policy['previous'], reason='Undo')
                    deadline = start + timedelta(minutes=9)
        finally:
            finish.set()
        response = pending.result(timeout=10)

    assert response.status_code == 200, response.text
    assert expiry(h, key) == deadline
    if edit == 'session-undo':
        with transaction(h.app.state.engine) as db:
            mark = session_activity.load(db.connection(), session_id)
            assert mark.policy_revision == session_activity.current_policy(db, department['id'])
            assert aware(mark.last_active_at) == start + timedelta(minutes=4)
    clock[0] = deadline - timedelta(seconds=1)
    assert staff.get('/api/pulse').status_code == 200
    clock[0] = deadline
    assert staff.get('/api/pulse').status_code == 401


@pytest.mark.parametrize('database', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_policy_transition_accounts_for_activity_at_its_commit_boundary(request, database, monkeypatch):
    from apps.api import session_activity
    from apps.api.services import accounts

    h = request.getfixturevalue(database)
    clock = [m.now()]
    start = freeze_clock(monkeypatch, lambda: clock[0])
    set_session_policy(h, idle_minutes=5, max_hours=1)
    staff = h.client('staff')
    key = digest(staff.cookies['rota_session'])
    clock[0] = start + timedelta(minutes=2)
    assert staff.get('/api/me').status_code == 200
    with transaction(h.app.state.engine) as db:
        session_id = db.scalar(select(m.Session.id).where(m.Session.token_hash == key))

    clock[0] = start + timedelta(minutes=4)
    engine = make_engine(h.settings.database_url, settings=h.settings)
    reconciled, admission, release = Event(), Event(), Event()
    reconcile, lock_admission = accounts.reconcile_session_limits, session_activity.lock_admission

    def pause_policy(*args):
        reconcile(*args)
        reconciled.set()
        assert release.wait(10), 'The independent request did not reach admission'

    def observe_admission(connection, department_id, session):
        if session == session_id:
            admission.set()
        return lock_admission(connection, department_id, session)

    monkeypatch.setattr(accounts, 'reconcile_session_limits', pause_policy)
    monkeypatch.setattr(session_activity, 'lock_admission', observe_admission)
    reader = TestClient(create_app(h.settings, engine), base_url=h.settings.public_origin, cookies=staff.cookies)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            changed = pool.submit(set_session_policy, h, idle_minutes=6, max_hours=1)
            try:
                assert reconciled.wait(10)
                pending = pool.submit(reader.get, '/api/requests/all')
                assert admission.wait(10)
                with transaction(engine) as db:
                    mark = session_activity.load(db.connection(), session_id)
                    assert aware(mark.last_active_at) == start + timedelta(minutes=2)
                assert not pending.done()
            finally:
                release.set()
            assert changed.result(timeout=10)['sessions']['idle_minutes'] == 6
            assert pending.result(timeout=10).status_code == 200
        deadline = start + timedelta(minutes=10)
        assert expiry(h, key) == deadline
        with transaction(engine) as db:
            mark = session_activity.load(db.connection(), session_id)
            row = db.get(m.Session, session_id)
            assert mark.policy_revision == session_activity.current_policy(db, row.department_id)
            assert aware(mark.last_active_at) == start + timedelta(minutes=4)
        clock[0] = deadline - timedelta(seconds=1)
        assert reader.get('/api/pulse').status_code == 200
        clock[0] = deadline
        assert reader.get('/api/pulse').status_code == 401
    finally:
        reader.close()
        engine.dispose()


@pytest.mark.parametrize('database', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_ending_other_sessions_preserves_only_the_current_credential(request, database, monkeypatch):
    from apps.api import session_activity
    from .conftest import TEST_PASSWORD

    h = request.getfixturevalue(database)
    clock = [m.now()]
    start = freeze_clock(monkeypatch, lambda: clock[0])
    set_session_policy(h, idle_minutes=5, max_hours=1)
    old = h.client('staff')
    old_key = digest(old.cookies['rota_session'])
    with transaction(h.app.state.engine) as db:
        old_id = db.scalar(select(m.Session.id).where(m.Session.token_hash == old_key))

    clock[0] = start + timedelta(minutes=4)
    with TestClient(h.app, base_url=h.settings.public_origin) as current:
        current.headers['origin'] = h.settings.public_origin
        assert current.post('/auth/login', json={'username': 'staff', 'password': TEST_PASSWORD}).status_code == 200
        current.headers['x-csrf-token'] = current.cookies['rota_csrf']
        ready, finish = Event(), Event()
        lock_admission = session_activity.lock_admission

        def pause_previous_session(connection, department_id, session):
            if session == old_id:
                ready.set()
                assert finish.wait(10), 'The session-ending command did not finish'
            return lock_admission(connection, department_id, session)

        monkeypatch.setattr(session_activity, 'lock_admission', pause_previous_session)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(old.get, '/api/requests/all')
            try:
                assert ready.wait(10)
                clock[0] = start + timedelta(minutes=5)
                ended = current.post('/api/commands', headers={'idempotency-key': str(uuid4())},
                    json={'kind': 'account.end_other_sessions', 'payload': {'reason': 'End other sessions'}})
                assert ended.status_code == 200, ended.text
                assert ended.json()['ended'] == 0  # Report only sessions live at the decision.
            finally:
                finish.set()
            assert pending.result(timeout=10).status_code == 401
        assert current.get('/api/pulse').status_code == 200
        assert old.get('/api/pulse').status_code == 401
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Session, old_id).revoked


@pytest.mark.parametrize('database', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
@pytest.mark.parametrize('boundary', ['idle', 'refresh'])
def test_foreground_admission_uses_current_session_before_recording_activity(request, database, boundary, monkeypatch):
    from apps.api import session_activity

    h = request.getfixturevalue(database)
    clock = [m.now()]
    start = freeze_clock(monkeypatch, lambda: clock[0])
    set_session_policy(h, idle_minutes=5, max_hours=1)
    staff = h.client('staff')
    with transaction(h.app.state.engine) as db:
        session_id = db.scalar(select(m.Session.id).where(m.Session.token_hash == digest(staff.cookies['rota_session'])))

    clock[0] = start + timedelta(minutes=4)
    engine = make_engine(h.settings.database_url, settings=h.settings)
    observer = TestClient(create_app(h.settings, engine), base_url=h.settings.public_origin, cookies=staff.cookies)
    reader = TestClient(h.app, base_url=h.settings.public_origin, cookies=staff.cookies)
    waiting, resume = Event(), Event()
    lock = session_activity.lock_admission

    def at_admission(*args):
        waiting.set()
        assert resume.wait(10)
        return lock(*args)

    monkeypatch.setattr(session_activity, 'lock_admission', at_admission)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(reader.get, '/api/requests/all')
            try:
                assert waiting.wait(10)
                if boundary == 'refresh':
                    assert staff.post('/auth/refresh').status_code == 200
                    observer.cookies.update(staff.cookies)
                    assert observer.get('/api/pulse').status_code == 200
                else:
                    clock[0] = start + timedelta(minutes=5)
                    assert observer.get('/api/pulse').status_code == 401
            finally:
                resume.set()
            refused = pending.result(timeout=10)
        assert refused.status_code == 401 and refused.json()['error']['code'] == 'SESSION_EXPIRED'
        with transaction(engine) as db:
            assert session_activity.load(db.connection(), session_id) is None
        clock[0] = start + timedelta(minutes=5)
        assert observer.get('/api/pulse').status_code == 401
    finally:
        observer.close()
        reader.close()
        engine.dispose()


@pytest.mark.parametrize('database', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
@pytest.mark.parametrize('change', ['role', 'session', 'identity'])
def test_workspace_response_uses_authority_from_its_own_snapshot(request, database, change, monkeypatch):
    from apps.api import auth

    h = request.getfixturevalue(database)
    clock = [m.now()]
    start = freeze_clock(monkeypatch, lambda: clock[0])
    set_session_policy(h, idle_minutes=5, max_hours=1)
    coordinator = h.client('coordinator')
    workspace = h.workspace()
    path = f"/api/workspaces/{workspace['id']}?view=compact"
    assert coordinator.get(path).status_code == 200
    key = digest(coordinator.cookies['rota_session'])
    transition = auth.between_read_snapshots
    engine = make_engine(h.settings.database_url, settings=h.settings)
    committed = []

    def change_before_response_snapshot(db, operation):
        result = transition(db, operation)
        with transaction(engine, write=True) as writer:
            session = writer.scalar(select(m.Session).where(m.Session.token_hash == key))
            if change == 'role':
                role = writer.scalar(select(m.RoleBinding).where(m.RoleBinding.identity_id == session.identity_id,
                    m.RoleBinding.department_id == session.department_id, m.RoleBinding.role == 'coordinator'))
                role.revoked = True
                writer.add(m.RoleBinding(identity_id=session.identity_id, department_id=session.department_id,
                                         role='staff', starts_on=date(2020, 1, 1)))
            elif change == 'identity':
                writer.get(m.Identity, session.identity_id).disabled = True
            else:
                auth.revoke_session(session)
        with transaction(engine, write=True) as writer:
            row = writer.get(m.Workspace, workspace['id'])
            row.name = 'Updated synthetic workspace'
            row.revision += 1
            committed.append(row.revision)
        return result

    monkeypatch.setattr(auth, 'between_read_snapshots', change_before_response_snapshot)
    clock[0] = start + timedelta(minutes=4)
    try:
        response = coordinator.get(path)
        assert committed == [workspace['revision'] + 1]
        assert response.status_code == (403 if change == 'role' else 401)
        assert response.json()['error']['code'] == {
            'role': 'FORBIDDEN', 'session': 'SESSION_EXPIRED', 'identity': 'ACCESS_REVOKED'}[change]
    finally:
        engine.dispose()


@pytest.mark.parametrize('database', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
@pytest.mark.parametrize('outcome', ['commit', 'rollback', 'before_confirmation', 'absolute'])
def test_idle_check_agrees_with_activity_commit_outcome(request, database, outcome, monkeypatch):
    from sqlalchemy.exc import TimeoutError as PoolTimeout
    from apps.api import session_activity

    h = request.getfixturevalue(database)
    clock = [m.now()]
    start = freeze_clock(monkeypatch, lambda: clock[0])
    set_session_policy(h, idle_minutes=5, max_hours=1)
    staff = h.client('staff')
    clock[0] = start + timedelta(minutes=4)
    engine = make_engine(h.settings.database_url, settings=h.settings)
    observer = TestClient(create_app(h.settings, engine), base_url=h.settings.public_origin, cookies=staff.cookies)
    stored, resume, completed = Event(), Event(), Event()
    publish = session_activity.publish

    def before_commit(*args, **kwargs):
        publish(*args, **kwargs)
        stored.set()
        assert resume.wait(10)
        if outcome == 'rollback':
            raise PoolTimeout('Synthetic activity transaction failure')

    def foreground_read():
        try:
            return staff.get('/api/requests/all')
        finally:
            completed.set()

    monkeypatch.setattr(session_activity, 'publish', before_commit)
    if outcome == 'before_confirmation':
        lock = session_activity.lock_idle_check

        def after_commit(*args):
            resume.set()
            assert completed.wait(10)
            return lock(*args)

        monkeypatch.setattr(session_activity, 'lock_idle_check', after_commit)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(foreground_read)
            try:
                assert stored.wait(10)
                clock[0] = start + timedelta(minutes=60 if outcome == 'absolute' else 5)
                pulse = observer.get('/api/pulse')
                if outcome == 'before_confirmation':
                    assert pulse.status_code == 200, pulse.text
                elif outcome == 'absolute':
                    assert pulse.status_code == 401 and pulse.json()['error']['code'] == 'SESSION_EXPIRED'
                    assert not pending.done()
                else:
                    assert pulse.status_code == 503 and pulse.json()['error']['code'] == 'DATABASE_READ_TIMEOUT'
                    assert not pending.done()
            finally:
                resume.set()
            response = pending.result(timeout=10)
        assert response.status_code == {'rollback': 503, 'absolute': 401}.get(outcome, 200), response.text
        assert observer.get('/api/pulse').status_code == (401 if outcome in {'rollback', 'absolute'} else 200)
        clock[0] = max(clock[0], start + timedelta(minutes=9))
        assert observer.get('/api/pulse').status_code == 401  # Pulses never register activity.
    finally:
        observer.close()
        engine.dispose()


@pytest.mark.parametrize('database', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
@pytest.mark.parametrize('preview', [False, True], ids=['command', 'preview'])
def test_foreground_trial_and_save_renew_before_the_writer(request, database, preview, monkeypatch):
    from contextlib import nullcontext
    from apps.api import commands
    from apps.api.services import planner_tools

    h = request.getfixturevalue(database)
    clock = [m.now()]
    start = freeze_clock(monkeypatch, lambda: clock[0])
    set_session_policy(h, idle_minutes=5, max_hours=1)
    coordinator = h.client('coordinator')
    key = digest(coordinator.cookies['rota_session'])
    if preview:
        workspace = h.shift(h.workspace())['workspace']
        before = h.detail(workspace)
        body = {'kind': 'shift.action', 'expected_revision': workspace['revision'], 'payload': {
            'workspace_id': workspace['id'], 'shift_ids': [before['shifts'][0]['id']],
            'action': 'cancel', 'reason': 'Preview a change'}}
        path = '/api/planner/preview'
    else:
        body = {'kind': 'notification.ack_all', 'payload': {}}
        path = '/api/commands'

    clock[0] = start + timedelta(minutes=4)
    authenticating, allow_auth, in_operation, finish = Event(), Event(), Event(), Event()
    if not preview:
        authenticate = commands.authenticate

        def wait_for_holder(*args, **kwargs):
            authenticating.set()
            assert allow_auth.wait(10)
            return authenticate(*args, **kwargs)

        monkeypatch.setattr(commands, 'authenticate', wait_for_holder)
    module, name = (planner_tools, 'difference') if preview else (commands, '_execute')
    operation = getattr(module, name)

    def pause_operation(*args, **kwargs):
        in_operation.set()
        assert finish.wait(10)
        return operation(*args, **kwargs)

    monkeypatch.setattr(module, name, pause_operation)
    engine = make_engine(h.settings.database_url, settings=h.settings)
    observer = TestClient(create_app(h.settings, engine), base_url=h.settings.public_origin, cookies=coordinator.cookies)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(coordinator.post, path, json=body, headers={'idempotency-key': str(uuid4())})
            try:
                with nullcontext() if preview else engine.begin() as holder:
                    if not preview:
                        assert authenticating.wait(10)
                        if database == 'pg':
                            holder.scalar(select(m.Session.id).where(m.Session.token_hash == key).with_for_update())
                        else:
                            holder.execute(text('BEGIN IMMEDIATE'))
                        allow_auth.set()
                    assert in_operation.wait(10)
                    clock[0] = start + timedelta(minutes=5)
                    assert observer.get('/api/pulse').status_code == 200
                    assert not pending.done()
            finally:
                allow_auth.set()
                finish.set()
            response = pending.result(timeout=10)
        assert response.status_code == 200, response.text
        if preview:
            assert response.json()['preview'] and not response.json()['committed']
            with transaction(engine) as db:
                assert db.get(m.Workspace, workspace['id']).revision == workspace['revision']
                assert not db.get(m.Shift, before['shifts'][0]['id']).cancelled
        clock[0] = start + timedelta(minutes=9)
        assert observer.get('/api/pulse').status_code == 401
    finally:
        observer.close()
        engine.dispose()


@pytest.mark.parametrize('database', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_requests_failed_activity_registration_is_retryable_and_does_not_extend_expiry(request, database, monkeypatch):
    from sqlalchemy.exc import TimeoutError as PoolTimeout

    h = request.getfixturevalue(database)
    start = m.now()
    clock = [start]
    freeze_clock(monkeypatch, lambda: clock[0])
    set_session_policy(h, idle_minutes=5, max_hours=1)
    staff = h.client('staff')
    clock[0] = start + timedelta(minutes=4)

    def fail_registration(_connection, _cursor, statement, *_args):
        if statement.startswith(('INSERT INTO session_activity', 'INSERT INTO activity_store.session_activity')):
            raise PoolTimeout('Synthetic activity store timeout')

    engine = h.app.state.engine
    event.listen(engine, 'before_cursor_execute', fail_registration)
    try:
        response = staff.get('/api/requests/all')
    finally:
        event.remove(engine, 'before_cursor_execute', fail_registration)
    assert response.status_code == 503, response.text
    assert response.json()['error']['code'] == 'DATABASE_READ_TIMEOUT'
    clock[0] = start + timedelta(minutes=5)
    assert staff.get('/api/pulse').status_code == 401


@pytest.mark.parametrize(('error_name', 'status', 'problem'), [
    ('SQLITE_BUSY', 503, 'DATABASE_READ_TIMEOUT'),
    ('SQLITE_CANTOPEN', 503, 'DATABASE_UNAVAILABLE'),
    ('SQLITE_NOTADB', 500, 'INTERNAL_ERROR'),
])
def test_sqlite_activity_storage_failure_uses_the_database_error_class(h, monkeypatch, error_name, status, problem):
    import sqlite3
    from apps.api import session_activity

    staff = h.client('staff')
    error = sqlite3.OperationalError('Synthetic storage diagnostic')
    error.sqlite_errorcode = getattr(sqlite3, error_name)
    attach = session_activity._attach

    class FailedAttachment:
        def __init__(self, raw):
            self.raw = raw

        def execute(self, statement, *args):
            if statement.startswith('ATTACH DATABASE'):
                raise error
            return self.raw.execute(statement, *args)

    monkeypatch.setattr(session_activity, '_attach', lambda raw: attach(FailedAttachment(raw)))
    engine = make_engine(h.settings.database_url, settings=h.settings)
    client = TestClient(create_app(h.settings, engine), base_url=h.settings.public_origin, cookies=staff.cookies)
    try:
        response = client.get('/api/requests/all')
        assert response.status_code == status and response.json()['error']['code'] == problem
        assert 'Synthetic storage diagnostic' not in response.text
    finally:
        client.close()
        engine.dispose()


def test_api_activity_and_commands_never_reemit_session_cookies(h):
    client = h.client("staff")
    token, csrf = client.cookies["rota_session"], client.cookies["rota_csrf"]
    response = client.get("/api/me")
    assert not response.headers.get_list("set-cookie")
    assert client.cookies["rota_session"] == token and client.cookies["rota_csrf"] == csrf
    me = response.json()
    admin = h.client("admin")
    response = admin.post("/api/commands", headers={"idempotency-key": "session-cookie-renewal"},
                          json={"kind": "department.sessions", "target_id": me["department"]["id"],
                                "expected_revision": me["department"]["revision"],
                                "payload": {"idle_minutes": 60, "max_hours": 8}})
    assert response.status_code == 200 and not response.headers.get_list("set-cookie")
    assert not client.get("/api/pulse").headers.get_list("set-cookie")
    rejected = client.post("/api/commands", headers={"x-csrf-token": "incorrect", "idempotency-key": "rejected-cookie-renewal"},
                           json={"kind": "account.end_other_sessions", "payload": {"reason": "Synthetic rejected request"}})
    assert rejected.status_code == 403 and not rejected.headers.get_list("set-cookie")
    shift_session(h, digest(token), expires_in=timedelta(seconds=-1))
    response = client.get("/api/me")
    assert response.status_code == 401 and not response.headers.get_list("set-cookie")


def test_absolute_cap_and_no_revival_after_idle_expiry(h):
    key = session_of(h, "staff")
    shift_session(h, key, expires_in=timedelta(minutes=2), created_ago=timedelta(hours=24) - timedelta(minutes=10))
    response = h.client("staff").get("/api/me")
    assert response.status_code == 200 and not response.headers.get_list("set-cookie")
    assert near(expiry(h, key), m.now() + timedelta(minutes=10))  # sign-in + 24 h, not now + 480 min
    shift_session(h, key, expires_in=timedelta(seconds=-1))
    assert h.client("staff").get("/api/me").status_code == 401
    assert expiry(h, key) < m.now()


def test_idle_limit_is_configurable_and_bounded(monkeypatch):
    monkeypatch.setenv("ROTA_SESSION_IDLE_MINUTES", "15")
    assert Settings.from_env().session_idle_minutes == 15
    for bad in (0, 8 * 60 + 1):
        with pytest.raises(RuntimeError, match="ROTA_SESSION_IDLE_MINUTES"):
            Settings(environment="test", session_idle_minutes=bad).check()


def test_session_defaults_share_department_validation(monkeypatch):
    monkeypatch.setenv("ROTA_SESSION_IDLE_MINUTES", "1440")
    monkeypatch.setenv("ROTA_SESSION_HOURS", "720")
    settings = Settings.from_env()
    settings.check()
    assert settings.session_idle_minutes == 1440 and settings.session_hours == 720
    Settings(environment="test", session_idle_minutes=5, session_hours=1).check()
    Settings(environment="test", session_idle_minutes=SESSION_LIMITS["idle_minutes"]["max"],
             session_hours=SESSION_DURATION_MAX_HOURS).check()
    for idle, hours in ((0, 8), (60, 0), (61, 1), (60, SESSION_DURATION_MAX_HOURS + 1),
                        (SESSION_LIMITS["idle_minutes"]["max"] + 1, SESSION_DURATION_MAX_HOURS)):
        with pytest.raises(RuntimeError, match="ROTA_SESSION"):
            Settings(environment="test", session_idle_minutes=idle, session_hours=hours).check()


@pytest.mark.parametrize("idle", [1, 2, 3, 4])
def test_legacy_deployment_idle_limits_remain_valid_without_becoming_admin_overrides(monkeypatch, idle):
    from pydantic import ValidationError
    from packages.contracts.schemas import DeploymentSessionSettingsInput, SessionSettingsInput
    monkeypatch.setenv("ROTA_SESSION_IDLE_MINUTES", str(idle))
    monkeypatch.setenv("ROTA_SESSION_HOURS", "4")
    settings = Settings.from_env()
    settings.check()
    assert settings.session_idle_minutes == idle and settings.session_hours == 4
    assert new_department_session_limits() == {"session_idle_minutes": None, "session_max_hours": 4}
    with pytest.raises(ValidationError):
        SessionSettingsInput(idle_minutes=idle, max_hours=4)
    for missing in ({"idle_minutes": None}, {"max_hours": None}):
        with pytest.raises(ValidationError):
            SessionSettingsInput(**missing)
    for invalid in (None, True, "1", 0):
        with pytest.raises(ValidationError):
            DeploymentSessionSettingsInput(idle_minutes=invalid, max_hours=4)
    with pytest.raises(ValidationError):
        DeploymentSessionSettingsInput(idle_minutes=idle, max_hours=None)


@pytest.mark.parametrize("database", ["h", pytest.param("pg", marks=pytest.mark.postgres)])
def test_new_department_defaults_preserve_legacy_inheritance(request, database, monkeypatch):
    from apps.api import auth
    monkeypatch.delenv("ROTA_SESSION_IDLE_MINUTES", raising=False)
    monkeypatch.delenv("ROTA_SESSION_HOURS", raising=False)
    h = request.getfixturevalue(database)
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed["department_id"])
        assert (department.session_idle_minutes, department.session_max_hours) == (480, 24)
        another = m.Department(organisation_id=department.organisation_id, name="New department (test)")
        db.add(another)
        db.flush()
        assert (another.session_idle_minutes, another.session_max_hours) == (480, 24)
        assert not another.session_idle_unlimited and not another.session_max_unlimited
        department.session_idle_minutes = department.session_max_hours = None
    assert new_department_session_limits() == {"session_idle_minutes": 480, "session_max_hours": 24}
    with transaction(h.app.state.engine) as db:
        department = db.get(m.Department, h.seed["department_id"])
        assert auth.session_limits(department, h.settings) == (60, 8)
    monkeypatch.setenv("ROTA_SESSION_HOURS", "4")
    assert new_department_session_limits() == {"session_idle_minutes": 240, "session_max_hours": 4}
    configured = Settings.from_env()
    configured.check()
    with transaction(h.app.state.engine) as db:
        department = db.get(m.Department, h.seed["department_id"])
        assert auth.session_limits(department, configured) == (60, 4)
        from apps.api.services.accounts import session_view
        assert session_view(department, configured)["defaults"] == {"idle_minutes": 240, "max_hours": 4,
            "agent_idle_days": configured.agent_idle_days, "agent_max_days": configured.agent_max_days}
    monkeypatch.setenv("ROTA_SESSION_IDLE_MINUTES", "15")
    monkeypatch.setenv("ROTA_SESSION_HOURS", "3")
    configured = Settings.from_env()
    assert new_department_session_limits() == {"session_idle_minutes": 15, "session_max_hours": 3}
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed["department_id"])
        assert department.session_idle_minutes is None and department.session_max_hours is None
        assert auth.session_limits(department, configured) == (15, 3)
        issued = auth.issue_session(db, db.get(m.Identity, h.seed["identities"]["staff"]), department.id, configured)
        session = db.get(m.Session, issued["session_id"])
        assert aware(session.expires_at) == aware(session.created_at) + timedelta(minutes=15)
        assert not session.expiry_unlimited
    monkeypatch.setenv("ROTA_SESSION_IDLE_MINUTES", "0")
    with pytest.raises(RuntimeError, match="ROTA_SESSION"):
        new_department_session_limits()


def set_session_policy(h, **values):
    department = h.get("admin", "/api/me")["department"]
    return h.command("admin", "department.sessions", values, department["id"], department["revision"])


@pytest.mark.parametrize("database", ["h", pytest.param("pg", marks=pytest.mark.postgres)])
@pytest.mark.parametrize("unlimited", [False, True])
def test_only_login_and_refresh_set_cookies_for_absolute_deadline_and_unlimited_transport_cap(
        request, database, unlimited, monkeypatch):
    from apps.api import auth
    from .conftest import TEST_PASSWORD
    h = request.getfixturevalue(database)
    set_session_policy(h, idle_minutes=5, max_hours=1, idle_unlimited=unlimited, max_unlimited=unlimited)
    with TestClient(h.app, base_url=h.settings.public_origin) as client:
        client.headers["origin"] = h.settings.public_origin
        response = client.post("/auth/login", json={"username": "staff", "password": TEST_PASSWORD})
        assert response.status_code == 200
        ages = cookie_ages(response)
        assert len(ages) == 2
        if unlimited:
            assert set(ages.values()) == {SESSION_COOKIE_MAX_AGE_SECONDS}
            assert response.json()["expires_at"] is None
        else:
            assert all(3595 <= age <= 3600 for age in ages.values())
            assert near(aware(response.json()["expires_at"]), m.now() + timedelta(minutes=5))
        cookies = response.headers.get_list("set-cookie")
        assert "HttpOnly" in next(cookie for cookie in cookies if cookie.startswith("rota_session="))
        assert "HttpOnly" not in next(cookie for cookie in cookies if cookie.startswith("rota_csrf="))
        client.headers["x-csrf-token"] = client.cookies["rota_csrf"]
        original = client.cookies["rota_session"]
        later = m.now() + timedelta(minutes=2)
        monkeypatch.setattr(auth, "now", lambda: later)
        activity = client.get("/api/me")
        assert activity.status_code == 200 and not activity.headers.get_list("set-cookie")
        if not unlimited:
            assert near(expiry(h, digest(original)), later + timedelta(minutes=5))
        refreshed = client.post("/auth/refresh")
        assert refreshed.status_code == 200
        ages = cookie_ages(refreshed)
        assert len(ages) == 2
        assert client.cookies["rota_session"] != original
        if unlimited:
            assert set(ages.values()) == {SESSION_COOKIE_MAX_AGE_SECONDS}
        else:
            assert all(3475 <= age <= 3480 for age in ages.values())


def test_cookie_transport_never_extends_expired_or_revoked_server_sessions(h, monkeypatch):
    from apps.api import auth
    from datetime import datetime
    moment = m.now()
    monkeypatch.setattr(auth, "now", lambda: moment)
    assert auth.session_cookie_max_age(moment - timedelta(seconds=1)) == 0
    assert auth.session_cookie_max_age(moment + timedelta(seconds=1, microseconds=900000)) == 1
    assert auth.session_cookie_max_age(aware(datetime.max)) == SESSION_COOKIE_MAX_AGE_SECONDS
    client = h.client("staff")
    token = client.cookies["rota_session"]
    with transaction(h.app.state.engine, write=True) as db:
        session = db.scalar(select(m.Session).where(m.Session.token_hash == digest(token)))
        session.revoked = True
    assert client.get("/api/me").status_code == 401
    assert client.post("/auth/refresh").status_code == 401
    admin = h.client("admin")
    response = admin.get("/api/me")
    assert response.status_code == 200 and not response.headers.get_list("set-cookie")
    with transaction(h.app.state.engine, write=True) as db:
        session = db.scalar(select(m.Session).where(m.Session.token_hash == digest(admin.cookies["rota_session"])))
        db.get(m.Identity, session.identity_id).person_id = h.seed["people"][0]
        target, revision = session.id, session.revision
    response = admin.post("/api/commands", headers={"idempotency-key": "revoke-current-cookie"},
                          json={"kind": "session.revoke", "target_id": target, "expected_revision": revision,
                                "payload": {"reason": "This device"}})
    assert response.status_code == 200 and not response.headers.get_list("set-cookie")
    assert admin.get("/api/me").status_code == 401
    assert admin.post("/auth/refresh").status_code == 401


@pytest.mark.parametrize("database", ["h", pytest.param("pg", marks=pytest.mark.postgres)])
@pytest.mark.parametrize("idle_unlimited,max_unlimited", [(True, False), (False, True), (True, True)])
def test_each_unlimited_choice_has_real_deadline_semantics(request, database, idle_unlimited, max_unlimited, monkeypatch):
    from apps.api import auth
    h = request.getfixturevalue(database)
    saved = set_session_policy(h, idle_minutes=5, max_hours=1,
                               idle_unlimited=idle_unlimited, max_unlimited=max_unlimited)
    assert saved["sessions"]["idle_unlimited"] is idle_unlimited
    assert saved["sessions"]["max_unlimited"] is max_unlimited
    assert (saved["sessions"]["idle_minutes"], saved["sessions"]["max_hours"]) == (5, 1)
    client = h.client("staff")
    key = digest(client.cookies["rota_session"])
    moment = m.now()
    created = moment - timedelta(hours=2 if max_unlimited else .5)
    active = created if idle_unlimited else moment - timedelta(minutes=1)
    deadline = auth.session_expiry(created, active, None if idle_unlimited else 5, None if max_unlimited else 1)
    with transaction(h.app.state.engine, write=True) as db:
        session = db.scalar(select(m.Session).where(m.Session.token_hash == key))
        session.created_at, session.last_active_at = created, active
        session.expiry_unlimited = deadline is None
        session.expires_at = deadline or moment - timedelta(days=4000)
    assert client.get("/api/pulse").status_code == 200  # background reads do not invent activity
    with transaction(h.app.state.engine) as db:
        session = db.scalar(select(m.Session).where(m.Session.token_hash == key))
        assert aware(session.last_active_at) == active
        assert auth.session_deadline(session) == deadline
    later = (moment + timedelta(days=365 * 5000) if idle_unlimited and max_unlimited else
             created + timedelta(hours=1, seconds=1) if not max_unlimited else moment + timedelta(minutes=6))
    monkeypatch.setattr(auth, "now", lambda: later)
    assert client.get("/api/pulse").status_code == (200 if deadline is None else 401)


@pytest.mark.parametrize("database", ["h", pytest.param("pg", marks=pytest.mark.postgres)])
def test_policy_transitions_and_undo_never_revive_an_ended_session(request, database, monkeypatch):
    from apps.api import auth
    from .conftest import TEST_PASSWORD
    h = request.getfixturevalue(database)
    set_session_policy(h, idle_minutes=5, max_hours=24, idle_unlimited=True, max_unlimited=True)
    staff = h.client("staff")
    key = digest(staff.cookies["rota_session"])
    moment = m.now()
    monkeypatch.setattr(auth, "now", lambda: moment)
    freeze_clock(monkeypatch, lambda: moment)
    with transaction(h.app.state.engine, write=True) as db:
        session = db.scalar(select(m.Session).where(m.Session.token_hash == key))
        session.created_at = session.last_active_at = moment
    finite = set_session_policy(h, idle_minutes=5, max_hours=24)
    with transaction(h.app.state.engine) as db:
        session = db.scalar(select(m.Session).where(m.Session.token_hash == key))
        assert not session.expiry_unlimited and aware(session.expires_at) == moment + timedelta(minutes=5)
        assert aware(session.last_active_at) == moment  # changing a setting did not count as staff activity
    moment += timedelta(minutes=3)
    h.get("admin", "/api/me")  # the admin stays active; the staff device remains unattended
    moment += timedelta(minutes=3)
    restored = set_session_policy(h, **finite["previous"], reason="Undo")
    assert restored["sessions"]["idle_unlimited"] and restored["sessions"]["max_unlimited"]
    assert staff.get("/api/pulse").status_code == 401  # no staff request happened during the finite interval
    with transaction(h.app.state.engine) as db:
        session = db.scalar(select(m.Session).where(m.Session.token_hash == key))
        assert not session.expiry_unlimited and aware(session.expires_at) < moment
    # A fresh session is genuinely unlimited, and the API has no fabricated expiry date.
    with TestClient(h.app, base_url=h.settings.public_origin) as fresh:
        fresh.headers["origin"] = h.settings.public_origin
        response = fresh.post("/auth/login", json={"username": "staff", "password": TEST_PASSWORD})
        assert response.status_code == 200 and response.json()["expires_at"] is None
        fresh.headers["x-csrf-token"] = fresh.cookies["rota_csrf"]
        fresh_token = digest(fresh.cookies["rota_session"])
        with transaction(h.app.state.engine) as db:
            session = db.scalar(select(m.Session).where(m.Session.token_hash == fresh_token))
            assert session.expiry_unlimited and aware(session.expires_at) == moment
        assert fresh.post("/auth/logout", headers={"x-csrf-token": "incorrect"}).status_code == 403
        assert fresh.post("/auth/logout").status_code == 200
        with transaction(h.app.state.engine) as db:
            session = db.scalar(select(m.Session).where(m.Session.token_hash == fresh_token))
            assert session.revoked and not session.expiry_unlimited
            assert aware(session.expires_at) == moment


@pytest.mark.parametrize("database", ["h", pytest.param("pg", marks=pytest.mark.postgres)])
def test_background_auth_and_policy_changes_enforce_last_actual_activity(request, database):
    from apps.api import auth
    h = request.getfixturevalue(database)
    set_session_policy(h, idle_minutes=5, max_hours=1)
    staff = h.client("staff")
    key = digest(staff.cookies["rota_session"])
    activity = m.now() - timedelta(minutes=10)
    with transaction(h.app.state.engine, write=True) as db:
        session = db.scalar(select(m.Session).where(m.Session.token_hash == key))
        session.created_at = session.last_active_at = activity
        session.expires_at = m.now() + timedelta(hours=1)  # stale cache cannot override the current finite policy
    assert staff.get("/api/pulse").status_code == 401
    with transaction(h.app.state.engine) as db:
        session = db.scalar(select(m.Session).where(m.Session.token_hash == key))
        assert aware(session.last_active_at) == activity
    set_session_policy(h, idle_minutes=5, max_hours=1, idle_unlimited=True, max_unlimited=True)
    with transaction(h.app.state.engine) as db:
        session = db.scalar(select(m.Session).where(m.Session.token_hash == key))
        assert not session.expiry_unlimited and aware(session.expires_at) == activity + timedelta(minutes=5)
    assert staff.get("/api/pulse").status_code == 401


@pytest.mark.postgres
def test_stale_keep_alive_cannot_overwrite_a_concurrent_policy_transition(pg, monkeypatch):
    from contextlib import contextmanager
    from sqlalchemy.sql.dml import Update
    from apps.api import auth
    token = pg.client("staff").cookies["rota_session"]
    department = pg.get("admin", "/api/me")["department"]
    activity = m.now() - timedelta(minutes=2)
    with transaction(pg.app.state.engine, write=True) as db:
        session = db.scalar(select(m.Session).where(m.Session.token_hash == digest(token)))
        session.last_active_at = activity
        session.expires_at = m.now() + timedelta(hours=1)
        session_id, revision = session.id, session.revision
    changed = []

    class BeforeRefresh:
        @contextmanager
        def begin(self):
            with pg.app.state.engine.begin() as connection:
                class BetweenReadAndWrite:
                    def execute(self, statement):
                        if isinstance(statement, Update) and not changed:
                            changed.append(pg.command("admin", "department.sessions", {"idle_minutes": 5, "max_hours": 24},
                                                      department["id"], department["revision"]))
                        return connection.execute(statement)
                yield BetweenReadAndWrite()

    class SessionAdapter:
        def __init__(self, connection):
            self._connection = connection

        def connection(self):
            return self._connection

    def test_liveness_write(engine, operation, **_):
        with engine.begin() as connection:
            return operation(SessionAdapter(connection))

    monkeypatch.setattr(auth, "liveness_write", test_liveness_write)

    auth.keep_alive(BeforeRefresh(), token, pg.settings)
    assert changed
    with transaction(pg.app.state.engine) as db:
        session = db.get(m.Session, session_id)
        assert aware(session.last_active_at) == activity
        assert aware(session.expires_at) == activity + timedelta(minutes=5)
        assert session.revision == revision + 1 and not session.expiry_unlimited


def test_an_older_deferred_activity_mark_cannot_shorten_a_session(h, monkeypatch):
    from apps.api.auth import keep_alive

    start = freeze_clock(monkeypatch)
    set_session_policy(h, idle_minutes=5, max_hours=1)
    staff = h.client('staff')
    engine = h.app.state.engine
    token = staff.cookies['rota_session']
    latest = start + timedelta(minutes=3)
    keep_alive(engine, token, h.settings, moment=latest)
    keep_alive(engine, token, h.settings, moment=start + timedelta(minutes=1))
    with transaction(engine) as db:
        session = db.scalar(select(m.Session).where(m.Session.token_hash == digest(token)))
        assert aware(session.last_active_at) == latest
        assert aware(session.expires_at) == latest + timedelta(minutes=5)


def test_a_read_refused_as_signed_out_never_renews_the_session(h, monkeypatch):
    from apps.api import main
    from apps.api.errors import Problem

    key = session_of(h, "staff")
    shift_session(h, key, expires_in=timedelta(minutes=5))
    before = expiry(h, key)
    client = h.client("staff")

    def ended(*args, **kwargs):
        # The session ends between the request's arrival and its sign-in check.
        raise Problem(401, "SESSION_EXPIRED", "Session expired")
    monkeypatch.setattr(main, "authenticate", ended)
    assert client.get("/api/me").status_code == 401
    assert expiry(h, key) == before
    monkeypatch.undo()
    assert client.get("/api/me").status_code == 200
    assert near(expiry(h, key), m.now() + timedelta(minutes=480))


def test_activity_finishing_at_idle_expiry_does_not_renew_the_session(h, monkeypatch):
    from apps.api.auth import authenticate, keep_alive

    clock = [m.now()]
    start = freeze_clock(monkeypatch, lambda: clock[0])
    set_session_policy(h, idle_minutes=5, max_hours=1)
    client = h.client('staff')
    token = client.cookies['rota_session']
    clock[0] = start + timedelta(minutes=4)

    def authorize(db):
        authenticate(db, token, settings=h.settings)
        clock[0] = start + timedelta(minutes=5)

    keep_alive(h.app.state.engine, token, h.settings, authorize=authorize)
    assert clock[0] == start + timedelta(minutes=5)
    assert expiry(h, digest(token)) == clock[0]
    assert client.get('/api/pulse').status_code == 401


def test_unlimited_flags_are_explicit_and_retained_numbers_stay_validated():
    from pydantic import ValidationError
    from packages.contracts.schemas import SessionSettingsInput
    for idle_unlimited, max_unlimited in ((True, False), (False, True), (True, True)):
        value = SessionSettingsInput(idle_minutes=120, max_hours=1, idle_unlimited=idle_unlimited, max_unlimited=max_unlimited)
        assert value.idle_minutes == 120 and value.max_hours == 1
    for payload in ({"idle_minutes": 120, "max_hours": 1},
                    {"idle_minutes": 4, "max_hours": 1, "idle_unlimited": True},
                    {"idle_minutes": 5, "max_hours": 0, "max_unlimited": True},
                    {"idle_minutes": 5, "max_hours": 1, "max_unlimited": "true"}):
        with pytest.raises(ValidationError):
            SessionSettingsInput(**payload)


def test_worker_prunes_only_expired_security_state_in_bounded_batches(h, monkeypatch):
    engine = h.app.state.engine
    key = session_of(h, "staff")
    with transaction(engine, write=True) as db:
        live = db.scalar(select(m.Session).where(m.Session.token_hash == key))
        audits = db.scalar(select(func.count()).select_from(m.AuditEvent))
        db.execute(delete(m.RateLimit))
        for n, ended in enumerate((timedelta(days=8), timedelta(days=9), timedelta(days=1))):
            db.add(m.Session(identity_id=live.identity_id, department_id=live.department_id, token_hash=f"old{n}",
                             csrf_hash="x", expires_at=m.now() - ended))
        for revoked in (False, True):
            db.add(m.Session(identity_id=live.identity_id, department_id=live.department_id,
                             token_hash=f"unlimited-{revoked}", csrf_hash="x", expiry_unlimited=True,
                             revoked=revoked, expires_at=m.now() - timedelta(days=10)))
        for n, age in enumerate((timedelta(days=2), timedelta(days=3), timedelta(minutes=5))):
            db.add(m.LoginAttempt(key_hash=f"k{n}", succeeded=False, created_at=m.now() - age))
        for n, remaining in enumerate((timedelta(days=-2), timedelta(days=-3), timedelta(minutes=5))):
            db.add(m.RateLimit(key_hash=f"limit{n}", hits=1, expires_at=m.now() + remaining))
    monkeypatch.setattr(worker, "_pruned", {})
    assert worker.prune_security_state(engine, batch=1) == 3  # one of each per batch
    assert worker.prune_security_state(engine) == 0  # at most every 10 minutes
    monkeypatch.setattr(worker, "_pruned", {})
    assert worker.prune_security_state(engine) == 4
    with transaction(engine) as db:
        assert set(db.scalars(select(m.Session.token_hash).where(m.Session.token_hash.like("old%")))) == {"old2"}
        assert set(db.scalars(select(m.LoginAttempt.key_hash).where(m.LoginAttempt.key_hash.like("k%")))) == {"k2"}
        assert set(db.scalars(select(m.RateLimit.key_hash))) == {"limit2"}
        assert set(db.scalars(select(m.Session.token_hash).where(m.Session.token_hash.like("unlimited-%")))) == {"unlimited-False"}
        assert db.scalar(select(func.count()).select_from(m.AuditEvent)) == audits
    assert h.client("staff").get("/api/me").status_code == 200


@pytest.mark.parametrize('database', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_worker_keeps_a_session_with_live_activity_and_prunes_orphaned_marks(request, database, monkeypatch):
    from apps.api import session_activity

    h = request.getfixturevalue(database)
    clock = [m.now()]
    start = freeze_clock(monkeypatch, lambda: clock[0])
    set_session_policy(h, idle_minutes=8 * 24 * 60, max_hours=30 * 24)
    staff = h.client('staff')
    key = digest(staff.cookies['rota_session'])
    engine = h.app.state.engine
    with transaction(engine) as db:
        session = db.scalar(select(m.Session).where(m.Session.token_hash == key))
        revision = session_activity.current_policy(db, session.department_id)
    last_activity = start + timedelta(days=7, hours=23)
    deadline = last_activity + timedelta(days=8)
    orphan_id = m.uid()
    with engine.begin() as connection:
        for target in (session.id, orphan_id):
            session_activity.lock_admission(connection, session.department_id, target)
            session_activity.publish(connection, target, revision, last_activity, deadline)

    clock[0] = start + timedelta(days=15, hours=1)
    monkeypatch.setattr(worker, '_pruned', {})
    worker.prune_security_state(engine)
    assert staff.get('/api/pulse').status_code == 200
    with transaction(engine) as db:
        assert db.get(m.Session, session.id) is not None
        assert session_activity.load(db.connection(), session.id) is not None
        assert session_activity.load(db.connection(), orphan_id) is None

    clock[0] = deadline + timedelta(days=8)
    monkeypatch.setattr(worker, '_pruned', {})
    worker.prune_security_state(engine)
    assert staff.get('/api/pulse').status_code == 401
    with transaction(engine) as db:
        assert db.get(m.Session, session.id) is None
        assert session_activity.load(db.connection(), session.id) is None


def test_unset_environment_means_production(monkeypatch):
    monkeypatch.delenv("ROTA_ENV", raising=False)
    monkeypatch.setenv("DATABASE_URL", "sqlite:///fictional.db")
    settings = Settings.from_env()
    assert settings.environment == "production"
    with pytest.raises(RuntimeError, match="PostgreSQL|refused in production"):
        settings.check()  # refuses unsafe production configuration rather than enabling legacy test identities


def test_deployment_names_the_badge_and_defaults_to_rota_env(monkeypatch):
    """ROTA_DEPLOYMENT is display only (DEV runs ROTA_ENV=production with ROTA_DEPLOYMENT=dev); unset it follows
    ROTA_ENV, so a production server that never set it still shows Production, never Test."""
    monkeypatch.setenv("DATABASE_URL", "sqlite:///fictional.db")
    for rota_env, deployment, expected in (("production", None, "production"), ("production", "dev", "dev"),
                                           ("production", " Production ", "production"), ("test", None, "test")):
        monkeypatch.setenv("ROTA_ENV", rota_env)
        if deployment is None:
            monkeypatch.delenv("ROTA_DEPLOYMENT", raising=False)
        else:
            monkeypatch.setenv("ROTA_DEPLOYMENT", deployment)
        settings = Settings.from_env()
        assert (settings.environment, settings.deployment) == (rota_env, expected)


class Dated(BaseModel):
    day: str

    @field_validator("day")
    @classmethod
    def parse(cls, value):
        date.fromisoformat(value)  # library error text quotes the input
        return value


def test_errors_carry_field_and_message_but_never_input_values(h):
    @h.app.get("/api/test-value-error")
    def value_error(kind: str):
        if kind == "ours":
            raise ValueError("End date must follow start date")
        int("private-internal-value")

    @h.app.post("/api/test-validation")
    def validation(data: Dated):
        return {}

    with TestClient(h.app, base_url=h.settings.public_origin) as c:
        ours = c.get("/api/test-value-error", params={"kind": "ours"})
        assert ours.status_code == 422 and ours.json()["error"]["message"] == "End date must follow start date"
        library = c.get("/api/test-value-error", params={"kind": "library"})
        assert library.status_code == 422 and "private-internal-value" not in library.text
        invalid = c.post("/api/test-validation", headers={"origin": h.settings.public_origin}, json={"day": "secret-token-value"})
        assert invalid.status_code == 422 and "secret-token-value" not in invalid.text
        assert invalid.json()["error"]["details"][0]["field"] == "body.day"


def test_only_the_proxy_hop_is_trusted_for_client_addresses():
    compose = (ROOT / "tests/fixtures/guards/compose.yml").read_text(encoding="utf-8")
    assert "FORWARDED_ALLOW_IPS: ${ROTA_EDGE_IP:?" in compose
    caddy = (ROOT / "tests/fixtures/guards/Caddyfile").read_text(encoding="utf-8")
    assert "trusted_proxies static {$ROTA_TRUSTED_PROXIES}" in caddy
    assert "private_ranges" not in caddy
    # Production server: clients reach Caddy directly (hospital LANs are private ranges too), so only an explicitly
    # configured load balancer is trusted; startup resolves Caddy's actual peer without changing existing networks.
    production = (ROOT / "tests/fixtures/guards/compose.production.yml").read_text(encoding="utf-8")
    assert "FORWARDED_ALLOW_IPS: ${ROTA_EDGE_IP:-}" in production
    assert "ipv4_address:" not in production and "ipam:" not in production
    assert "ROTA_TRUSTED_PROXIES: ${ROTA_TRUSTED_PROXIES:-127.0.0.1/32}" in production
    edge = (ROOT / "tests/fixtures/guards/Caddyfile").read_text(encoding="utf-8")
    assert "trusted_proxies static {$ROTA_TRUSTED_PROXIES}" in edge and "private_ranges" not in edge
    assert "header_up X-Forwarded-For {client_ip}" in edge and "header_up X-Forwarded-For {client_ip}" in caddy
