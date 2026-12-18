"""Exercise linked scheduling through the normal command, worker and Undo paths."""
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api import live, models as m
from apps.api.db import retry_write, transaction
from apps.api.services import generation_reconciliation, generation_sequence
from apps.worker import main as worker
from packages.contracts.schemas import GenerationOptions
from packages.domain import cp_sat
from packages.domain.solver_control import SolverControl
from packages.domain.solver_resume import prepared_state, resume_key
from tests.test_organisation_isolation import second_organisation
from tests.test_solver_diagnostic_continuation import shortfall


def linked(h, count=2, *, with_fixed=False, private_terminal=False):
    boundaries = ('2026-10-04', '2026-10-11', '2026-10-18', '2026-10-25')
    drafts = []
    for start, end in zip(boundaries[:count], boundaries[1:count + 1]):
        source = {'context_draft_id': drafts[-1]['id']} if drafts else {}
        if private_terminal and len(drafts) == count - 1:
            source.update(visibility='private', purpose='sandbox')
        workspace = h.command('coordinator', 'workspace.create', {
            'name': 'Draft ' + start, 'starts_on': start, 'ends_on': end, **source,
        })['workspace']
        workspace = h.shift(workspace, start=start + 'T08:00:00+03:00',
                            end=start + 'T12:00:00+03:00', people=[])['workspace']
        if with_fixed:
            start_time, end_time = start + 'T15:00:00+03:00', start + 'T19:00:00+03:00'
            workspace = h.shift(workspace, start=start_time, end=end_time, people=[
                {'person_id': h.seed['people'][0], 'start': start_time, 'end': end_time, 'fixed': True},
            ])['workspace']
        drafts.append(workspace)
    return drafts


def request(drafts):
    return {'steps': [{'workspace_id': draft['id'], 'expected_revision': draft['revision']}
                      for draft in drafts], 'reason': 'Apply linked synthetic drafts'}


def begin(h, drafts, **kwargs):
    return h.command('coordinator', 'generation.sequence.start', request(drafts), **kwargs)['sequence_id']


def detail(h, sequence_id, role='coordinator', status=200):
    return h.get(role, f'/api/planner/generation-sequences/{sequence_id}', status=status)


def work(h):
    assert worker.process_one(h.app.state.engine, settings=h.settings, solver_workers=1)


def job_rows(h):
    with transaction(h.app.state.engine) as db:
        return {job.workspace_id: job for job in db.scalars(select(m.Job).where(m.Job.kind == 'generation'))}


@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_three_linked_drafts_use_saved_receipts_and_per_apply_undo(cp_sat_engine, backend):
    h = cp_sat_engine
    drafts = linked(h, 3, with_fixed=True)
    fixed_ids = [{p['id'] for shift in h.detail(draft)['shifts'] for p in shift['participants'] if p['fixed']}
                 for draft in drafts]
    assert all(fixed_ids)
    key = str(uuid4())
    sequence = begin(h, drafts, key=key)
    assert sequence == begin(h, drafts, key=key)
    assert set(job_rows(h)) == {drafts[0]['id']}

    for index, draft in enumerate(drafts):
        work(h)  # The ordinary generation job completes first.
        job = job_rows(h)[draft['id']]
        assert job.status == 'succeeded'
        if index == 0:
            rejected = h.command('coordinator', 'generation.apply', {
                'workspace_id': draft['id'], 'job_id': job.id, 'reason': 'Attempt to apply before continuation',
            }, draft['id'], draft['revision'], status=409)
            assert rejected['error']['code'] == 'SEQUENCE_ONLY'
        work(h)  # The sequence checks and applies the retained proposal.
        step = detail(h, sequence)['steps'][index]
        assert step['status'] == 'applied'
        saved = h.detail(draft)
        assert step['saved_content_revision'] == saved['workspace']['content_revision']
        assert {p['id'] for shift in saved['shifts'] for p in shift['participants'] if p['fixed']} == fixed_ids[index]
        receipt = h.committed('coordinator', generation_sequence.step_key(sequence, index))
        assert receipt['receipt_id'] == step['apply_receipt_id']
        assert (receipt['sequence_id'], receipt['sequence_step_index']) == (sequence, index)
        if index + 1 < len(drafts):
            following = job_rows(h)[drafts[index + 1]['id']]
            assert following.input_snapshot[generation_sequence.BINDING]['previous'] == {
                'id': draft['id'], 'content_revision': step['saved_content_revision'],
            }
    completed = detail(h, sequence)
    assert completed['status'] == 'applied'
    assert all(not step['continuation_stale'] for step in completed['steps'])
    assert 'latest first' in completed['undo_guidance']

    first = h.detail(drafts[0])['workspace']
    h.lifecycle(first, 'undo')
    reviewed = detail(h, sequence)
    assert [step['continuation_stale'] for step in reviewed['steps']] == [False, True, True]
    assert h.detail(drafts[1])['workspace']['content_revision'] == completed['steps'][1]['saved_content_revision']


