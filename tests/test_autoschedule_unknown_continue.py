"""SR-25: a timed-out attempt can keep its private model and continue with more time."""
import json
from copy import deepcopy
from datetime import timedelta

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import retry_write, transaction
from apps.api.services.generation_resume import prune_generation_resume
from apps.worker import main as worker
from packages.contracts.schemas import GenerationOptions
from packages.domain import cp_sat
from packages.domain.solver_control import SolverControl
from packages.domain.solver_resume import prepared_state, resume_key
from packages.domain.time import aware
from tests.test_autoschedule_budget_api import budget_h, exhausted, start
from tests.test_generation_stop_grace import stop_clock  # noqa: F401


def test_unknown_time_limit_keeps_preparation_through_finish_prune_continue_and_worker(budget_h, monkeypatch):
    h = budget_h
    _, job = start(h, {'search_minutes': 5})
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    options = GenerationOptions.model_validate(claim['input']['generation_options'])
    prepared = cp_sat._prepare(claim['input'], 3, 1, SolverControl(), options, False, False)
    assert 'model' in prepared, prepared
    state = prepared_state(resume_key(claim['input'], options, False, False), prepared)
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state))
    result = {'status': 'unknown_time_limit', 'algorithm_version': claim['input']['compiler_version'],
              'input_fingerprint': claim['input']['fingerprint'], 'additions': [], 'removals': []}
    assert retry_write(engine, lambda db: worker.finish_job(db, claim, result, None))
    detail = h.get('coordinator', '/api/jobs/' + job['id'])['job']
    history = h.get('coordinator', '/api/jobs?workspace_id=' + claim['input']['workspace']['id'])['jobs']
    assert detail['status'] == 'succeeded' and detail['outcome'] == 'needs_more_time'
    assert next(row for row in history if row['id'] == job['id'])['outcome'] == 'needs_more_time'
    retry_write(engine, lambda db: prune_generation_resume(db, days=h.settings.generation_resume_days))
    with transaction(engine) as db:
        previous = db.get(m.Job, job['id'])
        snapshot, saved = deepcopy(previous.input_snapshot), deepcopy(previous.resume_state)
        checkpoint = deepcopy(previous.resume_checkpoint)
        assert saved is not None and checkpoint is not None
    continued = h.command('coordinator', 'job.continue',
        {'minutes': 10, 'reason': 'Double the limit after an inconclusive run'}, job['id'])['job']
    assert continued['id'] != job['id'] and continued['status'] == 'queued'
    assert continued['effective_options']['search_minutes'] == 10
    assert continued['search_control'] == {'minutes': 10, 'stop': False}
    assert not {'resume_state', 'resume_checkpoint'}.intersection(continued)
    with transaction(engine) as db:
        previous, current = db.get(m.Job, job['id']), db.get(m.Job, continued['id'])
        assert previous.input_snapshot == snapshot and previous.result == result
        assert previous.resume_state is None and previous.resume_checkpoint is None
        assert current.resume_state == saved and current.resume_checkpoint == checkpoint
        assert current.input_fingerprint == previous.input_fingerprint
        assert current.search_control['spent_seconds'] == 0
        assert db.scalar(select(m.AuditEvent.id).where(m.AuditEvent.action == 'job.continue',
            m.AuditEvent.target_id == job['id'], m.AuditEvent.reason == 'Double the limit after an inconclusive run'))
    monkeypatch.setattr(cp_sat, '_prepare', lambda *args: pytest.fail('Continuation rebuilt its saved model'))
    assert worker.process_one(engine)
    with transaction(engine) as db:
        current = db.get(m.Job, continued['id'])
        assert current.status == 'succeeded' and current.result['status'] == 'candidate_feasible'
        assert current.result['preparation_reused'] and current.result['validation']['valid']


