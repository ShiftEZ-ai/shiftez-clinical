"""Cross-worker compiled-scenario SQLite snapshot cache for golden scenario tests."""
from contextlib import closing, contextmanager
import copy
from functools import partial
import json
import os
from pathlib import Path
import sqlite3

from apps.api.main import create_app
from apps.api.settings import Settings
from apps.worker.main import process_one
from scripts.golden_scenarios import compile_scenario
from tests.conftest import Harness


class GoldenHarness(Harness):
    """Harness initialized directly for CP-SAT golden compilation without a discarded legacy app."""

    def __init__(self, url, seed):
        self.settings = Settings(
            environment="test",
            database_url=url,
            generation_engine="cp_sat",
            rate_commands_per_minute=10_000,
            sqlite_synchronous=os.getenv("ROTA_SQLITE_SYNCHRONOUS")
            or ("OFF" if os.getenv("ROTA_ALLOW_DISPOSABLE_TEST_DB") == "yes" else "FULL"),
        )
        self.app = create_app(self.settings)
        self.seed = copy.deepcopy(seed)
        self.clients = {}


def _backup_sqlite(source_path, destination_path):
    with closing(sqlite3.connect(source_path)) as source, closing(sqlite3.connect(destination_path)) as destination:
        source.backup(destination)


@contextmanager
def _scenario_lock(lock_path):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as handle:
        try:
            import fcntl
        except ImportError:
            fcntl = None
        if fcntl is not None:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def cache_root(tmp_path_factory):
    """Shared directory across pytest-xdist workers in one pytest session."""
    base = tmp_path_factory.getbasetemp()
    shared = base.parent if os.environ.get("PYTEST_XDIST_WORKER") else base
    return shared / "golden-compiled"


@contextmanager
def fresh_golden_harness(tmp_path, database_template):
    """One private CP-SAT Harness copied directly from the migrated base template."""
    template, seed = database_template
    path = Path(tmp_path) / "test.db"
    _backup_sqlite(template, path)
    harness = GoldenHarness("sqlite:///" + str(path), seed)
    try:
        yield harness
    finally:
        for client in harness.clients.values():
            client.close()
        harness.app.state.engine.dispose()


def ensure_compiled_scenario(cache_dir, spec, database_template):
    """Compile a golden scenario once per pytest session and persist its SQLite DB, receipt, and seed atomically."""
    scenario_id = spec["id"]
    cache_dir = Path(cache_dir)
    db_path = cache_dir / f"{scenario_id}.db"
    meta_path = cache_dir / f"{scenario_id}.json"

    if db_path.is_file() and meta_path.is_file():
        cached = json.loads(meta_path.read_text(encoding="utf-8"))
        return db_path, cached["compiled"], cached["seed"]

    with _scenario_lock(cache_dir / f"{scenario_id}.lock"):
        if db_path.is_file() and meta_path.is_file():
            cached = json.loads(meta_path.read_text(encoding="utf-8"))
            return db_path, cached["compiled"], cached["seed"]

        pid = os.getpid()
        build_dir = cache_dir / f".build-{scenario_id}-{pid}"
        build_dir.mkdir(parents=True, exist_ok=True)
        work_db = build_dir / "work.db"
        db_tmp = cache_dir / f".{scenario_id}.{pid}.db.tmp"
        meta_tmp = cache_dir / f".{scenario_id}.{pid}.json.tmp"
        template, seed = database_template
        _backup_sqlite(template, work_db)
        harness = GoldenHarness("sqlite:///" + str(work_db), seed)
        try:
            compiled = compile_scenario(
                partial(harness.command, hydrate_validation=False),
                spec,
                read=harness.get,
                committed=harness.committed,
                work=lambda: process_one(harness.app.state.engine, solver_workers=1),
            )
            for client in harness.clients.values():
                client.close()
            harness.clients.clear()
            harness.app.state.engine.dispose()
            _backup_sqlite(work_db, db_tmp)
            meta_tmp.write_text(json.dumps({"compiled": compiled, "seed": seed}), encoding="utf-8")
            os.replace(db_tmp, db_path)
            os.replace(meta_tmp, meta_path)
            return db_path, compiled, seed
        finally:
            for client in harness.clients.values():
                client.close()
            harness.app.state.engine.dispose()
            for leftover in (db_tmp, meta_tmp, work_db):
                if leftover.exists():
                    leftover.unlink()
            try:
                build_dir.rmdir()
            except OSError:
                pass


@contextmanager
def compiled_golden_harness(tmp_path_factory, database_template, spec):
    """Restore a private SQLite copy of the compiled golden scenario and yield (harness, compiled_receipt)."""
    db_path, compiled, seed = ensure_compiled_scenario(cache_root(tmp_path_factory), spec, database_template)
    work_dir = tmp_path_factory.mktemp("golden-" + spec["id"])
    private_db = work_dir / "test.db"
    _backup_sqlite(db_path, private_db)
    harness = GoldenHarness("sqlite:///" + str(private_db), seed)
    try:
        yield harness, copy.deepcopy(compiled)
    finally:
        for client in harness.clients.values():
            client.close()
        harness.app.state.engine.dispose()
