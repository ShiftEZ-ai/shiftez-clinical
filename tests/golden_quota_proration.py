"""Golden witness for workload minimum proration bases."""
import copy

from packages.domain.cp_sat import generate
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

    partial = expected['partial_bounds']
    work = change_basis('department_days')
    work['workspace']['ends_on'] = partial['ends_on']
    work['shifts'] = [shift(work, sessions[0])]
    work['focus_ids'] = sessions[:1]
    [policy] = [p for p in work['policies'] if p['id'] == rule]
    [line] = policy['definition']['rule']['lines']
    line['numbers'] = {slot: {'value': partial['configured'], 'level': level}
                       for slot, level in (('min', 'mandatory'), ('target', 'medium'), ('max', 'mandatory'))}
    validation = evaluate(work)
    rows = {r['comparison']: r for r in validation['quota_report']['rows'] if r['policy_id'] == rule}
    assert set(rows) == {'minimum', 'target', 'maximum'}, rows
    for comparison in ('minimum', 'target'):
        assert rows[comparison]['amount'] == partial['amount'], rows
        assert rows[comparison]['proration']['rounding'] == 'up', rows
        assert rows[comparison]['display'] == partial['display'], rows
    assert rows['maximum']['amount'] == partial['configured'] and not rows['maximum'].get('proration')
    quota_findings = [r for r in finding_observations(validation)
                      if r['rule_id'] == rule and r['code'].startswith('QUOTA_')]
    assert {(r['code'], r['detail']['display']) for r in quota_findings} == {
        (code, partial['display']) for code in partial['codes']}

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
    return {'assertions': {'validator', 'counterfactual', 'partial_bounds', 'precheck', 'seed_robustness'},
            'bindings': {'workload': len(counted)}}
