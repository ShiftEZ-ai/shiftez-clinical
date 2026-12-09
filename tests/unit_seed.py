"""Module-scoped SQLite and PostgreSQL scenario template caches for unit tests."""
from contextlib import ExitStack, closing, contextmanager
import copy
from dataclasses import dataclass
from pathlib import Path
import sqlite3
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.engine import make_url

from tests.conftest import Harness, postgres_database


def _backup_sqlite(source_path, destination_path):
    with closing(sqlite3.connect(source_path)) as source, closing(sqlite3.connect(destination_path)) as destination:
        source.backup(destination)


def _snapshot_cookies(client):
    return [(cookie.name, cookie.value, cookie.domain, cookie.path) for cookie in client.cookies.jar]


def _apply_cookies(client, saved_cookies):
    client.cookies.clear()
    csrf = None
    for name, value, domain, path in saved_cookies:
        client.cookies.set(name, value, domain=domain, path=path)
        if name == "rota_csrf":
            csrf = value
    if csrf is not None:
        client.headers["x-csrf-token"] = csrf


def _attach_cookies(harness, cookies_by_role):
    for role, saved_cookies in cookies_by_role.items():
        if role in harness._clients:
            _apply_cookies(harness._clients[role], saved_cookies)
        else:
            client = TestClient(harness._app, base_url=harness._settings.public_origin)
            client.headers["origin"] = harness._settings.public_origin
            _apply_cookies(client, saved_cookies)
            harness._clients[role] = client


def _close_harness(harness):
    try:
        for client in list(harness.clients.values()):
            client.close()
        harness.clients.clear()
    finally:
        harness.app.state.engine.dispose()


@dataclass
class _SqliteEntry:
    db_path: Path
    result: object
    seed: dict
    cookies: dict


@dataclass
class _PgEntry:
    db_name: str
    result: object
    seed: dict
    cookies: dict


class PooledSqliteHarness(Harness):
    """Module-reused SQLite Harness that tracks pristine state for scenario template restoration."""

    def __init__(self, url, seed, pool):
        self._pool = pool
        super().__init__(url, seed)
        self._pristine = True
        self._unit_seed_base_ready = pool.has_base_setup

    @property
    def app(self):
        self._pristine = False
        return self._app

    @app.setter
    def app(self, value):
        self._pristine = False
        self._app = value

    @property
    def settings(self):
        return self._settings

    @settings.setter
    def settings(self, value):
        self._pristine = False
        self._settings = value

    @property
    def clients(self):
        return self._clients

    @clients.setter
    def clients(self, value):
        self._clients = value

    def client(self, role):
        self._pristine = False
        return super().client(role)

    def _reset_to_entry(self, db_path, seed, cookies):
        for role in list(self._clients):
            if role not in cookies:
                self._clients.pop(role).close()
        self._app.state.engine.dispose()
        _backup_sqlite(db_path, self._pool.live_db)
        self.seed = copy.deepcopy(seed)
        _attach_cookies(self, cookies)


class SqliteScenarioPool:
    """Builds immutable SQLite scenario templates once per module and restores them via sqlite3.backup."""

    def __init__(self, work_dir, template_path, base_seed, *, base_setup=None):
        self.work_dir = Path(work_dir)
        self.base_db = self.work_dir / "base.db"
        self.live_db = self.work_dir / "live.db"
        self.has_base_setup = base_setup is not None
        _backup_sqlite(template_path, self.base_db)
        self.base_seed = copy.deepcopy(base_seed)
        self.base_cookies = {}
        if base_setup is not None:
            builder = Harness("sqlite:///" + str(self.base_db), self.base_seed)
            try:
                base_setup(builder)
                self.base_seed = copy.deepcopy(builder.seed)
                self.base_cookies = {r: _snapshot_cookies(c) for r, c in builder.clients.items()}
            finally:
                _close_harness(builder)
        _backup_sqlite(self.base_db, self.live_db)
        self.harness = PooledSqliteHarness("sqlite:///" + str(self.live_db), self.base_seed, self)
        self._entries = {}

    def prepare_test(self):
        self.harness._reset_to_entry(self.base_db, self.base_seed, self.base_cookies)
        self.harness._pristine = True
        self.harness._unit_seed_base_ready = self.has_base_setup
        return self.harness

    def restore(self, key, builder, *, clock_context=None):
        entry = self._entries.get(key)
        if entry is None:
            seed_db = self.work_dir / f"scenario-{len(self._entries)}.db"
            _backup_sqlite(self.base_db, seed_db)
            temp = Harness("sqlite:///" + str(seed_db), self.base_seed)
            try:
                if self.base_cookies:
                    for role, saved_cookies in self.base_cookies.items():
                        client = TestClient(temp.app, base_url=temp.settings.public_origin)
                        client.headers["origin"] = temp.settings.public_origin
                        _apply_cookies(client, saved_cookies)
                        temp.clients[role] = client
                with (clock_context() if clock_context is not None else _null_ctx()):
                    result = builder(temp)
                cookies = {r: _snapshot_cookies(c) for r, c in temp.clients.items()}
                entry = _SqliteEntry(
                    db_path=seed_db,
                    result=copy.deepcopy(result),
                    seed=copy.deepcopy(temp.seed),
                    cookies=cookies,
                )
            finally:
                _close_harness(temp)
            self._entries[key] = entry
        self.harness._reset_to_entry(entry.db_path, entry.seed, entry.cookies)
        self.harness._pristine = False
        return copy.deepcopy(entry.result)

    def close(self):
        try:
            for client in list(self.harness._clients.values()):
                client.close()
            self.harness._clients.clear()
        finally:
            self.harness._app.state.engine.dispose()


