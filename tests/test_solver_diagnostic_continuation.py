"""An incomplete proposal continues the strict search without rebuilding its inputs."""
import copy
import json
import logging
import time
from dataclasses import replace
from datetime import timedelta
from threading import Event, get_ident

import pytest

from packages.contracts.schemas import GenerationOptions, JobResult
from packages.domain import cp_sat, solver_resume
from packages.domain.solver_control import SolverControl
from packages.domain.validation import finding_observations
from tests.test_autoschedule_budget_api import budget_h, start
from tests.test_scheduler_performance import _budget
from tests.test_solver_search_budget import store_checkpoints


def shortfall(h, *, quota=False, people=None, cover_maximum=1):
    person = h.seed['people'][0]
    typ = h.configure('assignment_types', {
        'name': 'Synthetic bounded shortfall', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': cover_maximum}]}})['record']['id']
    h.policy({'kind': 'minimum_cover', 'minimum': 2})
    if quota:
        h.policy({'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
                  'metric': 'duties', 'comparison': 'minimum', 'amount': 2}, {'person_id': person})
    data = h.snapshot(h.shift(h.workspace(), typ=typ, people=[])['workspace'])
    selected_people = [person] if people is None else list(people)
    data['people'] = {pid: data['people'][pid] for pid in selected_people}
    return data


@pytest.mark.parametrize('quota', [False, True])
def test_diagnostic_continues_once_and_keeps_maximum_and_blocking_findings(h, monkeypatch, quota):
    data = shortfall(h, quota=quota)
    original = cp_sat._prepare
    preparations = []

    def prepare(*args, **kwargs):
        started = time.process_time()
        result = original(*args, **kwargs)
        preparations.append(time.process_time() - started)
        return result

    monkeypatch.setattr(cp_sat, '_prepare', prepare)
    progress = []
    result = cp_sat.generate(data, 3, deterministic=True, _diagnostic_continuation=True, progress=progress.append)
    assert result['status'] == 'candidate_with_gaps', result
    assert result['diagnostic_proposal'] and result['diagnostic_continued'] and result['preparation_reused']
    assert result['conflict']['strict_status'] == 'INFEASIBLE' and result['conflict']['proven']
    assert len(preparations) == 1
    assert any(not row['diagnostic_proposal'] for row in progress if row['stage'] == 'preparing')
    assert any(row['diagnostic_proposal'] for row in progress if row['stage'] == 'ready')
    assert len(result['additions']) == 1 and not result['removals']
    assert not result['validation']['valid'] and not result['optimality_proven']
    codes = {f['code'] for f in finding_observations(result['validation']) if f['severity'] == 'error'}
    assert 'SCOPED_COVERAGE_GAP' in codes
    assert ('QUOTA_BELOW_MINIMUM' in codes) is quota
    if quota:
        assert next(row for row in result['objectives'] if row['name'] == 'diagnostic_minima')['value'] > 0
    assert 'MAXIMUM_PARTICIPANTS' not in codes
    print('single diagnostic preparation CPU seconds', preparations[0])


def test_diagnostic_continuation_survives_checkpoint_and_never_reprepares(h, monkeypatch):
    assert_checkpoint_proof_binding(h, monkeypatch, 'matching')


@pytest.mark.parametrize('binding', ['fingerprint', 'implementation_error', 'preparation'])
def test_diagnostic_continuation_rejects_unbound_checkpoint_proof(h, monkeypatch, binding):
    assert_checkpoint_proof_binding(h, monkeypatch, binding)


def assert_checkpoint_proof_binding(h, monkeypatch, binding):
    from apps.worker.main import RESUME_CHECKPOINT_FIELDS

    data, saved = shortfall(h, quota=True), []
    original = cp_sat.generate(data, 3, deterministic=True, checkpoint=store_checkpoints(saved), _diagnostic_continuation=True)
    assert original['status'] == 'candidate_with_gaps', original
    [state] = saved
    native = {key: val for key, val in state.items() if key not in RESUME_CHECKPOINT_FIELDS}
    checkpoint = {key: val for key, val in state.items() if key in (RESUME_CHECKPOINT_FIELDS | {'key'}) and key != 'result'}
    if binding == 'preparation':
        native['key'] = 'different-preparation'
    else:
        monkeypatch.setattr(cp_sat, '_prepare', lambda *args: pytest.fail('Diagnostic continuation rebuilt preparation'))
    if binding == 'fingerprint':
        checkpoint['strict_conflict']['input_fingerprint'] = 'different-run'
    if binding == 'implementation_error':
        checkpoint['strict_conflict']['implementation_error'] = True
    resume = {**solver_resume.compress_state(native), 'checkpoint': checkpoint}
    progress = []
    resumed = cp_sat.generate(data, 3, deterministic=True, resume_state=resume, progress=progress.append,
                              diagnostic_proposal=binding == 'preparation')
    assert resumed['status'] == 'candidate_with_gaps', resumed
    assert resumed['preparation_reused'] is (binding != 'preparation')
    assert resumed['diagnostic_proposal']
    assert resumed.get('conflict') == (original['conflict'] if binding == 'matching' else None)
    assert resumed['generation_outcome']['strict_status'] == ('INFEASIBLE' if binding == 'matching' else None)
    assert progress and all(row['diagnostic_proposal'] for row in progress)
    assert resumed['additions'] == original['additions'] and resumed['removals'] == original['removals']


def test_preparation_preserves_live_coverage_and_rebuilds_format_four(h, monkeypatch):
    data, options = shortfall(h, quota=True), GenerationOptions()
    prepared = cp_sat._prepare(data, 3, 1, SolverControl(), options, False, False)
    key = solver_resume.resume_key(data, options, False, False)
    restored = solver_resume.restore(solver_resume.prepared_state(key, prepared), key)
    assert restored['live_coverage']
    assert solver_resume.pack(restored['live_coverage']) == solver_resume.pack(prepared['live_coverage'])
    with monkeypatch.context() as legacy:
        legacy.setattr(solver_resume, 'PREPARATION_FORMAT', 4)
        key = solver_resume.resume_key(data, options, False, False)
    state = solver_resume.prepared_state(key, {name: value for name, value in prepared.items()
                                              if name != 'live_coverage'})
    assert solver_resume.restore(state, solver_resume.resume_key(data, options, False, False)) is None
    original, preparations = cp_sat._prepare, []

    def prepare(*args, **kwargs):
        current = original(*args, **kwargs)
        assert current['live_coverage']
        preparations.append(True)
        return current

    monkeypatch.setattr(cp_sat, '_prepare', prepare)
    result = cp_sat.generate(data, 3, deterministic=True, _diagnostic_continuation=True,
                             resume_state=solver_resume.compress_state(state))
    assert preparations == [True]
    assert result['status'] == 'candidate_with_gaps', result
    assert result['diagnostic_continued'] and not result['validation']['valid']


def test_worker_checkpoint_keeps_diagnostic_mode_without_rewriting_preparation(h, monkeypatch):
    from apps.api import models as m
    from apps.api.db import retry_write, transaction
    from apps.worker import main as worker
    from apps.worker.main import prepare_deferred_generation
    from packages.domain.solver_rules import COMPILER_VERSION

    data = shortfall(h, quota=True)
    workspace = h.detail(data['workspace']['id'])['workspace']
    job_id = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation',
                       'generation_options': {'on_conflict': 'continue_flagged'}},
                       revision=workspace['revision'])['job']['id']
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        job = db.get(m.Job, job_id)
        job.input_snapshot = {**job.input_snapshot, 'generation_engine': 'cp_sat', 'compiler_version': COMPILER_VERSION}
    claim = retry_write(engine, worker.claim_job)
    prepare_deferred_generation(engine, claim, replace(h.settings, generation_engine='cp_sat'))
    options = GenerationOptions.model_validate(claim['input'].get('generation_options', {}))
    key = solver_resume.resume_key(claim['input'], options, False, False)
    prepared = cp_sat._prepare(claim['input'], 3, 1, SolverControl(), options, False, False)
    state = solver_resume.prepared_state(key, prepared)
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state))
    with transaction(engine) as db:
        original = copy.deepcopy(db.get(m.Job, job_id).resume_state)
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, {
        'key': key, 'diagnostic_proposal': True, 'hint': [], 'has_solution': False}))
    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        assert job.resume_state == original
        assert job.resume_checkpoint['diagnostic_proposal']
        resume = {**job.resume_state, 'checkpoint': job.resume_checkpoint}
    monkeypatch.setattr(cp_sat, '_prepare', lambda *args: pytest.fail('Recovered worker rebuilt preparation'))
    result = cp_sat.generate(claim['input'], 3, deterministic=True, resume_state=resume)
    assert result['status'] == 'candidate_with_gaps', result
    assert result['preparation_reused'] and result['diagnostic_proposal']
    assert not result['validation']['valid']


