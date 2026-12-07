"""Activation compares source-linked problems, not overall rota feasibility."""
import copy
from datetime import datetime, timedelta

import pytest

from packages.domain.feasibility import compare_findings
from packages.domain.input_manifest import digest


START = '2026-10-04T08:00:00+02:00'
END = '2026-10-04T16:00:00+02:00'


def finding(**changes):
    return {'code': 'MIN_REST', 'severity': 'error', 'shift_id': 'duty',
            'person_id': 'person', 'rule_id': 'rest-rule', 'start': START, 'end': END,
            'detail': {'required_hours': 24, 'actual_hours': 16, 'rule_severity': 'mandatory'},
            'message': 'Requires 24 hours of rest', **changes}


def supervision_caps():
    shared = {'shift_id': 'duty', 'person_id': 'supervisor', 'start': START, 'end': END,
              'supervision_population': digest(['trainee-a', 'trainee-b', 'trainee-c'])}
    duty = finding(**shared, code='SUPERVISOR_CAPACITY', rule_id=None,
                   detail={'maximum': 2, 'scheduled': 3})
    scoped = finding(**shared, code='SUPERVISOR_SCOPED_CAPACITY', rule_id='scope',
                     detail={'maximum': 2, 'scheduled': 3, 'rule_severity': 'mandatory',
                             'rule_strength': 'medium', 'slot': 'max', 'line': 0, 'line_id': 'scope-line'})
    return duty, scoped


@pytest.mark.parametrize('protect_intervals', [False, True])
@pytest.mark.parametrize('retain_duty_cap', [False, True])
def test_equivalent_supervision_caps_match_with_both_citations(protect_intervals, retain_duty_cap):
    duty, scoped = supervision_caps()
    baseline = phase(findings=[duty])
    proposed = phase(findings=[duty, scoped] if retain_duty_cap else [scoped])
    original = copy.deepcopy((baseline, proposed))

    result = compare_findings(baseline, proposed, protect_intervals=protect_intervals)

    assert result['comparison_complete'] and result['no_new_problems']
    assert result['new_or_worse_findings'] == []
    assert result['unchanged_existing_count'] == 1 + retain_duty_cap
    [citation] = result['recited']
    assert (citation['code'], citation['rule_id_before'], citation['rule_id_after']) == (
        'SUPERVISOR_CAPACITY', None, 'scope')
    assert citation['shift_id'] == 'duty' and citation['line_id_after'] == 'scope-line'
    assert (baseline, proposed) == original


@pytest.mark.parametrize('protect_intervals', [False, True])
@pytest.mark.parametrize('changes,detail', [
    ({}, {'maximum': 1}),
    ({}, {'scheduled': 4}),
    ({'shift_id': 'other-duty'}, {}),
    ({'person_id': 'other-supervisor'}, {}),
    ({'start': (datetime.fromisoformat(START) + timedelta(hours=1)).isoformat()}, {}),
    ({'supervision_population': digest(['trainee-a', 'trainee-b', 'trainee-d'])}, {}),
    ({'supervision_population': None}, {}),
    ({}, {'count_bucket': [['rank', 'synthetic-rank']]}),
], ids=['stricter-cap', 'changed-load', 'different-duty', 'different-supervisor',
        'different-window', 'different-population', 'missing-population', 'different-scope'])
def test_different_supervision_caps_remain_new(changes, detail, protect_intervals):
    duty, scoped = supervision_caps()
    scoped = {**scoped, **changes, 'detail': {**scoped['detail'], **detail}}
    result = compare_findings(phase(findings=[duty]), phase(findings=[duty, scoped]),
                              protect_intervals=protect_intervals)

    assert result['comparison_complete'] and not result['no_new_problems']
    assert result['new_or_worse_findings'] == [{**scoped, 'change': 'new'}]
    assert result['unchanged_existing_count'] == 1 and result['recited'] == []


