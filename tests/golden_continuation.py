"""A proposed earlier placement must leave a rule-valid later rota."""
from copy import deepcopy
from unittest.mock import patch

from apps.api.services import generation_reconciliation
from tests.golden_checks import disabled, expected_findings, place, register_check, shift, solve


@register_check
def check_continuation(data, ids, spec):
    h = spec['_harness']
    expect = spec['expect']
    earlier = h.detail(ids['earlier'])['workspace']
    later = h.detail(ids['workspace'])['workspace']
    assert set(data['focus_ids']) == {ids['early'], ids['afternoon']}

    def persisted():
        states = []
        for workspace in (earlier, later):
            saved = h.detail(workspace)['workspace']
            snapshot = h.snapshot(saved)
            own = [row for row in snapshot['shifts'] if row['workspace_id'] == workspace['id']]
            states.append((saved['revision'], saved['content_revision'], own))
        return states

    before = persisted()
    # Finish the sequence first so its generation cannot supersede the preview proposal.
    sequence = h.command('coordinator', 'generation.sequence.start', {
        'steps': [{'workspace_id': workspace['id'], 'expected_revision': workspace['revision']}
                  for workspace in (earlier, later)], 'reason': 'Check the full synthetic sequence',
    })['sequence_id']
    assert h.process_jobs()
    assert h.process_jobs()
    reviewed = h.get('coordinator', f'/api/planner/generation-sequences/{sequence}')
    assert reviewed['error_code'] == expect['sequence_error']
    assert reviewed['solver_status'] == 'INFEASIBLE'
    assert 'apply_receipt_id' not in reviewed['steps'][0] and 'job_id' not in reviewed['steps'][1]
    assert persisted() == before

    job = h.command('coordinator', 'job.create', {
        'workspace_id': earlier['id'], 'kind': 'generation',
    }, earlier['id'], earlier['revision'])['job']
    assert h.process_jobs()
    job_path = f"/api/jobs/{job['id']}?full=true"
    job = h.get('coordinator', job_path)['job']
    assert job['status'] == 'succeeded'
    additions = job['result']['additions']
    choices = {row['shift_id']: index for index, row in enumerate(additions)}
    assert set(choices) == {ids['night'], ids['safe']}
    assert {row['participant']['person_id'] for row in additions} == {ids['p0']}
    path = '/api/planner/continuation-preview'
    client = h.client('coordinator')
    request = {'proposal': {'workspace_id': earlier['id'], 'job_id': job['id'],
                            'reason': 'Reviewed synthetic suggestions'},
               'earlier_revision': earlier['revision'], 'later_workspace_id': later['id'],
               'later_revision': later['revision']}

    def preview(selection, wanted=200):
        payload = {**request, 'proposal': {**request['proposal'], 'addition_indexes': [choices[ids[selection]]]}}
        response = client.post(path, json=payload)
        assert response.status_code == wanted, response.text
        return response.json()

    denied = h.client('approver').post(path, json=request)
    assert denied.status_code == 403, denied.text
    probe = generation_reconciliation.solve_continuation
    bad = expect['quota']['infeasible_selection']
    good = expect['quota']['feasible_selection']
    with patch.object(generation_reconciliation, 'solve_continuation', wraps=probe) as captured:
        assert preview(bad)['status'] == 'requirements_conflict'
        assert preview(good)['status'] == 'feasible'
    assert persisted() == before
    assert h.get('coordinator', job_path)['job']['revision'] == job['revision']
    [(blocked,), (open_,)] = [call.args for call in captured.call_args_list]
    assert ids['night'] not in blocked['focus_ids']
    assert [p['person_id'] for p in shift(blocked, ids['night'])['participants']] == [ids['p0']]
    assert not shift(open_, ids['night'])['participants']

    bindings = {}
    for rule in ('rest', 'transition'):
        forced = deepcopy(blocked)
        place(forced, ids[expect[rule]['session']], [ids['p0']])
        bindings[rule] = len(expected_findings(forced, ids, expect[rule], rule))
    seeds = expect['seed_robustness']['seeds']
    for seed in seeds:
        assert solve(blocked, seed, feasibility_only=True)['status'] == 'requirements_conflict'
        assert solve(open_, seed, feasibility_only=True)['status'] == 'candidate_feasible'
    for rule in expect['binding_rules']:
        outcome = solve(disabled(blocked, ids[rule]), seeds[0], feasibility_only=True)
        assert outcome['status'] == 'candidate_feasible' and outcome['validation']['valid'], outcome
    bindings['quota'] = 1

    def cancel(workspace, session):
        return h.command('coordinator', 'shift.action', {
            'workspace_id': workspace['id'], 'action': 'cancel', 'shift_ids': [ids[session]],
            'reason': 'Changed the synthetic draft while reviewing suggestions',
        }, revision=workspace['revision'])['workspace']

    staleness = expect['staleness']

    def edit_while_checking(snapshot):
        result = probe(snapshot)
        cancel(later, staleness['later'])
        return result

    with patch.object(generation_reconciliation, 'solve_continuation', edit_while_checking):
        assert preview(good, 409)['error']['code'] == 'STALE_REVISION'
    assert preview(good, 409)['error']['code'] == 'STALE_REVISION'
    request['later_revision'] = h.detail(later)['workspace']['revision']
    cancel(earlier, staleness['earlier'])
    assert preview(good, 409)['error']['code'] == 'STALE_REVISION'
    return {'assertions': {'rest', 'transition', 'quota', 'sequence_error', 'staleness', 'seed_robustness'}, 'bindings': bindings}


