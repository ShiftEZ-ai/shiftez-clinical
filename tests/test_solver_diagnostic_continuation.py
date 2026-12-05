"""An incomplete proposal continues the strict search without rebuilding its inputs."""
import copy
import time
from dataclasses import replace
from datetime import timedelta
from threading import Event, get_ident

import pytest

from packages.contracts.schemas import GenerationOptions, JobResult
from packages.domain import cp_sat, solver_resume
from packages.domain.cp_sat_score import SCORE_SCALE
from packages.domain.generation_outcome import DIAGNOSTIC_PROPOSAL_MESSAGE
from packages.domain.solver_control import SolverControl, StopGraceExpired
from packages.domain.validation import finding_observations
from tests.test_autoschedule_budget_api import budget_h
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
        objectives = {row['name']: row['value'] for row in result['objectives']}
        assert objectives['diagnostic_minima'] == 1
        assert objectives['diagnostic_minimum_depth'] == SCORE_SCALE
    assert 'MAXIMUM_PARTICIPANTS' not in codes
    print('single diagnostic preparation CPU seconds', preparations[0])


def test_diagnostic_continuation_survives_checkpoint_and_never_reprepares(h, monkeypatch):
    data, saved = shortfall(h, quota=True), []
    original = cp_sat.generate(data, 3, deterministic=True, checkpoint=store_checkpoints(saved), _diagnostic_continuation=True)
    assert original['status'] == 'candidate_with_gaps', original
    monkeypatch.setattr(cp_sat, '_prepare', lambda *args: pytest.fail('Diagnostic continuation rebuilt preparation'))
    progress = []
    resumed = cp_sat.generate(data, 3, deterministic=True, resume_state=solver_resume.compress_state(saved[0]), progress=progress.append)
    assert resumed['status'] == 'candidate_with_gaps', resumed
    assert resumed['preparation_reused'] and resumed['diagnostic_proposal']
    assert resumed['conflict'] == original['conflict']
    assert progress and all(row['diagnostic_proposal'] for row in progress)
    assert resumed['additions'] == original['additions'] and resumed['removals'] == original['removals']


def test_preparation_reuses_legacy_key_for_its_input_snapshot(h, monkeypatch):
    data, options = shortfall(h), GenerationOptions()
    prepared = cp_sat._prepare(data, 3, 1, SolverControl(), options, False, False)
    legacy_key = solver_resume.resume_key(data, options, False, False, legacy=True)
    assert legacy_key != solver_resume.resume_key(data, options, False, False)
    state = solver_resume.compress_state(solver_resume.prepared_state(legacy_key, prepared))

    monkeypatch.setattr(cp_sat, '_prepare', lambda *args: pytest.fail('Legacy checkpoint rebuilt preparation'))
    result = cp_sat.generate(data, 3, deterministic=True, _diagnostic_continuation=True, resume_state=state)
    assert result['status'] == 'candidate_with_gaps' and result['preparation_reused']


@pytest.mark.parametrize('diagnostic', [False, True])
def test_restored_solver_preparation_uses_current_safety_scope(h, monkeypatch, diagnostic):
    from .test_resources_calendars import update

    person = h.seed['people'][0]
    rank = h.configure('categories', {'name': 'Synthetic expiring restriction rank',
        'starts_on': '2026-01-01'})['record']
    h.command('coordinator', 'membership.create', {'person_id': person,
        'category_id': rank['id'], 'starts_on': '2026-01-01'})
    if diagnostic:
        h.policy({'kind': 'minimum_cover', 'minimum': 2})
    draft = h.shift(h.workspace(), people=[])['workspace']
    update(h, 'categories', rank, ends_on='2026-10-04')
    h.policy({'kind': 'restriction'}, {'conditions': {'conditions': [
        {'field': 'category_ids', 'op': 'any', 'values': [rank['id']]},
    ]}})
    data, saved = h.snapshot(draft), []
    data['people'] = {person: data['people'][person]}
    options = {'deterministic': True, '_diagnostic_continuation': diagnostic}
    first = cp_sat.generate(data, 3, checkpoint=store_checkpoints(saved), **options)
    assert [row['participant']['person_id'] for row in first['additions']] == [person], first

    monkeypatch.setattr(cp_sat, '_prepare', lambda *args: pytest.fail('Continuation rebuilt the preparation'))
    resumed = cp_sat.generate(data, 3, resume_state=solver_resume.compress_state(saved[0]), **options)
    assert resumed['status'] == first['status'] and resumed['preparation_reused'], resumed
    assert resumed['additions'] == first['additions']
    assert list(finding_observations(resumed['validation'])) == list(finding_observations(first['validation']))


