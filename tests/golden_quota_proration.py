"""Golden witness for workload minimum proration bases."""
import copy
from datetime import timedelta

from apps.api.services.rule_effects import effect_projection
from apps.api.services.staffing import _new_candidate_findings
from packages.domain.cp_sat import generate
from packages.domain.quotas import applicable_policies, quota_bound
from packages.domain.rule_effects import observed_effect
from packages.domain.time import aware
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
    maximum = {**expanded['definition']['rule'], 'comparison': 'maximum', 'amount': comparison['maximum'],
               'participation': ['staff', 'trainee']}
    captured = {**expanded, 'definition': {**expanded['definition'], 'rule': maximum}}
    revised = {**captured, 'id': 'revised-bound', '_source_policy_id': rule, '_live_mandatory_recheck': True,
               'definition': {**captured['definition'], 'scope': {**captured['definition']['scope'],
                                                                  'weekdays': [comparison['weekday']]}}}
    duplicate = {**captured, 'id': 'equivalent-bound', '_source_policy_id': rule, '_live_mandatory_recheck': True,
                 'definition': {**captured['definition'],
                                'rule': {**maximum, 'participation': ['trainee', 'staff']}}}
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

    # Count the two groups of duties independently, including when they reach the same count.
    converging = copy.deepcopy(work)
    [broad, narrow, equivalent] = converging['policies']
    broad['definition']['scope'] = {**broad['definition']['scope'], 'weekdays': [2, 3]}
    narrow['definition']['scope'] = {**narrow['definition']['scope'], 'weekdays': [0, 1]}
    equivalent['definition']['scope'] = broad['definition']['scope']
    extra_sessions = []
    for sid in sessions:
        original = shift(converging, sid)
        # These duties vary quota counts without independently adding or clearing a headcount gap.
        typ = original['type_snapshot']
        extra = {**original, 'id': f'extra-{sid}', 'participants': [],
                 'type_snapshot': {**typ, 'definition': {**typ['definition'], 'requirements': []}},
                 **{key: (aware(original[key]) + timedelta(days=1)).isoformat() for key in ('start', 'end')}}
        converging['shifts'].append(extra)
        converging['focus_ids'].append(extra['id'])
        extra_sessions.append(extra['id'])
    place(converging, extra_sessions[1], [person])
    before = evaluate(converging, explain_findings=False)
    assert maximums(before) == [('error', comparison['maximum'], n) for n in comparison['after_actuals']]

    proposed = copy.deepcopy(converging)
    place(proposed, extra_sessions[0], [person])
    after = evaluate(proposed, explain_findings=False)
    equal = comparison['converged_actual']
    assert maximums(after) == [('error', comparison['maximum'], equal)] * 2
    assert maximums({'findings': _new_candidate_findings(before, after)}) == [('error', comparison['maximum'], equal)]
    effect = observed_effect(before, after)
    assert effect['status'] == 'ready' and effect['mandatory']['adds'] == 1
    assert observed_effect(after, before)['mandatory']['adds'] == 0
    assert effect_projection(converging, before, proposed, after)['new_must_checks'] == 1

    # Only the citation changes. Both checked bounds retain their obligation identities.
    for policy in proposed['policies']:
        policy['template_line'] = {**policy['template_line'], 'id': 'recited-line',
                                   'line': policy['template_line']['line'] + 1}
    recited = observed_effect(after, evaluate(proposed, explain_findings=False))
    assert recited['mandatory'] == {'adds': 0, 'clears': 0}
    assert len([f for f in recited['recited'] if f['code'] == 'QUOTA_ABOVE_MAXIMUM']) == 2

    disjoint = {**data, 'quota_dates': tuple(comparison['disjoint_dates'])}
    assert evaluate(disjoint, quota_only=True)['quota_report'] is None
    truncated = evaluate({**disjoint, 'quota_context': {**data['quota_context'], 'limit_exceeded': True}}, quota_only=True)
    assert not truncated['quota_report']['complete']
    assert [(f['code'], f['severity']) for f in truncated['findings']] == [('QUOTA_SCOPE_LIMIT', 'error')]

    amendment = {**work, 'quota_dates': disjoint['quota_dates'], '_published_session_checks': {sessions[0]},
                 'person_rule_subjects': {person}, 'quota_subjects': {person}}
    assert evaluate(amendment)['valid']
    unresolved = evaluate({**amendment, 'quota_context': {**amendment['quota_context'], 'limit_exceeded': True}})
    assert not unresolved['valid'] and not unresolved['quota_report']['complete']
    assert [(f['code'], f['severity']) for f in unresolved['findings']] == [('QUOTA_SCOPE_LIMIT', 'error')]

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
    return {'assertions': {'validator', 'counterfactual', 'partial_bounds', 'precheck', 'seed_robustness',
                           'exception_comparison', 'quota_comparison'},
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
            [generated] = [r for r in result['validation']['quota_report']['rows']
                           if r['policy_id'] == rule and r['person_id'] == person]
            assert generated['amount'] == amount and generated['proration'] == row['proration']
            solved = observed(feasible(candidate, result))
            assert solved['status'] == 'met' and solved['proration'] == row['proration']
        else:
            [shortfall] = [item for item in result['diagnostics'] if item['code'] == 'QUOTA_STRUCTURAL_SHORTFALL']
            assert shortfall['required'] == amount
        return row

    weekdays = work({'proration_weekdays': expected['weekdays']})
    narrower = work({'proration_weekdays': expected['weekdays'][:1]})
    [selected] = [policy for policy in applicable_policies(weekdays) if policy['id'] == rule]
    [other] = [policy for policy in applicable_policies(narrower) if policy['id'] == rule]
    assert quota_bound(selected) != quota_bound(other)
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

    partly_planned_ineligible = copy.deepcopy(partly_planned)
    next(row for row in partly_planned_ineligible['eligibilities'] if row['id'] == ids['eligible0'])[
        'ends_on'] = expected['no_eligibility_from']
    row = parity(partly_planned_ineligible, 0, 0, horizon['ineligible_amount'], 'candidate_feasible')
    assert (row['proration']['planned_days'], row['proration']['window_days']) == (
        horizon['planned_days'], horizon['window_days'])
    assert row['status'] == 'met' and row['severity'] == 'mandatory'
    assert row['display'] == horizon['ineligible_display']
    assert not any(f['rule_id'] == rule for f in finding_observations(evaluate(partly_planned_ineligible)))

    rotation = work({'proration_basis': eligible_basis})
    [before] = [item for item in rotation['rotations'] if item['id'] == ids['rotation']]
    after = {**before, 'id': _id('quota-proration-rotation'), 'starts_on': expected['rotation_change'],
             'department_available': False}
    before['ends_on'] = after['starts_on']
    rotation['rotations'].append(after)
    parity(rotation, 1, 2, expected['part_amount'], 'candidate_feasible')