@pytest.mark.parametrize('after_freeze', [False, True])
def test_undo_while_next_step_waits_stops_the_sequence(cp_sat_engine, after_freeze):
    h = cp_sat_engine
    first, later = linked(h)
    sequence = begin(h, [first, later])
    work(h)
    work(h)
    if after_freeze:
        work(h)
        assert job_rows(h)[later['id']].status == 'succeeded'
    h.lifecycle(h.detail(first)['workspace'], 'undo')
    if not after_freeze:
        work(h)
        assert job_rows(h)[later['id']].error_code == 'STALE_INPUTS'
    work(h)
    stopped = detail(h, sequence)
    assert stopped['status'] == 'stale', stopped
    assert stopped['error_code'] == 'STALE_INPUTS'
    assert 'apply_receipt_id' not in stopped['steps'][1]
    assert h.detail(later)['workspace']['content_revision'] == later['content_revision']


@pytest.mark.parametrize('outcome, expected', [
    ('unknown', 'inconclusive'), ('stale', 'stale'), ('stale-conflict', 'stale'), ('stale-unknown', 'stale'),
    ('held', 'held'), ('cancel', 'cancelled'), ('cancel-running', 'cancelled'), ('coverage', 'failed'), ('access', 'failed'),
    ('revoked-during-conflict', 'failed'), ('proposal-changed-during-unknown', 'stale'),
])
def test_step_refusals_never_queue_the_next_draft(cp_sat_engine, monkeypatch, outcome, expected):
    stale_proofs = {
        'stale': ('feasible', 'FEASIBLE'),
        'stale-conflict': ('requirements_conflict', 'INFEASIBLE'),
        'stale-unknown': ('inconclusive', 'UNKNOWN'),
    }
    h = cp_sat_engine
    first, later = linked(h)
    sequence = begin(h, [first, later])
    job = job_rows(h)[first['id']]
    if outcome in {'cancel', 'cancel-running'}:
        if outcome == 'cancel-running':
            claim = retry_write(h.app.state.engine, worker.claim_job)
            assert claim['id'] == job.id
            job = job_rows(h)[first['id']]
            assert job.status == 'running'
        h.command('coordinator', 'job.cancel', {'reason': 'Cancel synthetic generation'}, job.id, job.revision)
    else:
        work(h)
        if outcome == 'unknown':
            monkeypatch.setattr(generation_reconciliation, 'solve_continuation',
                                lambda *_args, **_kw: ('inconclusive', 'UNKNOWN'))
        elif outcome in stale_proofs:
            status, proof = stale_proofs[outcome]

            def change_next(*_args, **_kw):
                h.lifecycle(h.detail(later)['workspace'], 'undo')
                return status, proof
            monkeypatch.setattr(generation_reconciliation, 'solve_continuation', change_next)
        elif outcome == 'held':
            prepare = generation_reconciliation.solve_selection

            def with_quality_hold(*args, **kwargs):
                # Supply the producer's plan shape and exercise the ordinary reconciliation writer.
                plan = prepare(*args, **kwargs)
                plan['receipt'].update(status='allocation_quality_held', addition_indexes=[], removal_indexes=[],
                                       allocation_quality=[{
                                           'policy_id': str(uuid4()), 'policy_revision': 1, 'line_id': str(uuid4()),
                                           'policy_name': 'Allocation order', 'scope': 'allocation_round',
                                           'metric': 'allocation_places', 'apply_max_deficit': 1,
                                           'worst_deficit': 2, 'decision': 'over_limit',
                                           'worst_row': {'rank': 10, 'week_start': '2026-10-05',
                                               'location_id': h.seed['locations'][0], 'trainee_place': None,
                                               'available': 3, 'filled': 1}}])
                return plan
            monkeypatch.setattr(generation_reconciliation, 'solve_selection', with_quality_hold)
        elif outcome == 'coverage':
            prepare = generation_reconciliation.solve_selection

            def uncovered(*args, **kwargs):
                result = prepare(*args, **kwargs)
                return {**result, 'validation': {**result['validation'], 'valid': False}}
            monkeypatch.setattr(generation_reconciliation, 'solve_selection', uncovered)
        elif outcome in {'access', 'revoked-during-conflict'}:
            def revoke(*_args, **_kw):
                with transaction(h.app.state.engine, write=True) as db:
                    link = db.scalar(select(m.RoleBinding).where(m.RoleBinding.identity_id == job.requested_by,
                                                                 m.RoleBinding.role == 'coordinator'))
                    link.ends_on = m.now().date()
                return 'requirements_conflict', 'INFEASIBLE'

            if outcome == 'access':
                revoke()
            else:
                monkeypatch.setattr(generation_reconciliation, 'solve_continuation', revoke)
        elif outcome == 'proposal-changed-during-unknown':
            def replace_proposal(*_args, **_kw):
                with transaction(h.app.state.engine, write=True) as db:
                    row = db.get(m.Job, job.id)
                    row.result = {**row.result, 'optimality_proven': False}
                    row.revision += 1
                return 'inconclusive', 'UNKNOWN'
            monkeypatch.setattr(generation_reconciliation, 'solve_continuation', replace_proposal)
    if outcome in {'access', 'revoked-during-conflict'}:
        worker.process_one(h.app.state.engine, settings=h.settings, solver_workers=1)
        with transaction(h.app.state.engine) as db:
            row = db.get(m.Job, sequence)
            assert row.error_code == 'ACCESS_REVOKED'
            assert 'solver_status' not in row.result
    else:
        work(h)
        stopped = detail(h, sequence)
        assert stopped['status'] == expected, stopped
        if outcome in stale_proofs:
            assert stopped['error_code'] == 'STALE_REVISION'
        if outcome == 'proposal-changed-during-unknown':
            assert stopped['error_code'] == 'STALE_INPUTS'
        if expected == 'stale':
            assert stopped['solver_status'] is None
            assert 'apply_receipt_id' not in stopped['steps'][0]
        if outcome == 'unknown':
            assert stopped['solver_status'] == 'UNKNOWN'
        if outcome == 'held':
            receipt = h.committed('coordinator', generation_sequence.step_key(sequence, 0))
            assert receipt['reconciliation']['allocation_quality'][0]['worst_deficit'] == 2
            assert stopped['steps'][0]['allocation_quality'][0]['worst_deficit'] == 2
            path = '/api/jobs/' + job.id
            reviewed = h.get('coordinator', path)['job']
            assert reviewed['sequence_bound'] and reviewed['status'] == 'succeeded'
            assert reviewed['reconciliation']['status'] == stopped['steps'][0]['status']
            assert reviewed['reconciliation']['allocation_quality'] == stopped['steps'][0]['allocation_quality']
            h.get('approver', path, status=403)
    assert set(job_rows(h)) == {first['id']}
    if outcome not in {'access', 'revoked-during-conflict'}:
        assert h.detail(first)['workspace']['content_revision'] == first['content_revision']