def test_supervision_cap_equivalence_uses_the_permitted_maximum():
    duty, scoped = supervision_caps()
    scoped['detail'].update(maximum=1, permitted_extra=1, permitted_maximum=2, supervisor_person_id='supervisor')
    result = compare_findings(phase(findings=[duty]), phase(findings=[scoped]))
    assert result['no_new_problems'] and len(result['recited']) == 1

    scoped['detail'].update(permitted_extra=0, permitted_maximum=1)
    result = compare_findings(phase(findings=[duty]), phase(findings=[scoped]))
    assert result['new_or_worse_findings'] == [{**scoped, 'change': 'new'}]


def test_same_source_supervision_comparison_keeps_improvements_and_distinct_rules():
    _, scoped = supervision_caps()
    baseline = phase(findings=[scoped])
    deeper = {**scoped, 'detail': {**scoped['detail'], 'scheduled': 4}}
    assert compare_findings(phase(findings=[deeper]), baseline)['no_new_problems']

    another = {**scoped, 'rule_id': 'other-rule'}
    result = compare_findings(baseline, phase(findings=[scoped, another]))
    assert result['new_or_worse_findings'] == [{**another, 'change': 'new'}]


def shortage(**changes):
    return {'code': 'INSUFFICIENT_CAPABILITY_CANDIDATES', 'proof_kind': 'necessary_condition',
            'proven': True, 'shift_id': 'duty', 'start': START, 'end': END,
            'capability_id': 'capability', 'requirement_path': 'definition.requirements.0.capabilities.0.minimum',
            'required': 3, 'available_upper_bound': 1, 'checked_at': START,
            'input_fingerprint': 'baseline', 'message': 'Needs two more people', **changes}


def candidates():
    return [{'shift_id': 'duty', 'person_id': person, 'start': START, 'end': END,
             'eligible_and_available': True, 'exclusions': []}
            for person in ('person', 'second-person', 'third-person')]


def phase(*, findings=(), diagnostics=(), status='requirements_conflict'):
    return {'status': status, 'findings': copy.deepcopy(list(findings)),
            'diagnostics': copy.deepcopy(list(diagnostics)), 'candidate_evidence': candidates()}


def test_fact_only_check_keeps_solver_receipt_without_rule_comparison(monkeypatch):
    from packages.domain import feasibility
    data = {'workspace': {'status': 'draft'}, 'shifts': [], 'focus_ids': [], 'people': {}, 'policies': []}
    monkeypatch.setattr(feasibility, 'generate', lambda *args, **kwargs: {'status': 'candidate_feasible',
        'validation': {'valid': True}})
    def no_rule_comparison(*args, **kwargs):
        pytest.fail('A fact-only receipt must not add rule comparison or full validation passes')
    monkeypatch.setattr(feasibility, 'evaluate', no_rule_comparison)
    monkeypatch.setattr(feasibility, 'compare_findings', no_rule_comparison)

    result = feasibility.check({'baseline': data, 'proposed': copy.deepcopy(data),
        'bindings': [{'policy_id': 'fact', 'fact_id': 'fact'}], 'fingerprint': 'same-inputs', 'check_seconds': 1})

    assert result['full_feasibility_established']
    assert all(row['validation']['valid'] for row in result['checks'].values())
    assert not result['comparison_complete'] and not result['no_new_problems']


def test_mixed_rule_and_fact_check_still_compares_both_phases(monkeypatch):
    from packages.domain import feasibility
    data = {'workspace': {'status': 'draft'}, 'shifts': [], 'focus_ids': [], 'people': {}, 'policies': []}
    monkeypatch.setattr(feasibility, 'generate', lambda *args, **kwargs: {'status': 'candidate_feasible',
        'candidate_evidence': []})
    monkeypatch.setattr(feasibility, 'evaluate', lambda data: {'findings': []})

    result = feasibility.check({'baseline': data, 'proposed': copy.deepcopy(data),
        'bindings': [{'policy_id': 'fact', 'fact_id': 'fact'}, {'policy_id': 'rule'}],
        'fingerprint': 'same-inputs', 'check_seconds': 1})

    assert result['full_feasibility_established']
    assert result['comparison_complete'] and result['no_new_problems']


