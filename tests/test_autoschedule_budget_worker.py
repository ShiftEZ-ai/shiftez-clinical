"""Saved preparation and incumbent hints belong to the durable job, not a worker process."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from dataclasses import replace
from copy import deepcopy
import threading
import gc
from types import SimpleNamespace
from weakref import ref

import pytest
from ortools.sat.python import cp_model
from sqlalchemy import event, select

from apps.api import models as m
from apps.api.db import DatabaseWriteTimeout, make_engine, retry_write, transaction
from apps.worker import main as worker
from packages.domain import cp_sat, solver_control
from packages.domain.input_manifest import digest
from packages.domain.solver_control import SolverControl
from packages.domain.solver_rules import COMPILER_VERSION
from packages.domain.time import aware
from packages.domain.worker_contract import JOB_LEASE_SECONDS
from packages.domain.solver_resume import compress_state, decompress_state
from tests.test_autoschedule_budget_api import budget_h, start
from tests.test_generation_stop_grace import stop_clock  # noqa: F401


def generation_job(h):
    workspace = h.workspace()
    job = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation'},
                    revision=workspace['revision'])['job']
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Job, job['id'])
        row.input_snapshot = {**row.input_snapshot, 'generation_engine': 'cp_sat', 'compiler_version': COMPILER_VERSION}
        row.search_control = {'minutes': 5, 'stop': False}
    return job['id']


def unscoped_generation_job(h):
    job_id = generation_job(h)
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Job, job_id)
        row.input_snapshot = {key: value for key, value in row.input_snapshot.items()
                              if key not in {'generation_scope', 'generation_scope_source'}}
    return job_id


def expire(db, job_id, *, exhausted=False):
    row = db.get(m.Job, job_id)
    row.heartbeat_at = m.now() - timedelta(seconds=JOB_LEASE_SECONDS + 1)
    if exhausted:
        row.attempts = 3


def saved_state(row):
    state = decompress_state(row.resume_state)
    return {**state, **(row.resume_checkpoint or {})} if state is not None else None


@pytest.mark.parametrize('solver_workers,expected', [(8, 2), (1, 1)])
def test_native_generation_caps_cp_sat_workers(budget_h, monkeypatch, solver_workers, expected):
    h = budget_h
    workspace = h.shift(h.workspace(), people=[])['workspace']
    job_id = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation'},
                       revision=workspace['revision'])['job']['id']
    settings = replace(h.settings, worker_interactive_slots=2, worker_long_solve_slots=2, worker_cpu_cap=7)
    engine = h.app.state.engine.execution_options(rota_write_settings=settings)
    solve = cp_model.CpSolver.solve
    worker_counts = []

    def observe(solver, model, *args, **kwargs):
        worker_counts.append(solver.parameters.num_workers)
        return solve(solver, model, *args, **kwargs)

    monkeypatch.setattr(cp_model.CpSolver, 'solve', observe)
    assert worker.process_one(engine, solver_workers=solver_workers)
    with transaction(engine) as db:
        assert db.get(m.Job, job_id).status == 'succeeded'
    assert worker_counts and max(worker_counts) == expected


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_late_worker_checkpoint_preserves_cancelled_run_for_continue(budget_h, monkeypatch):
    h = budget_h
    workspace = h.shift(h.workspace(), people=[])['workspace']
    job_id = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation'},
                       revision=workspace['revision'])['job']['id']
    engine = h.app.state.engine
    state = {'key': 'saved-checkpoint', 'model': 'synthetic model', 'hint': [1]}
    stopped = []

    def solving(snapshot, *, checkpoint, cancelled, **kwargs):
        checkpoint(state)
        # The API commits the cancellation in its own session before the worker opens its next write.
        job = h.command('coordinator', 'job.cancel', {'reason': 'Cancel this attempt'}, job_id)['job']
        assert job['status'] == 'cancelled'
        with transaction(engine) as db:
            assert saved_state(db.get(m.Job, job_id)) == state
        checkpoint({**state, 'hint': [0]})
        stopped.append(cancelled())
        return {'status': 'cancelled', 'additions': [], 'removals': []}

    monkeypatch.setattr(cp_sat, 'generate', solving)
    assert h.process_jobs()
    assert stopped == [True]

    continued = h.command('coordinator', 'job.continue', {'reason': 'Continue the saved checkpoint'}, job_id)['job']
    assert continued['status'] == 'queued'
    with transaction(engine) as db:
        assert saved_state(db.get(m.Job, continued['id'])) == state


@pytest.mark.parametrize('recovery', ['expired', 'owned'])
def test_checkpoint_survives_worker_restart_and_is_passed_to_the_recovered_attempt(h, monkeypatch, recovery):
    job_id = generation_job(h)
    engine = h.app.state.engine
    state = {'key': 'synthetic-input', 'model': 'synthetic-model', 'prepared': {'data': []}, 'hint': [0, 1]}

    def interrupted(snapshot, *, checkpoint, resume_state, **kwargs):
        assert resume_state is None
        checkpoint(state)
        with transaction(engine) as db:
            assert saved_state(db.get(m.Job, job_id)) == state
        raise SystemExit('Simulated worker death after durable checkpoint')

    monkeypatch.setattr(cp_sat, 'generate', interrupted)
    with pytest.raises(SystemExit, match='Simulated worker death'):
        worker.process_one(engine, settings=replace(h.settings, generation_engine='cp_sat'))
    if recovery == 'expired':
        retry_write(engine, lambda db: expire(db, job_id))
    restarted = make_engine(h.settings.database_url)

    def resumed(snapshot, *, resume_state, checkpoint, search_control, **kwargs):
        assert resume_state['encoding'] == 'gzip' and 'model' not in resume_state
        assert decompress_state(resume_state) == {**state, 'provisional': True}
        assert search_control() == {'minutes': 5, 'stop': False}
        checkpoint({'key': state['key'], 'hint': state['hint']})
        return {'status': 'needs_more_time', 'additions': [], 'removals': []}

    monkeypatch.setattr(cp_sat, 'generate', resumed)
    try:
        assert worker.process_one(restarted, recover_owned=recovery == 'owned')
        with transaction(restarted) as db:
            row = db.get(m.Job, job_id)
            assert row.status == 'succeeded' and row.attempts == 2
            assert row.result['status'] == 'needs_more_time'
            assert saved_state(row) == state
    finally:
        restarted.dispose()


def test_running_search_observes_added_time_and_stop_from_heartbeat(h, monkeypatch):
    job_id = generation_job(h)
    engine = h.app.state.engine
    renewed = threading.Condition()
    monkeypatch.setattr(worker, 'GENERATION_HEARTBEAT_SECONDS', .01)
    def heartbeat(*args, **kwargs):
        with renewed:
            renewed.notify_all()
    monkeypatch.setattr(worker, 'heartbeat', heartbeat)

    def solving(snapshot, *, search_control, cancelled, **kwargs):
        assert search_control() == {'minutes': 5, 'stop': False}
        with transaction(engine, write=True) as db:
            db.get(m.Job, job_id).search_control = {'minutes': 10, 'stop': False}
        with renewed:
            assert renewed.wait_for(lambda: search_control() == {'minutes': 10, 'stop': False}, 5), 'Worker did not poll the updated search deadline'
        with transaction(engine, write=True) as db:
            db.get(m.Job, job_id).search_control = {'minutes': 10, 'stop': True}
        with renewed:
            assert renewed.wait_for(lambda: search_control() == {'minutes': 10, 'stop': True}, 5), 'Worker did not poll Stop and keep best'
        assert not cancelled(), 'Keep-best is a solver stop, not job cancellation'
        return {'status': 'candidate_feasible', 'additions': [], 'removals': []}

    monkeypatch.setattr(cp_sat, 'generate', solving)
    assert worker.process_one(engine, settings=replace(h.settings, generation_engine='cp_sat'))
    with transaction(engine) as db:
        assert db.get(m.Job, job_id).result['status'] == 'candidate_feasible'


@pytest.mark.parametrize('h', [pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('extension_first', [True, False])
def test_add_time_and_exhaustion_share_the_job_lock(budget_h, monkeypatch, extension_first):
    assert_add_time_exhaustion_order(budget_h, monkeypatch, extension_first, 'first_candidate')


@pytest.mark.parametrize('h', [pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('extension_first', [True, False])
@pytest.mark.parametrize('exit_path', ['feasible', 'unknown', 'short_slice'])
def test_add_time_and_incumbent_exhaustion_share_the_job_lock(budget_h, monkeypatch, extension_first, exit_path):
    assert_add_time_exhaustion_order(budget_h, monkeypatch, extension_first, exit_path)


def assert_add_time_exhaustion_order(budget_h, monkeypatch, extension_first, exit_path):
    h = budget_h
    duty = h.configure('assignment_types', {'name': 'Required cover', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]}})['record']['id']
    workspace = h.shift(h.workspace(), typ=duty, people=[])['workspace']
    job = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation',
        'generation_options': {'search_minutes': 1, 'shortlist_width': 0, 'on_conflict': 'report'}},
        revision=workspace['revision'])['job']
    job_id, engine = job['id'], h.app.state.engine
    assert engine.dialect.name == 'postgresql'
    exhaustion, heartbeat_read, heartbeat_held = threading.Event(), threading.Event(), threading.Event()
    release_search, release_heartbeat, closed = threading.Event(), threading.Event(), threading.Event()
    extended_search, time_stopped = threading.Event(), threading.Event()
    heartbeat_job, close_generation_search = worker.heartbeat_job, worker.close_generation_search
    native = cp_model.CpSolver.solve
    stage, stop_search = solver_control.SolverControl.stage, cp_model.CpSolver.stop_search
    with_incumbent = exit_path != 'first_candidate'
    target_stage = 'improving' if with_incumbent else 'finding'
    time_limited_solver = None
    elapsed, calls = [0.0], []
    clock = SimpleNamespace(monotonic=lambda: elapsed[0], thread_time=solver_control.time.thread_time)

    def record_heartbeat(db, claim, progress):
        alive = heartbeat_job(db, claim, progress)
        if alive and progress.get('stage') == target_stage and exhaustion.is_set() and not heartbeat_read.is_set():
            control = db.get(m.Job, claim['id']).search_control
            assert control['minutes'] == 1
            heartbeat_read.set()
        return alive

    def hold_heartbeat(*args, **kwargs):
        if heartbeat_read.is_set():
            heartbeat_held.set()
            release_heartbeat.wait()

    def record_close(db, claim, progress, extension_after):
        controls = close_generation_search(db, claim, progress, extension_after)
        if not extension_first and controls is not None:
            event.listen(db, 'after_commit', lambda _: closed.set(), once=True)
        return controls

    def hold_search():
        exhaustion.set()
        assert release_search.wait(15), 'The command and exhausted search were not ordered'

    def report_stage(control, name, **details):
        stage(control, name, **details)
        if exit_path == 'short_slice' and name == 'improving' and not exhaustion.is_set():
            hold_search()

    def interrupt(solver):
        if solver is time_limited_solver:
            time_stopped.set()
        stop_search(solver)

    def solve(solver, model, callback):
        nonlocal time_limited_solver
        if with_incumbent:
            if solver.parameters.max_time_in_seconds != float('inf'):
                return native(solver, model, callback)  # Score completion has its own finite budget.
            calls.append(('core' in solver.parameters.subsolvers, solver.parameters.cp_model_presolve))
            call = len(calls)
            if call == 1:
                native(solver, cp_model.CpModel(), None)
                elapsed[0] += 30
                return cp_model.UNKNOWN
            if call == 2:
                elapsed[0] += 29 if exit_path == 'short_slice' else 5
                return native(solver, model, callback)
            if call == 3 and exit_path != 'short_slice':
                native(solver, model if exit_path == 'feasible' else cp_model.CpModel(),
                       callback if exit_path == 'feasible' else None)
                time_limited_solver = solver
                hold_search()
                elapsed[0] += 25
                assert time_stopped.wait(5), 'The watcher did not stop at the cached budget'
                return cp_model.FEASIBLE if exit_path == 'feasible' else cp_model.UNKNOWN
            assert extension_first
            assert model.proto.solution_hint.vars, 'The extended improvement lost its incumbent'
            status = native(solver, model, callback)
            elapsed[0] += 35
            extended_search.set()
            return status

        if len(calls) >= 4:
            return native(solver, model, callback)
        core, presolve = 'core' in solver.parameters.subsolvers, solver.parameters.cp_model_presolve
        calls.append((core, presolve))
        call = len(calls)
        if call <= 3:
            native(solver, cp_model.CpModel(), None)
            if call == 3:
                hold_search()
            elapsed[0] += (30, 5, 25)[call - 1]
            return cp_model.INFEASIBLE if call == 2 else cp_model.UNKNOWN
        assert extension_first
        status = native(solver, model, callback)
        elapsed[0] += 35
        extended_search.set()
        return status

    monkeypatch.setattr(cp_sat, 'time', clock)
    monkeypatch.setattr(solver_control, 'time', clock)
    monkeypatch.setattr(solver_control.SolverControl, 'stage', report_stage)
    monkeypatch.setattr(cp_model.CpSolver, 'solve', solve)
    monkeypatch.setattr(cp_model.CpSolver, 'stop_search', interrupt)
    monkeypatch.setattr(worker, 'GENERATION_HEARTBEAT_SECONDS', .01)
    monkeypatch.setattr(worker, 'heartbeat', hold_heartbeat)
    monkeypatch.setattr(worker, 'heartbeat_job', record_heartbeat)
    monkeypatch.setattr(worker, 'close_generation_search', record_close)

    with ThreadPoolExecutor(max_workers=1) as pool:
        ran = pool.submit(h.process_jobs)
        try:
            assert heartbeat_held.wait(15), 'The next heartbeat did not wait after reading the old allowance'
            if not extension_first:
                release_search.set()
                assert closed.wait(15), 'Exhaustion did not close search under the job lock'
            reply = h.command('coordinator', 'job.add_time', {'minutes': 1, 'reason': 'Allow more search'},
                              job_id, status=200 if extension_first else 409)
            if extension_first:
                assert reply['job']['search_control']['minutes'] == 2
                release_search.set()
                assert extended_search.wait(15), 'The accepted minute was not used with heartbeat delivery held'
            else:
                assert reply['error']['code'] == 'JOB_STATE'
                with transaction(engine) as db:
                    row = db.get(m.Job, job_id)
                    assert row.status == 'running' and row.search_control['minutes'] == 1
        finally:
            release_search.set()
            release_heartbeat.set()
        assert ran.result(timeout=15)

    initial_calls = [(True, True), (False, True)]
    if exit_path != 'short_slice':
        initial_calls.append((False, False))
    assert calls == ([*initial_calls, (False, not with_incumbent)] if extension_first else initial_calls)
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded' and row.attempts == 1
        result = row.result
        charged = [attempt['seconds'] for attempt in result['phase_timings']['strict_probe_attempts']]
        if with_incumbent:
            assert charged == [30, 29 if exit_path == 'short_slice' else 5]
        else:
            assert charged == ([30, 30, 35] if extension_first else [30, 30])
        spent = (59 if exit_path == 'short_slice' else 60) + (35 if extension_first else 0)
        assert row.search_control['spent_seconds'] == result['search_elapsed_seconds'] == spent
        assert result['time_limit_seconds'] == (120 if extension_first else 60)
        assert 'conflict' not in result
        if extension_first or with_incumbent:
            assert result['status'] == 'candidate_feasible' and result['validation']['valid']
            assert len(result['additions']) == 1
            if not extension_first:
                weighted = next(row for row in result['objectives'] if row['name'] == 'weighted')
                expected = {'feasible': 'FEASIBLE', 'unknown': 'UNKNOWN', 'short_slice': 'NOT_RUN'}
                assert weighted['search_status'] == expected[exit_path]
        else:
            assert result['status'] == 'needs_more_time' and result['solver_status'] == 'UNKNOWN'
            assert result['additions'] == result['removals'] == []
        assert len(list(db.scalars(select(m.AuditEvent.id).where(
            m.AuditEvent.action == 'job.add_time', m.AuditEvent.target_id == job_id)))) == int(extension_first)


def test_search_close_write_timeout_keeps_the_job_result(h, monkeypatch, caplog):
    _assert_search_close_write_timeout_keeps_job_result(h, monkeypatch, caplog, extend=False)


def test_search_close_write_timeout_keeps_the_job_result_after_extension(h, monkeypatch, caplog):
    _assert_search_close_write_timeout_keeps_job_result(h, monkeypatch, caplog, extend=True)


def _assert_search_close_write_timeout_keeps_job_result(h, monkeypatch, caplog, *, extend):
    job_id = unscoped_generation_job(h)
    write = worker.retry_write
    close = worker.close_generation_search
    write_options = threading.local()
    serialized_close = []

    def record_write(engine, operation, *args, **kwargs):
        write_options.serialize = kwargs.get('serialize', True)
        try:
            return write(engine, operation, *args, **kwargs)
        except DatabaseWriteTimeout:
            if extend and serialized_close == [False]:
                reply = h.command('coordinator', 'job.add_time', {'minutes': 1, 'reason': 'Allow more search'}, job_id)
                assert reply['job']['search_control']['minutes'] == 6
            raise

    def time_out(db, claim, progress, extension_after):
        serialized_close.append(write_options.serialize)
        if len(serialized_close) == 1:
            raise DatabaseWriteTimeout()
        return close(db, claim, progress, extension_after)

    def solve(snapshot, *, close_search, search_control, **kwargs):
        close_search(300, 300)
        assert search_control()['minutes'] == (6 if extend else 5)
        if extend:
            close_search(360, 360)
        return {'status': 'needs_more_time', 'additions': [], 'removals': []}

    monkeypatch.setattr(worker, 'retry_write', record_write)
    monkeypatch.setattr(worker, 'close_generation_search', time_out)
    monkeypatch.setattr(cp_sat, 'generate', solve)
    engine = h.app.state.engine
    assert worker.process_one(engine, settings=replace(h.settings, generation_engine='cp_sat'))
    assert serialized_close == [False] * (3 if extend else 2)
    assert 'job_search_close_deferred' in caplog.text
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded' and row.result['status'] == 'needs_more_time'
        assert row.search_control['spent_seconds'] == (360 if extend else 300)


def test_search_close_with_expired_lease_leaves_added_time_for_recovery(h, monkeypatch):
    job_id = unscoped_generation_job(h)
    engine = h.app.state.engine
    settings = replace(h.settings, generation_engine='cp_sat')
    write, close = worker.retry_write, worker.close_generation_search
    time = worker.time
    offset, returned, timed_out = [0], [], []

    def record_write(engine, operation, *args, **kwargs):
        try:
            return write(engine, operation, *args, **kwargs)
        except DatabaseWriteTimeout:
            reply = h.command('coordinator', 'job.add_time', {'minutes': 1, 'reason': 'Allow more search'}, job_id)
            assert reply['job']['search_control']['minutes'] == 6
            offset[0] += JOB_LEASE_SECONDS
            raise

    def time_out(db, claim, progress, extension_after):
        timed_out.append(True)
        raise DatabaseWriteTimeout()

    def interrupted(snapshot, *, progress, close_search, **kwargs):
        progress({'stage': 'finding', 'search_elapsed_seconds': 300})
        close_search(300, 300)
        returned.append(True)
        return {'status': 'needs_more_time', 'additions': [], 'removals': []}

    def resume(snapshot, *, close_search, search_control, **kwargs):
        assert search_control()['minutes'] == 6
        close_search(360, 360)
        return {'status': 'needs_more_time', 'additions': [], 'removals': []}

    monkeypatch.setattr(worker, 'time', SimpleNamespace(monotonic=lambda: time.monotonic() + offset[0]))
    monkeypatch.setattr(worker, 'retry_write', record_write)
    monkeypatch.setattr(worker, 'close_generation_search', time_out)
    monkeypatch.setattr(cp_sat, 'generate', interrupted)
    assert worker.process_one(engine, settings=settings)
    assert timed_out == [True] and returned == []
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'running' and row.result is None and row.search_control['minutes'] == 6

    monkeypatch.setattr(worker, 'time', time)
    monkeypatch.setattr(worker, 'retry_write', write)
    monkeypatch.setattr(worker, 'close_generation_search', close)
    monkeypatch.setattr(cp_sat, 'generate', resume)
    assert worker.process_one(engine, settings=settings, recover_owned=True)
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded' and row.attempts == 2
        assert row.search_control['minutes'] == 6 and row.search_control['spent_seconds'] == 360


@pytest.mark.postgres
def test_heartbeat_commits_a_pending_checkpoint(pg, monkeypatch):
    job_id = unscoped_generation_job(pg)
    engine = pg.app.state.engine
    persisted = threading.Event()
    main_thread = threading.get_ident()
    checkpoint_job = worker.checkpoint_job
    monkeypatch.setattr(worker, 'GENERATION_HEARTBEAT_SECONDS', .01)
    monkeypatch.setattr(worker, 'heartbeat', lambda *args, **kwargs: None)

    def tracked_checkpoint(db, claim, state, **kwargs):
        alive = checkpoint_job(db, claim, state, **kwargs)
        if alive and threading.get_ident() != main_thread and state.get('key') == 'heartbeat-checkpoint':
            event.listen(db, 'after_commit', lambda _: persisted.set(), once=True)
        return alive

    monkeypatch.setattr(worker, 'checkpoint_job', tracked_checkpoint)

    def solving(snapshot, *, checkpoint, **kwargs):
        state = {'key': 'heartbeat-checkpoint', 'hint': [1], 'has_solution': True,
                 'search_elapsed_seconds': 1,
                 'result': {'status': 'candidate_feasible', 'input_fingerprint': snapshot['fingerprint'],
                            'additions': [], 'removals': []}}
        checkpoint(state)
        assert persisted.wait(5), 'Heartbeat did not persist the pending checkpoint'
        with transaction(engine) as db:
            row = db.get(m.Job, job_id)
            assert row.resume_checkpoint['key'] == state['key']
            assert row.resume_checkpoint['hint'] == state['hint']
        return state['result']

    monkeypatch.setattr(cp_sat, 'generate', solving)
    assert worker.process_one(engine, settings=replace(pg.settings, generation_engine='cp_sat'))


@pytest.mark.postgres
def test_checkpoint_and_heartbeat_do_not_invert_postgres_writer_locks(pg, monkeypatch):
    job_id = unscoped_generation_job(pg)
    engine = pg.app.state.engine.execution_options(
        rota_write_settings=replace(pg.settings, command_lock_timeout_ms=100, command_write_budget_ms=1_000))
    assert engine.dialect.name == 'postgresql'
    monkeypatch.setattr(worker, 'GENERATION_HEARTBEAT_SECONDS', .01)
    heartbeat_at_writer = threading.Event()
    checkpoint_waiting = threading.Event()
    checkpoint_returned = threading.Event()
    solver_thread = threading.current_thread()
    committed = []
    errors = []
    retry_write = worker.retry_write

    def require_progress(condition, message):
        if not condition:
            # The worker handles exceptions from the monitor and solver itself.
            errors.append(message)
            raise AssertionError(message)

    class ObservedLock:
        def __init__(self):
            self.lock = threading.Lock()

        def __enter__(self):
            if self.lock.acquire(blocking=False):
                return
            if threading.current_thread() is solver_thread and heartbeat_at_writer.is_set():
                checkpoint_waiting.set()
            require_progress(self.lock.acquire(timeout=5), 'Checkpoint and heartbeat deadlocked on a worker lock')

        def __exit__(self, *exc):
            self.lock.release()

    def tracked_retry_write(*args, context=None, **kwargs):
        phase = (context or {}).get('job_phase')
        first_heartbeat = phase == 'heartbeat' and not heartbeat_at_writer.is_set()
        if first_heartbeat:
            # The worker holds its checkpoint mutex here. Wait for actual contention
            # before starting the PostgreSQL transaction and its write budget.
            heartbeat_at_writer.set()
            require_progress(checkpoint_waiting.wait(5), 'Checkpoint did not wait on the heartbeat mutex')
        if phase == 'checkpoint':
            require_progress('heartbeat' in committed, 'Checkpoint entered the writer before the heartbeat committed')
        try:
            result = retry_write(*args, context=context, **kwargs)
        except DatabaseWriteTimeout:
            errors.append(f'PostgreSQL write timed out in {phase or "an unlabelled write"}')
            raise
        if first_heartbeat or phase == 'checkpoint':
            committed.append(phase)
        return result

    def hold_followup_heartbeat(*args, **kwargs):
        if threading.current_thread() is not solver_thread and heartbeat_at_writer.is_set():
            # A later heartbeat can coalesce the pending checkpoint. Let the
            # solver's own writer exercise the lock order first.
            require_progress(checkpoint_returned.wait(5), 'Solver did not return from the checkpoint callback')

    state = {'key': 'lock-order', 'hint': [1]}

    def solving(snapshot, *, checkpoint, **kwargs):
        try:
            require_progress(heartbeat_at_writer.wait(5), 'Heartbeat did not reach the writer')
            checkpoint(state)
        finally:
            checkpoint_returned.set()
        return {'status': 'needs_more_time', 'additions': [], 'removals': []}

    monkeypatch.setattr(worker, 'threading', SimpleNamespace(
        Lock=ObservedLock, Event=threading.Event, Thread=threading.Thread))
    monkeypatch.setattr(worker, 'heartbeat', hold_followup_heartbeat)
    monkeypatch.setattr(worker, 'retry_write', tracked_retry_write)
    monkeypatch.setattr(cp_sat, 'generate', solving)
    assert worker.process_one(engine, settings=replace(pg.settings, generation_engine='cp_sat'))
    assert not errors
    assert committed == ['heartbeat', 'checkpoint']
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded', row.error_code
        assert saved_state(row) == state


@pytest.mark.parametrize('lost_ownership', ['new_attempt', 'cancelled', 'access_revoked'])
def test_checkpoint_rejects_a_worker_that_no_longer_owns_an_authorised_attempt(h, lost_ownership):
    job_id = generation_job(h)
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    state = {'key': 'synthetic-key', 'prepared': 'kept', 'hint': [1]}
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state))
    with transaction(engine, write=True) as db:
        row = db.get(m.Job, job_id)
        if lost_ownership == 'new_attempt':
            row.attempts += 1
        elif lost_ownership == 'cancelled':
            row.status = 'cancelled'
        else:
            db.get(m.Identity, row.requested_by).disabled = True
    assert not retry_write(engine, lambda db: worker.checkpoint_job(db, claim, {'hint': [0]}))
    with transaction(engine) as db:
        assert saved_state(db.get(m.Job, job_id)) == (None if lost_ownership == 'access_revoked' else state)


@pytest.mark.parametrize('has_checkpoint', [True, False])
def test_exhausted_worker_recovery_keeps_saved_work_as_a_resumable_result(h, has_checkpoint):
    job_id = generation_job(h)
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    state = {'key': 'synthetic-key', 'prepared': 'kept', 'hint': [1]} if has_checkpoint else None
    if has_checkpoint:
        assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state))
    retry_write(engine, lambda db: expire(db, job_id, exhausted=True))
    assert retry_write(engine, worker.claim_job) is None
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'failed' and row.error_code == 'WORKER_LEASE_EXPIRED'
        assert row.result is None and row.completed_at is not None
        # The saved work stays resumable through Continue.
        assert saved_state(row) == state
    assert not retry_write(engine, lambda db: worker.checkpoint_job(db, claim, {'hint': [0]}))


def test_injected_scheduler_keeps_its_existing_signature(h):
    generation_job(h)

    def scheduler(snapshot, *, progress, cancelled):
        return {'status': 'candidate_feasible', 'additions': [], 'removals': []}

    assert worker.process_one(h.app.state.engine, scheduler=scheduler)


@pytest.mark.parametrize('exhausted', [False, True])
def test_recovery_returns_the_already_validated_proposal_without_another_search_attempt(h, exhausted):
    job_id = generation_job(h)
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    proposal = {'status': 'candidate_feasible', 'input_fingerprint': claim['input']['fingerprint'],
                'algorithm_version': COMPILER_VERSION, 'additions': [{'shift_id': 'synthetic'}],
                'removals': [], 'phase_timings': {'preparation_seconds': 12, 'search_seconds': 5}}
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim,
        {'key': worker.generation_preparation_key(claim['input']), 'prepared': 'kept', 'hint': [1], 'result': proposal}))
    retry_write(engine, lambda db: expire(db, job_id, exhausted=exhausted))
    assert retry_write(engine, worker.claim_job) is None
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.result == proposal and row.status == 'succeeded'
        assert row.attempts == (3 if exhausted else 1)
        assert row.resume_state is None and row.resume_checkpoint is None


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_delayed_raw_heartbeat_cannot_downgrade_validated_lease_recovery(budget_h, monkeypatch, stop_clock):
    h = budget_h
    workspace = h.shift(h.workspace(), people=[])['workspace']
    job_id = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation'},
                       revision=workspace['revision'])['job']['id']
    engine = h.app.state.engine
    owner = threading.get_ident()
    raw_ready, captured, canonical_written, heartbeat_done, reclaimed = (threading.Event() for _ in range(5))
    raw_writes, canonical = [], []
    generate = cp_sat.generate
    checkpoint_job = worker.checkpoint_job
    persist = worker.persist_generation_candidate

    def background_heartbeat(*args, **kwargs):
        if threading.get_ident() != owner:
            assert raw_ready.wait(5)
            if captured.is_set():
                assert reclaimed.wait(5)

    def delayed_write(engine, operation, *args, **kwargs):
        if (threading.get_ident() != owner and engine.get_execution_options().get('rota_defer_busy_writer')
                and not captured.is_set()):
            # The heartbeat has taken its snapshot but has not acquired the database writer lock.
            captured.set()
            assert canonical_written.wait(5)
            result = retry_write(engine, operation, *args, **kwargs)
            heartbeat_done.set()
            return result
        return retry_write(engine, operation, *args, **kwargs)

    def observe_write(db, claim, state, **kwargs):
        saved = state.get('result') or {}
        if threading.get_ident() != owner and saved.get('checkpointed'):
            raw_writes.append(saved)
        return checkpoint_job(db, claim, state, **kwargs)

    def run(snapshot, *, checkpoint, **kwargs):
        def publish(state):
            checkpoint(state)
            if (state.get('result') or {}).get('checkpointed') and not raw_ready.is_set():
                raw_ready.set()
                assert captured.wait(5)

        return generate(snapshot, 3, deterministic=True, checkpoint=publish, **kwargs)

    def persist_and_reclaim(engine, claim, result, **kwargs):
        assert result['solver_status'] in {'FEASIBLE', 'OPTIMAL'} and result['additions']
        assert result['validation']['valid'] and result['score'] is not None
        assert persist(engine, claim, result, **kwargs)
        canonical.append({key: result[key] for key in (
            'solver_status', 'score', 'validation', 'additions', 'removals', 'search_elapsed_seconds')})
        canonical_written.set()
        try:
            assert heartbeat_done.wait(5)
            retry_write(engine, lambda db: expire(db, job_id))
            assert worker.claim_pending(engine) is None
        finally:
            reclaimed.set()

    monkeypatch.setattr(worker, 'GENERATION_HEARTBEAT_SECONDS', .01)
    monkeypatch.setattr(worker, 'heartbeat', background_heartbeat)
    monkeypatch.setattr(worker, 'retry_write', delayed_write)
    monkeypatch.setattr(worker, 'checkpoint_job', observe_write)
    monkeypatch.setattr(worker, 'persist_generation_candidate', persist_and_reclaim)
    monkeypatch.setattr(cp_sat, 'generate', run)
    assert worker.process_one(engine)
    assert len(raw_writes) == len(canonical) == 1 and 'validation' not in raw_writes[0]
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded' and row.attempts == 1 and row.error_code is None
        assert not row.result.get('checkpointed') and row.resume_state is None and row.resume_checkpoint is None
        assert {key: row.result[key] for key in canonical[0]} == canonical[0]
    public = h.get('coordinator', f'/api/jobs/{job_id}/status')['job']
    assert public['outcome'] == 'complete' and public['solver_status'] == canonical[0]['solver_status']


@pytest.mark.parametrize('invalid', ['fingerprint', 'permission'])
def test_first_recovery_does_not_return_an_unmatched_or_unauthorised_saved_proposal(h, invalid):
    job_id = generation_job(h)
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    proposal = {'status': 'candidate_feasible', 'input_fingerprint': (
        'another-input' if invalid == 'fingerprint' else claim['input']['fingerprint'])}
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim,
        {'key': worker.generation_preparation_key(claim['input']), 'prepared': 'kept', 'hint': [1], 'result': proposal}))
    with transaction(engine, write=True) as db:
        expire(db, job_id)
        if invalid == 'permission':
            db.get(m.Identity, claim['requested_by']).disabled = True
    next_attempt = retry_write(engine, worker.claim_job)
    assert bool(next_attempt) == (invalid == 'fingerprint')
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.result is None
        assert row.status == ('running' if invalid == 'fingerprint' else 'failed')
        if invalid == 'permission':
            assert row.error_code == 'ACCESS_REVOKED'


@pytest.mark.parametrize('recovery', ['heartbeat', 'finish'])
def test_temporary_checkpoint_contention_keeps_solving_and_persists_pending_best(h, monkeypatch, recovery):
    job_id = generation_job(h)
    engine = h.app.state.engine
    persisted = threading.Event()
    checkpoint_job = worker.checkpoint_job
    writes = []
    state = {'key': 'synthetic-key', 'model': 'data', 'prepared': 'kept', 'hint': [1]}

    def busy_once(db, claim, saved, **kwargs):
        assert 'model' not in saved and 'prepared' not in saved
        writes.append(saved)
        if len(writes) == 1:
            raise DatabaseWriteTimeout()
        alive = checkpoint_job(db, claim, saved, **kwargs)
        if alive:
            event.listen(db, 'after_commit', lambda _: persisted.set(), once=True)
        return alive

    monkeypatch.setattr(worker, 'checkpoint_job', busy_once)
    if recovery == 'heartbeat':
        monkeypatch.setattr(worker, 'GENERATION_HEARTBEAT_SECONDS', .01)

    def solving(snapshot, *, checkpoint, cancelled, **kwargs):
        checkpoint(state)
        assert not cancelled(), 'Temporary checkpoint contention cancelled a useful search'
        if recovery == 'heartbeat':
            assert persisted.wait(5), 'Heartbeat did not retry the pending best solution'
        return {'status': 'needs_more_time', 'additions': [], 'removals': []}

    monkeypatch.setattr(cp_sat, 'generate', solving)
    assert worker.process_one(engine, settings=replace(h.settings, generation_engine='cp_sat'))
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded' and row.error_code is None
        assert saved_state(row) == state
    assert len(writes) == 2 and all(saved == {'key': state['key'], 'hint': state['hint']} for saved in writes)


def test_incumbent_checkpoint_does_not_read_or_rewrite_immutable_preparation(h):
    job_id = generation_job(h)
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    state = {'key': 'synthetic-key', 'model': 'large immutable model', 'prepared': {'data': [1, 2]},
             'hint': [0], 'has_solution': True}
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state))
    statements = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.lower())

    event.listen(engine, 'before_cursor_execute', capture)
    improved = {**state, 'hint': [1]}
    try:
        assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, improved))
    finally:
        event.remove(engine, 'before_cursor_execute', capture)
    updates = [statement for statement in statements if statement.startswith('update jobs')]
    assert updates and all('resume_checkpoint' in statement and 'resume_state' not in statement for statement in updates)
    assert not any('resume_state' in statement or 'input_snapshot' in statement for statement in statements)
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.resume_state['encoding'] == 'gzip'
        assert decompress_state(row.resume_state) == {key: state[key] for key in ('key', 'model', 'prepared')}
        assert saved_state(row) == improved


def test_changed_preparation_key_replaces_model_and_checkpoint_together(h):
    job_id = generation_job(h)
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    first = {'key': 'old-key', 'model': 'old-model', 'prepared': {}, 'hint': [0]}
    replacement = {'key': 'new-key', 'model': 'new-model', 'prepared': {'data': 1}, 'hint': [1]}
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, first))
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, replacement))
    with transaction(engine) as db:
        assert saved_state(db.get(m.Job, job_id)) == replacement


def test_native_worker_compresses_preparation_once_outside_write_transactions(h, monkeypatch):
    from packages.domain import solver_resume
    job_id = generation_job(h)
    engine = h.app.state.engine
    local = threading.local()
    writes = worker.retry_write
    compress = solver_resume.compress_state
    checkpoint_job = worker.checkpoint_job
    calls = []

    def tracked_write(engine, operation, *args, **kwargs):
        local.writing = True
        try:
            return writes(engine, operation, *args, **kwargs)
        finally:
            local.writing = False

    def compressed(state):
        assert not getattr(local, 'writing', False)
        calls.append(state['key'])
        return compress(state)

    def checked_checkpoint(db, claim, state, **kwargs):
        assert 'model' not in state and 'prepared' not in state
        return checkpoint_job(db, claim, state, **kwargs)

    def solving(snapshot, *, checkpoint, **kwargs):
        state = {'key': 'compressed-once', 'model': 'x' * 200_000, 'prepared': {'data': [1, 2]}, 'hint': []}
        checkpoint(state)
        checkpoint({'key': state['key'], 'hint': [1], 'search_elapsed_seconds': 2})
        return {'status': 'needs_more_time', 'additions': [], 'removals': []}

    monkeypatch.setattr(worker, 'retry_write', tracked_write)
    monkeypatch.setattr(worker, 'checkpoint_job', checked_checkpoint)
    monkeypatch.setattr(solver_resume, 'compress_state', compressed)
    monkeypatch.setattr(cp_sat, 'generate', solving)
    assert worker.process_one(engine, settings=replace(h.settings, generation_engine='cp_sat'))
    assert calls == ['compressed-once']
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert len(row.resume_state['data']) < 5000
        assert saved_state(row)['hint'] == [1]
        assert saved_state(row)['model'] == 'x' * 200_000


def test_completed_proposal_clears_private_resume_state_atomically(h):
    job_id = generation_job(h)
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    proposal = {'status': 'candidate_feasible', 'input_fingerprint': claim['input']['fingerprint'], 'additions': [], 'removals': []}
    state = {'key': 'prepared', 'model': 'data', 'prepared': {}, 'hint': [1], 'result': proposal}
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state))
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'running' and row.result == proposal and row.resume_state is not None
        assert 'result' not in row.resume_checkpoint
    assert retry_write(engine, lambda db: worker.finish_job(db, claim, proposal, None))
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded' and row.result == proposal
        assert row.resume_state is None and row.resume_checkpoint is None


def test_finish_keeps_new_result_when_prior_result_is_not_checkpointed(h):
    job_id = generation_job(h)
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    prior = {'status': 'candidate_feasible', 'input_fingerprint': claim['input']['fingerprint'],
             'additions': [], 'removals': []}
    with transaction(engine, write=True) as db:
        db.get(m.Job, job_id).result = prior
    new = {'status': 'requirements_conflict'}
    assert retry_write(engine, lambda db: worker.finish_job(db, claim, new, None))
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.result == new


def native_checkpoint(snapshot):
    states = []

    def capture(state):
        if 'model' in state or (state.get('result') or {}).get('checkpointed'):
            states.append(deepcopy(state))

    assert cp_sat.generate(snapshot, 3, deterministic=True, checkpoint=capture)['validation']['valid']
    return {**states[0], **states[-1]}


@pytest.mark.parametrize('checkpoint,solver_status,condition', [
    pytest.param('empty', 'FEASIBLE', 'current', id='empty'),
    pytest.param('invalid', 'FEASIBLE', 'current', id='invalid'),
    pytest.param('missing-removal', 'FEASIBLE', 'current', id='missing-removal'),
    pytest.param('missing-shift', 'FEASIBLE', 'current', id='missing-shift'),
    pytest.param('unchanged', 'FEASIBLE', 'current', id='unchanged'),
    pytest.param('valid', 'FEASIBLE', 'current', id='valid'),
    pytest.param('valid', 'OPTIMAL', 'current', id='valid-terminal-optimal'),
    pytest.param('valid', 'INFEASIBLE', 'current', id='valid-terminal-infeasible'),
    pytest.param('valid', None, 'current', id='valid-no-terminal-status'),
    pytest.param('none', 'FEASIBLE', 'expired', id='expired-no-checkpoint'),
    pytest.param('empty', 'FEASIBLE', 'expired', id='expired-empty'),
    pytest.param('invalid', 'FEASIBLE', 'expired', id='expired-invalid'),
    pytest.param('valid', 'FEASIBLE', 'expired', id='expired-valid'),
    pytest.param('valid', 'FEASIBLE', 'submitted', id='submitted'),
    pytest.param('valid', 'FEASIBLE', 'superseded', id='superseded'),
])
def test_finish_preserves_translation_error_without_a_populated_valid_checkpoint(
        budget_h, checkpoint, solver_status, condition):
    h = budget_h
    duty_type = h.configure('assignment_types', {'name': 'Checkpoint duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]}})['record']['id']
    person = h.seed['people'][0]
    booked = [person] if checkpoint in {'empty', 'missing-removal', 'missing-shift', 'unchanged'} else []
    workspace = h.shift(h.workspace(), typ=duty_type, people=booked)['workspace']
    job_id = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation'},
                       revision=workspace['revision'])['job']['id']
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    assert claim and claim['id'] == job_id
    worker.prepare_deferred_generation(engine, claim, h.settings)
    [duty] = claim['input']['shifts']
    if checkpoint != 'none':
        state = native_checkpoint(claim['input'])
        saved = {**state['result']}
        additions = saved['additions']
        removals = saved['removals']
        assert bool(additions) == (not booked) and not removals
        if checkpoint == 'invalid':
            [addition] = additions
            saved['additions'] = [{**addition, 'participant': {**addition['participant'],
                'end': (datetime.fromisoformat(duty['start']) + timedelta(hours=1)).isoformat()}}]
        elif checkpoint == 'missing-removal':
            saved['removals'] = [{'shift_id': duty['id'], 'assignment_id': 'absent', 'person_id': person}]
        elif checkpoint == 'missing-shift':
            saved['additions'] = [{'shift_id': 'absent', 'participant': duty['participants'][0]}]
        elif checkpoint == 'unchanged':
            original = duty['participants'][0]
            saved['additions'] = [{'shift_id': duty['id'], 'participant': original}]
            saved['removals'] = [{'shift_id': duty['id'], 'assignment_id': original['id'], 'person_id': person}]
        assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, {**state, 'result': saved}))
    stale = condition in {'submitted', 'superseded'}
    if condition != 'current':
        with transaction(engine, write=True) as db:
            row = db.get(m.Job, job_id)
            if condition == 'expired':
                row.created_at -= timedelta(days=h.settings.generation_resume_days + 1)
            elif condition == 'submitted':
                db.get(m.Workspace, row.workspace_id).status = 'submitted'
            else:
                db.add(m.Job(kind='generation', department_id=row.department_id, workspace_id=row.workspace_id,
                    requested_by=row.requested_by, input_fingerprint=row.input_fingerprint,
                    status='succeeded', input_snapshot=row.input_snapshot,
                    created_at=row.created_at + timedelta(microseconds=1)))
    error = {'status': 'translation_error', 'optimality_proven': False, 'additions': [], 'removals': []}
    if solver_status is not None:
        error['solver_status'] = solver_status
    with transaction(engine) as db:
        spent = (db.get(m.Job, job_id).search_control or {}).get('spent_seconds', 0)
    expected_error = {**error, 'search_elapsed_seconds': spent} if spent else error
    prepared = worker.prepare_generation_finish(engine, claim, error, None, progress=None, error_detail=None)
    assert retry_write(engine, lambda db: worker.finish_job(db, {**claim, '_generation_finish': prepared}, error, None))
    recovered = checkpoint == 'valid' and not stale
    resumable = recovered and condition == 'current'
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        result = row.result
        if recovered:
            assert '_checkpoint_recovery' not in result
            assert result['status'] == 'candidate_feasible' and result['validation']['valid']
            assert result['additions'] == additions
            assert result['checkpointed'] and not result['optimality_proven']
            assert bool(result.get('resume_available')) is resumable
            if resumable:
                assert row.resume_state and row.resume_checkpoint
                assert row.resume_checkpoint['result'] == saved
        else:
            assert result == (None if stale else expected_error)
        if not resumable:
            assert row.resume_state is None and row.resume_checkpoint is None

    path = f'/api/jobs/{job_id}'
    detail = h.get('coordinator', path)['job']
    status = h.get('coordinator', path + '/status')['job']
    for view in (detail, status):
        if stale:
            assert view['status'] == 'failed' and view['outcome'] == 'failed'
            assert view['error_code'] == 'STALE_INPUTS' and view['result'] is None
            assert 'solver_status' not in view
            continue
        assert view['status'] == 'succeeded'
        assert view.get('solver_status') == view['result'].get('solver_status') == solver_status
        if solver_status is None:
            assert 'solver_status' not in view and 'solver_status' not in view['result']
        if recovered:
            assert view['outcome'] == 'partial'
            assert view['result']['generation_outcome'] == {
                'status': 'UNKNOWN', 'candidate': 'with_gaps', 'strict_status': None, 'optimality_proven': False,
            }
        else:
            assert view['outcome'] == 'failed' and view['result']['status'] == 'translation_error'
    if recovered:
        assert detail['result']['checkpointed'] and detail['result']['optimality_proven'] is False
    assert bool((detail['result'] or {}).get('resume_available')) is resumable


@pytest.mark.parametrize('solver_status', ['OPTIMAL', 'FEASIBLE', 'INFEASIBLE', 'UNKNOWN', 'MODEL_INVALID'])
@pytest.mark.parametrize('failure_stage', ['stage', 'finish'])
def test_failed_terminal_write_preserves_the_returned_solver_status(budget_h, monkeypatch, solver_status, failure_stage):
    h = budget_h
    workspace = h.shift(h.workspace(), people=[])['workspace']
    job_id = h.command('coordinator', 'job.create', {'kind': 'generation', 'workspace_id': workspace['id']},
                       revision=workspace['revision'])['job']['id']
    if failure_stage == 'finish' and solver_status in {'OPTIMAL', 'FEASIBLE'}:
        result_status = 'candidate_feasible'
    else:
        result_status = 'model_invalid' if solver_status == 'MODEL_INVALID' else 'translation_error'
    solver_result = {'status': result_status, 'solver_status': solver_status, 'weighted_status': 'UNKNOWN',
                     'additions': [], 'removals': [], 'score_completed': False}
    monkeypatch.setattr(cp_sat, 'generate', lambda snapshot, **kwargs: {
        **solver_result, 'input_fingerprint': snapshot['fingerprint']})

    def fail_commit(_):
        raise RuntimeError('Interrupted before the terminal commit')

    if failure_stage == 'stage':
        store = worker.store_generation_candidate

        def fail_stage(job, *args, **kwargs):
            from sqlalchemy.orm import object_session

            store(job, *args, **kwargs)
            event.listen(object_session(job), 'before_commit', fail_commit, once=True)

        monkeypatch.setattr(worker, 'store_generation_candidate', fail_stage)
    else:
        finish = worker.finish_job

        def fail_finish(db, claim, result, error, **kwargs):
            stored = finish(db, claim, result, error, **kwargs)
            if error is None:
                event.listen(db, 'before_commit', fail_commit, once=True)
            return stored

        # Exercise a failure before either writer commits the solver receipt.
        monkeypatch.setattr(worker, 'persist_generation_terminal', lambda *args, **kwargs: None)
        monkeypatch.setattr(worker, 'finish_job', fail_finish)

    assert h.process_jobs(solver_workers=1)
    path = f'/api/jobs/{job_id}'
    for suffix in ('', '?full=true', '/status'):
        row = h.get('coordinator', path + suffix)['job']
        assert row['status'] == 'failed' and row['error_code'] == 'RuntimeError'
        assert row['solver_status'] == row['result']['solver_status'] == solver_status
        if suffix != '/status':
            assert row['result']['weighted_status'] == 'UNKNOWN'
        assert row['result']['status'] == ('failed' if result_status == 'candidate_feasible' else result_status)


def test_failed_terminal_write_keeps_status_from_a_private_checkpoint(budget_h, monkeypatch):
    h = budget_h
    _, created = start(h)
    terminal = {'status': 'translation_error', 'checkpointed': True, 'solver_status': 'UNKNOWN',
                'weighted_status': 'FEASIBLE', 'checkpoint_assignments': [{'person_id': h.seed['people'][0]}],
                'additions': [{'person_id': h.seed['people'][0]}], 'removals': []}
    monkeypatch.setattr(cp_sat, 'generate', lambda *args, **kwargs: terminal)

    def fail_stage(*args, **kwargs):
        raise RuntimeError('Interrupted before staging the terminal receipt')

    monkeypatch.setattr(worker, 'persist_generation_terminal', fail_stage)
    assert h.process_jobs(solver_workers=1)
    with transaction(h.app.state.engine) as db:
        job = db.get(m.Job, created['id'])
        assert job.status == 'failed' and job.error_code == 'RuntimeError'
        assert job.result == {'status': 'failed', 'score_completed': False,
                              'solver_status': 'UNKNOWN', 'weighted_status': 'FEASIBLE'}


@pytest.mark.parametrize('change', ['none', 'checkpoint', 'model', 'lease', 'cancel'])
def test_terminal_checkpoint_is_restored_outside_the_write_and_fenced(budget_h, monkeypatch, change):
    from packages.domain import solver_resume

    h = budget_h
    engine = h.app.state.engine
    _, created = start(h)
    job_id = created['id']
    claim = retry_write(engine, worker.claim_job)
    assert claim['id'] == job_id
    state = native_checkpoint(claim['input'])
    assert state['result']['additions']
    original = deepcopy(state)
    restore = solver_resume.restore
    restored = []
    active_writers = set()

    def begin_write(connection, cursor, sql, parameters, context, executemany):
        if sql == 'BEGIN IMMEDIATE' or 'FOR UPDATE' in sql:
            active_writers.add(connection)

    def end_write(connection):
        active_writers.discard(connection)

    def restore_unlocked(*args, **kwargs):
        assert not active_writers, 'The solver model was restored while a writer held the job row'
        restored.append(True)
        if len(restored) == 1 and change in {'checkpoint', 'model', 'lease'}:
            with transaction(engine, write=True) as db:
                job = db.get(m.Job, job_id, with_for_update=True)
                if change == 'checkpoint':
                    job.resume_checkpoint = {**job.resume_checkpoint, 'has_solution': False, 'confirmed': None}
                elif change == 'model':
                    job.resume_state = {**job.resume_state, 'data': 'changed under the same key'}
                else:
                    job.attempts += 1
        return restore(*args, **kwargs)

    terminal = {'status': 'translation_error', 'solver_status': 'INFEASIBLE', 'score_completed': False,
                'additions': [], 'removals': []}
    event.listen(engine, 'before_cursor_execute', begin_write)
    event.listen(engine, 'commit', end_write)
    event.listen(engine, 'rollback', end_write)
    monkeypatch.setattr(solver_resume, 'restore', restore_unlocked)
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state))
    worker.persist_generation_terminal(engine, claim, terminal, deadline=claim['lease_started'] + JOB_LEASE_SECONDS)
    assert restored and state == original
    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        if change == 'lease':
            assert job.result is None and job.attempts == claim['attempt'] + 1
        elif change in {'checkpoint', 'model'}:
            assert job.result['status'] == 'translation_error'
        else:
            assert job.result['status'] == 'candidate_feasible' and job.result['_checkpoint_recovery'] == 'translation_error'
    if change == 'cancel':
        h.command('coordinator', 'job.cancel', {'reason': 'Cancel the running attempt'}, job_id)
        with transaction(engine) as db:
            job = db.get(m.Job, job_id)
            assert job.status == 'cancelled' and '_checkpoint_recovery' not in job.result


def test_translation_fallback_tries_populated_provisional_after_empty_confirmed(budget_h):
    from packages.contracts.schemas import GenerationOptions
    from packages.domain.solver_control import SolverControl
    from packages.domain.solver_resume import prepared_state

    h = budget_h
    person = h.seed['people'][0]
    duty_type = h.configure('assignment_types', {'name': 'Optional checkpoint duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 0, 'maximum': 1}]}})['record']['id']
    workspace = h.shift(h.workspace(), typ=duty_type, people=[])['workspace']
    job_id = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation'},
                       revision=workspace['revision'])['job']['id']
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    worker.prepare_deferred_generation(engine, claim, h.settings)
    snapshot = claim['input']
    options = GenerationOptions.model_validate(snapshot['generation_options'])
    prepared = cp_sat._prepare(snapshot, 3, 1, SolverControl(), options, False, False)
    state = prepared_state(worker.generation_preparation_key(snapshot), prepared)
    [duty] = snapshot['shifts']

    def witness(attends, *, provisional):
        model = prepared['model'].clone()
        model.add(prepared['choices'][duty['id'], person] == attends)
        solver = cp_sat.cp_model.CpSolver()
        solver.parameters.num_workers = 1
        assert solver.solve(model) in (cp_sat.cp_model.OPTIMAL, cp_sat.cp_model.FEASIBLE)
        hint = list(solver.response_proto.solution)[:prepared['score_variable_start']]
        assignments = cp_sat.checkpoint_assignments(prepared, hint)
        return {'has_solution': True, 'hint': hint, 'provisional': provisional,
                'checkpoint_assignments': assignments,
                'result': cp_sat.checkpoint_candidate(snapshot, prepared, hint, assignments)}

    empty, populated = witness(0, provisional=False), witness(1, provisional=True)
    assert not empty['result']['additions'] and populated['result']['additions']
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, {**state, **populated, 'confirmed': empty}))
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        stopped = worker.recover_saved_checkpoint(row, {'status': 'needs_more_time', 'stop_reason': 'operator_stop'})
        assert stopped['validation']['valid'] and not stopped['additions']
        recovered = worker.recover_saved_checkpoint(row, {'status': 'translation_error', 'solver_status': 'INFEASIBLE'})
        assert recovered['additions'] == populated['result']['additions']
        assert recovered['validation']['valid'] and recovered['solver_status'] == 'INFEASIBLE'


@pytest.mark.parametrize('ending,raw,native_error', [
    ('finish', 'empty', cp_sat.cp_model.INFEASIBLE),
    ('lease', 'empty', cp_sat.cp_model.INFEASIBLE),
    ('finish', 'invalid', cp_sat.cp_model.INFEASIBLE),
    ('lease', 'invalid', cp_sat.cp_model.INFEASIBLE),
    ('finish', 'valid', cp_sat.cp_model.INFEASIBLE),
    ('lease', 'valid', cp_sat.cp_model.INFEASIBLE),
    ('exception', 'valid', cp_sat.cp_model.INFEASIBLE),
    ('finish', 'valid', cp_sat.cp_model.MODEL_INVALID),
    ('lease', 'valid', cp_sat.cp_model.MODEL_INVALID),
    ('before_receipt', 'empty', cp_sat.cp_model.INFEASIBLE),
    ('before_receipt', 'invalid', cp_sat.cp_model.INFEASIBLE),
    ('before_receipt', 'valid', cp_sat.cp_model.INFEASIBLE),
    ('timeout', 'valid', cp_sat.cp_model.INFEASIBLE),
    ('stop_retry', 'valid', cp_sat.cp_model.INFEASIBLE),
    ('exhausted', 'valid', cp_sat.cp_model.INFEASIBLE),
])
def test_native_completion_error_survives_heartbeat_and_lease_loss(budget_h, monkeypatch, ending, raw, native_error, stop_clock):
    from packages.domain.solver_control import SolverControl
    from tests.test_generation_population import apply, create
    from tests.test_solver_diagnostic_continuation import generation_views

    h = budget_h
    engine = h.app.state.engine
    duty_type = h.configure('assignment_types', {'name': 'Checkpoint duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]}})['record']['id']
    workspace = h.shift(h.workspace(), typ=duty_type, people=h.seed['people'][:1] if raw == 'empty' else [])['workspace']
    job = create(h, workspace, generation_options={'mode': 'rebalance', 'shortlist_width': 0})
    job_id = job['id']
    heartbeat_saved = threading.Event()
    checkpoint_job, generate, solve = worker.checkpoint_job, cp_sat.generate, SolverControl.solve
    recover_saved = worker.recover_saved_checkpoint
    checkpoints, terminal = [], []

    def recover_before_write(db_job, terminal_result, **kwargs):
        from sqlalchemy.orm import object_session

        assert 'rota_write' not in object_session(db_job).connection().info
        return recover_saved(db_job, terminal_result, **kwargs)

    def capture_write(db, claim, state, **kwargs):
        alive = checkpoint_job(db, claim, state, **kwargs)
        if alive and state.get('provisional') is True and state.get('result'):
            # Completion reads through a separate transaction.
            event.listen(db, 'after_commit', lambda _: heartbeat_saved.set(), once=True)
        return alive

    def generate_error(snapshot, *, checkpoint, **kwargs):
        def capture_solution(state):
            candidate = state.get('result')
            if state.get('provisional') is not True or not candidate:
                checkpoint(state)
                return
            if raw == 'empty':
                candidate = {**candidate, 'additions': [], 'removals': []}
            elif raw == 'invalid':
                [addition] = candidate['additions']
                participant = addition['participant']
                candidate = {**candidate, 'additions': [{**addition, 'participant': {**participant,
                    'end': (datetime.fromisoformat(participant['start']) + timedelta(minutes=1)).isoformat()}}]}
            state = {**state, 'result': candidate}
            checkpoints.append(state)
            heartbeat_saved.clear()
            checkpoint(state)
            assert heartbeat_saved.wait(5), 'Heartbeat did not commit the provisional checkpoint'

        result = generate(snapshot, 3, deterministic=True, checkpoint=capture_solution, **kwargs)
        terminal.append(result)
        if ending in {'before_receipt', 'stop_retry'} and len(terminal) == 1:
            raise SystemExit('Interrupted before receipt')
        return result

    def fail_completion(control, solver, model, tier):
        if tier is None:
            with transaction(engine) as db:
                row = db.get(m.Job, job_id)
                assert row.resume_checkpoint['provisional'] is True and row.result is None
                assert row.resume_checkpoint['result']['checkpointed']
            if ending == 'stop_retry' and terminal:
                assert control.stopped
                return cp_sat.cp_model.UNKNOWN
            control.stopped = True
            control.stop_deadline = stop_clock[0] + control.stop_grace_seconds
            native_solve = solver.solve
            presolve = []
            if native_error == cp_sat.cp_model.INFEASIBLE:
                model.add_bool_or([])
            else:
                model.proto.variables[0].domain.clear()

            def at_cutoff(model, callback):
                presolve.append(solver.parameters.cp_model_presolve)
                status = native_solve(model, callback)
                assert status == native_error
                # Infeasibility is definitive only after the confirmation.
                if status == cp_sat.cp_model.MODEL_INVALID or not presolve[-1]:
                    stop_clock[0] = control.stop_deadline
                return status

            monkeypatch.setattr(solver, 'solve', at_cutoff)
            status = solve(control, solver, model, tier)
            assert presolve == ([True, False] if native_error == cp_sat.cp_model.INFEASIBLE else [True])
            assert status == native_error
            return status
        return solve(control, solver, model, tier)

    def interrupt_finish(db, claim, result, error, **kwargs):
        # A delayed raw replay must leave the independently committed disposition alone.
        assert checkpoint_job(db, claim, checkpoints[0])
        assert db.get(m.Job, job_id).result['status'] == expected
        raise SystemExit('Interrupted before finish')

    recovered = raw == 'valid' and native_error == cp_sat.cp_model.INFEASIBLE
    error_status = 'translation_error' if native_error == cp_sat.cp_model.INFEASIBLE else 'model_invalid'
    expected = 'candidate_feasible' if recovered else error_status
    monkeypatch.setattr(worker, 'GENERATION_HEARTBEAT_SECONDS', .01)
    monkeypatch.setattr(worker, 'checkpoint_job', capture_write)
    monkeypatch.setattr(worker, 'recover_saved_checkpoint', recover_before_write)
    monkeypatch.setattr(cp_sat, 'generate', generate_error)
    monkeypatch.setattr(SolverControl, 'solve', fail_completion)
    if ending == 'lease':
        monkeypatch.setattr(worker, 'finish_job', interrupt_finish)
    if ending == 'exception':
        terminal_write = worker.persist_generation_terminal

        def committed_then_failed(*args, **kwargs):
            terminal_write(*args, **kwargs)
            with transaction(engine) as db:
                assert db.get(m.Job, job_id).result['status'] == expected
            raise RuntimeError('Interrupted after the terminal receipt committed')

        monkeypatch.setattr(worker, 'persist_generation_terminal', committed_then_failed)
    if ending not in {'finish', 'exception'}:
        with monkeypatch.context() as lost:
            if ending in {'timeout', 'exhausted'}:
                def writer_blocked(*args, **kwargs):
                    raise DatabaseWriteTimeout()

                def finish_lost(*args, **kwargs):
                    raise SystemExit('Interrupted before finish')

                lost.setattr(worker, 'persist_generation_terminal', writer_blocked)
                lost.setattr(worker, 'finish_job', finish_lost)
            with pytest.raises(SystemExit, match='Interrupted before'):
                h.process_jobs(solver_workers=1)
        if ending == 'stop_retry':
            h.command('coordinator', 'job.stop_keep_best', {'reason': 'Keep only a confirmed schedule'}, job_id)
        retry_write(engine, lambda db: expire(db, job_id, exhausted=ending == 'exhausted'))
        if ending == 'lease':
            assert worker.claim_pending(engine, kinds=('generation',)) is None
        elif ending == 'exhausted':
            assert worker.claim_pending(engine, kinds=('generation',)) is None
            for view in generation_views(h, workspace['id'], job_id):
                assert view['status'] == 'failed' and view['error_code'] == 'WORKER_LEASE_EXPIRED'
                assert view['result'] is None or view['result'].get('status') is None
            with transaction(engine) as db:
                row = db.get(m.Job, job_id)
                manifest = row.input_snapshot['generation_manifest']
                assert manifest['job']['status'] == 'failed'
                assert manifest['job']['completed_at'] == aware(row.completed_at).isoformat()
                assert manifest['result']['hash'] is None
            return
        else:
            assert h.process_jobs(solver_workers=1)
            with transaction(engine) as db:
                assert db.get(m.Job, job_id).attempts == 2
            if ending == 'stop_retry':
                assert terminal[1]['status'] == 'needs_more_time'
                for view in generation_views(h, workspace['id'], job_id):
                    result = view['result']
                    assert view['outcome'] == 'needs_more_time' and result['solver_status'] == 'UNKNOWN'
                    assert result['score_completed'] is False and result.get('change_count', 0) == 0
                assert h.command('coordinator', 'job.continue', {'reason': 'Resume the saved search'}, job_id)['job'][
                    'status'] == 'queued'
                return
            assert terminal[1]['status'] == terminal[0]['status']
    else:
        assert h.process_jobs(solver_workers=1)
    assert checkpoints and terminal[0]['status'] == error_status
    failed = ending == 'exception'
    receipt = terminal[-1]
    views = generation_views(h, workspace['id'], job_id)
    for view in views:
        assert view['status'] == ('failed' if failed else 'succeeded')
        assert view['outcome'] == ('partial' if recovered and not failed else 'failed')
        if failed:
            assert view['error_code'] == 'RuntimeError'
        assert view['solver_status'] == view['result']['solver_status'] == terminal[0]['solver_status'] == 'UNKNOWN'
        assert view['result']['status'] == expected and 'checkpoint_assignments' not in view['result']
        assert view['result']['search_stop']['reason'] == 'failed'
        assert view['result']['search_stop']['detail'] == receipt['search_stop']['detail']
    if recovered:
        detail, full, _, _ = views
        for view in (detail, full):
            assert receipt['message'] in view['result']['warnings']
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert '_checkpoint_recovery' not in row.result
        assert row.result['optimality_proven'] is False and row.result['score_completed'] is False
        manifest = row.input_snapshot['generation_manifest']
        assert manifest['result']['status'] == expected and manifest['result']['hash']
        assert manifest['job']['id'] == manifest['job']['run_id'] == job_id
        assert manifest['job']['status'] == row.status
        assert manifest['job']['completed_at'] == aware(row.completed_at).isoformat()
        assert manifest['input_fingerprint'] == row.input_fingerprint
        assert bool(row.resume_checkpoint) is (recovered and not failed)
        if recovered:
            assert row.result['validation']['valid'] and row.result['additions'] == checkpoints[0]['result']['additions']
            assert row.result['warnings'] == [receipt['message']]
        else:
            assert row.result['additions'] == row.result['removals'] == []
    if failed:
        assert apply(h, workspace, job, status=409)['error']['code'] == 'JOB_STATE'
    elif recovered:
        assert apply(h, workspace, job)['workspace']['validation']['valid']
    else:
        assert apply(h, workspace, job, status=422)['error']['code'] == 'NO_CANDIDATE'
        assert h.command('coordinator', 'job.continue', {'reason': 'Continue after completion'}, job_id,
                         status=409)['error']['code'] == 'JOB_STATE'


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_legacy_unvalidated_checkpoint_is_private_on_all_reads_and_apply(budget_h):
    from sqlalchemy import update
    from apps.api.auth import authenticate
    from apps.api.errors import Problem
    from apps.api.serialization import JOB_RESULT_VISIBILITY, job_read_metadata, job_result_projection
    from apps.api.services import generation_reconciliation, job_reads, jobs
    from packages.contracts import schemas
    from tests.test_autoschedule_budget_api import start
    from tests.test_generation_population import apply
    from tests.test_solver_diagnostic_continuation import generation_views

    h = budget_h
    workspace, job = start(h)
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    proposal = cp_sat.generate(claim['input'], 3, deterministic=True)
    assert proposal['additions'] and proposal['validation']['valid']
    raw = {key: value for key, value in proposal.items() if key not in {'validation', 'search_stop', 'stop_reason'}}
    raw.update(checkpointed=True)
    # Simulate both old materialized projections, which can survive a worker upgrade.
    metadata = job_read_metadata(claim['input'], proposal)
    metadata.pop(JOB_RESULT_VISIBILITY)
    summary = job_result_projection('generation', proposal)
    state = {'key': worker.generation_preparation_key(claim['input']), 'model': 'synthetic preparation',
             'has_solution': True, 'hint': [1], 'provisional': True, 'result': raw}
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state))

    def legacy(db, status):
        db.execute(update(m.Job).where(m.Job.id == job['id']).values(
            result=raw, read_metadata=metadata, result_summary=summary, status=status, revision=m.Job.revision + 1))

    def reads():
        for view in generation_views(h, workspace['id'], job['id']):
            result = view['result'] or {}
            assert result.get('status') is None and 'change_count' not in result
            assert 'additions' not in result and 'removals' not in result
            assert 'generation_outcome' not in result

    retry_write(engine, lambda db: legacy(db, 'running'))
    reads()
    evidence = h.get('coordinator', f"/api/jobs/{job['id']}/evidence")
    assert evidence['total'] == 0 and not evidence['candidates']
    cancelled = h.command('coordinator', 'job.cancel', {'reason': 'Cancel the unfinished run'}, job['id'])['job']
    assert cancelled['status'] == 'cancelled' and cancelled['result'] is None
    reads()
    with transaction(engine) as db:
        row = db.get(m.Job, job['id'])
        assert row.result is None and row.resume_checkpoint['result'] == raw

    retry_write(engine, lambda db: legacy(db, 'succeeded'))
    reads()
    assert apply(h, workspace, job, status=422)['error']['code'] == 'NO_CANDIDATE'
    client = h.client('coordinator')
    command = schemas.Command(kind='generation.apply', expected_revision=workspace['revision'],
        payload={'workspace_id': workspace['id'], 'job_id': job['id'], 'reason': 'Apply the verified proposal'})

    def actor(db):
        return authenticate(db, client.cookies['rota_session'], client.cookies['rota_csrf'], write=True)

    with transaction(engine) as db:
        assert not job_reads.proposals(db, actor(db), [db.get(m.Workspace, workspace['id'])])
    with transaction(engine, write=True) as db:
        db.get(m.Job, job['id']).result = proposal
    with transaction(engine) as db:
        plan = generation_reconciliation.prepare(db, actor(db), command)
        assert plan is not None
    retry_write(engine, lambda db: legacy(db, 'succeeded'))
    with transaction(engine, write=True) as db:
        db.info['_generation_plan'] = plan
        with pytest.raises(Problem) as denied:
            jobs.apply_generation(db, actor(db), command)
        assert denied.value.code == 'NO_CANDIDATE'


def test_lost_model_invalid_receipt_replays_search_after_a_confirmed_checkpoint(budget_h, monkeypatch):
    from packages.domain.solver_control import SolverControl
    from tests.test_generation_population import create
    from tests.test_solver_diagnostic_continuation import generation_views

    h = budget_h
    h.policy({'kind': 'max_duties', 'maximum': 0, 'window': 'day'}, severity='advisory')
    workspace = h.shift(h.workspace(), people=[])['workspace']
    job = create(h, workspace, generation_options={'shortlist_width': 0})
    engine = h.app.state.engine
    generate, solve = cp_sat.generate, SolverControl.solve
    confirmed, errors = [], []
    durable = threading.Event()
    original = worker.checkpoint_job

    def committed(db, claim, state, **kwargs):
        alive = original(db, claim, state, **kwargs)
        if alive and state.get('provisional') is False and (state.get('result') or {}).get('checkpointed'):
            event.listen(db, 'after_commit', lambda _: durable.set(), once=True)
        return alive

    def run(snapshot, *, checkpoint, **kwargs):
        def save(state):
            if state.get('provisional') is not False or not (state.get('result') or {}).get('checkpointed'):
                checkpoint(state)
                return
            durable.clear()
            checkpoint(state)
            assert durable.wait(5), 'Heartbeat did not commit the confirmed checkpoint'
            confirmed.append(state['hint'])

        result = generate(snapshot, 3, deterministic=True, checkpoint=save, **kwargs)
        assert result['status'] == 'model_invalid'
        errors.append(result)
        if len(errors) == 1:
            raise SystemExit('Interrupted before model error committed')
        return result

    def invalidate_later_model(control, solver, model, tier):
        if confirmed and tier is not None:
            damaged = model.clone()
            damaged.proto.variables[0].domain.clear()
            return solve(control, solver, damaged, tier)
        return solve(control, solver, model, tier)

    monkeypatch.setattr(cp_sat, 'generate', run)
    monkeypatch.setattr(SolverControl, 'solve', invalidate_later_model)
    monkeypatch.setattr(worker, 'checkpoint_job', committed)
    monkeypatch.setattr(worker, 'GENERATION_HEARTBEAT_SECONDS', .01)
    with pytest.raises(SystemExit, match='before model error committed'):
        h.process_jobs(solver_workers=1)
    with transaction(engine) as db:
        row = db.get(m.Job, job['id'])
        assert row.result is None and row.resume_checkpoint['provisional'] is False
    retry_write(engine, lambda db: expire(db, job['id']))
    assert h.process_jobs(solver_workers=1)
    assert len(errors) == 2
    with transaction(engine) as db:
        row = db.get(m.Job, job['id'])
        assert row.attempts == 2 and row.resume_checkpoint is None
    for view in generation_views(h, workspace['id'], job['id']):
        assert view['outcome'] == 'failed' and view['result']['status'] == 'model_invalid'


def test_generation_result_metadata_retains_immutable_manifest(h):
    job_id = generation_job(h)
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    proposal = {'status': 'candidate_feasible', 'input_fingerprint': claim['input']['fingerprint'],
                'additions': [], 'removals': []}
    assert retry_write(engine, lambda db: worker.finish_job(db, claim, proposal, None))
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded' and row.result == proposal
        manifest = row.read_metadata['result']['generation_manifest']
        assert manifest['job']['id'] == job_id
        assert manifest['baseline']['hash'] == row.input_snapshot['baseline']['hash']
        assert manifest['result']['status'] == proposal['status']


@pytest.mark.parametrize('invalidate', ['new_run', 'inputs', 'ttl'])
def test_late_checkpoint_cannot_resurrect_invalidated_preparation(h, invalidate):
    job_id = generation_job(h)
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    state = {'key': 'kept', 'model': 'prepared', 'hint': []}
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state))
    workspace = h.detail(claim['input']['workspace']['id'])['workspace']
    if invalidate == 'new_run':
        assert retry_write(engine, lambda db: worker.finish_job(db, claim, {'status': 'needs_more_time'}, None))
        newest = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation'},
                           revision=workspace['revision'])['job']
        with transaction(engine) as db:
            assert db.get(m.Job, newest['id']).created_at > db.get(m.Job, job_id).created_at
        new_claim = retry_write(engine, worker.claim_job)
        assert new_claim['id'] == newest['id']
        assert retry_write(engine, lambda db: worker.checkpoint_job(db, new_claim, {'key': 'newest', 'model': 'data', 'hint': []}))
    elif invalidate == 'inputs':
        h.shift(workspace, people=[])
    else:
        with transaction(engine, write=True) as db:
            db.get(m.Job, job_id).created_at = m.now() - timedelta(days=8)
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state)) == (invalidate != 'new_run')
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        if invalidate != 'new_run':
            assert row.resume_state is not None and row.resume_checkpoint is not None
        else:
            assert row.resume_state is None and row.resume_checkpoint is None
        if invalidate == 'new_run':
            assert list(db.scalars(select(m.Job.id).where(m.Job.workspace_id == row.workspace_id,
                m.Job.resume_state.is_not(None)))) == [newest['id']]
    if invalidate == 'ttl':
        assert retry_write(engine, lambda db: worker.finish_job(db, claim, {'status': 'needs_more_time'}, None))
        with transaction(engine) as db:
            row = db.get(m.Job, job_id)
            assert row.status == 'succeeded' and row.result['status'] == 'needs_more_time'
            assert row.resume_state is None and row.resume_checkpoint is None


@pytest.mark.parametrize('cache_name,sweep_name', [
    ('_pruned', 'prune_security_state'),
    ('_feedback_pruned', 'prune_feedback_screenshots'),
    ('_bulk_staged_pruned', 'prune_bulk_staged'),
    ('_generation_pruned', 'prune_generation_state'),
])
def test_housekeeping_throttle_follows_live_engines_not_recycled_ids(h, monkeypatch, cache_name, sweep_name):
    first, second = h.app.state.engine, make_engine(h.settings.database_url)
    elapsed, statements = [1000.0], []
    monkeypatch.setattr(worker, cache_name, type(getattr(worker, cache_name))())
    monkeypatch.setattr(worker, 'time', SimpleNamespace(monotonic=lambda: elapsed[0]))
    # Reproduce a recycled engine-ID slot without depending on allocator or collection order.
    monkeypatch.setattr(worker, 'id', lambda engine: 1, raising=False)
    sweep = getattr(worker, sweep_name)
    kwargs = {'settings': h.settings} if cache_name in {'_pruned', '_generation_pruned'} else {}

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(first, 'before_cursor_execute', capture)
    event.listen(second, 'before_cursor_execute', capture)
    try:
        sweep(first, **kwargs)
        assert statements
        statements.clear()
        assert sweep(first, **kwargs) == 0
        assert not statements
        sweep(second, **kwargs)
        assert statements, 'A different engine must run its own first sweep'
        statements.clear()
        elapsed[0] += 600
        sweep(first, **kwargs)
        assert statements, 'The same engine must resume sweeping after ten minutes'
    finally:
        event.remove(first, 'before_cursor_execute', capture)
        event.remove(second, 'before_cursor_execute', capture)
        second.dispose()
    released = ref(second)
    del second
    gc.collect()
    assert released() is None, 'Throttle state must not retain a discarded engine'


@pytest.mark.parametrize('instant', [
    '2026-10-03T21:59:59.999999+00:00', '2026-10-03T22:00:00+00:00',
    '2026-10-03T23:59:59.999999+00:00', '2026-10-04T00:00:00+00:00',
])
def test_resume_sweep_uses_configured_ttl_without_deleting_results(h, monkeypatch, instant):
    monkeypatch.setattr(m, 'clock_now', lambda: datetime.fromisoformat(instant))
    job_id = generation_job(h)
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    state = {'key': 'kept', 'model': 'prepared', 'hint': []}
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state))
    assert retry_write(engine, lambda db: worker.finish_job(db, claim, {'status': 'needs_more_time'}, None))
    with transaction(engine, write=True) as db:
        row = db.get(m.Job, job_id)
        row.created_at = row.completed_at = m.now() - timedelta(days=2)
    assert worker.prune_generation_state(engine, settings=replace(h.settings, generation_resume_days=1)) == 1
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.result == {'status': 'needs_more_time'}
        assert row.resume_state is None and row.resume_checkpoint is None


@pytest.mark.parametrize('checkpoint_kind', ['confirmed', 'provisional', 'unexpired'])
def test_finish_recovers_only_confirmed_timeout_checkpoint_when_resume_expires(budget_h, checkpoint_kind):
    h = budget_h
    duty_type = h.configure('assignment_types', {'name': 'Checkpoint duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]}})['record']['id']
    workspace = h.shift(h.workspace(), typ=duty_type, people=[])['workspace']
    job_id = h.command('coordinator', 'job.create', {
        'workspace_id': workspace['id'], 'kind': 'generation', 'generation_options': {'shortlist_width': 0},
    }, revision=workspace['revision'])['job']['id']
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    worker.prepare_deferred_generation(engine, claim, h.settings)
    # A full solve writes a confirmed witness. Simulate a later attempt to finish
    # search that runs out of time before it can return a validated candidate.
    state = native_checkpoint(claim['input'])
    assert state['provisional'] is False and state['result']['additions']
    if checkpoint_kind == 'provisional':
        state = {**state, 'provisional': True}
        state.pop('confirmed', None)
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state))
    expired = checkpoint_kind != 'unexpired'
    if expired:
        with transaction(engine, write=True) as db:
            db.get(m.Job, job_id).created_at -= timedelta(days=h.settings.generation_resume_days + 1)
    assert worker.prune_generation_state(engine, settings=h.settings) == 0

    terminal = {'status': 'needs_more_time', 'stop_reason': 'time_limit', 'solver_status': 'UNKNOWN',
                'additions': [], 'removals': []}
    claim['_generation_finish'] = worker.prepare_generation_finish(engine, claim, terminal, None,
                                                                    progress=None, error_detail=None)
    assert claim['_generation_finish'] is not None
    assert retry_write(engine, lambda db: worker.finish_job(db, claim, terminal, None))

    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded' and row.result['solver_status'] == terminal['solver_status']
        if checkpoint_kind == 'confirmed':
            assert row.result['status'] == 'candidate_feasible'
            assert row.result['validation']['valid'] and row.result['additions'] == state['result']['additions']
            assert not row.result['optimality_proven'] and row.result['score_completed'] is False
        else:
            assert row.result['status'] == 'needs_more_time' and row.result['additions'] == []
        assert bool(row.resume_state) is bool(row.resume_checkpoint) is (not expired)
        assert bool(row.result.get('resume_available')) is (not expired)


def test_crash_after_final_checkpoint_preserves_proposal_across_ttl_and_input_invalidation(h):
    from apps.api.services.generation_resume import clear_generation_resume
    job_id = generation_job(h)
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    proposal = {'status': 'candidate_feasible', 'input_fingerprint': claim['input']['fingerprint'], 'additions': [], 'removals': []}
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim,
        {'key': worker.generation_preparation_key(claim['input']), 'model': 'data', 'hint': [1], 'result': proposal}))
    with transaction(engine, write=True) as db:
        row = db.get(m.Job, job_id)
        row.created_at = m.now() - timedelta(days=8)
        db.get(m.Workspace, row.workspace_id).content_revision += 1
        clear_generation_resume(db, job_id=job_id)
        expire(db, job_id)
    worker.process_one(engine, settings=replace(h.settings, generation_engine='cp_sat'))
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded' and row.result == proposal
        assert row.resume_state is None and row.resume_checkpoint is None


def test_lease_recovery_of_final_checkpoint_attaches_allocation_quality(budget_h, monkeypatch):
    from packages.domain.quotas import allocation_quality_limits, allocation_quality_receipt
    from packages.domain.validation import evaluate
    from tests.clock_support import freeze_clock
    from tests.test_allocation_quality import target
    from tests.test_rule_catalogue_api import approve

    h = budget_h
    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    policy = approve(h, target(h, 0))
    workspace = h.shift(h.workspace(), people=[])['workspace']
    job_id = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation'},
                       revision=workspace['revision'])['job']['id']
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    assert claim and claim['id'] == job_id
    worker.prepare_deferred_generation(engine, claim, h.settings)
    validation = evaluate(claim['input'])
    expected = allocation_quality_receipt(allocation_quality_limits(claim['input']), validation['quota_report'])
    assert expected and expected[0]['policy_id'] == policy['id']
    proposal = {'status': 'candidate_feasible', 'algorithm_version': COMPILER_VERSION,
                'input_fingerprint': claim['input']['fingerprint'], 'additions': [], 'removals': [],
                'validation': validation}
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim,
        {'key': worker.generation_preparation_key(claim['input']), 'model': 'data', 'hint': [1], 'result': proposal}))
    with transaction(engine, write=True) as db:
        expire(db, job_id)
    assert retry_write(engine, worker.claim_job) is None
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded'
        assert row.result['allocation_quality'] == expected
    shown = h.get('coordinator', f'/api/jobs/{job_id}')['job']
    assert shown['status'] == 'succeeded' and shown['result']['allocation_quality'] == expected


@pytest.mark.parametrize('restored', [False, True], ids=['rebuild', 'restore-replacement'])
@pytest.mark.parametrize('infeasible', [False, True], ids=['unknown', 'infeasible-fixed-pairs'])
def test_expired_lease_discards_old_result_when_native_completion_is_interrupted(
        budget_h, monkeypatch, restored, infeasible):
    from ortools.sat.python import cp_model

    h = budget_h
    engine = h.app.state.engine
    if infeasible:
        duty_type = h.configure('assignment_types', {'name': 'Two-seat duty', 'starts_on': '2020-01-01',
            'definition': {'requirements': [{'minimum': 2, 'maximum': 2}]}})['record']['id']
        workspace = h.shift(h.workspace(), typ=duty_type, people=[])['workspace']
        job = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation'},
                        revision=workspace['revision'])['job']
    else:
        _, job = start(h)
    job_id = job['id']
    claim = retry_write(engine, worker.claim_job)
    if infeasible:
        worker.prepare_deferred_generation(engine, claim, h.settings)
    snapshot = claim['input']
    if infeasible:
        unrestricted = cp_sat.generate(snapshot, 5, deterministic=True, feasibility_only=True)
        assert unrestricted['solver_status'] in {'OPTIMAL', 'FEASIBLE'}, unrestricted
    pairs = [[snapshot['focus_ids'][0], h.seed['people'][0]]]
    old = {'key': 'old-cover-preparation', 'hint': [1], 'has_solution': True, 'checkpoint_assignments': pairs}
    stale_result = {'status': 'candidate_feasible', 'algorithm_version': COMPILER_VERSION,
                    'input_fingerprint': claim['input_fingerprint'], 'additions': [], 'removals': [],
                    'solver_status': 'OPTIMAL', 'optimality_proven': True, 'score': 100,
                    'validation': {'valid': True, 'findings': [{'code': 'OLD_COVER_FINDING'}]}}
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, old))
    with transaction(engine, write=True) as db:
        row = db.get(m.Job, job_id)
        row.result = stale_result
        if restored:
            row.read_metadata = {**row.read_metadata, '_candidate_preparation_key': old['key']}

    if restored:
        def save_replacement(state):
            assert not state['has_solution'] and state['hint'] == []
            assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state))
            raise SystemExit('Interrupted after rebuilding')

        with pytest.raises(SystemExit, match='after rebuilding'):
            cp_sat.generate(snapshot, 5, deterministic=True, resume_state=old, checkpoint=save_replacement)

    attempted = []
    native_solve = SolverControl.solve

    def interrupted(control, solver, model, tier):
        assert tier is None
        status = native_solve(control, solver, model, tier) if infeasible else cp_model.UNKNOWN
        attempted.append(status)
        control.search_control = lambda: {'stop': True}
        control.poll()
        return status

    monkeypatch.setattr(SolverControl, 'solve', interrupted)
    retry_write(engine, lambda db: expire(db, job_id))
    assert worker.process_one(engine, settings=h.settings)
    assert attempted == [cp_model.INFEASIBLE if infeasible else cp_model.UNKNOWN]
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.attempts == 2
        assert row.resume_checkpoint['checkpoint_assignments'] == pairs
        assert row.resume_checkpoint['has_solution'] is False and row.resume_checkpoint['hint'] == []
        assert row.result['preparation_reused'] is restored
        assert row.result['additions'] == row.result['removals'] == []
        assert 'validation' not in row.result and not row.result.get('optimality_proven')
        assert 'conflict' not in row.result and 'strict_conflict' not in row.resume_checkpoint
    path = f'/api/jobs/{job_id}'
    for suffix in ('', '?full=true', '/status'):
        view = h.get('coordinator', path + suffix)['job']
        assert view['status'] == 'succeeded' and view['outcome'] == 'needs_more_time'
        assert view['solver_status'] == view['result']['solver_status'] == 'UNKNOWN'
        assert view.get('score') is None and view['result']['generation_outcome']['candidate'] == 'none'
        assert view['result']['generation_outcome']['optimality_proven'] is False
        assert view['result']['generation_outcome']['strict_status'] is None
        assert view['search_stop']['reason'] == 'operator_stop'


@pytest.mark.parametrize('spent_seconds', [0.003368696000052296, 0.006870719000005465])
def test_generation_search_receipt_preserves_exact_continuation_time(spent_seconds):
    from math import nextafter

    from apps.api.services.generation_resume import generation_search_receipt

    snapshot = {'continuation': {'from_job_id': 'previous-run', 'previous_search_seconds': 12}}
    # The adjacent value rounds up when added to the same previous time.
    for seconds in (spent_seconds, nextafter(spent_seconds, 0)):
        current, receipt = generation_search_receipt(snapshot, None, seconds)
        assert current == receipt['search_seconds'] == seconds
        assert receipt['total_search_seconds'] == 12 + seconds
        assert generation_search_receipt(snapshot, {'continuation': receipt}, 0) == (current, receipt)


@pytest.mark.parametrize('saved_time', [{}, {'search_seconds': 2}], ids=['total-only', 'larger-total'])
def test_generation_search_receipt_recovers_larger_legacy_total(saved_time):
    from apps.api.services.generation_resume import generation_search_receipt

    snapshot = {'continuation': {'from_job_id': 'previous-run', 'previous_search_seconds': 12}}
    saved = {'from_job_id': 'previous-run', 'total_search_seconds': 15, **saved_time}
    assert generation_search_receipt(snapshot, {'continuation': saved}, 0) == (
        3, {'from_job_id': 'previous-run', 'previous_search_seconds': 12,
            'search_seconds': 3, 'total_search_seconds': 15})


@pytest.mark.parametrize('legacy', [False, True], ids=['retained', 'legacy'])
def test_generation_status_preserves_exact_search_time(h, legacy):
    from apps.api.serialization import JOB_RESULT_VISIBILITY

    job_id = generation_job(h)
    spent_seconds = 0.003368696000052296
    continuation = {'from_job_id': 'previous-run', 'previous_search_seconds': 12,
                    'search_seconds': spent_seconds, 'total_search_seconds': 12 + spent_seconds}
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Job, job_id)
        row.input_snapshot = {**row.input_snapshot, 'continuation': {
            'from_job_id': continuation['from_job_id'], 'previous_search_seconds': 12}}
        row.result = {'status': 'needs_more_time', 'search_elapsed_seconds': spent_seconds,
                      'continuation': continuation}
        row.status = 'succeeded'
        if legacy:
            row.result = {'status': 'candidate_with_gaps', 'checkpointed': True,
                          'search_stop': {'reason': 'operator_stop', 'search_seconds': spent_seconds}}
            db.flush()
            row.read_metadata = {key: value for key, value in row.read_metadata.items() if key != JOB_RESULT_VISIBILITY}

    view = h.get('coordinator', f'/api/jobs/{job_id}/status')['job']
    assert view['continuation'] == continuation
    assert view['result']['search_elapsed_seconds'] == spent_seconds


@pytest.fixture
def recovered_continuation(budget_h, monkeypatch, diagnostic):
    from tests.test_autoschedule_budget_api import exhausted

    h = budget_h
    _, previous = start(h)
    exhausted(h, previous)
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        row = db.get(m.Job, previous['id'])
        row.search_control = {**row.search_control, 'spent_seconds': 12}
    job = h.command('coordinator', 'job.continue', {
        'reason': 'Continue the previous search', 'minutes': 10,
    }, previous['id'])['job']
    job_id = job['id']
    if diagnostic:
        with transaction(engine, write=True) as db:
            row = db.get(m.Job, job_id)
            row.input_snapshot = {**row.input_snapshot, 'diagnostic_proposal': True}

    persisted = threading.Event()
    recorded = []
    checkpoint_job = worker.checkpoint_job
    generate = cp_sat.generate

    def track_final(db, claim, state, **kwargs):
        alive = checkpoint_job(db, claim, state, **kwargs)
        if alive and (state.get('result') or {}).get('validation') is not None:
            event.listen(db, 'after_commit', lambda _: persisted.set(), once=True)
        return alive

    def interrupted(snapshot, *, checkpoint, **kwargs):
        def save(state):
            checkpoint(state)
            result = state.get('result') or {}
            if result.get('validation') is not None:
                recorded.append(result)
                assert persisted.wait(5), 'Heartbeat did not write the final checkpoint'
                raise SystemExit('Interrupted before terminal save')
        return generate(snapshot, checkpoint=save, **kwargs)

    monkeypatch.setattr(worker, 'GENERATION_HEARTBEAT_SECONDS', .01)
    monkeypatch.setattr(worker, 'checkpoint_job', track_final)
    monkeypatch.setattr(cp_sat, 'generate', interrupted)
    with pytest.raises(SystemExit, match='before terminal save'):
        worker.process_one(engine, settings=h.settings)
    [final] = recorded
    current_seconds = final['search_elapsed_seconds']
    continuation = {'from_job_id': previous['id'], 'previous_search_seconds': 12,
                    'search_seconds': current_seconds, 'total_search_seconds': 12 + current_seconds}
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'running' and row.result == {**final, 'continuation': continuation}
        assert row.read_metadata['_candidate_preparation_key'] == worker.generation_preparation_key(row.input_snapshot)
    assert final['solver_status'] in {'OPTIMAL', 'FEASIBLE'}
    assert final['score_completed'] and final['validation']['valid']
    assert final['generation_outcome']['candidate'] == ('with_gaps' if diagnostic else 'valid')

    retry_write(engine, lambda db: expire(db, job_id))
    assert retry_write(engine, worker.claim_job) is None
    return previous['id'], job_id, final


@pytest.mark.parametrize('diagnostic', [False, True], ids=['complete', 'partial'])
def test_worker_recovers_finalized_continuation_receipt_after_checkpoint_commit(
        budget_h, diagnostic, recovered_continuation):
    from apps.api.snapshots import snapshot_hash

    h = budget_h
    engine = h.app.state.engine
    previous_id, job_id, final = recovered_continuation
    continuation = {'from_job_id': previous_id, 'previous_search_seconds': 12,
                    'search_seconds': final['search_elapsed_seconds'],
                    'total_search_seconds': 12 + final['search_elapsed_seconds']}
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded' and row.attempts == 1
        # Completed evidence moves out of the receipt into its own rows.
        from apps.api.serialization import CANDIDATE_EVIDENCE_REF
        stored = {**final, 'continuation': continuation}
        if 'candidate_evidence' in stored:
            assert row.result[CANDIDATE_EVIDENCE_REF]['count'] == len(stored.pop('candidate_evidence'))
            stored[CANDIDATE_EVIDENCE_REF] = row.result[CANDIDATE_EVIDENCE_REF]
        assert row.result == stored
        manifest = row.input_snapshot['generation_manifest']
        assert manifest == row.read_metadata['result']['generation_manifest']
        assert manifest['job']['status'] == 'succeeded' and manifest['job']['id'] == job_id
        assert manifest['job']['completed_at'] and manifest['result']['status'] == stored['status']
        assert manifest['result']['hash'] == snapshot_hash(stored)
    path = f'/api/jobs/{job_id}'
    for suffix in ('', '?full=true', '/status'):
        view = h.get('coordinator', path + suffix)['job']
        assert view['outcome'] == ('partial' if diagnostic else 'complete')
        assert view['solver_status'] == final['solver_status']
        assert view.get('score') == final['score']
        assert view['search_stop'] == final['search_stop']
        assert view['continuation'] == continuation
        assert view['result']['generation_outcome'] == final['generation_outcome']
        if suffix != '/status':
            assert view['result']['validation']['findings'] == final['validation']['findings']
            assert view['result']['optimality_proven'] == final['optimality_proven']


@pytest.mark.wall_benchmark
@pytest.mark.parametrize('diagnostic', [False, True], ids=['complete', 'partial'])
def test_finalized_continuation_checkpoint_records_search_time(recovered_continuation):
    _, _, final = recovered_continuation
    assert final['search_elapsed_seconds'] > 0


@pytest.mark.parametrize('mismatch', [None, 'proof', 'assignments', 'model', 'expired'])
def test_worker_recovers_automatic_diagnostic_incumbent_with_its_strict_proof(budget_h, monkeypatch, mismatch):
    from tests.test_solver_diagnostic_continuation import shortfall

    h = budget_h
    data = shortfall(h, quota=True)
    workspace = h.detail(data['workspace']['id'])['workspace']
    job_id = h.command('coordinator', 'job.create', {
        'workspace_id': workspace['id'], 'kind': 'generation',
        'generation_options': {'on_conflict': 'continue_flagged'},
    }, revision=workspace['revision'])['job']['id']
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    worker.prepare_deferred_generation(engine, claim, h.settings)
    monkeypatch.setattr(cp_sat, 'CHECKPOINT_INTERVAL_SECONDS', 0)

    def save(state):
        result = state.get('result') or {}
        if (state.get('diagnostic_proposal') and state.get('provisional') is False
                and result.get('checkpointed') and result['additions']):
            assert state['strict_conflict']['strict_status'] == 'INFEASIBLE'
            assert 'validation' not in result
            assert result['checkpoint_assignments'] == state['checkpoint_assignments']
            if mismatch == 'proof':
                state = {**state, 'strict_conflict': {**state['strict_conflict'], 'input_fingerprint': 'different-input'}}
            assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state))
            raise SystemExit('Interrupted after the first diagnostic incumbent')
        assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state))

    with pytest.raises(SystemExit, match='first diagnostic incumbent'):
        cp_sat.generate(claim['input'], 5, deterministic=True, checkpoint=save)
    reject_candidate = mismatch in {'assignments', 'model', 'expired'}
    with transaction(engine, write=True) as db:
        row = db.get(m.Job, job_id)
        if mismatch == 'assignments':
            row.resume_checkpoint = {**row.resume_checkpoint, 'checkpoint_assignments': []}
        if mismatch == 'model':
            row.resume_state = compress_state({**decompress_state(row.resume_state), 'key': 'different-model'})
        if mismatch == 'expired':
            row.created_at -= timedelta(days=h.settings.generation_resume_days + 1)
        expire(db, job_id)

    def stop_retried_search(snapshot, **kwargs):
        with transaction(engine) as db:
            row = db.get(m.Job, job_id)
            assert row.attempts == 2 and row.result is None
        assert kwargs['search_control']()['stop'] is True
        return {'status': 'needs_more_time', 'stop_reason': 'operator_stop', 'solver_status': 'UNKNOWN',
                'additions': [], 'removals': []}

    h.command('coordinator', 'job.stop_keep_best', {'reason': 'Keep only the confirmed schedule'}, job_id)
    monkeypatch.setattr(cp_sat, 'generate', stop_retried_search)
    assert h.process_jobs(solver_workers=1)
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        if reject_candidate:
            assert row.result['status'] == 'needs_more_time'
            assert not row.result['additions']
        else:
            assert row.result['status'] == 'candidate_with_gaps'
            assert row.result['additions'] and not row.result['validation']['valid']
            assert row.result.get('conflict') == (row.resume_checkpoint['strict_conflict'] if not mismatch else None)

    for suffix in ('', '?full=true', '/status'):
        view = h.get('coordinator', f'/api/jobs/{job_id}{suffix}')['job']
        assert view['status'] == 'succeeded'
        assert view['outcome'] == ('needs_more_time' if reject_candidate else 'partial')
        outcome = view['result']['generation_outcome']
        if not reject_candidate:
            assert outcome['strict_status'] == ('INFEASIBLE' if not mismatch else None)
        assert outcome['candidate'] == ('none' if reject_candidate else 'with_gaps')
        assert not outcome['optimality_proven']
        assert 'candidate_digest' not in view['result'] and 'checkpoint_assignments' not in view['result']


@pytest.mark.parametrize('has_solution', [False, True])
def test_worker_restart_preserves_spent_search_budget_and_validates_saved_hint(h, monkeypatch, has_solution):
    job_id = generation_job(h)
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    assert retry_write(engine, lambda db: worker.heartbeat_job(db, claim, {'stage': 'improving', 'search_elapsed_seconds': 290}))
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, {
        'key': 'prepared', 'model': 'data', 'hint': [1] if has_solution else [], 'has_solution': has_solution,
        'search_elapsed_seconds': 300}))
    assert retry_write(engine, lambda db: worker.heartbeat_job(db, claim, {'stage': 'improving', 'search_elapsed_seconds': 295}))
    retry_write(engine, lambda db: expire(db, job_id))
    called = []

    def resumed(snapshot, *, resume_state, search_control, **kwargs):
        called.append(True)
        assert has_solution and decompress_state(resume_state)['hint'] == [1]
        assert search_control()['spent_seconds'] == 300
        return {'status': 'candidate_feasible', 'input_fingerprint': snapshot['fingerprint'], 'additions': [], 'removals': []}

    monkeypatch.setattr(cp_sat, 'generate', resumed)
    worker.process_one(engine, settings=replace(h.settings, generation_engine='cp_sat'))
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.search_control['spent_seconds'] == 300
        if has_solution:
            assert row.result['status'] == 'candidate_feasible'
        else:
            assert row.status == 'failed' and row.error_code == 'WORKER_LEASE_EXPIRED' and row.result is None
        assert row.attempts == (2 if has_solution else 1)
    assert bool(called) == has_solution


@pytest.mark.parametrize('failure', ['permission', 'exception'])
def test_finish_failure_preserves_already_validated_proposal_evidence(h, failure):
    job_id = generation_job(h)
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    proposal = {'status': 'candidate_feasible', 'input_fingerprint': claim['input']['fingerprint'], 'additions': [], 'removals': []}
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim,
        {'key': worker.generation_preparation_key(claim['input']), 'model': 'data', 'hint': [1], 'result': proposal}))
    if failure == 'permission':
        with transaction(engine, write=True) as db:
            db.get(m.Identity, claim['requested_by']).disabled = True
    assert retry_write(engine, lambda db: worker.finish_job(db, claim, None, 'RuntimeError' if failure == 'exception' else None))
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'failed' and row.result == (None if failure == 'permission' else proposal)
        assert row.error_code == ('ACCESS_REVOKED' if failure == 'permission' else 'RuntimeError')
        assert row.resume_state is None and row.resume_checkpoint is None


@pytest.mark.parametrize(('error', 'stop_reason', 'kept'), [
    ('RuntimeError', None, False),
    (None, 'operator_stop', True),
])
def test_checkpointed_finish_retains_only_non_error_stops(budget_h, error, stop_reason, kept):
    h = budget_h
    job_id = generation_job(h)
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    worker.prepare_deferred_generation(engine, claim, h.settings)
    proposal = {'status': 'candidate_feasible', 'checkpointed': True,
                'input_fingerprint': claim['input']['fingerprint'], 'additions': [], 'removals': [],
                **({'stop_reason': stop_reason} if stop_reason else {})}
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim,
        {'key': worker.generation_preparation_key(claim['input']), 'model': 'data', 'hint': [1],
         'has_solution': True, 'checkpoint_assignments': [], 'result': proposal}))
    assert retry_write(engine, lambda db: worker.finish_job(db, claim, proposal, error))
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert (row.resume_state is not None and row.resume_checkpoint is not None) is kept
        assert ('resume_available' in (row.result or {})) is kept
        if kept:
            retained = {key: value for key, value in row.result.items() if key != 'resume_available'}
            assert row.input_snapshot['generation_manifest']['result']['hash'] == digest(retained)


@pytest.mark.parametrize('invalidate', ['inputs', 'permission'])
def test_finish_keeps_incoming_validated_proposal_without_a_prior_final_checkpoint(h, invalidate):
    job_id = generation_job(h)
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    proposal = {'status': 'candidate_feasible', 'input_fingerprint': claim['input']['fingerprint'], 'additions': [], 'removals': []}
    with transaction(engine, write=True) as db:
        if invalidate == 'inputs':
            db.get(m.Workspace, claim['input']['workspace']['id']).content_revision += 1
        else:
            db.get(m.Identity, claim['requested_by']).disabled = True
    assert retry_write(engine, lambda db: worker.finish_job(db, claim, proposal, None))
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.result == (proposal if invalidate == 'inputs' else None)
        assert row.status == ('succeeded' if invalidate == 'inputs' else 'failed')
        assert row.error_code == (None if invalidate == 'inputs' else 'ACCESS_REVOKED')
        assert row.resume_state is None and row.resume_checkpoint is None


def test_final_checkpoint_keeps_validated_proposal_after_input_invalidation(h):
    job_id = generation_job(h)
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    proposal = {'status': 'candidate_feasible', 'input_fingerprint': claim['input']['fingerprint'], 'additions': [], 'removals': []}
    with transaction(engine, write=True) as db:
        db.get(m.Workspace, claim['input']['workspace']['id']).content_revision += 1
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim,
        {'key': worker.generation_preparation_key(claim['input']), 'model': 'data', 'hint': [1], 'result': proposal}))
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'running' and row.result == proposal
        assert row.resume_state is not None and row.resume_checkpoint is not None
    retry_write(engine, lambda db: expire(db, job_id))
    assert retry_write(engine, worker.claim_job) is None
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded' and row.result == proposal


def test_revoked_final_checkpoint_preserves_proposal_if_worker_dies_before_finishing(h):
    # Keep the historical node name for the revoked-access case, which now drops the proposal.
    job_id = generation_job(h)
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    proposal = {'status': 'candidate_feasible', 'input_fingerprint': claim['input']['fingerprint'], 'additions': [], 'removals': []}
    with transaction(engine, write=True) as db:
        db.get(m.Identity, claim['requested_by']).disabled = True
    assert not retry_write(engine, lambda db: worker.checkpoint_job(db, claim,
        {'key': worker.generation_preparation_key(claim['input']), 'model': 'data', 'hint': [1], 'result': proposal}))
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.result is None and row.status == 'running'
        assert row.resume_state is None and row.resume_checkpoint is None
    retry_write(engine, lambda db: expire(db, job_id))
    assert retry_write(engine, worker.claim_job) is None
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'failed' and row.error_code == 'ACCESS_REVOKED'
        assert row.result is None