def test_feasibility_model_never_relaxes_the_minimum(h):
    result = cp_sat.generate(shortfall(h, quota=True), 3, feasibility_only=True, deterministic=True, _diagnostic_continuation=True)
    assert result['status'] == 'requirements_conflict', result
    assert not result['additions'] and not result['removals']
    assert not result['diagnostic_proposal']


def test_diagnostic_continuation_never_relaxes_a_mandatory_people_ceiling(h):
    data = shortfall(h)
    h.policy({'kind': 'maximum_participants', 'maximum': 0})
    data = h.snapshot(h.detail(data['workspace']['id'])['workspace'])
    result = cp_sat.generate(data, 3, deterministic=True, _diagnostic_continuation=True)
    assert result['status'] == 'candidate_with_gaps', result
    assert result['diagnostic_proposal'] and result['diagnostic_continued']
    assert not result['additions'] and not result['removals']
    codes = {f['code'] for f in finding_observations(result['validation']) if f['severity'] == 'error'}
    assert 'COVERAGE_GAP' in codes and 'SCOPED_COVERAGE_GAP' in codes
    assert 'SCOPED_PARTICIPANT_LIMIT' not in codes


def test_coverage_search_does_not_plateau_stop_with_unfilled_places(h, monkeypatch):
    data = shortfall(h)
    original = SolverControl.solve
    checked = []

    def solve(control, solver, model, tier):
        if tier == 0:
            checked.append(control.stall_seconds)
        return original(control, solver, model, tier)

    monkeypatch.setattr(SolverControl, 'solve', solve)
    result = cp_sat.generate(data, 3, diagnostic_proposal=True)
    assert result['status'] == 'candidate_with_gaps', result
    assert checked and all(value is None for value in checked)


def generation_views(h, workspace_id, job_id):
    path = f'/api/jobs/{job_id}'
    history = h.get('coordinator', f'/api/jobs?workspace_id={workspace_id}')['jobs']
    views = (h.get('coordinator', path)['job'], h.get('coordinator', path + '?full=true')['job'],
             h.get('coordinator', path + '/status')['job'], next(row for row in history if row['id'] == job_id))
    from apps.api.serialization import JOB_RESULT_VISIBILITY
    # The internal visibility flag never leaves the API, private rows included.
    assert all(JOB_RESULT_VISIBILITY not in (view.get('result') or {}) for view in views)
    return views


@pytest.mark.parametrize('binding', ['matching', 'different_input', 'missing_error_flag'])
def test_legacy_conflict_reads_and_continue_use_the_same_input_proof(budget_h, binding):
    from sqlalchemy import update
    from apps.api import models as m
    from apps.api.db import retry_write, transaction
    from apps.api.serialization import JOB_RESULT_VISIBILITY
    from apps.worker import main as worker

    h = budget_h
    h.policy({'kind': 'restriction'})
    workspace, job = start(h, {'on_conflict': 'report'})
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)

    def save(state):
        assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state))

    result = cp_sat.generate(claim['input'], 3, deterministic=True, checkpoint=save)
    assert result['status'] == 'requirements_conflict'
    assert retry_write(engine, lambda db: worker.finish_job(db, claim, result, None))
    with transaction(engine, write=True) as db:
        row = db.get(m.Job, job['id'])
        assert row.resume_state and row.resume_checkpoint['strict_conflict']
        conflict = dict(result['conflict'])
        if binding == 'different_input':
            conflict['input_fingerprint'] = 'different input'
        if binding == 'missing_error_flag':
            conflict.pop('implementation_error')
        stop = result['search_stop'] if binding == 'matching' else {
            'reason': 'operator_stop', 'search_seconds': 1, 'detail': 'Private staged notes'}
        raw = {**row.result, 'checkpointed': True, 'conflict': conflict, 'search_stop': stop}
        indexed = {key: value for key, value in row.read_metadata['result'].items() if key != JOB_RESULT_VISIBILITY}
        db.execute(update(m.Job).where(m.Job.id == row.id).values(
            result=raw, read_metadata={**row.read_metadata, 'result': indexed}, revision=m.Job.revision + 1))

    expected = 'requirements_conflict' if binding == 'matching' else 'needs_more_time'
    for view in generation_views(h, workspace['id'], job['id']):
        assert view['result']['status'] == expected
        assert view['result']['resume_available']
        assert view['search_stop']['reason'] == ('conflict' if binding == 'matching' else 'operator_stop')
    current = h.command('coordinator', 'job.continue', {'reason': 'Continue from search evidence'}, job['id'])['job']
    with transaction(engine) as db:
        row = db.get(m.Job, current['id'])
        assert bool(row.input_snapshot.get('diagnostic_proposal')) is (binding == 'matching')
        assert row.input_snapshot['generation_options']['on_conflict'] == (
            'continue_flagged' if binding == 'matching' else 'report')
        assert row.resume_state['key'] == row.resume_checkpoint['key']


