"""Contention aborts whole writes within a bound, with a safe error and usable reads."""
from contextlib import closing, contextmanager
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
import logging
import sqlite3
from threading import Event
import time
from types import SimpleNamespace
from unittest.mock import MagicMock
import uuid

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine, event, func, select, text
from sqlalchemy.exc import OperationalError, TimeoutError as PoolTimeout

from apps.api import db, models as m, session_activity
from apps.api.main import create_app
from apps.api.settings import Settings
from packages.contracts import schemas as s
from .conftest import TEST_PASSWORD


@pytest.fixture
def bounded(pg,monkeypatch):
    settings=replace(pg.settings,command_lock_timeout_ms=80,command_statement_timeout_ms=150,
        command_write_budget_ms=500,db_pool_timeout_seconds=1)
    engine=db.make_engine(settings.database_url,settings=settings)
    monkeypatch.setattr(db,"WRITE_LOCK_KEY",1_000_000_000+uuid.uuid4().int%1_000_000_000)
    # The diagnostic rate limit is per process; an earlier test's diagnostic must not suppress this one.
    monkeypatch.setattr(db,"_lock_diagnostic_last_at",None)
    monkeypatch.setattr(db,"_lock_diagnostic_suppressed",0)
    yield settings,engine
    engine.dispose()


@pytest.mark.postgres
def test_session_table_lock_reports_the_request_kind(pg, bounded):
    settings, engine = bounded
    client = TestClient(create_app(settings, engine), base_url=settings.public_origin)
    try:
        client.cookies.update(pg.client("coordinator").cookies)
        client.headers.update({"origin": settings.public_origin, "x-csrf-token": client.cookies["rota_csrf"]})
        with engine.begin() as holder:
            holder.exec_driver_sql("LOCK TABLE sessions IN ACCESS EXCLUSIVE MODE")
            read = client.get("/api/requests/all")
            question = client.post("/api/time/resolve", json={"locals": ["2026-10-04T08:00"]})
            command = client.post("/api/commands", headers={"idempotency-key": str(uuid.uuid4())},
                                  json={"kind": "notification.ack_all", "payload": {}})
            # Refreshing a score check materializes data for a read.
            refresh = client.get(f"/api/score-imports/{uuid.uuid4()}/check")
        for response, code in [(read, s.DATABASE_READ_TIMEOUT), (question, s.DATABASE_READ_TIMEOUT),
                               (command, s.COMMAND_WRITE_TIMEOUT), (refresh, s.DATABASE_READ_TIMEOUT)]:
            assert response.status_code == 503, response.text
            reply = response.json()
            assert reply["error"] == {"code": code, "message": s.DATABASE_TIMEOUT_MESSAGES[code], "details": None}
            assert reply["correlation_id"] == response.headers["x-correlation-id"]
    finally:
        client.close()


def test_foreground_read_spends_one_pool_wait(h, monkeypatch):
    client = h.client('staff')
    attempts = []

    def exhausted():
        attempts.append(1)
        raise PoolTimeout('Synthetic exhausted pool')

    monkeypatch.setattr(h.app.state.engine.pool, '_do_get', exhausted)
    response = client.get('/api/requests/all')
    assert attempts == [1]
    assert response.status_code == 503
    assert response.json()['error']['code'] == s.DATABASE_READ_TIMEOUT