@pytest.mark.parametrize('known_history_start', ['2026-09-27', '2026-09-20'])
def test_rule_check_distinguishes_goal_history_from_a_changed_source(monkeypatch, known_history_start):
    from packages.domain import feasibility

    baseline = {'workspace': {'status': 'draft'}, 'shifts': [], 'focus_ids': [], 'people': {}, 'policies': [],
                'fairness_history': {}, 'fairness_history_start': '2026-09-27'}
    proposed = {**baseline, 'fairness_history': {'goal': {'people': {'person': {'value': 1}}}},
                'fairness_history_start': known_history_start}
    monkeypatch.setattr(feasibility, 'generate', lambda *args, **kwargs: {'status': 'candidate_feasible',
        'candidate_evidence': []})
    monkeypatch.setattr(feasibility, 'evaluate', lambda data: {'findings': []})

    result = feasibility.check({'baseline': baseline, 'proposed': proposed, 'bindings': [{'policy_id': 'goal'}],
                                'fingerprint': 'same-inputs', 'check_seconds': 1})

    assert result['comparison_complete'] is (known_history_start == baseline['fairness_history_start'])
    assert result['no_new_problems'] is result['comparison_complete']


def test_published_fact_conflict_keeps_required_protected_assignment_evidence(monkeypatch):
    from packages.domain import feasibility
    baseline = {'workspace': {'status': 'published'}, 'shifts': [], 'policies': []}
    proposed = {**baseline, 'policies': [{'id': 'fact', 'definition': {'rule': {'kind': 'restriction'}},
                                       'status': 'active'}]}
    monkeypatch.setattr(feasibility, 'generate', lambda data, *args, **kwargs: {
        'status': 'requirements_conflict' if data['policies'] else 'candidate_feasible'})
    finding = {'code': 'RESTRICTION', 'severity': 'error', 'rule_id': 'fact', 'shift_id': 'duty'}
    monkeypatch.setattr(feasibility, 'evaluate', lambda data: {'findings': [finding]})

    result = feasibility.check({'baseline': baseline, 'proposed': proposed,
        'bindings': [{'policy_id': 'fact', 'fact_id': 'fact'}], 'fingerprint': 'same-inputs', 'check_seconds': 1})

    assert result['newly_introduced_contradiction'] and not result['full_feasibility_established']
    assert result['protected_assignment_conflicts'] == [finding]
    assert not result['no_new_problems']


@pytest.mark.parametrize('status', ['unknown_time_limit', 'invalid_inputs', 'model_invalid'])
def test_unsuccessful_rule_check_does_not_repeat_full_validation(monkeypatch, status):
    from packages.domain import feasibility
    data = {'workspace': {'status': 'draft'}, 'shifts': [], 'focus_ids': [], 'people': {}, 'policies': []}
    monkeypatch.setattr(feasibility, 'generate', lambda *args, **kwargs: {'status': status})
    def no_full_validation(*args, **kwargs):
        pytest.fail('An unsuccessful check cannot establish comparison evidence')
    monkeypatch.setattr(feasibility, 'evaluate', no_full_validation)

    result = feasibility.check({'baseline': data, 'proposed': copy.deepcopy(data),
        'bindings': [], 'fingerprint': 'same-inputs', 'check_seconds': 1})

    assert not result['full_feasibility_established']
    assert not result['comparison_complete'] and not result['no_new_problems']


@pytest.mark.parametrize('defect', [None, 'validation', 'quota', 'measure', 'candidates', 'findings',
                                    'safety', 'contradiction', 'proposed_timeout'])
