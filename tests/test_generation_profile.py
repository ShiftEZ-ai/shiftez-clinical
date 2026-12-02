"""Record generation queue and worker timings on the existing synthetic scale fixture."""
import json
import logging
import os
import subprocess
import sys
import time
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from apps.api import main as api, models as m
from apps.api.db import make_engine, transaction
from apps.api.settings import Settings
from apps.api.snapshots import snapshot_hash
from apps.worker import main as worker
from packages.domain import cp_sat
from packages.domain.time import pin_clock
from tests.test_planning_groups_drafts import group
from tests.test_scheduler_performance import seed_department_preparation


def queue(harness, workspace, role='coordinator', **options):
    phases = {}

    class WriterTiming(logging.Handler):
        def emit(self, entry):
            if getattr(entry, 'command_kind', None) != 'job.create':
                return
            if entry.msg == 'write_lock_acquired':
                phases['locked'] = entry.created
            if entry.msg == 'write_phase_completed' and entry.phase == 'commit':
                phases['committed'] = entry.created

    logger = logging.getLogger('rota.db')
    previous_level = logger.level
    handler = WriterTiming()
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    started = time.perf_counter()
    try:
        job = harness.command(role, 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation', **options},
                              revision=workspace['revision'])['job']
        wall_seconds = time.perf_counter() - started
    finally:
        logger.removeHandler(handler)
        logger.setLevel(previous_level)
    return job, {'wall_seconds': wall_seconds, 'writer_seconds': phases['committed'] - phases['locked']}


def profile_worker(job_id):
    from ortools.init.python.init import OrToolsVersion
    from ortools.sat.python import cp_model

    settings = Settings(environment='test', generation_engine='cp_sat', database_url=os.environ['TEST_POSTGRES_URL'])
    engine = make_engine(settings.database_url, settings=settings)
    prepare = cp_sat._prepare
    solve = cp_model.CpSolver.solve
    builds = []
    native_calls = []
    phases = {}

    class WorkerTiming(logging.Handler):
        def emit(self, entry):
            if getattr(entry, 'job_id', None) != job_id:
                return
            if entry.msg == 'job_computation_finished':
                for key in ('request_preparation_seconds', 'worker_setup_seconds', 'solver_wall_seconds',
                            'result_preparation_seconds'):
                    phases[key] = getattr(entry, key)
            elif entry.msg == 'job_finished':
                phases['result_persistence_seconds'] = entry.result_persistence_seconds

    def timed_prepare(*args, **kwargs):
        started = time.perf_counter()
        build = {'start_seconds': started - worker_started}
        builds.append(build)
        try:
            prepared = prepare(*args, **kwargs)
            model = prepared.get('model')
            if model is not None:
                build.update(variables=len(model.proto.variables), constraints=len(model.proto.constraints))
            else:
                build['status'] = prepared.get('status')
            return prepared
        finally:
            build['wall_seconds'] = time.perf_counter() - started

    def timed_solve(solver, model, *args, **kwargs):
        started = time.perf_counter()
        status = solve(solver, model, *args, **kwargs)
        response = solver.response_proto
        row = {'start_seconds': started - worker_started, 'wall_seconds': time.perf_counter() - started,
               'native_wall_seconds': response.wall_time, 'deterministic_time': response.deterministic_time,
               'status': status.name, 'workers': solver.parameters.num_workers,
               'seed': solver.parameters.random_seed, 'presolve_enabled': solver.parameters.cp_model_presolve,
               'variables': len(model.proto.variables), 'constraints': len(model.proto.constraints)}
        if model.has_objective() and status in (cp_model.FEASIBLE, cp_model.OPTIMAL):
            row.update(objective=response.objective_value, best_bound=response.best_objective_bound)
        native_calls.append(row)
        return status

    handler = WorkerTiming()
    previous_level = worker.log.level
    worker.log.addHandler(handler)
    worker.log.setLevel(logging.INFO)
    cp_sat._prepare = timed_prepare
    cp_model.CpSolver.solve = timed_solve
    try:
        worker_started = time.perf_counter()
        cpu_started = time.process_time()
        assert worker.process_one(engine, settings=settings, solver_workers=1)
        wall_seconds = time.perf_counter() - worker_started
        cpu_seconds = time.process_time() - cpu_started
        peak_rss_kib = None
        if sys.platform.startswith('linux'):
            import resource
            peak_rss_kib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        with transaction(engine) as db:
            job = db.get(m.Job, job_id)
            assert job.status == 'succeeded', job.error_code
            # An expired job can replace the solver result with an older heartbeat.
            assert timedelta(0) <= job.completed_at - job.created_at < timedelta(days=settings.generation_resume_days)
            assert phases.keys() == {'request_preparation_seconds', 'worker_setup_seconds', 'solver_wall_seconds',
                                     'result_preparation_seconds', 'result_persistence_seconds'}
            return {'wall_seconds': wall_seconds, 'cpu_seconds': cpu_seconds, 'peak_rss_kib': peak_rss_kib,
                    'input_snapshot_sha256': snapshot_hash(job.input_snapshot),
                    'worker_phases': phases,
                    'outside_worker_phases_seconds': wall_seconds - sum(phases.values()),
                    'model_preparation_seconds': sum(row['wall_seconds'] for row in builds), 'builds': builds,
                    'native_calls': native_calls,
                    'python_version': sys.version.split()[0], 'native_version': OrToolsVersion.version_string(),
                    'solver_version': job.result.get('solver_version'), 'solver_workers': job.result.get('solver_workers'),
                    'first_native_incumbent_seconds': job.result.get('first_solution_seconds'),
                    'model_size': job.result.get('model_size'), 'objectives': job.result.get('objectives'),
                    'status': job.result.get('status'), 'solver_status': job.result.get('solver_status'),
                    'phase_timings': job.result.get('phase_timings')}
    finally:
        cp_sat._prepare = prepare
        cp_model.CpSolver.solve = solve
        worker.log.removeHandler(handler)
        worker.log.setLevel(previous_level)
        engine.dispose()