def assert_no_proposal(views, status):
    for view in views:
        assert view['status'] == status
        result = view['result'] or {}
        assert not str(result.get('status')).startswith('candidate_')
        assert (result.get('generation_outcome') or {}).get('candidate', 'none') == 'none'
        assert not {'additions', 'removals', 'change_count'} & result.keys()
        assert not {'resume_state', 'resume_checkpoint'} & view.keys()


def assert_completion_manifest(row, history):
    from apps.api.snapshots import snapshot_hash
    from packages.domain.time import aware

    manifest = row.input_snapshot['generation_manifest']
    assert manifest == row.read_metadata['result']['generation_manifest'] == history['result']['generation_manifest']
    assert manifest['job']['id'] == manifest['job']['run_id'] == row.id
    assert manifest['job']['status'] == row.status == 'succeeded'
    assert aware(manifest['job']['completed_at']) == aware(row.completed_at)
    assert manifest['baseline'] == row.input_snapshot['baseline']
    assert manifest['result']['status'] == row.result['status']
    assert manifest['result']['hash'] == snapshot_hash(row.result)
    assert manifest['result']['candidate_hash'] == snapshot_hash(
        {key: row.result[key] for key in ('additions', 'removals')})
    return manifest


def commit_worker_checkpoint(engine, job_id, state):
    from apps.api import models as m
    from apps.api.db import retry_write
    from apps.worker import main as worker

    def write(db):
        row = db.get(m.Job, job_id)
        return worker.checkpoint_job(db, {'id': job_id, 'attempt': row.attempts}, state)

    assert retry_write(engine, write)


def test_worker_generation_enables_same_job_diagnostic_continuation(budget_h, monkeypatch):
    assert_diagnostic_worker_outcome(budget_h, monkeypatch, 'completed')


@pytest.mark.parametrize('ending', ['pending_expiry', 'heartbeat_expiry', 'pruned_expiry',
                                   'proof_only', 'proof_lease', 'proof_error',
                                    'incumbent_error', 'unbound_incumbent_error',
                                   'matching_proof', 'mismatched_proof', 'late_heartbeat'])
def test_worker_diagnostic_recovery_retains_only_bound_evidence(budget_h, monkeypatch, ending):
    assert_diagnostic_worker_outcome(budget_h, monkeypatch, ending)


