"""Record generation queue and worker timings on the existing synthetic scale fixture."""
import cProfile
import json
import logging
import os
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from apps.api import main as api, models as m
from apps.api.db import make_engine, transaction
from apps.api.settings import Settings
from apps.worker import main as worker
from packages.domain import cp_sat, solver_resume
from tests.test_planning_groups_drafts import group
from tests.test_scheduler_performance import seed_department_preparation


def queue(harness, workspace, role='coordinator', **options):
    profile = cProfile.Profile()
    execute = api.execute
    phases = {}

    class WriterTiming(logging.Handler):
        def emit(self, entry):
            if getattr(entry, 'command_kind', None) != 'job.create':
                return
            if entry.msg == 'write_lock_acquired':
                phases['locked'] = entry.created
            if entry.msg == 'write_phase_completed' and entry.phase == 'commit':
                phases['committed'] = entry.created

    def profiled_execute(*args, **kwargs):
        return profile.runcall(execute, *args, **kwargs)

    logger = logging.getLogger('rota.db')
    previous_level = logger.level
    handler = WriterTiming()
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    api.execute = profiled_execute
    started = time.perf_counter()
    try:
        job = harness.command(role, 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation', **options},
                              revision=workspace['revision'])['job']
        wall_seconds = time.perf_counter() - started
    finally:
        api.execute = execute
        logger.removeHandler(handler)
        logger.setLevel(previous_level)
    return job, {'wall_seconds': wall_seconds, 'writer_seconds': phases['committed'] - phases['locked']}


def timed(totals, name, function):
    def run(*args, **kwargs):
        started = time.perf_counter()
        try:
            return function(*args, **kwargs)
        finally:
            totals[name] += time.perf_counter() - started
    return run


def profile_worker(job_id):
    settings = Settings(environment='test', generation_engine='cp_sat', database_url=os.environ['TEST_POSTGRES_URL'])
    engine = make_engine(settings.database_url, settings=settings)
    originals = {(cp_sat, '_prepare'): cp_sat._prepare,
                 (solver_resume, 'prepared_state'): solver_resume.prepared_state,
                 (solver_resume, 'compress_state'): solver_resume.compress_state,
                 (worker, 'checkpoint_job'): worker.checkpoint_job, (worker, 'retry_write'): worker.retry_write}
    totals = {'model_preparation_seconds': 0.0, 'checkpoint_pack_seconds': 0.0, 'checkpoint_compress_seconds': 0.0,
              'checkpoint_write_seconds': 0.0}
    # Heartbeats write from another thread; attribute only this thread's preparation write.
    writing = threading.local()

    def checkpoint_job(db, claim, state, *, prepared=None, **options):
        if prepared is not None:
            writing.preparation = True
        return originals[worker, 'checkpoint_job'](db, claim, state, prepared=prepared, **options)

    def retry_write(engine, operation, *args, **kwargs):
        # The durable write of the immutable preparation, including retried transactions and the commit.
        writing.preparation = False
        started = time.perf_counter()
        try:
            return originals[worker, 'retry_write'](engine, operation, *args, **kwargs)
        finally:
            if writing.preparation:
                totals['checkpoint_write_seconds'] += time.perf_counter() - started

    cp_sat._prepare = timed(totals, 'model_preparation_seconds', cp_sat._prepare)
    solver_resume.prepared_state = timed(totals, 'checkpoint_pack_seconds', solver_resume.prepared_state)
    solver_resume.compress_state = timed(totals, 'checkpoint_compress_seconds', solver_resume.compress_state)
    worker.checkpoint_job, worker.retry_write = checkpoint_job, retry_write
    try:
        started = time.perf_counter()
        assert cProfile.Profile().runcall(worker.process_one, engine, settings=settings, solver_workers=1)
        wall_seconds = time.perf_counter() - started
        with transaction(engine) as db:
            job = db.get(m.Job, job_id)
            assert job.status == 'succeeded', job.error_code
            return {'wall_seconds': wall_seconds, **totals,
                    'status': job.result.get('status'), 'solver_status': job.result.get('solver_status'),
                    'phase_timings': job.result.get('phase_timings')}
    finally:
        for (module, name), function in originals.items():
            setattr(module, name, function)
        engine.dispose()


@pytest.mark.postgres
def test_generation_profile_at_department_scale(pg, request, tmp_path):
    harness = pg
    # PostgreSQL stores 1,001 rule versions. The reachable snapshot carries the 12 active rules.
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
    subprocess.run([sys.executable, '-m', 'tests.test_generation_profile', job['id'], str(worker_report)],
                   check=True, env=env)
    measurement = {'people': len(data['people']), 'sessions': len(data['shifts']),
                   'rule_versions': rule_versions, 'snapshot_rule_versions': len(data['policies']),
                   'queue': timings, 'worker': json.loads(worker_report.read_text(encoding='utf-8'))}
    request.node.user_properties.append(('generation_profile', json.dumps(measurement)))


if __name__ == '__main__':
    job_id, output = sys.argv[1:]
    Path(output).write_text(json.dumps(profile_worker(job_id)), encoding='utf-8')