@pytest.mark.parametrize('skip_safety_scope', [False, True])
def test_restored_solver_keeps_advisory_cover_targets(h, skip_safety_scope):
    from .test_rule_lines import line, rule

    w = h.shift(h.workspace(), people=[])['workspace']
    data, saved = h.snapshot(w), []
    person = h.seed['people'][0]
    data['people'] = {person: data['people'][person]}
    cover = rule('people_per_session', line(numbers={'min': {'value': 1, 'level': 'mandatory'},
        'target': {'value': 2, 'level': 'medium'}}), department_id=w['department_id'])
    data['policies'].append({**cover, '_skip_safety_scope': skip_safety_scope})
    first = cp_sat.generate(data, 3, deterministic=True, checkpoint=store_checkpoints(saved))
    assert first['status'] == 'candidate_feasible', first
    findings = list(finding_observations(first['validation']))
    assert any(f['rule_id'] == cover['id'] and f['severity'] != 'error' for f in findings)
    resumed = cp_sat.generate(data, 3, deterministic=True, resume_state=solver_resume.compress_state(saved[0]))
    assert resumed['status'] == first['status'] and resumed['preparation_reused'], resumed
    assert list(finding_observations(resumed['validation'])) == findings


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
    return (h.get('coordinator', path)['job'], h.get('coordinator', path + '?full=true')['job'],
            h.get('coordinator', path + '/status')['job'], next(row for row in history if row['id'] == job_id))


def test_worker_generation_enables_same_job_diagnostic_continuation(budget_h, monkeypatch):
    check_worker_generation_diagnostic_continuation(budget_h, monkeypatch, 'completed')


@pytest.mark.parametrize('ending', [
    'stopped', 'pending_expiry', 'renewed_expiry', 'pruned_expiry',
    'proof_only', 'proof_lease', 'proof_exception', 'mismatched_proof', 'implementation_error',
    'incompatible_model', 'incompatible_checkpoint',
])
def test_worker_generation_diagnostic_continuation_across_endings(budget_h, monkeypatch, ending):
    check_worker_generation_diagnostic_continuation(budget_h, monkeypatch, ending)