def assert_diagnostic_worker_outcome(h, monkeypatch, ending):
    from apps.api import models as m
    from apps.api.db import retry_write, transaction
    from apps.worker import main as worker
    from .test_autoschedule_budget_worker import expire

    data = shortfall(h, quota=True)
    workspace = h.detail(data['workspace']['id'])['workspace']
    job_id = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation',
                       'generation_options': {'on_conflict': 'continue_flagged'}},
                       revision=workspace['revision'])['job']['id']
    engine = h.app.state.engine
    generate = cp_sat.generate
    proof, incumbents, renewals = [], [], []
    failed = ending.endswith('_error')
    unbound = ending in {'mismatched_proof', 'unbound_incumbent_error'}
    proof_only = ending in {'proof_only', 'proof_lease', 'proof_error'}
    expired = ending.endswith('_expiry')
    watch_heartbeat = ending in {'heartbeat_expiry', 'pruned_expiry'}
    heartbeat_write = Event()
    monkeypatch.setattr(worker, 'GENERATION_HEARTBEAT_SECONDS', .01 if watch_heartbeat else 60)

    if watch_heartbeat:
        worker_thread = get_ident()
        checkpoint_job = worker.checkpoint_job

        def observe_checkpoint(db, claim, state, **kwargs):
            alive = checkpoint_job(db, claim, state, **kwargs)
            if get_ident() != worker_thread and state.get('score_verified') and (state.get('result') or {}).get('additions'):
                renewals.append(alive)
                heartbeat_write.set()
            return alive

        monkeypatch.setattr(worker, 'checkpoint_job', observe_checkpoint)

    def age_job():
        with transaction(engine, write=True) as db:
            db.get(m.Job, job_id).created_at -= timedelta(days=h.settings.generation_resume_days + 1)

    def run(snapshot, *, checkpoint, **kwargs):
        assert kwargs['_diagnostic_continuation']
        assert snapshot['workspace']['id'] == workspace['id']
        control = SolverControl(kwargs['progress'], kwargs['cancelled'], search_control=kwargs['search_control'])

        def save(state):
            result = state.get('result') or {}
            reset = state.get('diagnostic_proposal') and state.get('has_solution') is False
            if reset:
                assert not result and not state['hint']
                proof.append(copy.deepcopy(state['strict_conflict']))
            if unbound and state.get('strict_conflict'):
                state = {**state, 'strict_conflict': {**state['strict_conflict'], 'input_fingerprint': 'different-run'}}
            confirmed = result.get('checkpointed') and result.get('additions') and state.get('score_verified')
            if confirmed:
                incumbents.append(copy.deepcopy(result))
                if ending in {'pending_expiry', 'heartbeat_expiry'}:
                    age_job()
            checkpoint(state)
            if ending == 'completed' or not (reset and proof_only or confirmed and not proof_only):
                return
            if ending == 'proof_lease':
                raise SystemExit('Simulated worker loss before the diagnostic search')
            if failed:
                raise RuntimeError('Simulated diagnostic worker error')
            if watch_heartbeat:
                assert heartbeat_write.wait(5), 'The heartbeat did not write the confirmed incumbent'
                if ending == 'pruned_expiry':
                    age_job()
                    assert worker.prune_generation_state(engine.execution_options(), settings=h.settings) == 0
                with transaction(engine, write=True) as db:
                    job = db.get(m.Job, job_id)
                    assert job.resume_checkpoint['strict_conflict'] == proof[0]
                    assert job.result is None and job.resume_checkpoint['result']['checkpointed']
                    assert job.resume_checkpoint['score_verified']
            if ending == 'pending_expiry':
                with transaction(engine) as db:
                    job = db.get(m.Job, job_id)
                    assert job.result is None and not job.resume_checkpoint['has_solution']
            control.stopped = True
            control.mark_stop('operator_stop')
            control.stop_deadline = 0
            control.check_stop_grace()

        return generate(snapshot, 3, deterministic=True, checkpoint=save, _control=control, **kwargs)

    monkeypatch.setattr(cp_sat, 'generate', run)
    if ending == 'proof_lease':
        with pytest.raises(SystemExit, match='before the diagnostic search'):
            worker.process_one(engine)
        retry_write(engine, lambda db: expire(db, job_id, exhausted=True))
        worker.process_one(engine)
    else:
        assert worker.process_one(engine)
    if watch_heartbeat:
        assert renewals and all(renewals)
    [strict] = proof
    assert strict['strict_status'] == 'INFEASIBLE' and strict['proven']
    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        assert job.status == ('failed' if failed else 'succeeded'), job.error_code
        assert job.error_code == ('RuntimeError' if failed else None)
        result = job.result
        resumable = not expired and not failed and ending != 'completed'
        assert bool(job.resume_state and job.resume_checkpoint) is resumable
        assert bool((result or {}).get('resume_available')) is resumable
    if failed and unbound:
        assert incumbents and result is None
        for view in generation_views(h, workspace['id'], job_id):
            assert view['status'] == view['outcome'] == 'failed'
            assert view['error_code'] == 'RuntimeError'
            assert not (view.get('result') or {}).get('generation_outcome', {}).get('strict_status')
        rejected = h.command('coordinator', 'job.continue', {'reason': 'Continue the interrupted run'},
                             job_id, status=409)
        assert rejected['error']['code'] == 'JOB_STATE'
        return
    assert not result['optimality_proven']
    if ending == 'completed':
        assert result['status'] == 'candidate_with_gaps' and not result['validation']['valid']
        assert result['diagnostic_continued'] and result['preparation_reused']
        return

    if proof_only or failed:
        assert bool(incumbents) is not proof_only
        assert result['status'] == ('failed' if failed else 'needs_more_time')
        assert not result['additions'] and not result['removals'] and not result.get('checkpointed')
    else:
        [kept] = incumbents
        assert result['status'] == 'candidate_with_gaps' and not result['validation']['valid']
        assert result['checkpointed'] and result['additions'] == kept['additions'] and result['removals'] == kept['removals']
    expected_proof = None if unbound else strict
    assert result.get('conflict') == expected_proof
    strict_status = 'INFEASIBLE' if expected_proof else None
    for view in generation_views(h, workspace['id'], job_id):
        assert view['status'] == ('failed' if failed else 'succeeded')
        assert view['outcome'] == ('failed' if failed else 'needs_more_time' if proof_only else 'partial')
        if failed:
            assert view['error_code'] == 'RuntimeError'
            assert JobResult.model_validate(view['result']).status == 'failed'
        assert view['solver_status'] == view['result']['solver_status'] == 'UNKNOWN'
        assert view['result']['generation_outcome'] == {
            'status': strict_status or 'UNKNOWN', 'strict_status': strict_status,
            'candidate': 'none' if proof_only or failed else 'with_gaps', 'optimality_proven': False,
        }
        assert 'checkpoint_assignments' not in view['result']

    if expired or failed:
        rejected = h.command('coordinator', 'job.continue', {'reason': 'Continue from the saved candidate'},
                             job_id, status=409)
        assert rejected['error']['code'] == 'JOB_STATE'
    elif ending in {'matching_proof', 'mismatched_proof', 'late_heartbeat'}:
        continued = h.command('coordinator', 'job.continue', {'minutes': 2, 'reason': 'Continue diagnostic search'},
                              job_id)['job']
        with transaction(engine) as db:
            next_job = db.get(m.Job, continued['id'])
            assert next_job.resume_state['encoding'] == 'gzip'
            assert next_job.resume_checkpoint.get('strict_conflict') == expected_proof
        monkeypatch.setattr(cp_sat, 'generate', lambda snapshot, **kwargs: generate(snapshot, 3, deterministic=True, **kwargs))
        if ending == 'late_heartbeat':
            assert_reclaim_keeps_durable_result(h, monkeypatch, continued, generate)
        else:
            assert worker.process_one(engine)
        for view in generation_views(h, workspace['id'], continued['id']):
            assert view['status'] == 'succeeded' and view['outcome'] == 'partial'
            assert view['result']['generation_outcome']['strict_status'] == strict_status
            assert view['solver_status'] in {'OPTIMAL', 'FEASIBLE'}
        full = h.get('coordinator', f"/api/jobs/{continued['id']}?full=true")['job']['result']
        assert full['preparation_reused'] and not full['optimality_proven']
        assert full.get('conflict') == expected_proof
        assert all(row.get('input_fingerprint') != 'different-run' for row in full.get('diagnostics', []))


def assert_reclaim_keeps_durable_result(h, monkeypatch, continued, generate):
    from sqlalchemy import select
    from apps.api import models as m
    from apps.api.db import retry_write, transaction
    from apps.api.serialization import CANDIDATE_EVIDENCE_REF
    from apps.worker import main as worker
    from packages.domain.input_manifest import digest
    from .test_autoschedule_budget_worker import expire

    engine = h.app.state.engine
    pending = {}
    persist_result = worker.persist_generation_result

    def run(snapshot, *, checkpoint, **kwargs):
        def save(state):
            if result := state.get('result'):
                pending[bool(result.get('checkpointed'))] = copy.deepcopy(state)
            checkpoint(state)

        return generate(snapshot, 3, deterministic=True, checkpoint=save, **kwargs)

    def persist(engine, claim, result, **kwargs):
        assert result['continuation']['from_job_id'] and 'continuation' not in pending[False]['result']
        assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, pending[False]))
        with transaction(engine) as db:
            row = db.get(m.Job, claim['id'])
            assert row.result == result and row.search_control['spent_seconds'] == result['search_elapsed_seconds']
        assert persist_result(engine, claim, result, **kwargs)
        # Replay the snapshots the heartbeat could have captured before canonical persistence.
        for old in (pending[True], pending[False]):
            assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, old))
            with transaction(engine) as db:
                assert db.get(m.Job, claim['id']).result == result
        raise SystemExit('Simulated loss after the durable result')

    monkeypatch.setattr(cp_sat, 'generate', run)
    monkeypatch.setattr(worker, 'persist_generation_result', persist)
    with pytest.raises(SystemExit, match='loss after the durable result'):
        worker.process_one(engine)
    retry_write(engine, lambda db: expire(db, continued['id']))
    assert retry_write(engine, worker.claim_job) is None
    assert retry_write(engine, worker.claim_job) is None
    views = generation_views(h, continued['workspace_id'], continued['id'])
    with transaction(engine) as db:
        row = db.get(m.Job, continued['id'])
        assert row.attempts == 1
        manifest = assert_completion_manifest(row, views[-1])
        reference = manifest['result'][CANDIDATE_EVIDENCE_REF]
        assert reference == row.result[CANDIDATE_EVIDENCE_REF]
        evidence = list(db.scalars(select(m.JobCandidateEvidence.payload)
            .where(m.JobCandidateEvidence.job_id == row.id).order_by(m.JobCandidateEvidence.ordinal)))
        assert len(evidence) == reference['count'] and digest(evidence) == reference['digest']
        assert all(view['continuation'] == row.result['continuation'] for view in views)
    page = h.get('coordinator', f"/api/jobs/{continued['id']}/evidence?limit=1")
    assert page['total'] == len(evidence) and page['candidates'] == evidence[:1]