def test_sequence_admission_checks_role_scope_and_link_order(cp_sat_engine):
    h = cp_sat_engine
    drafts = linked(h)
    sequence = begin(h, drafts)
    events = f'/api/events?once=true&job_id={sequence}'
    assert h.client('admin').get(events).status_code == 200
    h.command('approver', 'generation.sequence.start', request(drafts), status=403)
    detail(h, sequence, role='approver', status=403)
    h.get('approver', events, status=403)
    h.command('coordinator', 'generation.sequence.start', request(drafts[::-1]), status=409)
    with transaction(h.app.state.engine, write=True) as db:
        from apps.api.auth import PASSWORDS
        from tests.conftest import TEST_PASSWORD
        second_organisation(db, PASSWORDS.hash(TEST_PASSWORD))
    detail(h, sequence, role='b_coordinator', status=404)
    h.get('b_coordinator', events, status=404)
    h.command('b_coordinator', 'generation.sequence.start', request(drafts), status=404)
    assert set(job_rows(h)) == {drafts[0]['id']}


@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
@pytest.mark.parametrize('access_check', ['mixed', 'step_visibility', 'private_owner'])
def test_sequence_event_subscription_checks_owner_and_every_workspace(cp_sat_engine, backend, access_check):
    h = cp_sat_engine
    first, later = linked(h, private_terminal=True)
    sequence = begin(h, [first, later])
    h.get('admin', '/api/workspaces/' + first['id'])
    if access_check == 'step_visibility':
        # The workspace check must hold even without the sequence's private marker.
        with transaction(h.app.state.engine, write=True) as db:
            job = db.get(m.Job, sequence)
            assert job.input_snapshot['private'] is True
            job.input_snapshot = {key: value for key, value in job.input_snapshot.items() if key != 'private'}
    elif access_check == 'private_owner':
        h.command('coordinator', 'workspace.share', {'reason': 'Share the synthetic draft'},
                  later['id'], later['revision'])
    h.get('admin', '/api/workspaces/' + later['id'], status=200 if access_check == 'private_owner' else 404)
    events = f'/api/events?once=true&job_id={sequence}'
    owner = h.client('coordinator').get(events)
    assert owner.status_code == 200 and 'event: pulse' in owner.text
    denied = h.get('admin', events, status=404)['error']
    assert (denied['code'], denied['message']) == ('NOT_FOUND', 'Job not found')



