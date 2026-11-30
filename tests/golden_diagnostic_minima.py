"""Diagnostic quota witnesses over the seeded golden rota."""
from packages.domain.cp_sat_score import SCORE_SCALE
from packages.domain.validation import evaluate, finding_observations
from tests.golden_checks import register_check, solve
from tests.scheduler_departments import apply


@register_check
def check_diagnostic_minima(data, ids, spec):
    expected = spec['expect']
    initial = evaluate(data)
    observations = finding_observations(initial)
    shortfalls = [row['rule_id'] for row in observations if row['code'] == 'QUOTA_BELOW_MINIMUM']
    assert set(shortfalls) == {ids[key] for key in expected['binding_rules']}
    for seed in expected['seed_robustness']['seeds']:
        result = solve(data, seed, diagnostic_proposal=True)
        assert result['status'] == 'candidate_with_gaps', result
        validation = evaluate(apply(data, result))
        errors = [row for row in finding_observations(validation) if row['severity'] == 'error']
        assert len(errors) == expected['shortfall']['count']
        assert all(row['code'] == 'QUOTA_BELOW_MINIMUM' for row in errors), errors
        assert {row['person_id'] for row in errors} == {ids[expected['shortfall']['person']]}
        assert -sum(row['detail']['difference'] for row in errors) == expected['shortfall']['depth']
        objective = {row['name']: row for row in result['objectives']}
        count, depth = objective['diagnostic_minima'], objective['diagnostic_minimum_depth']
        assert count['tier'] < depth['tier'] and count['proven_optimal'] and depth['proven_optimal']
        assert count['value'] == expected['shortfall']['count']
        assert depth['value'] == expected['shortfall']['depth'] * SCORE_SCALE
    return {'assertions': {'shortfall', 'seed_robustness'},
            'bindings': {key: shortfalls.count(ids[key]) for key in expected['binding_rules']}}