@pytest.mark.postgres
def test_generation_profile_at_department_scale(pg, request, tmp_path):
    harness = pg
    data, rule_versions = seed_department_preparation(harness)
    for client in harness.clients.values():
        client.close()
    harness.clients.clear()
    harness.settings = replace(harness.settings, generation_engine='cp_sat')
    harness.app = api.create_app(harness.settings, engine=harness.app.state.engine)
    harness.client('coordinator')
    harness.client('admin')
    workspace = harness.detail(data['workspace']['id'])['workspace']
    population = {'conditions': {'conditions': [{'field': 'person_ids', 'values': harness.seed['people']}]}}
    timings = {}
    for name, options in (('unscoped', {}), ('population', {'generation_scope': population})):
        job, timings[name] = queue(harness, workspace, **options)
        harness.command('coordinator', 'job.cancel', {'reason': 'Profile next request'}, job['id'], job['revision'])

    planning_group = group(harness, people=list(data['people']))
    workspace = harness.detail(workspace['id'])['workspace']
    if workspace['purpose'] != 'integrated':
        workspace = harness.command('admin', 'workspace.designate', {'reason': 'Use the synthetic group rota'},
                                    workspace['id'], workspace['revision'])['workspace']
    job, timings['group'] = queue(harness, workspace, planning_group_version_id=planning_group['id'], lookahead='none')
    harness.command('coordinator', 'job.cancel', {'reason': 'Profile next request'}, job['id'], job['revision'])
    job, timings['worker_request'] = queue(harness, workspace, role='admin', generation_options={'search_minutes': 1})

    env = {**os.environ, 'TEST_POSTGRES_URL': harness.settings.database_url}
    worker_report = tmp_path / 'worker.json'
    subprocess.run([sys.executable, '-m', 'tests.test_generation_profile', job['id'], str(worker_report),
                    m.now().isoformat()],
                   check=True, env=env)
    measurement = {'people': len(data['people']), 'sessions': len(data['shifts']),
                   'rule_versions': rule_versions, 'snapshot_rule_versions': len(data['policies']),
                   'queue': timings, 'worker': json.loads(worker_report.read_text(encoding='utf-8'))}
    request.node.user_properties.append(('generation_profile', json.dumps(measurement)))


if __name__ == '__main__':
    job_id, output, fixture_now = sys.argv[1:]
    pin_clock(fixture_now)
    Path(output).write_text(json.dumps(profile_worker(job_id)), encoding='utf-8')
