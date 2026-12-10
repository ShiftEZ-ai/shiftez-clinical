"""Reads carry a bounded PostgreSQL statement default; writes and migrations keep their own limits."""
from dataclasses import replace

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError

from apps.api.db import make_engine, transaction
from apps.api.main import create_app
from apps.api.services import availability
from apps.api.settings import Settings
from packages.contracts import schemas as s

READ_MS = 200
WRITE_MS = 5_000


@pytest.mark.parametrize("value", [0, 200, 30_000, 2_147_483_647])
def test_read_timeout_setting_loads_environment_and_accepts_off(monkeypatch, value):
    monkeypatch.setenv("ROTA_READ_STATEMENT_TIMEOUT_MS", str(value))
    settings = Settings.from_env()
    assert settings.read_statement_timeout_ms == value
    settings.check()


@pytest.mark.parametrize("value", [-1, 2_147_483_648])
def test_read_timeout_setting_rejects_out_of_range(value):
    with pytest.raises(RuntimeError, match="ROTA_READ_STATEMENT_TIMEOUT_MS"):
        replace(Settings(environment="test"), read_statement_timeout_ms=value).check()


def test_read_timeout_defaults_to_the_write_statement_bound(monkeypatch):
    monkeypatch.delenv("ROTA_READ_STATEMENT_TIMEOUT_MS", raising=False)
    settings = Settings.from_env()
    assert settings.read_statement_timeout_ms == settings.command_statement_timeout_ms == 30_000


def test_sqlite_reads_emit_no_statement_timeout(monkeypatch):
    monkeypatch.setenv("ROTA_READ_STATEMENT_TIMEOUT_MS", "17")
    engine = make_engine("sqlite:///:memory:")
    statements = []
    event.listen(engine, "before_cursor_execute", lambda conn, cursor, statement, *args: statements.append(statement))
    try:
        assert engine.get_execution_options()["rota_write_settings"].read_statement_timeout_ms == 17
        with transaction(engine) as db:
            assert db.scalar(text("SELECT 1")) == 1
        assert statements == ["SELECT 1"]
    finally:
        engine.dispose()


def _bounded(url, **changes):
    settings = replace(Settings(environment="test", database_url=url), read_statement_timeout_ms=READ_MS,
                       command_statement_timeout_ms=WRITE_MS, **changes)
    return settings, make_engine(url, settings=settings)


SETTING = text("SELECT setting::int FROM pg_settings WHERE name = 'statement_timeout'")


@pytest.mark.postgres
def test_postgres_slow_read_is_cancelled_and_the_connection_returns_clean(postgres_worker_url):
    _, engine = _bounded(postgres_worker_url)
    try:
        with transaction(engine) as db:
            assert db.scalar(SETTING) == READ_MS
            # A read under the limit completes.
            assert db.scalar(text("SELECT 1 FROM pg_sleep(0.02)")) == 1
        with pytest.raises(OperationalError) as failure:
            with transaction(engine) as db:
                db.execute(text("SELECT pg_sleep(5)"))
        assert failure.value.orig.sqlstate == "57014"
        # The cancelled transaction rolled back and its connection went back to the pool, usable and idle.
        assert engine.pool.checkedout() == 0
        with engine.connect() as connection:
            assert connection.connection.driver_connection.info.transaction_status.name == "IDLE"
            assert connection.scalar(text("SELECT 1")) == 1
    finally:
        engine.dispose()


@pytest.mark.postgres
def test_postgres_writes_keep_their_own_statement_timeout(postgres_worker_url):
    _, engine = _bounded(postgres_worker_url)
    try:
        with transaction(engine, write=True) as db:
            assert db.scalar(SETTING) == WRITE_MS
            # Longer than the read default, within the write limit.
            assert db.scalar(text("SELECT 1 FROM pg_sleep(0.4)")) == 1
        # The write's limits were transaction-local; the same pooled connection reads under the read default again.
        with transaction(engine) as db:
            assert db.scalar(SETTING) == READ_MS
    finally:
        engine.dispose()


@pytest.mark.postgres
@pytest.mark.parametrize("long_statements, changes", [(True, {"read_statement_timeout_ms": READ_MS}),
                                                       (False, {"read_statement_timeout_ms": 0})],
                         ids=["migrations", "disabled"])
def test_postgres_long_statement_or_disabled_engines_keep_the_server_default(postgres_worker_url, long_statements, changes):
    settings = replace(Settings(environment="test", database_url=postgres_worker_url), **changes)
    engine = make_engine(postgres_worker_url, settings=settings, long_statements=long_statements)
    try:
        with engine.connect() as connection:
            # reset_val is the server, role or connection-option value, never a session set_config.
            setting, server = connection.execute(text(
                "SELECT setting, reset_val FROM pg_settings WHERE name = 'statement_timeout'")).one()
            assert setting == server
            assert connection.scalar(text("SELECT 1 FROM pg_sleep(0.4)")) == 1
    finally:
        engine.dispose()


@pytest.mark.postgres
def test_postgres_slow_read_endpoint_returns_typed_read_timeout(pg, monkeypatch):
    settings = replace(pg.settings, read_statement_timeout_ms=READ_MS, command_statement_timeout_ms=WRITE_MS)
    engine = make_engine(settings.database_url, settings=settings)
    client = TestClient(create_app(settings, engine), base_url=settings.public_origin)
    original = availability.requests_etag
    try:
        client.cookies.update(pg.client("coordinator").cookies)
        assert client.get("/api/requests/all").status_code == 200

        def slow(db, *args, **kwargs):
            db.execute(text("SELECT pg_sleep(5)"))
            return original(db, *args, **kwargs)

        monkeypatch.setattr(availability, "requests_etag", slow)
        response = client.get("/api/requests/all")
        assert response.status_code == 503, response.text
        assert response.json()["error"] == {"code": s.DATABASE_READ_TIMEOUT, "details": None,
                                            "message": s.DATABASE_TIMEOUT_MESSAGES[s.DATABASE_READ_TIMEOUT]}
        assert engine.pool.checkedout() == 0
        monkeypatch.setattr(availability, "requests_etag", original)
        assert client.get("/api/requests/all").status_code == 200
    finally:
        client.close()
        engine.dispose()