def check_worker_generation_diagnostic_continuation(h, monkeypatch, ending):
    from apps.api import models as m
    from apps.api.db import transaction
    from apps.worker import main as worker

    data = shortfall(h, quota=True)
    workspace = h.detail(data['workspace']['id'])['workspace']
    job_id = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation',
                       'generation_options': {'on_conflict': 'continue_flagged'}},
                       revision=workspace['revision'])['job']['id']
    engine = h.app.state.engine
    generate, solve, evaluate = cp_sat.generate, SolverControl.solve, cp_sat.evaluate
    controls, calls = [], []
    expired = ending.endswith('_expiry') or ending == 'proof_lease'
    no_candidate = ending in {'proof_only', 'proof_lease', 'proof_exception'}
    rejected_proof = ending in {'mismatched_proof', 'implementation_error'}
    proof, incumbent = [], []
    heartbeat_write, renewals = Event(), []
    wait_for_heartbeat = ending in {'renewed_expiry', 'pruned_expiry'}
    monkeypatch.setattr(worker, 'GENERATION_HEARTBEAT_SECONDS', .01 if wait_for_heartbeat else 60)

    if wait_for_heartbeat:
        solve_thread = get_ident()
        checkpoint_job = worker.checkpoint_job

        def observe_checkpoint(db, claim, state, **kwargs):
            alive = checkpoint_job(db, claim, state, **kwargs)
            candidate = state.get('result') or {}
            if (get_ident() != solve_thread and state.get('diagnostic_proposal')
                    and candidate.get('checkpointed') and candidate.get('additions')):
                renewals.append(alive)
                heartbeat_write.set()
            return alive

        monkeypatch.setattr(worker, 'checkpoint_job', observe_checkpoint)

    def age_job():
        with transaction(engine, write=True) as db:
            db.get(m.Job, job_id).created_at -= timedelta(days=h.settings.generation_resume_days + 1)

    def run(snapshot, *, checkpoint, **kwargs):
        assert kwargs['_diagnostic_continuation'] and not snapshot.get('diagnostic_proposal')
        calls.append(snapshot['workspace']['id'])

        def save(state):
            saved = state.get('result') or {}
            if state.get('diagnostic_proposal') and state.get('has_solution') is False:
                assert not saved and not state.get('hint')
                proof.append(copy.deepcopy(state['strict_conflict']))
            if (state.get('diagnostic_proposal') and state.get('provisional') is False
                    and saved.get('checkpointed') and saved.get('additions')):
                assert 'validation' not in saved
                if not incumbent and ending in {'pending_expiry', 'renewed_expiry'}:
                    age_job()
                incumbent.append(copy.deepcopy(saved))
                if rejected_proof:
                    changes = ({'input_fingerprint': 'other-input'} if ending == 'mismatched_proof'
                               else {'implementation_error': True})
                    state = {**state, 'strict_conflict': {**state['strict_conflict'], **changes}}
            if 'validation' in saved:
                assert saved['solver_status'] and saved['search_stop'] and saved['generation_outcome']
            checkpoint(state)
            if (wait_for_heartbeat and len(incumbent) == 1 and state.get('provisional') is False
                    and saved.get('checkpointed') and saved.get('additions')):
                assert heartbeat_write.wait(5), 'The worker heartbeat did not consume the pending incumbent'
                if ending == 'pruned_expiry':
                    age_job()
                    assert worker.prune_generation_state(engine.execution_options(), settings=h.settings) == 0
                with transaction(engine, write=True) as db:
                    job = db.get(m.Job, job_id)
                    assert job.resume_checkpoint['strict_conflict'] == proof[0] and job.result is None
                    assert job.resume_checkpoint['result']['checkpointed']

        return generate(snapshot, 3, deterministic=True, checkpoint=save, **kwargs)

    def stop_at_checkpoint(control, *args, **kwargs):
        controls[:] = [control]
        if proof and no_candidate:
            if ending == 'proof_exception':
                raise RuntimeError('Diagnostic search interrupted after the strict proof')
            if ending == 'proof_lease':
                age_job()
                with transaction(engine, write=True) as db:
                    job = db.get(m.Job, job_id)
                    job.heartbeat_at = m.now() - timedelta(seconds=worker.JOB_LEASE_SECONDS + 1)
                    job.attempts = 3
                assert worker.claim_pending(engine) is None
            control.stopped = True
            control.mark_stop('operator_stop')
            raise StopGraceExpired()
        return solve(control, *args, **kwargs)

    def expire_before_canonical_validation(data, **kwargs):
        if incumbent and controls[0]._stage == 'validating':
            if ending == 'pending_expiry':
                with transaction(engine) as db:
                    job = db.get(m.Job, job_id)
                    assert job.resume_checkpoint['has_solution'] is False and job.result is None
            controls[0].stopped = True
            controls[0].mark_stop('operator_stop')
            raise StopGraceExpired()
        return evaluate(data, **kwargs)

    monkeypatch.setattr(cp_sat, 'generate', run)
    if ending != 'completed':
        monkeypatch.setattr(cp_sat, 'CHECKPOINT_INTERVAL_SECONDS', 0)
        monkeypatch.setattr(SolverControl, 'solve', stop_at_checkpoint)
        monkeypatch.setattr(cp_sat, 'evaluate', expire_before_canonical_validation)
    assert worker.process_one(engine)
    monkeypatch.setattr(cp_sat, 'evaluate', evaluate)
    if wait_for_heartbeat:
        assert renewals and all(renewals)
    assert proof[0]['strict_status'] == 'INFEASIBLE' and proof[0]['proven']
    if ending in {'proof_exception', 'proof_lease'}:
        error = 'RuntimeError' if ending == 'proof_exception' else 'WORKER_LEASE_EXPIRED'
        assert not incumbent
        with transaction(engine) as db:
            job = db.get(m.Job, job_id)
            assert job.status == 'failed' and job.error_code == error
            assert job.resume_state is None and job.resume_checkpoint is None
            assert job.result['conflict'] == proof[0] and job.result['diagnostics'] == proof
            assert not job.result['additions'] and not job.result['removals']
            manifest = job.input_snapshot['generation_manifest']
            assert manifest['job']['id'] == manifest['job']['run_id'] == job_id
            assert manifest['job']['status'] == 'failed' and manifest['job']['completed_at']
            assert manifest['input_fingerprint'] == job.input_fingerprint
            assert manifest['result']['status'] == 'failed' and manifest['result']['hash']
        for view in generation_views(h, workspace['id'], job_id):
            JobResult.model_validate(view['result'])
            assert view['status'] == view['outcome'] == view['result']['status'] == 'failed'
            assert view['error_code'] == error
            assert view['solver_status'] == view['result']['solver_status'] == 'UNKNOWN'
            assert view['result']['generation_outcome'] == {
                'status': 'INFEASIBLE', 'strict_status': 'INFEASIBLE', 'candidate': 'none',
                'optimality_proven': False,
            }
            assert 'checkpoint_assignments' not in view['result']
        return
    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        assert job.status == 'succeeded', job.error_code
        result = job.result
        resumable = not expired and ending != 'completed'
        assert bool(job.resume_state and job.resume_checkpoint) is resumable
        assert bool(result.get('resume_available')) is resumable
    assert not result['optimality_proven']
    if ending == 'completed':
        assert calls == [workspace['id']]
        assert result['status'] == 'candidate_with_gaps' and not result['validation']['valid']
        assert result['diagnostic_continued'] and result['preparation_reused']
        return

    if no_candidate:
        assert not incumbent and result['status'] == 'needs_more_time'
        assert not result['additions'] and not result['removals'] and not result.get('checkpointed')
    else:
        assert result['status'] == 'candidate_with_gaps' and not result['validation']['valid']
        assert result['checkpointed'] and result['message'] == DIAGNOSTIC_PROPOSAL_MESSAGE
        assert result['additions'] == incumbent[-1]['additions'] and result['removals'] == incumbent[-1]['removals']
    assert result['diagnostic_proposal']
    assert result.get('conflict') == (None if rejected_proof else proof[0])
    for view in generation_views(h, workspace['id'], job_id):
        assert view['status'] == 'succeeded'
        assert view['outcome'] == ('needs_more_time' if no_candidate else 'partial')
        assert view['solver_status'] == view['result']['solver_status'] == ('UNKNOWN' if no_candidate else 'FEASIBLE')
        assert view.get('stop_reason') == 'operator_stop'
        assert 'checkpoint_assignments' not in view['result']
        assert view['result']['generation_outcome'] == {
            'status': 'UNKNOWN' if rejected_proof else 'INFEASIBLE',
            'strict_status': None if rejected_proof else 'INFEASIBLE',
            'candidate': 'none' if no_candidate else 'with_gaps',
            'optimality_proven': False,
        }

    if ending not in {'stopped', 'incompatible_model', 'incompatible_checkpoint'} and not rejected_proof:
        return
    if ending in {'incompatible_model', 'incompatible_checkpoint'}:
        with transaction(engine, write=True) as db:
            job = db.get(m.Job, job_id)
            if ending == 'incompatible_model':
                old_preparation = solver_resume.decompress_state(job.resume_state)
                job.resume_state = solver_resume.compress_state({**old_preparation, 'key': 'other-model'})
            else:
                job.resume_checkpoint = {**job.resume_checkpoint, 'key': 'other-checkpoint'}
            job.input_snapshot = {**job.input_snapshot, 'diagnostic_proposal': True}
    with transaction(engine) as db:
        saved_proof = db.get(m.Job, job_id).resume_checkpoint['strict_conflict']
    continued = h.command('coordinator', 'job.continue', {'minutes': 2, 'reason': 'Continue diagnostic search'},
                          job_id)['job']
    with transaction(engine, write=True) as db:
        job = db.get(m.Job, continued['id'])
        compatible = ending not in {'incompatible_model', 'incompatible_checkpoint'}
        keeps_proof = compatible and not rejected_proof
        assert job.resume_checkpoint.get('strict_conflict') == (saved_proof if keeps_proof else None)
        # Check the solver's own guard against a legacy queued row as well as Continue's copy.
        job.resume_checkpoint = {**job.resume_checkpoint, 'strict_conflict': saved_proof}

    monkeypatch.setattr(cp_sat, 'generate', lambda snapshot, **kwargs: generate(snapshot, 3, deterministic=True, **kwargs))
    if ending == 'stopped':
        delayed = []
        real_persist = worker.persist_generation_candidate

        def capture_final(snapshot, *, checkpoint, **kwargs):
            def save(state):
                if (state.get('result') or {}).get('validation'):
                    delayed.append(copy.deepcopy(state))
                checkpoint(state)
            return generate(snapshot, 3, deterministic=True, checkpoint=save, **kwargs)

        def replay_after_continuation(engine, claim, result, **kwargs):
            from apps.api.db import retry_write

            assert real_persist(engine, claim, result, **kwargs)
            [state] = delayed
            receipt = result['continuation']
            assert receipt['total_search_seconds'] == receipt['previous_search_seconds'] + receipt['search_seconds']
            assert 'continuation' not in state['result'] and state['strict_conflict'] == saved_proof
            assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state))
            with transaction(engine) as db:
                persisted = db.get(m.Job, claim['id']).result
                for key in ('continuation', 'solver_status', 'conflict', 'score', 'validation', 'additions', 'removals'):
                    assert persisted[key] == result[key]
            return True

        monkeypatch.setattr(cp_sat, 'generate', capture_final)
        monkeypatch.setattr(worker, 'persist_generation_candidate', replay_after_continuation)
    if ending == 'incompatible_checkpoint':
        def stop_after_preparation(control, *args, **kwargs):
            control.stopped = True
            control.mark_stop('operator_stop')
            raise StopGraceExpired()

        monkeypatch.setattr(SolverControl, 'solve', stop_after_preparation)
        assert worker.process_one(engine)
        with transaction(engine) as db:
            rebuilt = db.get(m.Job, continued['id'])
            assert rebuilt.status == 'succeeded' and rebuilt.result['status'] == 'needs_more_time'
            saved = solver_resume.decompress_state(rebuilt.resume_state)
            assert saved['model'] and saved['prepared']
            assert saved['key'] == rebuilt.resume_checkpoint['key'] and saved['key'] != 'other-checkpoint'
            assert 'strict_conflict' not in rebuilt.resume_checkpoint
        continued = h.command('coordinator', 'job.continue', {'minutes': 2, 'reason': 'Resume rebuilt search'},
                              continued['id'])['job']
        compatible = True

    monkeypatch.setattr(SolverControl, 'solve', solve)
    assert worker.process_one(engine)
    with transaction(engine) as db:
        current = db.get(m.Job, continued['id'])
        result = current.result
        assert current.status == 'succeeded' and result['status'] == 'candidate_with_gaps'
        assert result['preparation_reused'] is compatible and result['diagnostic_proposal']
        assert result.get('conflict') == (proof[0] if keeps_proof else None)
        diagnostics = [row for row in result.get('diagnostics', []) if row.get('strict_status')]
        assert diagnostics == ([proof[0]] if keeps_proof else [])
    for view in generation_views(h, workspace['id'], continued['id']):
        assert view['outcome'] == 'partial' and view['solver_status'] == result['solver_status']
        assert view['result']['generation_outcome']['strict_status'] == ('INFEASIBLE' if keeps_proof else None)