class LazyPgHarness(Harness):
    """PostgreSQL Harness that defers CREATE DATABASE until first access or scenario template restore."""

    def __init__(self, pool, stack):
        self._pool = pool
        self._stack = stack
        self._pristine = True
        self._unit_seed_base_ready = pool.has_base_setup
        self._app = None
        self._settings = None
        self._clients = {}
        self.seed = copy.deepcopy(pool.base_seed)

    def _materialize(self, db_name, seed, cookies):
        raw_url = self._stack.enter_context(
            postgres_database(self._pool.worker_url, "rota_test_" + uuid.uuid4().hex, db_name)
        )
        scoped_url = make_url(raw_url).update_query_dict(self._pool.query).render_as_string(hide_password=False)
        inner = Harness(scoped_url, seed)
        self._stack.callback(_close_harness, self)
        self._stack.callback(_close_harness, inner)
        self._app = inner.app
        self._settings = inner.settings
        self._clients = inner.clients
        self.seed = inner.seed
        _attach_cookies(self, cookies)
        self._pristine = False

    def _ensure_blank(self):
        if self._app is None:
            self._materialize(self._pool.base_db_name, self._pool.base_seed, self._pool.base_cookies)

    @property
    def app(self):
        self._ensure_blank()
        self._pristine = False
        return self._app

    @app.setter
    def app(self, value):
        self._ensure_blank()
        self._pristine = False
        self._app = value

    @property
    def settings(self):
        self._ensure_blank()
        return self._settings

    @settings.setter
    def settings(self, value):
        self._ensure_blank()
        self._pristine = False
        self._settings = value

    @property
    def clients(self):
        self._ensure_blank()
        return self._clients

    @clients.setter
    def clients(self, value):
        self._ensure_blank()
        self._pristine = False
        self._clients = value

    def client(self, role):
        self._ensure_blank()
        self._pristine = False
        return super().client(role)

    def restore_scenario(self, key, builder, *, clock_context=None):
        entry = self._pool.ensure(key, builder, clock_context=clock_context)
        self._materialize(entry.db_name, entry.seed, entry.cookies)
        return copy.deepcopy(entry.result)


