"""Golden witness for quota proration when future periods are unplanned."""
from packages.domain.validation import evaluate
from tests.golden_checks import feasible, register_check, shift, solve


def quota_row(data, rule, person):
    report = evaluate(data)['quota_report']
    assert report['complete'], report
    [row] = [item for item in report['rows'] if item['policy_id'] == rule and item['person_id'] == person]
    return row


@register_check
def check_quota_planned(data, ids, spec):
    expected = spec['expect']
    amounts = expected['validator']
    person = ids[amounts['person']]
    rule = ids['workload']
    context = expected['context_draft']
    assert data['workspace']['id'] == ids[context['workspace']]
    assert data['context_draft']['id'] == ids['workspace']
    row = quota_row(data, rule, person)
    proration = row['proration']
    assert row['amount'] == context['amount'], row
    assert (proration['planned_days'], proration['window_days']) == (context['planned_days'], amounts['window_days']), row
    assert (proration['working_days'], proration['full_working_days']) == (
        context['working_days'], context['full_working_days']), row

    harness = spec['_harness']
    initial = harness.refresh_draft_baseline(harness.detail(ids['workspace'])['workspace'])
    data = harness.snapshot(initial)
    row = quota_row(data, rule, person)
    proration = row['proration']
    assert row['amount'] == amounts['amount'], row
    assert proration['basis'] == 'countable_session_days', row
    assert (proration['planned_days'], proration['window_days']) == (amounts['planned_days'], amounts['window_days']), row
    assert proration['working_days'] == proration['full_working_days'] == amounts['matching_days'], row

    outcome = expected['counterfactual']
    sessions = [ids[key] for key in outcome['sessions']]
    for seed in expected['seed_robustness']['seeds']:
        result = solve(data, seed, feasibility_only=True)
        assert not any(item['code'] == outcome['shortage'] for item in result.get('diagnostics', [])), result
        assert result['status'] == outcome['on'], result
        candidate = feasible(data, result)
        assert all(person in {p['person_id'] for p in shift(candidate, sid)['participants']} for sid in sessions)
    return {'assertions': {'validator', 'counterfactual', 'seed_robustness'}, 'bindings': {'workload': len(sessions)}}