@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_private_sequence_owner_can_read_both_receipts_without_sharing_its_reason(cp_sat_engine, backend, monkeypatch):
    h = cp_sat_engine
    first, later = linked(h, private_terminal=True)
    key = str(uuid4())
    payload = {**request([first, later]), 'reason': 'Synthetic sandbox review note'}
    sequence = h.command('coordinator', 'generation.sequence.start', payload, key=key)['sequence_id']
    workspace_signals = []
    signal = live.signal

    def capture_signal(db, department_id, **change):
        if change.get('scope') == 'workspace':
            workspace_signals.append((department_id, change.get('id')))
        return signal(db, department_id, **change)

    monkeypatch.setattr(live, 'signal', capture_signal)
    for _ in range(4):
        work(h)

    owner = h.seed['identities']['coordinator']
    reviewed = detail(h, sequence)
    assert reviewed['status'] == 'applied', reviewed
    assert h.committed('coordinator', key)['sequence_id'] == sequence
    detail(h, sequence, role='admin', status=404)
    for step in reviewed['steps']:
        assert step['status'] == 'applied'
    keys = [generation_sequence.step_key(sequence, n) for n in range(2)]
    for step, step_key in zip(reviewed['steps'], keys, strict=True):
        assert h.committed('coordinator', step_key)['receipt_id'] == step['apply_receipt_id']
        assert h.committed('admin', step_key) is None

    audit = h.get('auditor', '/api/audit')['events']
    events = [row for row in audit if row['action'] in {'generation.sequence.start', 'generation.apply'}]
    assert len(events) == 3
    assert all(row['reason'] == 'Private draft operation' and row['detail'] == {'private': True} for row in events)
    assert all(row['target_id'] is None and row['correlation_id'] != sequence for row in events)
    assert (h.seed['department_id'], first['id']) in workspace_signals
    assert all(workspace_id != later['id'] for _, workspace_id in workspace_signals)
    with transaction(h.app.state.engine) as db:
        receipts = list(db.scalars(select(m.CommandReceipt).where(m.CommandReceipt.key.in_([key, *keys]))))
        assert len(receipts) == 3 and {receipt.private_owner_id for receipt in receipts} == {owner}
        shared = db.scalar(select(m.ChangeSet).where(m.ChangeSet.workspace_id == first['id'],
            m.ChangeSet.resulting_content_revision == reviewed['steps'][0]['saved_content_revision']))
        assert shared.reason == 'Apply linked scheduling step'