class PgTemplatePool:
    """Builds immutable PostgreSQL scenario templates once per module and drops all of them on teardown."""

    def __init__(self, worker_url, template_url, base_seed, *, base_setup=None):
        self.worker_url = worker_url
        parsed = make_url(template_url)
        self.query = parsed.query
        self.stack = ExitStack()
        self.has_base_setup = base_setup is not None
        self.base_seed = copy.deepcopy(base_seed)
        self.base_cookies = {}
        self.base_db_name = parsed.database
        if base_setup is not None:
            try:
                base_name = "rota_template_" + uuid.uuid4().hex
                raw_url = self.stack.enter_context(postgres_database(worker_url, base_name, parsed.database))
                scoped_url = make_url(raw_url).update_query_dict(self.query).render_as_string(hide_password=False)
                builder = Harness(scoped_url, self.base_seed)
                try:
                    base_setup(builder)
                    self.base_seed = copy.deepcopy(builder.seed)
                    self.base_cookies = {r: _snapshot_cookies(c) for r, c in builder.clients.items()}
                finally:
                    _close_harness(builder)
                self.base_db_name = base_name
            except BaseException:
                self.stack.close()
                raise
        self._entries = {}

    def ensure(self, key, builder, *, clock_context=None):
        entry = self._entries.get(key)
        if entry is not None:
            return entry
        db_name = "rota_template_" + uuid.uuid4().hex
        raw_url = self.stack.enter_context(postgres_database(self.worker_url, db_name, self.base_db_name))
        scoped_url = make_url(raw_url).update_query_dict(self.query).render_as_string(hide_password=False)
        temp = Harness(scoped_url, self.base_seed)
        try:
            if self.base_cookies:
                for role, saved_cookies in self.base_cookies.items():
                    client = TestClient(temp.app, base_url=temp.settings.public_origin)
                    client.headers["origin"] = temp.settings.public_origin
                    _apply_cookies(client, saved_cookies)
                    temp.clients[role] = client
            with (clock_context() if clock_context is not None else _null_ctx()):
                result = builder(temp)
            cookies = {r: _snapshot_cookies(c) for r, c in temp.clients.items()}
            entry = _PgEntry(
                db_name=db_name,
                result=copy.deepcopy(result),
                seed=copy.deepcopy(temp.seed),
                cookies=cookies,
            )
        finally:
            _close_harness(temp)
        self._entries[key] = entry
        return entry

    @contextmanager
    def test_harness(self):
        with ExitStack() as stack:
            yield LazyPgHarness(self, stack)

    def close(self):
        self.stack.close()


@pytest.fixture(scope="module")
def sqlite_scenario_pool(tmp_path_factory, database_template):
    path, seed = database_template
    pool = SqliteScenarioPool(tmp_path_factory.mktemp("sqlite-scenarios"), path, seed)
    try:
        yield pool
    finally:
        pool.close()


@pytest.fixture
def scenario_h(sqlite_scenario_pool):
    return sqlite_scenario_pool.prepare_test()


@pytest.fixture(scope="module")
def pg_scenario_pool(postgres_worker_url, postgres_template):
    url, seed = postgres_template
    pool = PgTemplatePool(postgres_worker_url, url, seed)
    try:
        yield pool
    finally:
        pool.close()


@pytest.fixture
def scenario_pg(pg_scenario_pool):
    with pg_scenario_pool.test_harness() as harness:
        yield harness


@contextmanager
def _null_ctx():
    yield


def fast_workspace(h, name="Independent acceptance fixture", start="2026-10-04", end="2026-10-11", base=None):
    return h.command(
        "coordinator",
        "workspace.create",
        {"name": name, "starts_on": start, "ends_on": end, "base_publication_id": base},
        hydrate_validation=False,
    )["workspace"]


def fast_shift(h, w, start="2026-10-04T08:00:00+02:00", end="2026-10-04T12:00:00+02:00",
               people=None, service=0, location=0, typ=None, attributes=None):
    people = [h.seed["people"][0]] if people is None else people
    participants = [p if isinstance(p, dict) else {"person_id": p, "start": start, "end": end} for p in people]
    payload = {
        "workspace_id": w["id"],
        "assignment_type_id": typ or h.seed["type"],
        "location_id": h.seed["locations"][location],
        "service_ids": [h.seed["services"][service]],
        "start": start,
        "end": end,
        "participants": participants,
        "attributes": attributes or {},
        "override_reason": "Synthetic assignment for independent validation",
    }
    return h.command("coordinator", "shift.create", payload, revision=w["revision"], hydrate_validation=False)


def fast_publish(h, w):
    reason = {"reason": "Independent test review decision"}
    w = h.command("coordinator", "workspace.submit", reason, w["id"], w["revision"], hydrate_validation=False)["workspace"]
    w = h.command("approver", "workspace.approve", reason, w["id"], w["revision"], hydrate_validation=False)["workspace"]
    return h.command("coordinator", "workspace.publish", reason, w["id"], w["revision"], hydrate_validation=False)


def restore_scenario(h, key, builder, *, clock_context=None):
    """Restore a cached module scenario into a pristine pooled harness, or run builder(h) live."""
    if isinstance(h, PooledSqliteHarness) and h._pristine:
        return h._pool.restore(key, builder, clock_context=clock_context)
    if isinstance(h, LazyPgHarness) and h._pristine:
        return h.restore_scenario(key, builder, clock_context=clock_context)
    return builder(h)
