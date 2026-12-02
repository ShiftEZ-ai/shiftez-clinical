"""Golden witness for workload minimum proration bases."""
import copy

from apps.api.services.staffing import _new_candidate_findings
from packages.domain.cp_sat import generate
from packages.domain.quotas import applicable_policies
from packages.domain.rule_effects import observed_effect
from packages.domain.validation import evaluate, finding_observations
from tests.golden_checks import feasible, place, register_check, shift, solve


@register_check
def check_quota_proration(data, ids, spec):
    expected = spec['expect']
    amounts = expected['validator']
    person = ids[expected['counterfactual']['person']]
    sessions = [ids[key] for key in expected['counterfactual']['sessions']]
    rule = ids['workload']

    def observed(work):
        report = evaluate(work)['quota_report']
        assert report['complete'], report
        [row] = [r for r in report['rows'] if r['policy_id'] == rule and r['person_id'] == person]
        return row

    def change_basis(basis):
        work = copy.deepcopy(data)
        [policy] = [p for p in work['policies'] if p['id'] == rule]
        [line] = policy['definition']['rule']['lines']
        line['settings']['block_quota']['proration_basis'] = basis
        return work

    row = observed(data)
    assert row['amount'] == amounts['amount']
    assert (row['proration']['basis'], row['proration']['working_days'], row['proration']['full_working_days']) == (
        amounts['basis'], amounts['rotation_days'], amounts['department_days'])
    assert observed(change_basis('department_days'))['amount'] == amounts['default_amount']
    structural = expected['precheck']
    too_little = change_basis(structural['basis'])
    assert observed(too_little)['amount'] == structural['required']

    progress = []
    result = generate(too_little, 5, workers=1, feasibility_only=True, progress=progress.append)
    assert any(update['stage'] == 'preparing' and any(item['code'] == structural['code']
               and {'rule_id': rule, 'person_id': person} in item['samples'] for item in update['precheck_issues'])
               for update in progress if update.get('precheck_issues')), progress
    [warning] = [r for r in result['diagnostics'] if r['code'] == structural['code']]
    assert (warning['required'], warning['available_upper_bound'], warning['proven']) == (
        structural['required'], structural['available'], True)
    assert result['status'] == 'requirements_conflict', result

    weekend = expected['weekend_minimum']
    weekend_work = change_basis(structural['basis'])
    [policy] = [p for p in weekend_work['policies'] if p['id'] == rule]
    [line] = policy['definition']['rule']['lines']
    line['ends_on'] = weekend['line_ends_on']
    line['settings']['block_quota'].update(metric='weekends', weekend_start=weekend['weekend_start'], weekend_days=1)
    line['numbers']['min']['value'] = weekend['amount']
    row = observed(weekend_work)
    assert row['metric'] == 'weekends', row
    assert row['amount'] == weekend['amount'] and not row.get('proration'), row
    result = generate(weekend_work, 5, workers=1, feasibility_only=True)
    assert result['status'] == expected['counterfactual']['on'], result
    candidate = feasible(weekend_work, result)
    assert person in {p['person_id'] for p in shift(candidate, sessions[0])['participants']}

    exception = expected['exception_comparison']
    excepted = copy.deepcopy(data)
    [policy] = [p for p in excepted['policies'] if p['id'] == rule]
    policy['definition']['exception_allowed'] = True
    excepted['exceptions'].append({'id': 'approved-exception', 'status': 'approved', 'person_id': person,
        'policy_id': rule, 'policy_revision': policy['revision'], 'starts_on': exception['starts_on'],
        'ends_on': exception['ends_on']})

    def exception_check(actual):
        report = evaluate(excepted)
        assert report['quota_report']['complete']
        [warning] = [f for f in finding_observations(report)
                     if f['code'] == 'RULE_EXCEPTION' and f['rule_id'] == rule and f['person_id'] == person]
        assert (warning['severity'], warning['detail']['actual']) == ('warning', actual)
        return {'findings': [warning], 'quota_report': report['quota_report']}

    short = exception_check(exception['original_actual'])
    place(excepted, sessions[0], [person])
    improved = exception_check(exception['improved_actual'])
    assert observed_effect(short, improved)['advisory']['adds'] == 0
    assert observed_effect(improved, short)['advisory']['adds'] == 1

    comparison = expected['quota_comparison']
    [expanded] = [p for p in applicable_policies(data) if p['id'] == rule]
    maximum = {**expanded['definition']['rule'], 'comparison': 'maximum', 'amount': comparison['maximum']}
    captured = {**expanded, 'definition': {**expanded['definition'], 'rule': maximum}}
    revised = {**captured, 'id': 'revised-bound', '_source_policy_id': rule, '_live_mandatory_recheck': True,
               'definition': {**captured['definition'], 'scope': {**captured['definition']['scope'],
                                                                  'weekdays': [comparison['weekday']]}}}
    duplicate = {**captured, 'id': 'equivalent-bound', '_source_policy_id': rule, '_live_mandatory_recheck': True}
    work = {**copy.deepcopy(data), 'policies': [captured, revised, duplicate]}
    place(work, sessions[0], [person])

    def maximums(checked):
        return sorted((f['severity'], f['detail']['amount'], f['detail']['actual'])
                      for f in finding_observations(checked)
                      if f['code'] == 'QUOTA_ABOVE_MAXIMUM' and f['rule_id'] == rule and f['person_id'] == person)

    before = evaluate(work)
    assert maximums(before) == [('error', comparison['maximum'], n) for n in comparison['before_actuals']]
    place(work, sessions[1], [person])
    after = evaluate(work)
    assert maximums(after) == [('error', comparison['maximum'], n) for n in comparison['after_actuals']]
    assert maximums({'findings': _new_candidate_findings(before, after)}) == [
        ('error', comparison['maximum'], comparison['worsened_actual'])]

    disjoint = {**data, 'quota_dates': tuple(comparison['disjoint_dates'])}
    assert evaluate(disjoint, quota_only=True)['quota_report'] is None
    truncated = evaluate({**disjoint, 'quota_context': {**data['quota_context'], 'limit_exceeded': True}}, quota_only=True)
    assert not truncated['quota_report']['complete']
    assert [(f['code'], f['severity']) for f in truncated['findings']] == [('QUOTA_SCOPE_LIMIT', 'error')]

    counted = set()
    for seed in expected['seed_robustness']['seeds']:
        result = solve(data, seed, feasibility_only=True)
        assert result['status'] == expected['counterfactual']['on'], result
        candidate = feasible(data, result)
        assert all(person in {p['person_id'] for p in shift(candidate, sid)['participants']} for sid in sessions)
        without_one = copy.deepcopy(candidate)
        place(without_one, sessions[0], [])
        reduced = observed(without_one)
        assert reduced['status'] == 'below_minimum' and reduced['actual'] == amounts['amount'] - 1
        counted.update(sessions)
    return {'assertions': {'validator', 'counterfactual', 'precheck', 'seed_robustness', 'exception_comparison', 'quota_comparison'},
            'bindings': {'workload': len(counted)}}