@pytest.mark.parametrize('last_run', ['stop_during_restore', 'cancel', 'incompatible'])
def test_three_generation_runs_bind_their_own_manifest_and_cumulative_time(budget_h, monkeypatch, last_run, stop_clock):
    from packages.domain import solver_resume
    from packages.domain.solver_control import StopGraceExpired
    from .test_solver_diagnostic_continuation import generation_views

    h = budget_h
    workspace, first = start(h, {'search_minutes': 5})
    engine = h.app.state.engine
    generate, stage, decompress = cp_sat.generate, SolverControl.stage, solver_resume.decompress_state
    restored = []
    controls = []

    def expire(control):
        control.stopped = True
        control.mark_stop('operator_stop')
        raise StopGraceExpired()

    def validating(control, name, **kwargs):
        if name == 'validating' and control.full_model_witness:
            expire(control)
        return stage(control, name, **kwargs)

    def run(snapshot, *, resume_state, progress, cancelled, search_control, **kwargs):
        continuation = snapshot.get('continuation') or {}
        current = 0 if continuation.get('previous_search_seconds') == 5 else 3 if continuation else 2
        control = SolverControl(progress, cancelled, search_control=lambda: {
            **search_control(), 'spent_seconds': current})
        controls.append(control)
        return generate(snapshot, 3, deterministic=True, resume_state=resume_state, _control=control, **kwargs)

    def restore(state, *, check=None):
        decoded = decompress(state, check=check)
        if state and check is not None:
            assert state['encoding'] == 'gzip' and decoded['model'] and decoded['prepared']
            restored.append(state['key'])
            if len(restored) == 2:
                expire(controls[-1])
        return decoded

    def manifest(job, predecessor, state):
        view = generation_views(h, workspace['id'], job['id'])[-1]
        receipt = view['result']['generation_manifest']
        assert receipt['job']['id'] == receipt['job']['run_id'] == job['id']
        assert receipt['job'].get('from_job_id') == predecessor
        assert receipt['job']['status'] == state
        if state == 'cancelled':
            with transaction(engine) as db:
                row = db.get(m.Job, job['id'])
                assert row.input_snapshot['generation_manifest'] == receipt
                assert receipt['job']['completed_at'] == aware(row.completed_at).isoformat()
                assert receipt['input_fingerprint'] == row.input_fingerprint
        evidence = h.get('coordinator', f"/api/jobs/{job['id']}/evidence")
        assert evidence['job_id'] == job['id'] and evidence['total'] == 0 and not evidence['candidates']
        if state != 'succeeded':
            assert receipt['result']['status'] is None and receipt['result']['hash'] is None
            assert 'candidate_evidence_ref' not in receipt['result']
        return receipt

    def continue_job(source):
        return h.command('coordinator', 'job.continue', {'reason': 'Continue the confirmed schedule'}, source['id'])['job']

    def check_time(job, source, earlier, current):
        for view in generation_views(h, workspace['id'], job['id']):
            assert view['continuation'] == {'from_job_id': source['id'], 'previous_search_seconds': earlier,
                'search_seconds': current, 'total_search_seconds': earlier + current}

    monkeypatch.setattr(cp_sat, 'generate', run)
    monkeypatch.setattr(SolverControl, 'stage', validating)
    monkeypatch.setattr(solver_resume, 'decompress_state', restore)
    assert worker.process_one(engine)
    first_manifest = manifest(first, None, 'succeeded')
    for view in generation_views(h, workspace['id'], first['id']):
        assert view['result']['score_completed'] is False and view['result']['search_elapsed_seconds'] == 2
    second = continue_job(first)
    manifest(second, first['id'], 'queued')
    assert worker.process_one(engine)
    assert len(restored) == 1
    check_time(second, first, 2, 3)
    second_manifest = manifest(second, first['id'], 'succeeded')
    if last_run == 'incompatible':
        with transaction(engine, write=True) as db:
            row = db.get(m.Job, second['id'])
            row.resume_checkpoint = {**row.resume_checkpoint, 'key': 'other-preparation'}
    third = continue_job(second)
    manifest(third, second['id'], 'queued')
    check_time(third, second, 5, 0)
    if last_run == 'cancel':
        h.command('coordinator', 'job.cancel', {'reason': 'Cancel before the next search'}, third['id'])
        manifest(third, second['id'], 'cancelled')
        check_time(third, second, 5, 0)
        fourth = continue_job(third)
        check_time(fourth, third, 5, 0)
    else:
        assert worker.process_one(engine)
        assert len(restored) == 2
        manifest(third, second['id'], 'succeeded')
        check_time(third, second, 5, 0)
        detail = generation_views(h, workspace['id'], third['id'])[0]['result']
        assert detail['solver_status'] == 'UNKNOWN' and detail['score_completed'] is False
        if last_run == 'incompatible':
            assert detail['status'] == 'needs_more_time' and not detail['additions']
        else:
            assert detail['checkpointed'] and detail['validation']['valid'] and detail['additions']
    assert manifest(first, None, 'succeeded') == first_manifest
    assert manifest(second, first['id'], 'succeeded') == second_manifest