@pytest.mark.parametrize(('method', 'path', 'statement_prefix', 'code'), [
    ('POST', 'account/password', 'SELECT sessions.identity_id', s.COMMAND_WRITE_TIMEOUT),
    ('POST', 'account/password', 'INSERT INTO rate_limits', s.COMMAND_WRITE_TIMEOUT),
    ('POST', 'account-links/synthetic-link', 'INSERT INTO rate_limits', s.COMMAND_WRITE_TIMEOUT),
    ('PUT', 'system/monitor-integration', 'SELECT sessions.identity_id', s.COMMAND_WRITE_TIMEOUT),
    ('POST', 'planner/issues/replace-preview', 'BEGIN IMMEDIATE', s.DATABASE_READ_TIMEOUT),
    ('POST', 'planner/preview', 'BEGIN IMMEDIATE', s.DATABASE_READ_TIMEOUT),
    ('POST', 'planner/preview?async_preview=1', 'BEGIN IMMEDIATE', s.COMMAND_WRITE_TIMEOUT),
    ('POST', 'timeline/preview', 'BEGIN IMMEDIATE', s.DATABASE_READ_TIMEOUT),
    ('POST', 'commands/preview', 'INSERT INTO rate_limits', s.DATABASE_READ_TIMEOUT),
    ('POST', 'catalogue/preview', 'SAVEPOINT', s.DATABASE_READ_TIMEOUT),
])
def test_timeout_reply_follows_operation_through_its_database_phases(h, method, path, statement_prefix, code):
    client = h.client('admin')
    engine = h.app.state.engine
    synthetic_id = str(uuid.uuid4())
    payloads = {
        'account/password': {'current_password': TEST_PASSWORD, 'new_password': 'New synthetic passphrase'},
        'account-links/synthetic-link': {'password': 'New synthetic passphrase'},
        'system/monitor-integration': {'rotate': True, 'reason': 'Rotate a synthetic token'},
        'planner/issues/replace-preview': {'workspace_id': synthetic_id, 'expected_revision': 1, 'keys': ['issue']},
        'planner/preview': {'kind': 'shift.action'},
        'timeline/preview': {'action': 'create', 'person_id': synthetic_id, 'cohort_id': synthetic_id,
            'service_id': synthetic_id, 'starts_on': '2026-10-04', 'ends_on': '2026-10-05', 'reason': 'Trial rotation'},
        'commands/preview': {'kind': 'bulk.apply'},
        'catalogue/preview': {'kind': 'catalogue.create', 'payload': {'catalogue': 'resource_pools',
            'value': {'name': 'Trial capacity', 'starts_on': '2026-10-04', 'capacity': 1}, 'reason': 'Check capacity'}},
    }
    reached = []

    def timeout(_connection, _cursor, statement, *_args):
        if statement.startswith(statement_prefix):
            reached.append(statement_prefix)
            raise PoolTimeout('Synthetic database timeout')

    event.listen(engine, 'before_cursor_execute', timeout)
    try:
        response = client.request(method, f'/api/{path}', json=payloads.get(path.partition('?')[0]))
    finally:
        event.remove(engine, 'before_cursor_execute', timeout)
    assert reached == [statement_prefix]
    assert response.status_code == 503, response.text
    assert response.json()['error'] == {'code': code, 'message': s.DATABASE_TIMEOUT_MESSAGES[code], 'details': None}
    assert response.json()['correlation_id'] == response.headers['x-correlation-id']


def test_sqlite_idle_probe_stays_nonwaiting_as_the_writer_budget_shrinks(h, monkeypatch):
    engine = h.app.state.engine
    settings = engine.get_execution_options()['rota_write_settings']
    clock = [1.0]
    deadline = 2.0
    monkeypatch.setattr(db, 'time', SimpleNamespace(monotonic=lambda: clock[0]))
    seen = []

    def capture(connection, cursor, statement, *_args):
        if statement.startswith('UPDATE activity_store.session_activity '):
            with closing(cursor.connection.execute('PRAGMA busy_timeout')) as setting:
                seen.append((setting.fetchone()[0], connection.info['rota_write']['statement_deadline']))

    event.listen(engine, 'before_cursor_execute', capture)
    try:
        with db.transaction(engine, write=True, deadline=deadline) as session:
            connection = session.connection()
            assert connection.scalar(text('PRAGMA busy_timeout')) == 1000
            raw = connection.connection.driver_connection
            clock[0] = 1.75
            session_activity.lock_idle_check(connection, h.seed['department_id'], 'synthetic-session')
            with closing(raw.execute('PRAGMA busy_timeout')) as setting:
                assert setting.fetchone()[0] == 1000
            assert connection.scalar(text('PRAGMA busy_timeout')) == 250
    finally:
        event.remove(engine, 'before_cursor_execute', capture)

    assert seen == [(0, deadline)]
    with engine.connect() as connection:
        assert connection.scalar(text('PRAGMA busy_timeout')) == settings.command_lock_timeout_ms
        assert 'rota_write' not in connection.info