@pytest.mark.parametrize('stored', ['mismatched-key', 'key-only'])
def test_worker_continue_keeps_rebuilt_preparation(budget_h, monkeypatch, stored):
    from apps.api import models as m
    from apps.api.db import transaction
    from apps.worker import main as worker
    from .test_generation_population import create

    h = budget_h
    workspace = h.detail(shortfall(h, quota=True)['workspace']['id'])['workspace']
    job = create(h, workspace, generation_options={'on_conflict': 'continue_flagged'})
    engine, generate = h.app.state.engine, cp_sat.generate
    preparations = []

    def stop_after_strict_proof(snapshot, *, checkpoint, **kwargs):
        control = SolverControl(kwargs['progress'], kwargs['cancelled'], search_control=kwargs['search_control'])

        def save(state):
            if 'model' in state:
                assert not state.get('strict_conflict')
                preparations.append(state['key'])
            checkpoint(state)
            if state.get('diagnostic_proposal') and not state['has_solution']:
                assert state['strict_conflict']['strict_status'] == 'INFEASIBLE'
                control.stopped = True
                control.mark_stop('operator_stop')
                control.stop_deadline = 0
                control.check_stop_grace()

        return generate(snapshot, 3, deterministic=True, checkpoint=save, _control=control, **kwargs)

    monkeypatch.setattr(cp_sat, 'generate', stop_after_strict_proof)
    assert worker.process_one(engine)
    with transaction(engine, write=True) as db:
        row = db.get(m.Job, job['id'])
        key = row.resume_state['key']
        assert row.result['status'] == 'needs_more_time'
        if stored == 'mismatched-key':
            row.resume_checkpoint = {**row.resume_checkpoint, 'key': 'different-preparation'}
        else:
            row.resume_state = solver_resume.compress_state({'key': key})

    def continue_job(previous):
        return h.command('coordinator', 'job.continue', {'reason': 'Continue diagnostic search'}, previous['id'])['job']

    rebuilt = continue_job(job)
    assert worker.process_one(engine)
    assert preparations == [key, key]
    with transaction(engine) as db:
        row = db.get(m.Job, rebuilt['id'])
        assert solver_resume.restore(solver_resume.decompress_state(row.resume_state), key) is not None
        assert row.resume_checkpoint['key'] == key
        assert row.resume_checkpoint['strict_conflict']['strict_status'] == 'INFEASIBLE'

    resumed = continue_job(rebuilt)
    monkeypatch.setattr(cp_sat, 'generate', lambda snapshot, **kwargs: generate(snapshot, 3, deterministic=True, **kwargs))
    assert worker.process_one(engine)
    for view in generation_views(h, workspace['id'], resumed['id']):
        assert view['outcome'] == 'partial' and view['result']['generation_outcome']['strict_status'] == 'INFEASIBLE'
        assert view['solver_status'] in {'FEASIBLE', 'OPTIMAL'}
    full = h.get('coordinator', f"/api/jobs/{resumed['id']}?full=true")['job']['result']
    assert full['preparation_reused'] and not full['optimality_proven']


@pytest.mark.parametrize('boundary', ['staged_error', 'lost_error_receipt', 'interrupted_completion',
                                      'stopped_completion', 'cancelled'])