def test_infeasible_baseline_repair_needs_complete_safe_evidence(monkeypatch, defect):
    from packages.domain import feasibility

    before = {'workspace': {'status': 'draft'}, 'shifts': [], 'focus_ids': [], 'people': {}, 'policies': []}
    after = copy.deepcopy(before)
    baseline = phase(diagnostics=[{'code': 'CONFLICT_EXPLANATION_UNRESOLVED', 'strict_status': 'INFEASIBLE',
                                   'solver_status': 'UNKNOWN', 'proven': False}])
    baseline.update(solver_status='INFEASIBLE', candidate_evidence=[])
    proposed = phase(status='candidate_feasible')
    proposed.update(solver_status='FEASIBLE', candidate_evidence=[],
                    validation={'valid': True, 'error_count': 0, 'findings': []})
    before_findings, after_findings = [], []
    if defect == 'validation':
        proposed['validation'].pop('findings')
    elif defect == 'quota':
        proposed['validation']['quota_report'] = {'complete': False}
    elif defect == 'measure':
        before_findings.append(finding(code='MAXIMUM_PARTICIPANTS', detail={'maximum': None, 'scheduled': 5}))
    elif defect == 'candidates':
        proposed.pop('candidate_evidence')
    elif defect == 'findings':
        after_findings.append(finding(severity='warning'))
    elif defect == 'safety':
        before['policies'].append({'id': 'rest', 'status': 'active', 'active': True,
            'starts_on': '2026-01-01', 'definition': {'rule': {'kind': 'min_rest', 'hours': 24},
                                                    'scope': {}, 'severity': 'mandatory'}})
    elif defect == 'contradiction':
        proposed['diagnostics'] = [shortage()]
    elif defect == 'proposed_timeout':
        proposed.update(status='unknown_time_limit', solver_status='UNKNOWN')
    phases = iter((baseline, proposed))
    evaluations = iter((before_findings, after_findings))
    monkeypatch.setattr(feasibility, 'generate', lambda *args, **kwargs: next(phases))
    monkeypatch.setattr(feasibility, 'evaluate', lambda *args: {'findings': next(evaluations)})

    result = feasibility.check({'baseline': before, 'proposed': after,
        'bindings': [{'policy_id': 'rule'}], 'fingerprint': 'same-inputs', 'check_seconds': 1})

    assert result['checks']['baseline']['diagnostics'][0]['proven'] is False
    assert ('repair_evidence' in result) is (defect is None)
    assert result['no_new_problems'] is (defect is None)


def test_unchanged_problems_ignore_display_text_receipt_metadata_and_order():
    baseline = phase(findings=[finding()], diagnostics=[shortage()])
    proposed = copy.deepcopy(baseline)
    proposed['findings'][0].update(message='Rest period remains too short', key='new-display-key')
    proposed['diagnostics'][0].update(checked_at=END, input_fingerprint='proposed',
                                      message='Existing capability shortage')
    proposed['candidate_evidence'].reverse()

    result = compare_findings(baseline, proposed)

    assert result['comparison_complete'] and result['no_new_problems']
    assert result['new_or_worse_findings'] == []
    assert result['unchanged_existing_count'] == 2


def test_added_mandatory_finding_keeps_existing_problem_count():
    baseline = phase(findings=[finding()])
    proposed = phase(findings=[finding(), finding(code='RESTRICTION', rule_id='new-rule')])

    result = compare_findings(baseline, proposed)

    assert result['comparison_complete'] and not result['no_new_problems']
    assert [row['code'] for row in result['new_or_worse_findings']] == ['RESTRICTION']
    assert result['unchanged_existing_count'] == 1


@pytest.mark.parametrize('changes', [
    {'person_id': 'second-person'}, {'shift_id': 'other-duty'},
    {'start': '2026-10-04T07:00:00+02:00'}, {'end': '2026-10-04T17:00:00+02:00'},
    {'detail': {'required_hours': 28, 'actual_hours': 16, 'rule_severity': 'mandatory'}},
])
def test_mandatory_finding_semantic_changes_are_new(changes):
    result = compare_findings(phase(findings=[finding()]), phase(findings=[finding(**changes)]))

    assert result['comparison_complete'] and not result['no_new_problems']
    assert len(result['new_or_worse_findings']) == 1
    assert result['unchanged_existing_count'] == 0


def test_advisory_warning_escalating_to_mandatory_is_new():
    advisory = finding(severity='warning', detail={'required_hours': 24, 'actual_hours': 16,
                                                 'rule_severity': 'advisory'})
    result = compare_findings(phase(findings=[advisory]), phase(findings=[finding()]))

    assert result['comparison_complete'] and not result['no_new_problems']
    assert [row['code'] for row in result['new_or_worse_findings']] == ['MIN_REST']
    assert result['unchanged_existing_count'] == 0