@pytest.mark.parametrize('bound', [False, True])
def test_continue_admission_matches_saved_checkpoint_actions(cp_sat_engine, bound):
    h = cp_sat_engine
    first, later = linked(h)
    if bound:
        sequence = begin(h, [first, later])
    else:
        h.command('coordinator', 'job.create', {'workspace_id': first['id'], 'kind': 'generation'},
                  first['id'], first['revision'])
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    worker.prepare_deferred_generation(engine, claim, h.settings)
    inputs = claim['input']
    options = GenerationOptions.model_validate(inputs['generation_options'])
    model = cp_sat._prepare(inputs, 3, 1, SolverControl(), options, False, False)
    assert 'model' in model, model
    checkpoint = prepared_state(resume_key(inputs, options, False, False), model)
    placement = next(pair for pair in model['choices'] if pair[0] in model['selected'])
    checkpoint.update(has_solution=True, checkpoint_assignments=[list(placement)])
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, checkpoint))
    recovered = retry_write(engine, lambda db: worker.claim_job(db, recovering_worker=worker.WORKER_ID))
    assert (recovered['id'], recovered['attempt']) == (claim['id'], claim['attempt'] + 1)
    assert recovered['resume_state'] is not None and recovered['resume_state']['key'] == checkpoint['key']
    assert recovered['resume_checkpoint'] is not None
    assert recovered['resume_checkpoint']['checkpoint_assignments'] == [list(placement)]
    claim = recovered
    result = {'status': 'unknown_time_limit', 'solver_status': 'UNKNOWN',
              'algorithm_version': inputs['compiler_version'], 'input_fingerprint': claim['input_fingerprint'],
              'additions': [], 'removals': []}
    assert retry_write(engine, lambda db: worker.finish_job(db, claim, result, None))

    path = '/api/jobs/' + claim['id']
    job = h.get('coordinator', path)['job']
    listed = next(row for row in h.get('coordinator', '/api/jobs?workspace_id=' + first['id'])['jobs']
                  if row['id'] == claim['id'])
    assert all(row['outcome'] == 'needs_more_time' for row in (job, listed))
    assert all(bool(row.get('sequence_bound')) == bound for row in (job, listed, h.get('coordinator', path + '/status')['job']))
    assert all(bool(row['result'].get('resume_available')) != bound for row in (job, listed))
    reply = h.command('coordinator', 'job.continue', {'reason': 'Continue the saved synthetic checkpoint'},
                      claim['id'], status=409 if bound else 200)
    if bound:
        assert reply['error']['code'] == 'SEQUENCE_ONLY'
        with transaction(engine) as db:
            finished = db.get(m.Job, claim['id'])
            assert finished.resume_state is None and finished.resume_checkpoint is None
        work(h)
        reviewed = detail(h, sequence)
        assert (reviewed['status'], reviewed['generation_status'], reviewed['solver_status']) == (
            'inconclusive', 'unknown_time_limit', 'UNKNOWN')
        assert set(job_rows(h)) == {first['id']}
        assert 'apply_receipt_id' not in reviewed['steps'][0]
    else:
        assert reply['job']['status'] == 'queued' and reply['job']['id'] != claim['id']