def test_rebuilt_assignment_hints_cannot_become_an_incumbent_on_stop(h, monkeypatch):
    data, saved = shortfall(h, quota=True), []
    original = cp_sat.generate(data, 3, deterministic=True, checkpoint=store_checkpoints(saved),
                               _diagnostic_continuation=True)
    assert original['additions'] and saved[0]['has_solution'] and saved[0]['checkpoint_assignments']
    monkeypatch.setattr(solver_resume, 'PREPARATION_FORMAT', solver_resume.PREPARATION_FORMAT + 1)
    controls, search = {}, cp_sat._search

    def stop_before_search(*args, **kwargs):
        assert kwargs['has_solution'] is False and not kwargs['hint']
        controls['stop'] = True
        return search(*args, **kwargs)

    monkeypatch.setattr(cp_sat, '_search', stop_before_search)
    monkeypatch.setattr(SolverControl, 'solve', lambda *args: pytest.fail('A stopped hint must not become a solve'))
    result = cp_sat.generate(data, 3, diagnostic_proposal=True, resume_state=saved[0], search_control=lambda: controls)
    assert controls['stop']
    assert result['status'] == 'needs_more_time' and result['preparation_reused'] is False
    assert result['solver_status'] == 'UNKNOWN' and not result['additions'] and not result['removals']
    assert result['generation_outcome']['strict_status'] is None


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