@pytest.mark.parametrize('changes', [{'required': 4}, {'available_upper_bound': 0},
                                    {'capability_id': 'different-capability'},
                                    {'requirement_path': 'definition.requirements.1.minimum'}])
def test_worse_or_new_shortage_requires_acknowledgement(changes):
    result = compare_findings(phase(diagnostics=[shortage()]),
                              phase(diagnostics=[shortage(**changes)]))

    assert result['comparison_complete'] and not result['no_new_problems']
    assert [row['code'] for row in result['new_or_worse_findings']] == [shortage()['code']]
    assert result['unchanged_existing_count'] == 0


def test_fewer_eligible_candidates_is_new_even_when_duty_can_still_be_staffed():
    baseline = phase(status='candidate_feasible')
    proposed = copy.deepcopy(baseline)
    proposed['candidate_evidence'][0].update(eligible_and_available=False,
        exclusions=[{'code': 'RESTRICTION', 'rule_id': 'new-rule', 'rule_revision': 1}])

    result = compare_findings(baseline, proposed)

    assert result['comparison_complete'] and not result['no_new_problems']
    assert len(result['new_or_worse_findings']) == 1
    assert result['unchanged_existing_count'] == 0


@pytest.mark.parametrize('changes', [{'required': 2}, {'available_upper_bound': 2},
                                    {'required': 2, 'available_upper_bound': 2}])
def test_improved_existing_shortage_adds_no_problem(changes):
    result = compare_findings(phase(diagnostics=[shortage()]),
                              phase(diagnostics=[shortage(**changes)]))

    assert result['comparison_complete'] and result['no_new_problems']
    assert result['new_or_worse_findings'] == []
    assert result['unchanged_existing_count'] == 1


def test_subset_of_existing_findings_adds_no_problem():
    baseline = phase(findings=[finding(), finding(code='RESTRICTION', rule_id='other-rule')])
    proposed = phase(findings=[finding()])

    result = compare_findings(baseline, proposed)

    assert result['comparison_complete'] and result['no_new_problems']
    assert result['new_or_worse_findings'] == []
    assert result['unchanged_existing_count'] == 1


def test_generation_reconciliation_aggregates_same_scoped_cover_deficit_across_sessions():
    baseline = phase(findings=[
        finding(code='SCOPED_COVERAGE_GAP', shift_id=f'old-{i}', rule_id='cover',
                start=f'2026-10-{4 + i:02d}T08:00:00+02:00', end=f'2026-10-{4 + i:02d}T12:00:00+02:00',
                detail={'required': 2, 'available': 1, 'line': 7, 'slot': 'min', 'rule_severity': 'mandatory'})
        for i in range(5)])
    proposed = phase(findings=[
        finding(code='SCOPED_COVERAGE_GAP', shift_id=f'new-{i}', rule_id='cover',
                start=f'2026-10-{14 + i:02d}T08:00:00+02:00', end=f'2026-10-{14 + i:02d}T12:00:00+02:00',
                detail={'required': 2, 'available': 1, 'line': 7, 'slot': 'min', 'rule_severity': 'mandatory'})
        for i in range(5)])
    result = compare_findings(baseline, proposed, aggregate_coverage=True)
    assert result['comparison_complete'] and result['no_new_problems']
    assert result['new_or_worse_findings'] == []

    extra = copy.deepcopy(proposed)
    extra['findings'].append(finding(code='SCOPED_COVERAGE_GAP', shift_id='new-extra', rule_id='cover',
        start='2026-10-20T08:00:00+02:00', end='2026-10-20T12:00:00+02:00',
        detail={'required': 2, 'available': 1, 'line': 7, 'slot': 'min', 'rule_severity': 'mandatory'}))
    result = compare_findings(baseline, extra, aggregate_coverage=True)
    assert not result['no_new_problems'] and len(result['new_or_worse_findings']) == 1

    deeper = copy.deepcopy(proposed)
    deeper['findings'][0]['detail']['available'] = 0
    result = compare_findings(baseline, deeper, aggregate_coverage=True)
    assert not result['no_new_problems'] and len(result['new_or_worse_findings']) == 1