def test_real_mandatory_coverage_gap_stops_a_sequence_candidate(cp_sat_engine):
    h = cp_sat_engine
    first, later = linked(h)
    before = h.shift(first, start='2026-10-05T08:00:00+03:00', end='2026-10-05T12:00:00+03:00', people=[])
    locked = before['shift_id']
    first = h.command('coordinator', 'shift.action', {
        'workspace_id': first['id'], 'shift_ids': [locked], 'action': 'lock', 'reason': 'Keep a synthetic gap',
    }, revision=before['workspace']['revision'])['workspace']
    sequence = begin(h, [first, later])
    work(h)
    child = job_rows(h)[first['id']]
    assert child.result['status'] == 'candidate_with_gaps' and child.result['additions']
    assert any(f['severity'] == 'error' and f['shift_id'] == locked for f in child.result['validation']['findings'])
    work(h)
    reviewed = detail(h, sequence)
    assert reviewed['error_code'] == 'INVALID_SEQUENCE_PROPOSAL'
    assert reviewed['generation_status'] == 'candidate_with_gaps'
    assert reviewed['solver_status'] == child.result['solver_status']
    assert 'apply_receipt_id' not in reviewed['steps'][0]
    assert set(job_rows(h)) == {first['id']}


@pytest.mark.parametrize('spent, remaining', [(60, 0), (47, 13)])
def test_probe_uses_the_active_steps_persisted_remaining_search(cp_sat_engine, monkeypatch, spent, remaining):
    h = cp_sat_engine
    first, later = linked(h)
    payload = request([first, later])
    payload['steps'][0]['generation_options'] = {'search_minutes': 1}
    sequence = h.command('coordinator', 'generation.sequence.start', payload)['sequence_id']
    work(h)
    child = job_rows(h)[first['id']]
    assert child.result['status'] == 'candidate_feasible'
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Job, child.id)
        row.search_control = {**row.search_control, 'spent_seconds': spent}

    calls = []
    generate = cp_sat.generate

    def inspect_allowance(data, seconds, **kwargs):
        calls.append(seconds)
        return generate(data, seconds, **kwargs)

    monkeypatch.setattr(cp_sat, 'generate', inspect_allowance)
    work(h)
    reviewed = detail(h, sequence)
    if remaining:
        assert calls == [remaining]
        assert reviewed['steps'][0]['status'] == 'applied', reviewed
        assert 'job_id' in reviewed['steps'][1]
    else:
        assert calls == []
        assert (reviewed['status'], reviewed['solver_status']) == ('inconclusive', 'UNKNOWN')
        assert 'apply_receipt_id' not in reviewed['steps'][0]
        assert set(job_rows(h)) == {first['id']}



def test_confirmed_current_generation_conflict_stops_without_probe(cp_sat_engine, monkeypatch):
    h = cp_sat_engine
    data = shortfall(h, quota=True)
    first = h.detail(data['workspace']['id'])['workspace']
    later = h.command('coordinator', 'workspace.create', {
        'name': 'Later synthetic draft', 'starts_on': '2026-10-11', 'ends_on': '2026-10-18',
        'context_draft_id': first['id'],
    })['workspace']
    sequence = begin(h, [first, later])
    work(h)
    child = job_rows(h)[first['id']]
    assert child.result['status'] == 'requirements_conflict' and child.result['solver_status'] == 'INFEASIBLE'
    monkeypatch.setattr(generation_reconciliation, 'solve_continuation',
                        lambda *_a, **_k: pytest.fail('A missing current proposal cannot reach the probe'))
    work(h)
    reviewed = detail(h, sequence)
    assert (reviewed['error_code'], reviewed['generation_status'], reviewed['solver_status']) == (
        'GENERATION_CONFLICT', 'requirements_conflict', 'INFEASIBLE')
    assert 'apply_receipt_id' not in reviewed['steps'][0]
    assert set(job_rows(h)) == {first['id']}