@pytest.mark.parametrize('committed', [False, True])
def test_command_preflight_timeout_keeps_the_existing_receipt_outcome(h, committed):
    key = str(uuid.uuid4())
    engine = h.app.state.engine
    client = h.client('coordinator')
    name = 'Synthetic receipt workspace'
    command = {'kind': 'workspace.create', 'payload': {
        'name': name, 'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}}
    headers = {'idempotency-key': key}
    if committed:
        original = client.post('/api/commands', headers=headers, json=command)
        assert original.status_code == 200, original.text

    def timeout(_connection, _cursor, statement, *_args):
        if statement.startswith('INSERT INTO rate_limits'):
            raise PoolTimeout('Synthetic timeout before receipt lookup')

    event.listen(engine, 'before_cursor_execute', timeout)
    try:
        response = client.post('/api/commands', headers=headers, json=command)
    finally:
        event.remove(engine, 'before_cursor_execute', timeout)
    assert response.status_code == 503
    assert response.json()['error'] == {'code': s.COMMAND_WRITE_TIMEOUT,
        'message': 'The system is busy. We could not confirm whether this change was saved.', 'details': None}
    receipt = client.get(f'/api/commands/{key}')
    assert receipt.status_code == (200 if committed else 404)
    if committed:
        assert receipt.json()['result'] == original.json()
        replay = client.post('/api/commands', headers=headers, json=command)
        assert replay.status_code == 200 and replay.json() == original.json()
    with db.transaction(engine) as session:
        assert session.scalar(select(func.count()).select_from(m.CommandReceipt).where(m.CommandReceipt.key == key)) == int(committed)
        assert session.scalar(select(func.count()).select_from(m.Workspace).where(m.Workspace.name == name)) == int(committed)


@pytest.fixture
def advisory_lock_timeout(bounded,pg,caplog,monkeypatch,request):
    settings,engine=bounded
    client=TestClient(create_app(settings,engine),base_url=settings.public_origin)
    try:
        client.headers["origin"]=settings.public_origin
        with TestClient(pg.app,base_url=settings.public_origin) as login_client:
            login_client.headers["origin"]=settings.public_origin
            login=login_client.post("/auth/login",json={"username":"coordinator","password":TEST_PASSWORD})
            assert login.status_code==200,login.text
            client.cookies.update(login_client.cookies)
        client.headers["x-csrf-token"]=client.cookies["rota_csrf"]
        key=str(uuid.uuid4())
        with engine.begin() as holder:
            holder.execute(text("SELECT pg_advisory_xact_lock(:key)"),{"key":db.WRITE_LOCK_KEY})
            holder_pid=holder.scalar(text("SELECT pg_backend_pid()"))
            before=client.get("/api/me")
            started=time.monotonic()
            with caplog.at_level(logging.INFO), monkeypatch.context() as patch:
                if not request.node.get_closest_marker("wall_benchmark"):
                    # Keep the write budget available for the diagnostic; PostgreSQL still times out the real lock.
                    patch.setattr(db,"time",SimpleNamespace(monotonic=lambda:started,sleep=time.sleep))
                response=client.post("/api/commands",headers={"idempotency-key":key},json={"kind":"workspace.create",
                    "payload":{"name":"Private synthetic lock fixture","starts_on":"2026-10-04","ends_on":"2026-10-11"}})
            elapsed=time.monotonic()-started
            after=client.get("/api/me")
        with db.transaction(engine) as session:
            receipts=session.scalar(text("SELECT count(*) FROM command_receipts WHERE key=:key"),{"key":key})
            workspaces=session.scalar(text("SELECT count(*) FROM workspaces WHERE name=:name"),{"name":"Private synthetic lock fixture"})
        records=json.dumps([vars(record) for record in caplog.records],default=str)
        return login,before,response,after,receipts,workspaces,records,holder_pid,elapsed
    finally:
        client.close()


@pytest.mark.postgres
def test_command_advisory_lock_times_out_without_receipt_and_reads_stay_usable(advisory_lock_timeout):
    login,before,response,after,receipts,workspaces,records,holder_pid,_=advisory_lock_timeout
    assert login.status_code==200
    assert before.status_code==200
    assert response.status_code==503,response.text
    assert response.json()["error"]["code"]=="COMMAND_WRITE_TIMEOUT"
    assert response.json()["error"]["message"]=="The system is busy. We could not confirm whether this change was saved."
    assert after.status_code==200
    assert receipts==0
    assert workspaces==0
    database_logs=[row for row in json.loads(records) if row["name"]=="rota.db"]
    blockers=[holder for row in database_logs if row["msg"]=="write_lock_wait"
              and row.get("command_kind")=="workspace.create" for holder in row["blockers"]]
    assert holder_pid in {holder["pid"] for holder in blockers}, [
        (row["msg"],row.get("phase"),row.get("error_code")) for row in database_logs]
    assert "Private synthetic lock fixture" not in records and TEST_PASSWORD not in records


@pytest.mark.postgres
@pytest.mark.wall_benchmark
def test_command_advisory_lock_timeout_cpu_budget(advisory_lock_timeout):
    assert advisory_lock_timeout[-1]<2


@pytest.mark.postgres
@pytest.mark.parametrize("stage", ["savepoint", "query"])
def test_command_cancelled_in_lock_diagnostic_is_retryable(pg, monkeypatch, caplog, stage):
    pg.client("coordinator")
    engine = pg.app.state.engine
    engine.update_execution_options(rota_write_settings=replace(pg.settings, command_write_budget_ms=5000))
    monkeypatch.setattr(db, "_lock_diagnostic_last_at", None)

    def cancel_diagnostic(connection, cursor, statement, parameters, context, executemany):
        target = statement.startswith("SAVEPOINT ") if stage == "savepoint" else "WITH blockers AS" in statement
        if target and connection.info.get("rota_write", {}).get("serializing"):
            cursor.execute("SET LOCAL lock_timeout = 0")
            cursor.execute("SET LOCAL statement_timeout = '25ms'")
            return "SELECT pg_advisory_xact_lock(%s)", (db.WRITE_LOCK_KEY,)
        return statement, parameters

    key = str(uuid.uuid4())
    name = "Cancelled lock diagnostic fixture"
    payload = {"name": name, "starts_on": "2026-10-04", "ends_on": "2026-10-11"}
    with engine.begin() as holder:
        holder.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": db.WRITE_LOCK_KEY})
        event.listen(engine, "before_cursor_execute", cancel_diagnostic, retval=True)
        try:
            failure = pg.command("coordinator", "workspace.create", payload, key=key, status=503)
        finally:
            event.remove(engine, "before_cursor_execute", cancel_diagnostic)
    assert failure["error"]["code"] == "COMMAND_WRITE_TIMEOUT"
    assert any(record.message == "write_attempt_failed" and record.error_code == "57014" for record in caplog.records)
    assert pg.committed("coordinator", key) is None
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM workspaces WHERE name=:name"), {"name": name}) == 0

    saved = pg.command("coordinator", "workspace.create", payload, key=key)
    replay = pg.command("coordinator", "workspace.create", payload, key=key)
    assert replay["receipt_id"] == saved["receipt_id"]
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM workspaces WHERE name=:name"), {"name": name}) == 1


def test_lock_diagnostic_rolls_back_and_propagates_statement_cancellation(monkeypatch):
    monkeypatch.setattr(db, "_allow_lock_diagnostic", lambda _settings: (True, 0))
    session = MagicMock()
    cancelled = OperationalError("SELECT 1", {}, SimpleNamespace(sqlstate="57014"))
    session.execute.side_effect = cancelled
    with pytest.raises(OperationalError) as failure:
        db._advisory_blockers(session, Settings())
    assert failure.value is cancelled
    session.begin_nested.return_value.__enter__.return_value.rollback.assert_called_once_with()


@pytest.fixture(scope="module",params=[pytest.param("postgresql",marks=pytest.mark.postgres),"sqlite"])
def serialized_writer_wait(scale_harness,request,tmp_path_factory):
    backend=request.param
    tmp_path=tmp_path_factory.mktemp("serialized-writer")
    monkeypatch=pytest.MonkeyPatch()
    settings=scale_harness("pg").settings if backend=="postgresql" else Settings(
        environment="test",database_url="sqlite:///"+str(tmp_path/"queued.db"))
    settings=replace(settings,command_lock_timeout_ms=80,command_statement_timeout_ms=200,command_write_budget_ms=10_000)
    engine=db.make_engine(settings.database_url,settings=settings)
    monkeypatch.setattr(db,"WRITE_LOCK_KEY",1_000_000_000+uuid.uuid4().int%1_000_000_000)
    held,release=Event(),Event()
    operations=[]
    @event.listens_for(engine,"commit")
    def record_commit(connection):
        if connection.info.get("rota_write"):
            operations.append("commit")
    clock=[0.0]
    # Advance only the database deadline clock; the real lock hand-off stays event-driven.
    monkeypatch.setattr(db,"time",SimpleNamespace(monotonic=lambda:clock[0],sleep=time.sleep))
    serialization_limits=[]
    @event.listens_for(engine,"before_cursor_execute")
    def release_at_queued_lock(connection,cursor,statement,parameters,context,many):
        if held.is_set() and (statement=="BEGIN IMMEDIATE" or statement.startswith("SELECT pg_advisory_xact_lock")):
            state=connection.info["rota_write"]
            assert state["serializing"]
            if backend=="postgresql":
                cursor.execute("SELECT setting::integer FROM pg_settings WHERE name IN ('lock_timeout','statement_timeout') ORDER BY name")
                limits=tuple(row[0] for row in cursor.fetchall())
            else:
                cursor.execute("PRAGMA busy_timeout")
                limits=(cursor.fetchone()[0],)
                cursor.execute("PRAGMA busy_timeout=0")
                with pytest.raises(sqlite3.OperationalError,match="database is locked"):
                    cursor.execute("BEGIN IMMEDIATE")
                cursor.execute(f"PRAGMA busy_timeout={limits[0]}")
            serialization_limits.append(limits)
            assert limits==(settings.command_write_budget_ms,)*(2 if backend=="postgresql" else 1)
            clock[0]=5.0
            release.set()
    def first_writer():
        with db.transaction(engine,write=True) as session:
            operations.append("first operation")
            session.execute(text("INSERT INTO command_timeout_probe VALUES (1)"))
            held.set()
            assert release.wait(10)
    def queued_writer(session):
        operations.append("second operation")
        session.execute(text("INSERT INTO command_timeout_probe VALUES (2)"))
        state=session.connection().info["rota_write"]
        assert not state["serializing"]
        assert state["limits"]==(settings.command_lock_timeout_ms,settings.command_statement_timeout_ms)
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE command_timeout_probe (id integer PRIMARY KEY)"))
        with ThreadPoolExecutor(max_workers=1) as executor:
            first=executor.submit(first_writer)
            try:
                assert held.wait(10)
                db.retry_write(engine,queued_writer)
            finally:
                release.set()
                first.result(timeout=10)  # A holder failure must remain visible when the contender also fails.
        with db.transaction(engine) as session:
            rows=session.scalars(text("SELECT id FROM command_timeout_probe ORDER BY id")).all()
        return rows,operations,clock[0],serialization_limits
    finally:
        engine.dispose()
        monkeypatch.undo()


def test_serialized_writer_can_wait_five_seconds_past_lock_and_statement_limits(serialized_writer_wait):
    rows,operations,deadline,serialization_limits=serialized_writer_wait
    assert rows==[1,2]
    assert operations==["first operation","commit","second operation","commit"]
    assert deadline==5.0 and len(serialization_limits)==1


@pytest.fixture
def row_lock_timeout(bounded):
    _,engine=bounded
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE command_timeout_probe (id integer PRIMARY KEY, value integer)"))
        connection.execute(text("INSERT INTO command_timeout_probe VALUES (1,1)"))
    with engine.begin() as holder:
        holder.execute(text("UPDATE command_timeout_probe SET value=2 WHERE id=1"))
        def operation(session):
            session.execute(text("INSERT INTO command_timeout_probe VALUES (2,99)"))
            session.execute(text("UPDATE command_timeout_probe SET value=3 WHERE id=1"))
        started=time.monotonic()
        with pytest.raises(db.DatabaseWriteTimeout):
            db.retry_write(engine,operation)
        elapsed=time.monotonic()-started
        with db.transaction(engine) as session:
            during=session.execute(text("SELECT id,value FROM command_timeout_probe ORDER BY id")).all()
    with db.transaction(engine) as session:
        after=session.execute(text("SELECT id,value FROM command_timeout_probe ORDER BY id")).all()
    return during,after,elapsed


@pytest.mark.postgres
def test_row_lock_timeout_rolls_back_prior_writes(row_lock_timeout):
    during,after,_=row_lock_timeout
    assert during==[(1,1)]
    assert after==[(1,2)]


@pytest.mark.postgres
@pytest.mark.wall_benchmark
def test_row_lock_timeout_cpu_budget(row_lock_timeout):
    assert row_lock_timeout[-1]<2


@pytest.fixture
def statement_timeout(bounded):
    _,engine=bounded
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE command_timeout_probe (id integer PRIMARY KEY)"))
        before=connection.scalar(text("SHOW statement_timeout"))
    def operation(session):
        session.execute(text("INSERT INTO command_timeout_probe VALUES (1)"))
        session.execute(text("SELECT pg_sleep(1)"))
    started=time.monotonic()
    with pytest.raises(db.DatabaseWriteTimeout):
        db.retry_write(engine,operation)
    elapsed=time.monotonic()-started
    with db.transaction(engine) as session:
        count=session.scalar(text("SELECT count(*) FROM command_timeout_probe"))
        after=session.scalar(text("SHOW statement_timeout"))
    return count,before,after,elapsed


@pytest.mark.postgres
def test_statement_timeout_rolls_back_and_does_not_leak_into_reads(statement_timeout):
    count,before,after,_=statement_timeout
    assert count==0
    assert after==before


@pytest.mark.postgres
@pytest.mark.wall_benchmark
def test_statement_timeout_cpu_budget(statement_timeout):
    *_,elapsed=statement_timeout
    assert elapsed<2


@pytest.mark.postgres
def test_caught_statement_timeout_still_rolls_back_prior_writes(pg):
    engine = pg.app.state.engine
    engine.update_execution_options(rota_write_settings=replace(
        pg.settings, command_statement_timeout_ms=50, command_lock_timeout_ms=1000, command_write_budget_ms=5000))
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE command_timeout_probe (id integer PRIMARY KEY)"))
    lock = text("SELECT pg_advisory_xact_lock(:key)")
    parameters = {"key": -db.WRITE_LOCK_KEY}

    def operation(session):
        session.execute(text("INSERT INTO command_timeout_probe VALUES (1)"))
        with pytest.raises(OperationalError) as failure:
            session.execute(lock, parameters)
        assert failure.value.orig.sqlstate == "57014"

    with engine.begin() as holder:
        holder.execute(lock, parameters)
        with pytest.raises(db.DatabaseWriteTimeout):
            db.retry_write(engine, operation)
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM command_timeout_probe")) == 0


@pytest.fixture
def exhausted_pool_timeout(bounded):
    settings,_=bounded
    engine=create_engine(settings.database_url,pool_size=1,max_overflow=0,pool_timeout=.08,
        hide_parameters=True).execution_options(rota_write_settings=settings)
    try:
        with engine.connect():
            started=time.monotonic()
            with pytest.raises(db.DatabaseWriteTimeout) as failure:
                db.retry_write(engine,lambda session:session.execute(text("SELECT 1")))
            elapsed=time.monotonic()-started
            return failure.value,elapsed
    finally:
        engine.dispose()


@pytest.mark.postgres
def test_exhausted_pool_fails_with_bounded_command_error(exhausted_pool_timeout):
    failure,_=exhausted_pool_timeout
    assert failure.status==503 and failure.code=="COMMAND_WRITE_TIMEOUT"


@pytest.mark.postgres
@pytest.mark.wall_benchmark
def test_exhausted_pool_timeout_cpu_budget(exhausted_pool_timeout):
    assert exhausted_pool_timeout[-1]<2


@pytest.mark.postgres
def test_blocker_diagnostic_query_failure_preserves_outer_transaction(bounded,caplog):
    _,engine=bounded
    @event.listens_for(engine,"before_cursor_execute",retval=True)
    def reject_diagnostic(connection,cursor,statement,parameters,context,executemany):
        return ("SELECT 1/0",{}) if "FROM pg_locks" in statement else (statement,parameters)
    with db.transaction(engine) as session:
        assert db._advisory_blockers(session)==[]
        assert session.scalar(text("SELECT 1"))==1
    assert any(record.message=="write_lock_diagnostics_unavailable" for record in caplog.records)


@pytest.fixture(scope="module")
def sqlite_held_writer_timeout(tmp_path_factory):
    tmp_path=tmp_path_factory.mktemp("held-writer")
    settings=Settings(environment="test",database_url="sqlite:///"+str(tmp_path/"locked.db"),
        command_lock_timeout_ms=50,command_statement_timeout_ms=100,command_write_budget_ms=120)
    engine=db.make_engine(settings.database_url,settings=settings)
    calls=[]
    try:
        with engine.connect() as holder:
            holder.execute(text("BEGIN IMMEDIATE"))
            started=time.monotonic()
            with pytest.raises(db.DatabaseWriteTimeout):
                db.retry_write(engine,lambda session:calls.append(session),attempts=100)
            elapsed=time.monotonic()-started
        return calls,elapsed
    finally:
        engine.dispose()


def test_sqlite_held_writer_times_out_without_running_operation(sqlite_held_writer_timeout):
    calls,_=sqlite_held_writer_timeout
    assert not calls


@pytest.mark.wall_benchmark
def test_sqlite_held_writer_timeout_cpu_budget(sqlite_held_writer_timeout):
    assert sqlite_held_writer_timeout[-1]<1


def test_retry_budget_stops_transient_failures_without_real_delays(tmp_path,monkeypatch):
    settings=Settings(environment="test",database_url="sqlite:///"+str(tmp_path/"retry.db"),command_write_budget_ms=50)
    engine=db.make_engine(settings.database_url,settings=settings)
    clock=[0.0]
    calls=[]
    @contextmanager
    def transaction(*args,**kwargs):
        yield None
    def operation(_session):
        calls.append(clock[0])
        raise OperationalError("UPDATE synthetic_probe",{},Exception("database is locked"))
    monkeypatch.setattr(db,"transaction",transaction)
    monkeypatch.setattr(db.time,"monotonic",lambda:clock[0])
    monkeypatch.setattr(db.time,"sleep",lambda seconds:clock.__setitem__(0,clock[0]+seconds))
    try:
        with pytest.raises(db.DatabaseWriteTimeout):
            db.retry_write(engine,operation,attempts=100)
        assert 1<len(calls)<100 and .05<=clock[0]<.1
    finally:
        engine.dispose()


@pytest.mark.parametrize('detail', [
    'connection failed: FATAL: the database system is in recovery mode',
    'connection to server at "db" port 5432 failed: the database system is not yet accepting connections',
])
def test_retry_budget_converts_postgres_recovery_connections_to_bounded_timeout(tmp_path,monkeypatch,detail):
    settings=Settings(environment='test',database_url='sqlite:///'+str(tmp_path/'recovery.db'),command_write_budget_ms=50)
    engine=db.make_engine(settings.database_url,settings=settings)
    clock=[0.0]
    calls=[]
    @contextmanager
    def transaction(*args,**kwargs):
        yield None
    def operation(_session):
        calls.append(clock[0])
        raise OperationalError('SELECT 1', {}, Exception(detail))
    monkeypatch.setattr(db,'transaction',transaction)
    monkeypatch.setattr(db.time,'monotonic',lambda:clock[0])
    monkeypatch.setattr(db.time,'sleep',lambda seconds:clock.__setitem__(0,clock[0]+seconds))
    try:
        with pytest.raises(db.DatabaseWriteTimeout):
            db.retry_write(engine,operation,attempts=100)
        assert 1 < len(calls) < 100 and .05 <= clock[0] < .1
    finally:
        engine.dispose()


@pytest.fixture(scope="module")
def sqlite_statement_timeout(tmp_path_factory):
    tmp_path=tmp_path_factory.mktemp("statement-timeout")
    settings=Settings(environment="test",database_url="sqlite:///"+str(tmp_path/"statement.db"),
        command_lock_timeout_ms=50,command_statement_timeout_ms=50,command_write_budget_ms=3000)
    engine=db.make_engine(settings.database_url,settings=settings)
    try:
        with engine.begin() as connection:
            connection.execute(text("CREATE TABLE command_timeout_probe (id integer PRIMARY KEY)"))
        def operation(session):
            session.execute(text("INSERT INTO command_timeout_probe VALUES (1)"))
            session.execute(text("WITH RECURSIVE numbers(x) AS (VALUES(1) UNION ALL SELECT x+1 FROM numbers WHERE x<10000000) SELECT sum(x) FROM numbers"))
        started=time.monotonic()
        with pytest.raises(db.DatabaseWriteTimeout):
            db.retry_write(engine,operation)
        elapsed=time.monotonic()-started
        with engine.connect() as connection:
            during_clean="rota_write" not in connection.info
            count=connection.scalar(text("SELECT count(*) FROM command_timeout_probe"))
            total=connection.scalar(text("WITH RECURSIVE numbers(x) AS (VALUES(1) UNION ALL SELECT x+1 FROM numbers WHERE x<3000) SELECT sum(x) FROM numbers"))
        db.retry_write(engine,lambda session:session.execute(text("INSERT INTO command_timeout_probe VALUES (2)")))
        with engine.connect() as connection:
            after_clean="rota_write" not in connection.info
            busy_timeout=connection.scalar(text("PRAGMA busy_timeout"))
            row=connection.scalar(text("SELECT id FROM command_timeout_probe"))
        return during_clean,count,total,after_clean,busy_timeout,settings.command_lock_timeout_ms,row,elapsed
    finally:
        engine.dispose()


def test_sqlite_statement_timeout_rolls_back_and_cleans_pooled_state(sqlite_statement_timeout):
    during_clean,count,total,after_clean,busy_timeout,expected,row,_=sqlite_statement_timeout
    assert during_clean
    assert count==0
    assert total==4_501_500
    assert after_clean
    assert busy_timeout==expected
    assert row==2


@pytest.mark.wall_benchmark
def test_sqlite_statement_timeout_cpu_budget(sqlite_statement_timeout):
    *_,elapsed=sqlite_statement_timeout
    assert elapsed<1.5


@pytest.mark.parametrize("caller_deadline",[None,.1])
def test_write_budget_spans_repeated_short_statements(tmp_path,monkeypatch,caller_deadline):
    settings=Settings(environment="test",database_url="sqlite:///"+str(tmp_path/"total.db"),
        command_write_budget_ms=100 if caller_deadline is None else 10_000)
    engine=db.make_engine(settings.database_url,settings=settings)
    clock=[0.0]
    completed=[]
    def operation(session):
        for _ in range(20):
            session.execute(text("SELECT 1"))
            completed.append(True)
            clock[0]+=.04
    monkeypatch.setattr(db.time,"monotonic",lambda:clock[0])
    try:
        with pytest.raises(db.DatabaseWriteTimeout):
            db.retry_write(engine,operation,deadline=caller_deadline)
        assert 1<len(completed)<20 and clock[0]>=.1
        with engine.connect() as connection:
            assert "rota_write" not in connection.info
            assert connection.scalar(text("SELECT 1"))==1
    finally:
        engine.dispose()


@pytest.mark.parametrize("name",["command_lock_timeout_ms","command_statement_timeout_ms","command_write_budget_ms","db_pool_timeout_seconds"])
def test_timeout_settings_are_positive_and_loaded_from_environment(name,monkeypatch):
    with pytest.raises(RuntimeError,match="ROTA_"+name.upper()):
        replace(Settings(environment="test"),**{name:0}).check()
    monkeypatch.setenv("ROTA_"+name.upper(),"7")
    assert getattr(Settings.from_env(),name)==7
    ceiling=2_147_483_647//1000 if name=="db_pool_timeout_seconds" else 2_147_483_647
    replace(Settings(environment="test"),**{name:ceiling}).check()
    with pytest.raises(RuntimeError,match="ROTA_"+name.upper()):
        replace(Settings(environment="test"),**{name:ceiling+1}).check()


def test_unavailable_database_message_uses_plain_words_without_promising_rollback(h):
    @h.app.get("/_test/unavailable")
    def unavailable():
        raise OperationalError("SELECT 1",{},Exception("synthetic connection lost"))
    with TestClient(h.app,base_url=h.settings.public_origin) as client:
        response=client.get("/_test/unavailable")
    assert response.status_code==503
    assert response.json()["error"]=={"code":"DATABASE_UNAVAILABLE",
        "message":"The system is unavailable, so we could not confirm whether this change was saved. Try again."}


def test_statement_database_error_is_reported_as_server_error_without_sql(h, caplog):
    @h.app.get("/_test/statement-error")
    def statement_error():
        raise OperationalError("SELECT private_table", {}, Exception("Expression tree is too large; private-value"))
    with caplog.at_level(logging.ERROR), TestClient(h.app,base_url=h.settings.public_origin) as client:
        response=client.get("/_test/statement-error")
    assert response.status_code == 500
    assert response.json()["error"] == {"code": "INTERNAL_ERROR",
        "message": "Something went wrong. Quote the reference if you contact support."}
    assert "private-value" not in response.text
    assert any(record.message == "database_error" for record in caplog.records)


def test_unrecognized_command_kind_is_not_copied_into_logs(h,caplog):
    with caplog.at_level(logging.INFO):
        result=h.command("coordinator","Private arbitrary command kind",status=403)
    assert result["error"]["code"]=="FORBIDDEN"
    assert "Private arbitrary command kind" not in json.dumps([vars(record) for record in caplog.records],default=str)
    kinds=[record.command_kind for record in caplog.records if hasattr(record,"command_kind")]
    assert kinds and set(kinds)=={"unknown"}


@pytest.fixture(scope="module")
def command_rate_limit_timeout(scale_harness):
    h=scale_harness()
    settings=replace(h.settings,command_lock_timeout_ms=50,command_write_budget_ms=200)
    engine=db.make_engine(settings.database_url,settings=settings)
    try:
        with TestClient(create_app(settings,engine),base_url=settings.public_origin) as client:
            client.headers["origin"]=settings.public_origin
            with TestClient(h.app,base_url=settings.public_origin) as login_client:
                login_client.headers["origin"]=settings.public_origin
                login=login_client.post("/auth/login",json={"username":"coordinator","password":TEST_PASSWORD})
                assert login.status_code==200,login.text
                client.cookies.update(login_client.cookies)
            client.headers["x-csrf-token"]=client.cookies["rota_csrf"]
            with engine.connect() as holder:
                holder.execute(text("BEGIN IMMEDIATE"))
                started=time.monotonic()
                response=client.post("/api/commands",headers={"idempotency-key":str(uuid.uuid4())},
                    json={"kind":"notification.ack_all","payload":{}})
                elapsed=time.monotonic()-started
                return login,response,elapsed
    finally:
        engine.dispose()


def test_command_rate_limit_write_is_bounded_before_execute(command_rate_limit_timeout):
    login,response,_=command_rate_limit_timeout
    assert login.status_code==200
    assert response.status_code==503,response.text
    assert response.json()["error"]["code"]=="COMMAND_WRITE_TIMEOUT"


@pytest.mark.wall_benchmark
def test_command_rate_limit_timeout_cpu_budget(command_rate_limit_timeout):
    assert command_rate_limit_timeout[-1]<1


def test_concurrent_commands_wait_for_rate_limit_write_past_sqlite_lock_timeout(h):
    workspace=h.workspace()
    settings=replace(h.settings,command_lock_timeout_ms=200,command_write_budget_ms=5_000)
    engine=db.make_engine(settings.database_url,settings=settings)
    held,waiting,release=Event(),Event(),Event()

    @event.listens_for(engine,"before_cursor_execute")
    def competing_write(connection,cursor,statement,parameters,context,many):
        if held.is_set() and (statement=="BEGIN IMMEDIATE" or statement.startswith("INSERT INTO rate_limits")):
            waiting.set()

    @event.listens_for(engine,"after_cursor_execute")
    def hold_first_command(connection,cursor,statement,parameters,context,many):
        state=connection.info.get("rota_write",{})
        if statement=="BEGIN IMMEDIATE" and state.get("context",{}).get("command_kind")=="shift.create" and not held.is_set():
            held.set()
            assert waiting.wait(10)
            release.wait(.6)  # Deliberately hold the first command beyond the 200 ms SQLite lock timeout.

    try:
        with TestClient(create_app(settings,engine),base_url=settings.public_origin) as client:
            client.headers["origin"]=settings.public_origin
            assert client.post("/auth/login",json={"username":"coordinator","password":TEST_PASSWORD}).status_code==200
            client.headers["x-csrf-token"]=client.cookies["rota_csrf"]
            payload={"workspace_id":workspace["id"],"assignment_type_id":h.seed["type"],
                "location_id":h.seed["locations"][0],"service_ids":[h.seed["services"][0]],
                "start":"2026-10-04T08:00:00+02:00","end":"2026-10-04T12:00:00+02:00","participants":[]}
            def write():
                return client.post("/api/commands",headers={"idempotency-key":str(uuid.uuid4())},
                    json={"kind":"shift.create","payload":payload,"expected_revision":workspace["revision"]})
            with ThreadPoolExecutor(max_workers=2) as executor:
                first=executor.submit(write)
                try:
                    assert held.wait(10)
                    second=executor.submit(write)
                    responses=[first.result(timeout=15),second.result(timeout=15)]
                finally:
                    release.set()
            assert sorted(response.status_code for response in responses)==[200,409], [response.text for response in responses]
            assert next(response for response in responses if response.status_code==409).json()["error"]["code"]=="STALE_REVISION"
            assert len(h.detail(workspace)["shifts"])==1
    finally:
        engine.dispose()


def test_explicit_database_url_does_not_read_unrelated_secrets(monkeypatch,tmp_path):
    monkeypatch.setenv("OIDC_CLIENT_SECRET_FILE",str(tmp_path/"missing-unrelated-secret"))
    engine=db.make_engine("sqlite:///:memory:")
    try:
        assert db.retry_write(engine,lambda session:session.scalar(text("SELECT 1")))==1
    finally:
        engine.dispose()


def test_bulk_transaction_has_statement_limits_without_a_command_total_budget(tmp_path,monkeypatch):
    settings=Settings(command_write_budget_ms=50)
    engine=db.make_engine("sqlite:///"+str(tmp_path/"bulk.db"),settings=settings)
    clock=[0.0]
    monkeypatch.setattr(db.time,"monotonic",lambda:clock[0])
    try:
        with db.transaction(engine,write=True) as session:
            clock[0]=.1
            assert session.scalar(text("SELECT 1"))==1
    finally:
        engine.dispose()