@pytest.mark.parametrize('scheduled,maximum,adds', [(4, 6, False), (3, 2, True), (7, 4, True)])
def test_existing_maximum_violation_compares_directionally(scheduled, maximum, adds):
    baseline = finding(code='MAXIMUM_PARTICIPANTS', detail={'maximum': 4, 'scheduled': 5})
    proposed = finding(code='MAXIMUM_PARTICIPANTS', detail={'maximum': maximum, 'scheduled': scheduled})
    result = compare_findings(phase(findings=[baseline]), phase(findings=[proposed]))
    assert result['no_new_problems'] is not adds
    assert len(result['new_or_worse_findings']) == int(adds)


@pytest.mark.parametrize('code,comparison,before,after,adds', [
    ('QUOTA_BELOW_MINIMUM', 'minimum', 0, 1, False),
    ('QUOTA_BELOW_MINIMUM', 'minimum', 1, 0, True),
    ('QUOTA_ABOVE_MAXIMUM', 'maximum', 5, 4, False),
    ('QUOTA_ABOVE_MAXIMUM', 'maximum', 4, 5, True),
])
def test_quota_breaches_compare_actuals_and_ignore_the_derived_difference(code, comparison, before, after, adds):
    def quota(actual):
        return finding(code=code, shift_id=None, detail={'amount': 3, 'actual': actual,
            'difference': actual - 3, 'comparison': comparison, 'metric': 'duties'})
    result = compare_findings(phase(findings=[quota(before)]), phase(findings=[quota(after)]))
    assert len(result['new_or_worse_findings']) == int(adds)
    assert result['unchanged_existing_count'] == int(not adds)


@pytest.mark.parametrize('code,detail,empty_field', [
    ('MAXIMUM_PARTICIPANTS', {'maximum': 4, 'scheduled': 5}, 'maximum'),
    ('QUOTA_BELOW_MINIMUM', {'amount': 3, 'actual': 2, 'difference': -1}, 'actual'),
])
def test_empty_measure_cannot_certify_a_mandatory_finding(code, detail, empty_field):
    from packages.domain.rule_effects import observed_effect

    known = phase(findings=[finding(code=code, detail=detail)])
    empty = phase(findings=[finding(code=code, detail={**detail, empty_field: None})])
    for before, after in ((known, empty), (empty, known)):
        result = compare_findings(before, after)
        assert not result['comparison_complete'] and not result['no_new_problems']
        [change] = result['new_or_worse_findings']
        assert change['change'] == 'new' and change['detail'] == after['findings'][0]['detail']
        effect = observed_effect(before, after)
        assert effect['status'] == 'unresolved'
        assert effect['mandatory'] == {'adds': 1, 'clears': 0}

    same = compare_findings(empty, empty)
    assert same['unchanged_existing_count'] == 0
    assert same['new_or_worse_findings'] == [{**empty['findings'][0], 'change': 'new'}]
    assert not same['comparison_complete'] and not same['no_new_problems']
    assert observed_effect(empty, empty)['mandatory'] == {'adds': 1, 'clears': 0}
    assert observed_effect(empty, phase())['mandatory'] == {'adds': 0, 'clears': 0}


@pytest.mark.parametrize('left,same,changed', [
    ({'first': 3, 'second': 1}, {'second': 1, 'first': 3}, {'first': 2, 'second': 1}),
    (True, True, 1),
], ids=['supervisor-counts', 'boolean'])
def test_nonnumeric_measures_compare_by_exact_evidence(left, same, changed):
    def spread(actual):
        return phase(findings=[finding(code='SUPERVISION_LEVEL', detail={'maximum': 2, 'actual': actual})])

    result = compare_findings(spread(left), spread(same))
    assert result['comparison_complete'] and result['no_new_problems']
    assert result['unchanged_existing_count'] == 1 and result['new_or_worse_findings'] == []

    for baseline, proposed in ((spread(left), spread(changed)), (spread(changed), spread(left))):
        result = compare_findings(baseline, proposed)
        assert result['comparison_complete'] and not result['no_new_problems']
        assert result['unchanged_existing_count'] == 0
        assert result['new_or_worse_findings'] == [{**proposed['findings'][0], 'change': 'new'}]