def test_worker_reclaim_checks_native_score_evidence_when_finish_is_lost(budget_h, monkeypatch, boundary):
    from ortools.sat.python import cp_model
    from sqlalchemy import update

    from apps.api import models as m
    from apps.api.db import retry_write, transaction
    from apps.worker import main as worker
    from .test_autoschedule_budget_worker import expire
    from .test_generation_population import apply, create

    h = budget_h
    workspace = h.shift(h.workspace(), people=[])['workspace']
    job = create(h, workspace, generation_options={'shortlist_width': 0})
    engine, job_id = h.app.state.engine, job['id']
    generate, solve = cp_sat.generate, SolverControl.solve
    interrupted, second_attempt, legacy_results, live = [], [], [], []
    staged = boundary == 'staged_error'
    valid_incumbent = boundary == 'interrupted_completion'
    stopped = boundary == 'stopped_completion'
    cancelled = boundary == 'cancelled'

    def run(snapshot, *, checkpoint, **kwargs):
        report = kwargs.pop('progress')

        def progress(value):
            report(value)
            if cancelled and value.get('solution') and not live:
                def write(db):
                    row = db.get(m.Job, job_id)
                    return worker.heartbeat_job(db, {'id': job_id, 'attempt': row.attempts}, value)

                assert retry_write(engine, write)
                live.append(value['solution'])

        def save(state):
            checkpoint(state)
            if not interrupted and (state.get('result') or {}).get('checkpointed'):
                assert not state['score_verified']
                commit_worker_checkpoint(engine, job_id, state)
                assert_no_proposal(generation_views(h, workspace['id'], job_id), 'running')
                if cancelled:
                    legacy_results.append(copy.deepcopy(state['result']))
                interrupted.append(state['hint'][:])

        return generate(snapshot, 3, deterministic=True, checkpoint=save, progress=progress, **kwargs)

    def reject_score_completion(control, solver, model, tier):
        if tier is None:
            assert interrupted, 'Score completion started before a native incumbent was saved'
            if valid_incumbent or stopped or cancelled:
                raise SystemExit('Simulated loss before score completion')
            # A contradiction in the compiled score model leaves the earlier coverage model satisfiable.
            model.add_bool_or([])
        status = solve(control, solver, model, tier)
        if tier is None:
            assert status == cp_model.INFEASIBLE
        return status

    def lose_finish(db, claim, result, error, **kwargs):
        assert result['status'] == 'translation_error' and error is None
        assert ((db.get(m.Job, job_id).result or {}).get('status') == 'translation_error') is staged
        raise SystemExit('Simulated loss of terminal write')

    monkeypatch.setattr(SolverControl, 'solve', reject_score_completion)
    monkeypatch.setattr(cp_sat, 'generate', run)
    with monkeypatch.context() as crash:
        crash.setattr(worker, 'finish_job', lose_finish)
        if not staged:
            crash.setattr(worker, 'persist_generation_result', lambda *args, **kwargs: False)
        with pytest.raises(SystemExit, match='loss before score completion' if valid_incumbent or stopped or cancelled
                           else 'loss of terminal write'):
            worker.process_one(engine)
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'running'
        assert row.resume_checkpoint['hint'] == interrupted[0] and not row.resume_checkpoint['score_verified']
        assert 'result' not in row.resume_checkpoint
        if not staged:
            assert row.result is None and row.result_summary is None

    if cancelled:
        [legacy] = legacy_results

        def install_legacy_projection(db):
            row = db.get(m.Job, job_id)
            retained = {'status': legacy['status'], 'change_count': len(legacy['additions']) + len(legacy['removals']),
                'generation_outcome': {'status': 'UNKNOWN', 'candidate': 'with_gaps', 'strict_status': None,
                                       'optimality_proven': False}}
            db.execute(update(m.Job).where(m.Job.id == job_id).values(
                result=legacy, result_summary={'result': legacy},
                read_metadata={**row.read_metadata, '_result_visible': True, 'result': retained},
                revision=m.Job.revision + 1))

        retry_write(engine, install_legacy_projection)
        assert_no_proposal(generation_views(h, workspace['id'], job_id), 'running')
        assert h.get('coordinator', f'/api/jobs/{job_id}/status?events=true')['job']['progress']['solution'] == live[0]
        cancelled_job = h.command('coordinator', 'job.cancel', {'reason': 'Cancel the search'}, job_id)['job']
        assert_no_proposal([cancelled_job], 'cancelled')
        with transaction(engine) as db:
            row = db.get(m.Job, job_id)
            assert row.result is None and row.resume_checkpoint['hint'] == interrupted[0]
        # A previous worker may have left the stale projection on an already terminal row.
        retry_write(engine, install_legacy_projection)
        assert_no_proposal(generation_views(h, workspace['id'], job_id), 'cancelled')
        retry_write(engine, lambda db: db.execute(update(m.Job).where(m.Job.id == job_id)
                                                   .values(status='succeeded', revision=m.Job.revision + 1)))
        assert_no_proposal(generation_views(h, workspace['id'], job_id), 'succeeded')
        assert apply(h, workspace, job, status=422)['error']['code'] == 'NO_CANDIDATE'
        assert not h.detail(workspace)['shifts'][0]['participants']
        return

    def check_restarted_incumbent(control, solver, model, tier):
        assert not staged, 'A durable terminal error must complete without another solve'
        if not second_attempt:
            assert tier is None, 'The reclaimed worker must check its saved native decisions before searching'
            assert [list(variable.domain) for variable in list(model.proto.variables)[:len(interrupted[0])]] == [
                [value, value] for value in interrupted[0]]
        second_attempt.append(tier)
        if stopped:
            assert control.stopped
            control.last_solve_deterministic_time = 0
            return cp_model.UNKNOWN
        return (solve if valid_incumbent else reject_score_completion)(control, solver, model, tier)

    monkeypatch.setattr(SolverControl, 'solve', check_restarted_incumbent)
    if stopped:
        h.command('coordinator', 'job.stop_keep_best', {'reason': 'Keep only a verified solution'}, job_id)
        monkeypatch.setattr(cp_sat, '_prepare', lambda *args: pytest.fail('Stopped reclaim rebuilt its native preparation'))
    retry_write(engine, lambda db: expire(db, job_id))
    worker.process_one(engine)
    assert bool(second_attempt) is not staged
    for view in generation_views(h, workspace['id'], job_id):
        assert view['attempts'] == (1 if staged else 2)
        if valid_incumbent:
            assert view['outcome'] == 'complete' and view['result']['status'] == 'candidate_feasible'
            assert view['solver_status'] in {'FEASIBLE', 'OPTIMAL'}
        elif stopped:
            assert view['outcome'] == view['result']['status'] == 'needs_more_time'
            assert view['solver_status'] == 'UNKNOWN' and view['search_stop']['reason'] == 'operator_stop'
            assert not view['result'].get('change_count') and not view['result']['generation_outcome']['optimality_proven']
        else:
            assert view['outcome'] == 'failed' and view['result']['status'] == 'translation_error'
            assert view['solver_status'] == 'UNKNOWN' and view['search_stop']['reason'] == 'failed'
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert bool(row.result['additions']) is valid_incumbent and not row.result['removals']
        if stopped:
            assert row.resume_state and row.resume_checkpoint and not row.resume_checkpoint['score_verified']
        else:
            assert row.resume_state is None and row.resume_checkpoint is None


def test_worker_reclaim_does_not_publish_a_canonical_rejection(budget_h, monkeypatch):
    from apps.api import models as m
    from apps.api.db import retry_write, transaction
    from apps.worker import main as worker
    from .test_autoschedule_budget_worker import expire
    from .test_generation_population import create

    h = budget_h
    workspace = h.detail(shortfall(h)['workspace']['id'])['workspace']
    job_id = create(h, workspace, generation_options={'on_conflict': 'continue_flagged'})['id']
    engine, generate, evaluate = h.app.state.engine, cp_sat.generate, cp_sat.evaluate
    confirmed = []

    def run(snapshot, *, checkpoint, **kwargs):
        def save(state):
            checkpoint(state)
            result = state.get('result') or {}
            if result.get('checkpointed') and result.get('additions') and state.get('score_verified') and not confirmed:
                commit_worker_checkpoint(engine, job_id, state)
                confirmed.append(result['additions'][0])

        return generate(snapshot, 3, deterministic=True, checkpoint=save, **kwargs)

    def find_overlap(data, **kwargs):
        result = evaluate(data, **kwargs)
        if not confirmed:
            return result
        addition = confirmed[0]
        finding = {'code': 'TIME_OVERLAP', 'severity': 'error', 'message': 'Synthetic overlap',
                   'shift_id': addition['shift_id'], 'person_id': addition['participant']['person_id']}
        return {**result, 'valid': False, 'error_count': result['error_count'] + 1,
                'findings': [*result['findings'], finding]}

    def lose_finish(db, claim, result, error, **kwargs):
        assert result['status'] == 'translation_error' and error is None
        assert not result['additions'] and not result['removals']
        raise SystemExit('Simulated loss after canonical rejection')

    monkeypatch.setattr(cp_sat, 'generate', run)
    monkeypatch.setattr(cp_sat, 'evaluate', find_overlap)
    monkeypatch.setattr(worker, 'evaluate', find_overlap)
    with monkeypatch.context() as crash:
        crash.setattr(worker, 'persist_generation_result', lambda *args, **kwargs: False)
        crash.setattr(worker, 'finish_job', lose_finish)
        with pytest.raises(SystemExit, match='loss after canonical rejection'):
            worker.process_one(engine)
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'running' and row.result is None
        assert row.resume_checkpoint['result']['checkpointed'] and row.resume_checkpoint['score_verified']

    retry_write(engine, lambda db: expire(db, job_id))
    assert retry_write(engine, worker.claim_job) is None
    for view in generation_views(h, workspace['id'], job_id):
        assert view['attempts'] == 1 and view['outcome'] == 'failed'
        result = view['result']
        assert result['status'] == 'translation_error'
        assert not (result.get('change_count') or result.get('additions') or result.get('removals'))
        assert view['solver_status'] == 'UNKNOWN' and view['search_stop']['reason'] == 'failed'


