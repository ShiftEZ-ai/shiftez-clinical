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