def test_nan_measure_cannot_match_recite_or_clear_a_mandatory_finding():
    from packages.domain.rule_effects import observed_effect

    detail = {'maximum': 2, 'actual': float('nan')}
    baseline = phase(findings=[finding(code='SUPERVISION_LEVEL', detail=detail)])
    proposed = phase(findings=[finding(code='SUPERVISION_LEVEL', detail=detail, rule_id='other-rule')])

    result = compare_findings(baseline, proposed, protect_intervals=False)

    assert not result['comparison_complete'] and not result['no_new_problems']
    assert result['unchanged_existing_count'] == 0 and result['recited'] == []
    [problem] = result['new_or_worse_findings']
    assert problem['change'] == 'new' and problem['rule_id'] == 'other-rule'
    assert observed_effect(baseline, phase())['mandatory'] == {'adds': 0, 'clears': 0}


def test_spread_evenly_feasibility_keeps_finding_with_empty_measure(monkeypatch):
    from packages.domain import feasibility

    baseline = {'workspace': {'status': 'draft'}, 'shifts': [], 'policies': []}
    proposed = {**baseline, 'policies': [{'id': 'spread', 'definition': {
        'rule': {'kind': 'catalogue', 'id': 'spread_evenly'}}}]}
    spread = finding(code='SUPERVISION_LEVEL', rule_id='spread',
                     detail={'maximum': 3, 'actual': None, 'maximum_gap': 1})
    monkeypatch.setattr(feasibility, 'generate', lambda *args, **kwargs: {
        'status': 'candidate_feasible', 'candidate_evidence': []})
    monkeypatch.setattr(feasibility, 'evaluate', lambda data: {'findings': [spread] if data['policies'] else []})

    result = feasibility.check({'baseline': baseline, 'proposed': proposed, 'bindings': [{'policy_id': 'spread'}],
                                'fingerprint': 'same-inputs', 'check_seconds': 1})

    assert result['status'] == 'feasible' and result['full_feasibility_established']
    assert not result['comparison_complete'] and not result['no_new_problems']
    assert result['new_or_worse_findings'] == [{**spread, 'change': 'new'}]
    assert result['effect']['status'] == 'unresolved'


def test_worsened_nested_capability_deficit_is_not_hidden_by_unchanged_headcount_gap():
    baseline = finding(code='COVERAGE_GAP', detail={'required': 20, 'available': 1, 'derived_findings': [
        {'code': 'CAPABILITY_GAP', 'severity': 'error',
         'detail': {'required': 3, 'available': 1, 'capability_id': 'skill'}}]})
    proposed = copy.deepcopy(baseline)
    proposed['detail']['derived_findings'][0]['detail']['available'] = 0
    result = compare_findings(phase(findings=[baseline]), phase(findings=[proposed]))
    assert not result['no_new_problems']
    assert result['unchanged_existing_count'] == 1
    assert [f['code'] for f in result['new_or_worse_findings']] == ['CAPABILITY_GAP']


def test_worsened_deeply_grouped_finding_uses_every_constraint_observation():
    baseline = finding(code='SCOPED_COVERAGE_GAP', detail={'required': 20, 'available': 1,
        'line': 'primary', 'derived_findings': [
            {'detail': {'required': 3, 'available': 1, 'line': 'secondary', 'derived_findings': [
                {'detail': {'required': 2, 'available': 1, 'line': 'nested'}}]}}]})
    proposed = copy.deepcopy(baseline)
    proposed['detail']['derived_findings'][0]['detail']['derived_findings'][0]['detail']['available'] = 0

    result = compare_findings(phase(findings=[baseline]), phase(findings=[proposed]))

    assert result['comparison_complete'] and not result['no_new_problems']
    assert result['unchanged_existing_count'] == 2
    assert len(result['new_or_worse_findings']) == 1
    assert result['new_or_worse_findings'][0]['detail']['line'] == 'nested'