@register_check
def check_allocation_quality_continuation(data, ids, spec):
    from packages.domain.quotas import allocation_quality_limits, allocation_quality_receipt
    from tests.test_generation_apply_scale import completed_proposal

    h = spec['_harness']
    assert data['context_draft']['id'] == ids['earlier']
    earlier = h.refresh_draft_baseline(h.detail(ids['earlier'])['workspace'])
    later = h.detail(ids['workspace'])['workspace']
    before = h.snapshot(earlier)
    expected = spec['expect']['allocation_quality']
    limits = allocation_quality_limits(before)
    for seed in spec['expect']['seed_robustness']['seeds']:
        candidate = solve(before, seed)
        assert candidate['status'] == 'candidate_feasible', candidate
        assert candidate['solver_status'] in {'OPTIMAL', 'FEASIBLE'}
        [quality] = allocation_quality_receipt(limits, candidate['validation']['quota_report'])
        assert quality['decision'] == 'passed' and quality['worst_deficit'] == 0
        assert candidate['compiled_component_values']['rules'] == candidate['objective_components']['rules']['value']

    created = h.command('coordinator', 'job.create', {'workspace_id': earlier['id'], 'kind': 'generation'},
                        revision=earlier['revision'])['job']
    assert h.process_jobs()
    job_path = f"/api/jobs/{created['id']}"
    job = h.get('coordinator', job_path + '?full=true')['job']
    assert job['status'] == 'succeeded'
    result = job['result']
    [review] = result['allocation_quality']
    assert review['policy_id'] == ids['quality'] and review['line_id'] == expected['line_id']
    assert review['scope'] == 'person_window' and review['metric'] == 'duties'
    assert review['apply_max_deficit'] == review['worst_deficit'] == 0
    assert review['worst_row'] == {'person_id': ids['p0'], 'starts_on': '2027-01-02', 'ends_on': '2027-01-05',
                                   'comparison': 'target', 'count_bucket': None}
    assert review['decision'] == 'passed'
    assert h.get('coordinator', job_path)['job']['result']['allocation_quality'] == [review]

    additions = {row['shift_id']: i for i, row in enumerate(result['additions'])}
    assert set(additions) == {ids['safe'], ids['night']}
    request = {'workspace_id': earlier['id'], 'job_id': job['id'], 'reason': 'Review the synthetic proposal'}
    partial = {**request, 'addition_indexes': [additions[ids['safe']]]}
    continuation = {'proposal': partial, 'earlier_revision': earlier['revision'],
                    'later_workspace_id': later['id'], 'later_revision': later['revision']}

    def own_shifts(workspace):
        return [row for row in h.detail(workspace)['shifts'] if row['workspace_id'] == workspace['id']]

    path = '/api/planner/continuation-preview'
    client = h.client('coordinator')
    with patch.object(generation_reconciliation, 'solve_continuation', return_value=('feasible', 'FEASIBLE')) as solver:
        response = client.post(path, json=continuation)
        assert response.status_code == 200, response.text
        solver.assert_called_once()
        assert response.json()['status'] == 'feasible'
        assert solver.call_args.args[0]['context_draft']['id'] == earlier['id']

    later_shifts = own_shifts(later)
    reply = h.command('coordinator', 'generation.apply', request, revision=earlier['revision'])
    applied = reply['reconciliation']
    assert applied['status'] == 'applied' and applied['allocation_quality'] == [review]
    assert sum(len(row['participants']) for row in own_shifts(earlier)) == 2
    assert own_shifts(later) == later_shifts

    # A third duty would take the person further from the target, which the saved draft now meets.
    start, end = '2027-01-04T20:00:00+02:00', '2027-01-04T23:00:00+02:00'
    added = h.command('coordinator', 'shift.create', {'workspace_id': earlier['id'],
        'assignment_type_id': ids['night_type'], 'location_id': ids['location'], 'service_ids': [ids['earlier_service']],
        'start': start, 'end': end, 'participants': []}, revision=reply['workspace']['revision'])
    earlier = added['workspace']
    later = h.detail(later)['workspace']
    [extra] = [row for row in own_shifts(earlier) if row['id'] not in additions]
    bad_job = completed_proposal(h, earlier, [{'shift_id': extra['id'], 'participant': {
        'person_id': ids['p0'], 'start': start, 'end': end}}])
    worsening = {**request, 'job_id': bad_job['id']}
    continuation = {**continuation, 'proposal': worsening, 'earlier_revision': earlier['revision'],
                    'later_revision': later['revision']}

    shifts = (own_shifts(earlier), own_shifts(later))
    later_jobs_path = f"/api/jobs?workspace_id={later['id']}"
    later_jobs = {row['id'] for row in h.get('coordinator', later_jobs_path)['jobs']}
    with patch.object(generation_reconciliation, 'solve_continuation') as solver:
        response = client.post(path, json=continuation)
        assert response.status_code == 409, response.text
        solver.assert_not_called()

    held = {**review, 'decision': 'over_limit', 'worst_deficit': expected['worsened_deficit']}
    error = response.json()['error']
    assert error['code'] == 'ALLOCATION_QUALITY_HELD' and error['details'] == [held]
    receipt = h.command('coordinator', 'generation.apply', worsening, revision=earlier['revision'])['reconciliation']
    assert receipt['status'] == 'allocation_quality_held'
    assert receipt['addition_indexes'] == receipt['removal_indexes'] == []
    assert receipt['allocation_quality'] == [held]
    retained = h.get('coordinator', f"/api/jobs/{bad_job['id']}")['job']
    assert retained['status'] == 'succeeded'
    assert retained['reconciliation']['allocation_quality'] == [held]
    assert (own_shifts(earlier), own_shifts(later)) == shifts
    assert {row['id'] for row in h.get('coordinator', later_jobs_path)['jobs']} == later_jobs
    return {'assertions': {'allocation_quality', 'seed_robustness'}, 'bindings': {'quality': 1}}
