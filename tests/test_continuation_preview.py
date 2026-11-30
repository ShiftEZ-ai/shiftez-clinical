import pytest

from apps.api.services.generation_reconciliation import solve_continuation


@pytest.mark.parametrize(('status', 'validation', 'solver_status', 'expected'), [
    ('candidate_feasible', {'valid': True}, 'FEASIBLE', 'feasible'),
    ('candidate_feasible', {'valid': False}, 'FEASIBLE', 'inconclusive'),
    ('candidate_feasible', {'valid': True, 'quota_report': {'complete': False}}, 'FEASIBLE', 'inconclusive'),
    ('requirements_conflict', {}, 'INFEASIBLE', 'requirements_conflict'),
    ('unknown_time_limit', {}, 'UNKNOWN', 'inconclusive'),
])
def test_continuation_requires_a_complete_strict_proof(monkeypatch, status, validation, solver_status, expected):
    from packages.domain import cp_sat
    from apps.api.services.jobs import FEASIBILITY_CHECK_SECONDS

    def generate(data, seconds, *, workers, feasibility_only, cancelled):
        assert data == {'captured': True}
        assert seconds == FEASIBILITY_CHECK_SECONDS and workers == 1 and feasibility_only
        assert callable(cancelled)
        return {'status': status, 'validation': validation, 'solver_status': solver_status}

    monkeypatch.setattr(cp_sat, 'generate', generate)
    assert solve_continuation({'captured': True}) == (expected, solver_status)