def test_worker_lease_recovery_promotes_checkpoint_candidate_for_review_and_resume(budget_h, monkeypatch):
    from tests.test_autoschedule_budget_worker import expire, native_checkpoint
    from tests.test_cp_sat_generation import stop_before_completion_callback

    h = budget_h
    engine = h.app.state.engine
    for native in (False, True):
        _, job = start(h, {'search_minutes': 5})
        job_id = job['id']
        claim = retry_write(engine, worker.claim_job)
        assert claim['id'] == job_id
        state = native_checkpoint(claim['input'])
        state.update(state.pop('confirmed', None) or {})
        assert state['provisional'] is False and state['result']['additions']
        if not native:
            # Keep the native model and decision vector but substitute an unbound result envelope.
            assignments = [['checkpoint-session', 'checkpoint-person']]
            state.update(checkpoint_assignments=assignments, result={
                **state['result'], 'checkpoint_assignments': assignments, 'additions': [], 'removals': [],
            })
        assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state))
        h.command('coordinator', 'job.stop_keep_best', {'reason': 'Keep the confirmed schedule'}, job_id)
        retry_write(engine, lambda db: expire(db, job_id))
        with monkeypatch.context() as stopped:
            stopped.setattr(SolverControl, 'solve', stop_before_completion_callback)
            assert h.process_jobs(solver_workers=1)
        detail = h.get('coordinator', f'/api/jobs/{job_id}?full=true')['job']
        assert detail['status'] == 'succeeded' and detail['solver_status'] == 'UNKNOWN'
        result = detail['result']
        with transaction(engine) as db:
            row = db.get(m.Job, job_id)
            assert row.attempts == 2
            assert row.resume_checkpoint['checkpoint_assignments'] == state['checkpoint_assignments']
            if native:
                assert row.result['additions'] == state['result']['additions']
        if native:
            assert detail['outcome'] == 'partial' and result['status'] == 'candidate_feasible'
            assert result['checkpointed'] and result['validation']['valid'] and result['validation']['fingerprint']
            assert result['resume_available'] and not result['optimality_proven']
            assert 'checkpoint_assignments' not in result
            # Older workers could duplicate resume-only pairs in both public result sources.
            legacy_pairs = [['checkpoint-session', 'checkpoint-person']]
            with transaction(engine, write=True) as db:
                row = db.get(m.Job, job_id)
                row.result = {**row.result, 'checkpoint_assignments': legacy_pairs}
                db.flush()
                row.result_summary = {**row.result_summary, 'result': {
                    **row.result_summary['result'], 'checkpoint_assignments': legacy_pairs}}
            for suffix in ('', '?full=true', '/status'):
                view = h.get('coordinator', f'/api/jobs/{job_id}{suffix}')['job']
                assert view['outcome'] == 'partial'
                public = json.dumps(view)
                assert all(value not in public for value in (
                    'checkpoint_assignments', 'checkpoint-person', 'checkpoint-session',
                    '_checkpoint_recovery', '_scoped_cover_key', '_scoped_cover_policy',
                    '_advisory_catalogue_slot', '_candidate_preparation_key', 'candidate_digest'))
            continued = h.command('coordinator', 'job.continue',
                {'minutes': 10, 'reason': 'Continue the confirmed schedule'}, job_id)['job']
            assert continued['status'] == 'queued'
            with transaction(engine) as db:
                row = db.get(m.Job, continued['id'])
                assert row.resume_state and row.resume_checkpoint['checkpoint_assignments'] == state['checkpoint_assignments']
                assert row.input_snapshot['continuation']['from_job_id'] == job_id
        else:
            assert detail['outcome'] == result['status'] == 'needs_more_time'
            assert not result.get('checkpointed') and not result.get('validation')
            assert not result.get('additions') and not result.get('removals')