@pytest.mark.parametrize('side', ['baseline', 'proposed'])
@pytest.mark.parametrize('field', ['findings', 'diagnostics', 'candidate_evidence'])
def test_missing_phase_evidence_cannot_certify_no_new_problems(side, field):
    checks = {'baseline': phase(), 'proposed': phase()}
    del checks[side][field]

    result = compare_findings(checks['baseline'], checks['proposed'])

    assert not result['comparison_complete']
    assert not result['no_new_problems']


@pytest.mark.parametrize('side', ['baseline', 'proposed'])
@pytest.mark.parametrize('status', ['unknown_time_limit', 'model_invalid', 'translation_error',
                                   'invalid_inputs', 'cancelled'])
def test_unsuccessful_phase_cannot_certify_no_new_problems(side, status):
    checks = {'baseline': phase(), 'proposed': phase()}
    checks[side]['status'] = status

    result = compare_findings(checks['baseline'], checks['proposed'])

    assert not result['comparison_complete']
    assert not result['no_new_problems']


@pytest.mark.parametrize('change', ['missing', 'different_person', 'different_shift'])
def test_candidate_identity_mismatch_is_incomplete(change):
    baseline, proposed = phase(), phase()
    if change == 'missing':
        proposed['candidate_evidence'].pop()
    elif change == 'different_person':
        proposed['candidate_evidence'][0]['person_id'] = 'unrelated-person'
    else:
        proposed['candidate_evidence'][0]['shift_id'] = 'unrelated-duty'

    result = compare_findings(baseline, proposed)

    assert not result['comparison_complete']
    assert not result['no_new_problems']


@pytest.mark.parametrize('definition_changed', [False, True])
def test_conflict_core_retains_requirement_definition_but_ignores_display_metadata(definition_changed):
    core = {'code': 'CONFLICTING_REQUIREMENTS', 'proven': True,
            'proof_kind': 'sufficient_set_with_background', 'solver_status': 'INFEASIBLE',
            'requirements': [{'kind': 'policy', 'rule_id': 'quota', 'revision': 1,
                'name': 'Existing weekly quota', 'starts_on': '2026-01-01',
                'definition': {'rule': {'kind': 'block_quota', 'minimum': 4}}}],
            'checked_at': START, 'input_fingerprint': 'baseline', 'elapsed_seconds': 0.1,
            'message': 'Existing requirements conflict'}
    baseline = phase(diagnostics=[core])
    proposed = copy.deepcopy(baseline)
    diagnostic = proposed['diagnostics'][0]
    diagnostic.update(checked_at=END, input_fingerprint='proposed', elapsed_seconds=0.2,
                      message='The same named conflict')
    diagnostic['requirements'][0]['name'] = 'Renamed weekly quota'
    if definition_changed:
        diagnostic['requirements'][0]['definition']['rule']['minimum'] = 5

    result = compare_findings(baseline, proposed)

    assert result['comparison_complete']
    assert result['no_new_problems'] is not definition_changed
    assert len(result['new_or_worse_findings']) == int(definition_changed)
    assert result['unchanged_existing_count'] == int(not definition_changed)


def test_conflict_requirement_order_is_metadata_but_nested_constraint_order_is_semantic():
    core = {'code': 'CONFLICTING_REQUIREMENTS', 'proven': True, 'requirements': [
        {'kind': 'policy', 'rule_id': 'quota', 'definition': {
            'scope': {'conditions': [{'field': 'person_ids'}, {'field': 'service_ids'}]},
            'count_bucket': [['who.0', 'person'], ['where.0', 'clinic']]}},
        {'kind': 'duty', 'shift_id': 'duty'}]}
    baseline = phase(diagnostics=[core])
    reordered = copy.deepcopy(core)
    reordered['requirements'].reverse()
    result = compare_findings(baseline, phase(diagnostics=[reordered]))
    assert result['no_new_problems'] and result['unchanged_existing_count'] == 1
    for field in ('conditions', 'count_bucket'):
        changed = copy.deepcopy(core)
        definition = changed['requirements'][0]['definition']
        if field == 'conditions':
            definition['scope'][field].reverse()
        else:
            definition[field][0].reverse()
        result = compare_findings(baseline, phase(diagnostics=[changed]))
        assert not result['no_new_problems']
        assert len(result['new_or_worse_findings']) == 1
