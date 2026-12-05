"""Golden witness for workload minimum proration bases."""
import copy

from packages.domain.cp_sat import generate
from packages.domain.validation import evaluate, finding_observations
from tests.golden_checks import feasible, place, register_check, shift, solve
from tests.scheduler_departments import _id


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
    check_line_proration(data, ids, expected['line_proration'], person, rule, observed)
    return {'assertions': {'validator', 'counterfactual', 'partial_bounds', 'precheck', 'seed_robustness'},
            'bindings': {'workload': len(counted)}}


def check_line_proration(data, ids, expected, person, rule, observed):
    eligible_basis = 'eligible_duty_days'

    def work(settings, *, amount=expected['full_amount']):
        candidate = copy.deepcopy(data)
        [policy] = [p for p in candidate['policies'] if p['id'] == rule]
        [line] = policy['definition']['rule']['lines']
        line['numbers']['min']['value'] = amount
        # Swap only the proration choice; the stored line keeps its measure and other settings.
        kept = {key: value for key, value in line['settings']['block_quota'].items()
                if key not in ('proration_basis', 'proration_weekdays')}
        line['settings']['block_quota'] = {**kept, **settings}
        return candidate

    def leave(candidate, intervals):
        candidate['availability'].extend(
            {'id': _id('quota-proration-leave', start), 'person_id': person,
             'kind': 'approved_leave', 'start': start, 'end': end}
            for start, end in intervals)

    def parity(candidate, days, eligible, amount, status):
        row = observed(candidate)
        assert (row['proration']['working_days'], row['proration']['full_working_days'], row['amount']) == (
            days, eligible, amount)
        result = generate(candidate, 5, workers=1, feasibility_only=True)
        assert result['status'] == status, result
        if status == 'candidate_feasible':
            solved = observed(feasible(candidate, result))
            assert solved['status'] == 'met' and solved['proration'] == row['proration']
        else:
            [shortfall] = [item for item in result['diagnostics'] if item['code'] == 'QUOTA_STRUCTURAL_SHORTFALL']
            assert shortfall['required'] == amount
        return row

    weekdays = work({'proration_weekdays': expected['weekdays']})
    leave(weekdays, expected['non_duty_leave'])
    row = parity(weekdays, 2, 2, expected['full_amount'], 'candidate_feasible')
    assert row['proration']['weekdays'] == expected['weekdays']
    assert 'selected weekdays' in row['display']
    legacy = work({})
    leave(legacy, expected['non_duty_leave'])
    assert observed(legacy)['amount'] == expected['part_amount']

    ineligible = work({'proration_basis': eligible_basis})
    next(row for row in ineligible['eligibilities'] if row['id'] == ids['eligible0'])['ends_on'] = expected['no_eligibility_from']
    row = parity(ineligible, 0, 0, expected['full_amount'], 'requirements_conflict')
    assert row['proration']['basis'] == eligible_basis

    partial = work({'proration_basis': eligible_basis})
    leave(partial, [expected['part_window_leave']])
    parity(partial, 1, 2, expected['part_amount'], 'candidate_feasible')

    horizon = expected['planning_horizon']
    partly_planned = work({'proration_basis': eligible_basis}, amount=horizon['configured_amount'])
    partly_planned['workspace']['ends_on'] = horizon['draft_ends_on']
    row = parity(partly_planned, 2, 2, horizon['amount'], 'candidate_feasible')
    assert (row['proration']['planned_days'], row['proration']['window_days']) == (
        horizon['planned_days'], horizon['window_days'])

    rotation = work({'proration_basis': eligible_basis})
    [before] = [item for item in rotation['rotations'] if item['id'] == ids['rotation']]
    after = {**before, 'id': _id('quota-proration-rotation'), 'starts_on': expected['rotation_change'],
             'department_available': False}
    before['ends_on'] = after['starts_on']
    rotation['rotations'].append(after)
    parity(rotation, 1, 2, expected['part_amount'], 'candidate_feasible')