@pytest.mark.parametrize('boundary', ['finish', 'reclaim', 'write_timeout'])
def test_terminal_continue_receipt_survives_staging_and_timeout(budget_h, monkeypatch, caplog, boundary):
    from apps.api import models as m
    from apps.api.db import DatabaseWriteTimeout, retry_write, transaction
    from apps.api.logging_setup import JsonFormatter
    from apps.worker import main as worker
    from .test_autoschedule_budget_worker import expire

    h = budget_h
    workspace, previous = start(h)
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)

    def finish_previous(db):
        result = worker.needs_more_time(db.get(m.Job, previous['id']))
        return worker.finish_job(db, claim, {**result, 'search_elapsed_seconds': 2}, None)

    assert retry_write(engine, finish_previous)
    job_id = h.command('coordinator', 'job.continue', {'reason': 'Continue the synthetic run'}, previous['id'])['job']['id']
    with transaction(engine, write=True) as db:
        row, predecessor = db.get(m.Job, job_id), db.get(m.Job, previous['id'])
        assert 'generation_manifest' not in row.input_snapshot
        if boundary == 'reclaim':
            row.input_snapshot = {**row.input_snapshot, 'generation_manifest': predecessor.input_snapshot['generation_manifest']}
    before = generation_views(h, workspace['id'], job_id)[-1]
    assert not (before['result'] or {}).get('generation_manifest')
    expected = {'from_job_id': previous['id'], 'previous_search_seconds': 2, 'search_seconds': 3, 'total_search_seconds': 5}
    terminal = {'status': 'translation_error', 'solver_status': 'UNKNOWN', 'score': None,
                'search_elapsed_seconds': 3, 'additions': [], 'removals': []}
    persist = worker.persist_generation_result
    stages = []

    def stage(engine, claim, result, *, deadline):
        assert claim['id'] == job_id and claim['attempt'] == 1
        stages.append(True)
        if boundary == 'write_timeout':
            raise DatabaseWriteTimeout()
        assert persist(engine, claim, result, deadline=deadline)
        if boundary == 'reclaim':
            raise SystemExit('Simulated loss after staging the terminal error')
        return True

    monkeypatch.setattr(cp_sat, 'generate', lambda snapshot, **kwargs: terminal.copy())
    monkeypatch.setattr(worker, 'persist_generation_result', stage)
    with caplog.at_level(logging.WARNING, logger=worker.log.name):
        if boundary == 'reclaim':
            with pytest.raises(SystemExit, match='loss after staging the terminal error'):
                worker.process_one(engine)
            retry_write(engine, lambda db: expire(db, job_id))
            assert retry_write(engine, worker.claim_job) is None
        else:
            assert worker.process_one(engine)
    assert stages == [True]

    warnings = [json.loads(JsonFormatter().format(record)) for record in caplog.records
                if record.getMessage() == 'generation_error_receipt_write_timeout']
    if boundary == 'write_timeout':
        [warning] = warnings
        assert {key: value for key, value in warning.items() if key != 'ts'} == {
            'level': 'WARNING', 'logger': worker.log.name, 'message': 'generation_error_receipt_write_timeout',
            'error_code': 'DatabaseWriteTimeout',
        }
    else:
        assert not warnings
    views = generation_views(h, workspace['id'], job_id)
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded' and row.attempts == 1 and row.error_code is None
        assert row.result == {**terminal, 'continuation': expected}
        assert row.search_control['spent_seconds'] == 3
        assert_completion_manifest(row, views[-1])
    for view in views:
        assert view['outcome'] == 'failed' and view['result']['status'] == 'translation_error'
        assert view['continuation'] == view['result']['continuation'] == expected