@pytest.mark.parametrize('status', ['failed', 'cancelled'])
def test_checkpointed_failed_or_cancelled_run_can_continue_without_changing_options(budget_h, status):
    h = budget_h
    _, job = start(h, {'search_minutes': 5, 'target_score': 90})
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    candidate = {'status': 'candidate_with_gaps', 'checkpointed': True,
                 'algorithm_version': claim['input']['compiler_version'],
                 'input_fingerprint': claim['input_fingerprint'], 'additions': [], 'removals': [],
                 'checkpoint_assignments': []}
    state = {'key': worker.generation_preparation_key(claim['input']), 'hint': [], 'has_solution': True,
             'checkpoint_assignments': [], 'result': candidate}
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state))
    with transaction(engine, write=True) as db:
        row = db.get(m.Job, job['id'])
        row.status, row.completed_at = status, m.now()
        row.result = candidate
    continued = h.command('coordinator', 'job.continue',
                          {'reason': 'Continue the saved checkpoint'}, job['id'])
    assert continued['job']['status'] == 'queued'
    assert continued['job']['effective_options']['target_score'] == 90
    with transaction(engine) as db:
        current = db.get(m.Job, continued['job']['id'])
        assert current.resume_checkpoint is not None
        assert current.input_snapshot['continuation']['from_job_id'] == job['id']


@pytest.mark.parametrize('status', ['candidate_feasible', 'candidate_with_gaps', 'requirements_conflict',
    'invalid_inputs', 'unsupported_rules', 'unsupported_size', 'model_invalid', 'translation_error', 'cancelled', None])
def test_continue_still_refuses_other_result_statuses(budget_h, status):
    h = budget_h
    _, job = start(h)
    exhausted(h, job)
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Job, job['id'])
        row.result = {'status': status}
    reply = h.command('coordinator', 'job.continue', {'minutes': 10, 'reason': 'Refuse a non-continuable outcome'},
                      job['id'], status=409)
    assert reply['error']['code'] == 'JOB_STATE'
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Job, job['id']).result == {'status': status}
        assert not db.scalar(select(m.AuditEvent.id).where(m.AuditEvent.action == 'job.continue'))


@pytest.mark.parametrize('change,code', [('stale', None), ('limit', 'SEARCH_MINUTES_LIMIT'),
                                      ('compiler', 'STALE_SCHEDULER'), ('role', 'FORBIDDEN')])
def test_unknown_time_limit_preserves_continuation_safety_gates(budget_h, change, code):
    h = budget_h
    workspace, job = start(h)
    exhausted(h, job)
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Job, job['id'])
        row.result = {'status': 'unknown_time_limit', 'algorithm_version': row.input_snapshot['compiler_version']}
        if change == 'stale':
            db.get(m.Workspace, workspace['id']).content_revision += 1
        elif change == 'compiler':
            row.input_snapshot = {**row.input_snapshot, 'compiler_version': 'stale-compiler'}
    reply = h.command('staff' if change == 'role' else 'coordinator', 'job.continue',
        {'minutes': 61 if change == 'limit' else 10, 'reason': 'Retain the existing safety checks'},
        job['id'], status=422 if change == 'limit' else 403 if change == 'role' else 409 if code else 200)
    if code:
        assert reply['error']['code'] == code
    else:
        assert reply['job']['input_fingerprint'] == job['input_fingerprint']
