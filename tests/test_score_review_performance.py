"""Department-scale score-review read budgets."""
from collections import Counter
from datetime import date
from time import perf_counter, process_time

import pytest
from sqlalchemy import event, insert, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import score_review
from tests.test_backend_scale import scale_department
from tests.test_performance_budget import python_budget

RETIRED_RULES = 1300


def _retire_history(h):
    """Synthetic rule history: retired rows outside every current lineage."""
    with transaction(h.app.state.engine, write=True) as db:
        sample = db.scalar(select(m.Policy).where(m.Policy.department_id == h.seed['department_id']))
        db.execute(insert(m.Policy), [
            dict(department_id=h.seed['department_id'], name=f'Retired rule {index}', kind=sample.kind,
                 definition=sample.definition, active=False, status='retired', owner=sample.owner,
                 source=sample.source, starts_on=date(2018, 1, 1), ends_on=date(2019, 1, 1),
                 created_by=sample.created_by, approved_by=sample.approved_by)
            for index in range(RETIRED_RULES)])


def _measure_department_score_review(h, database, monkeypatch):
    workspace, _, _, _ = scale_department(h, assigned=True)
    _retire_history(h)
    workspace = h.command('coordinator', 'workspace.validate',
                          {'reason': 'Build department-scale score review evidence'},
                          workspace['id'], workspace['revision'])['workspace']
    calls = Counter()
    for name in ('domain_snapshot', 'evaluate', 'schedule_score', 'score_review_lines'):
        original = getattr(score_review, name)

        def counted(*args, _name=name, _original=original, **kwargs):
            calls[_name] += 1
            return _original(*args, **kwargs)

        monkeypatch.setattr(score_review, name, counted)

    def measure(role):
        statements = Counter()

        def count_sql(_connection, _cursor, statement, _parameters, _context, _many):
            statements[statement.split()[0].upper()] += 1

        calls.clear()
        event.listen(h.app.state.engine, 'before_cursor_execute', count_sql)
        started, wall = process_time(), perf_counter()
        try:
            response = h.client(role).get(f"/api/workspaces/{workspace['id']}/score-review")
        finally:
            elapsed, wall = process_time() - started, perf_counter() - wall
            event.remove(h.app.state.engine, 'before_cursor_execute', count_sql)
        assert response.status_code == 200, response.text
        return response.json(), Counter(calls), statements, elapsed, wall

    cold = measure('coordinator')
    return database, cold, [measure(role) for role in ('coordinator', 'admin')]


@pytest.fixture
def department_score_review_measurement(scale_harness, monkeypatch):
    return _measure_department_score_review(scale_harness('h'), 'h', monkeypatch)


@pytest.fixture
def department_score_review_postgres_measurement(scale_harness, monkeypatch):
    return _measure_department_score_review(scale_harness('pg'), 'pg', monkeypatch)


def _assert_department_score_review_reuses_current_validation_and_bounds_queries(measurement, record_property):
    database, (cold_body, cold_calls, cold_statements, _, cold_wall), warm = measurement
    assert cold_calls == {'domain_snapshot': 1, 'score_review_lines': 1}, cold_calls
    # PostgreSQL stores the projection behind a lock timeout and a row-lock read: two SELECTs beyond SQLite.
    store = 2 if database == 'pg' else 0
    assert cold_statements['SELECT'] <= 31 + store, cold_statements
    record_property('cold_wall_s', cold_wall)
    for body, calls, statements, _, wall in warm:
        # Warm reads match relational revisions and never rebuild the snapshot or review lines.
        assert body == cold_body
        assert not calls, calls
        assert statements['SELECT'] <= 12, statements
        record_property('warm_wall_s', wall)


def test_department_score_review_reuses_current_validation_and_bounds_queries(department_score_review_measurement,
                                                                              record_property):
    _assert_department_score_review_reuses_current_validation_and_bounds_queries(
        department_score_review_measurement, record_property)


@pytest.mark.postgres
def test_department_score_review_reuses_current_validation_and_bounds_queries_postgres(
        department_score_review_postgres_measurement, record_property):
    _assert_department_score_review_reuses_current_validation_and_bounds_queries(
        department_score_review_postgres_measurement, record_property)


@pytest.mark.cpu_budget
def test_department_score_review_elapsed_budget(department_score_review_measurement):
    _, (_, _, statements, elapsed, _), warm = department_score_review_measurement
    assert elapsed < python_budget(3), (elapsed, statements)
    warm_cpu = [cpu for _, _, _, cpu, _ in warm]
    assert all(cpu < python_budget(0.5) for cpu in warm_cpu), warm_cpu