@pytest.mark.parametrize('boundary', ['reclaim', 'stop', 'legacy_stop', 'replaced'])
def test_recovered_scoped_native_candidate_reaches_apply(budget_h, monkeypatch, boundary):
    from apps.api import models as m
    from apps.api.db import retry_write, transaction
    from apps.api.services import jobs
    from apps.worker import main as worker
    from .test_autoschedule_budget_worker import expire
    from .test_generation_population import apply, create, scope

    h = budget_h
    person = h.seed['people'][0]
    workspace = h.shift(h.workspace(), people=[])['workspace']
    previous = create(h, workspace, scope('person_ids', person))
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    worker.prepare_deferred_generation(engine, claim, h.settings)
    assert retry_write(engine, lambda db: worker.finish_job(db, claim, {
        **worker.needs_more_time(db.get(m.Job, claim['id'])), 'search_elapsed_seconds': 2}, None))
    job = h.command('coordinator', 'job.continue', {'reason': 'Continue the scoped search'}, previous['id'])['job']
    job_id = job['id']
    expected = {'from_job_id': previous['id'], 'previous_search_seconds': 2, 'search_seconds': 3, 'total_search_seconds': 5}
    generate = cp_sat.generate

    def run(snapshot, *, checkpoint, **kwargs):
        report = kwargs['progress']
        control = SolverControl(lambda value: report({**value, 'search_elapsed_seconds': 0}),
                                kwargs['cancelled'], search_control=kwargs['search_control'])

        def save(state):
            # Use a durable clock sample for this lifecycle check regardless of native wall time.
            checkpoint({**state, 'search_elapsed_seconds': 0})
            result = state.get('result') or {}
            if result.get('additions') and result.get('checkpointed') and state.get('score_verified'):
                commit_worker_checkpoint(engine, job_id, {**state, 'search_elapsed_seconds': 3})
                assert_no_proposal(generation_views(h, workspace['id'], job_id), 'running')
                if boundary == 'replaced':
                    hint = list(state['hint'])
                    hint[0] = 1 - hint[0]
                    replacement = {**state, 'hint': hint, 'checkpoint_assignments': [],
                        'score_verified': False, 'search_elapsed_seconds': 3,
                        'result': {**result, 'additions': [], 'removals': []}}
                    checkpoint(replacement)
                    commit_worker_checkpoint(engine, job_id, replacement)
                    with transaction(engine) as db:
                        row = db.get(m.Job, job_id)
                        assert row.result is None and row.result_summary is None
                        assert row.resume_checkpoint['hint'] == hint and 'result' not in row.resume_checkpoint
                    assert_no_proposal(generation_views(h, workspace['id'], job_id), 'running')
                if boundary in {'stop', 'legacy_stop'}:
                    control.search_spent = 0
                    control.stopped = True
                    control.mark_stop('operator_stop')
                    control.stop_deadline = 0
                    control.check_stop_grace()
                raise SystemExit('Simulated loss after a checked scoped incumbent')

        return generate(snapshot, 3, deterministic=True, checkpoint=save, _control=control, **kwargs)

    monkeypatch.setattr(cp_sat, 'generate', run)
    # Save at the callback boundary above, before the real heartbeat; leave a positive write allowance.
    heartbeat = (worker.JOB_LEASE_SECONDS - h.settings.db_pool_timeout_seconds) / 2
    assert heartbeat > 0
    monkeypatch.setattr(worker, 'GENERATION_HEARTBEAT_SECONDS', heartbeat)
    if boundary in {'stop', 'legacy_stop'}:
        assert worker.process_one(engine)
    else:
        with pytest.raises(SystemExit, match='loss after a checked scoped incumbent'):
            worker.process_one(engine)
        retry_write(engine, lambda db: expire(db, job_id, exhausted=boundary == 'replaced'))
        assert retry_write(engine, worker.claim_job) is None
        assert retry_write(engine, worker.claim_job) is None
    views = generation_views(h, workspace['id'], job_id)
    if boundary == 'replaced':
        assert all(view['outcome'] == view['result']['status'] == 'needs_more_time' for view in views)
        assert all(view['result'].get('change_count', 0) == 0 for view in views)
        assert apply(h, workspace, job, status=422)['error']['code'] == 'NO_CANDIDATE'
        assert not h.detail(workspace)['shifts'][0]['participants']
        return
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert_completion_manifest(row, views[-1])
        assert row.result['continuation'] == expected and row.search_control['spent_seconds'] == 3
    for view in views:
        assert view['attempts'] == 1 and view['status'] == 'succeeded' and view['outcome'] == 'partial'
        assert view['result_stale'] is False and view['currency'] == 'current'
        assert view['result']['generation_scope'] == job['generation_scope']
        assert view['result']['generation_scope_source'] == jobs.catalogue_proof_identity()['source_digest']
        assert view['continuation'] == view['result']['continuation'] == expected
        assert view['result']['change_count'] == 1 and view['result']['score_completed'] is False
        assert view['result'].get('score') is None and not view['result']['generation_outcome']['optimality_proven']
        assert not {'checkpoint_validated', 'checkpoint_assignments'} & view['result'].keys()
        if boundary == 'reclaim':
            assert 'solver_status' not in view
        else:
            assert view['solver_status'] == 'UNKNOWN' and view['search_stop']['reason'] == 'operator_stop'
            assert view['search_stop']['search_seconds'] == 3

    if boundary in {'stop', 'legacy_stop'}:
        if boundary == 'legacy_stop':
            with transaction(engine, write=True) as db:
                row = db.get(m.Job, job_id)
                row.result = {key: value for key, value in row.result.items()
                              if key not in {'continuation', 'search_elapsed_seconds'}}
        next_job = h.command('coordinator', 'job.continue', {'reason': 'Continue the remaining search'}, job_id)['job']
        expected_next = {'from_job_id': job_id, 'previous_search_seconds': 5, 'search_seconds': 0, 'total_search_seconds': 5}
        assert next_job['continuation'] == expected_next
        with transaction(engine) as db:
            row = db.get(m.Job, next_job['id'])
            assert row.search_control['spent_seconds'] == 0 and row.input_snapshot['continuation'] == expected_next
            assert row.resume_checkpoint['score_verified'] and 'result' not in row.resume_checkpoint
        return

    for role in ('staff', 'approver'):
        for suffix in ('', '?full=true', '/status'):
            denied = h.get(role, f'/api/jobs/{job_id}{suffix}', status=403)
            assert denied['error']['code'] == 'FORBIDDEN'
        denied = h.command(role, 'generation.apply',
                           {'workspace_id': workspace['id'], 'job_id': job_id, 'reason': 'Apply reviewed proposal'},
                           revision=workspace['revision'], status=403)
        assert denied['error']['code'] == 'FORBIDDEN'

    with monkeypatch.context() as stale:
        stale.setattr(jobs, 'catalogue_proof_identity', lambda: {'source_digest': 'different-build'})
        assert apply(h, workspace, job, status=409)['error']['code'] == 'STALE_SCHEDULER'
        assert not h.detail(workspace)['shifts'][0]['participants']
    applied = apply(h, workspace, job)
    assert applied['reconciliation']['status'] == 'applied'
    [assignment] = h.detail(workspace)['shifts'][0]['participants']
    assert assignment['person_id'] == person and assignment['source_run_id'] == job_id
    assert assignment['source_actor_id'] == job['requested_by'] == h.seed['identities']['coordinator']


@pytest.mark.cpu_budget
def test_reused_diagnostic_preparation_cpu_budget(h):
    data = shortfall(h, quota=True)
    options, control = GenerationOptions(), SolverControl()
    started = time.process_time()
    prepared = cp_sat._prepare(copy.deepcopy(data), 3, 1, control, options, False, False)
    preparation_seconds = time.process_time() - started
    key = solver_resume.resume_key(data, options, False, False)
    assert key == solver_resume.resume_key(data, options, False, True)
    assert key == solver_resume.resume_key({**data, 'diagnostic_proposal': True}, options, False, True)
    state = solver_resume.prepared_state(key, prepared)
    original = str(prepared['model'].proto)
    started = time.process_time()
    restored = solver_resume.restore(state, key)
    cp_sat._diagnostic_mode(restored, True)
    elapsed = time.process_time() - started
    assert restored['result']['diagnostic_proposal']
    assert len(restored['model'].proto.variables) == len(prepared['model'].proto.variables)
    assert str(restored['model'].proto) != original
    assert elapsed < _budget(1), elapsed
    print('diagnostic preparation vs restore/domain switch CPU seconds', preparation_seconds, elapsed)
