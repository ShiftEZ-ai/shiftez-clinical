"""Bounded Home and rota-list reads at the department's representative scale."""
import time
from datetime import date, timedelta

import pytest

from apps.api import models as m, snapshots
from apps.api.db import transaction
from packages.domain.quotas import METRIC_VERSION
from .clock_support import freeze_clock
from .test_backend_scale import measure
from .test_home import big_department


@pytest.mark.postgres
def test_home_and_workspace_reads_stay_bounded_at_five_year_scale(pg, monkeypatch):
    """150+ people and retained rotas must not make boot reads grow with history."""
    big_department(pg)
    coordinator = pg.seed["identities"]["coordinator"]
    department = pg.seed["department_id"]
    frozen_now = freeze_clock(monkeypatch)
    rows = []
    stored_check = {"fingerprint": "0" * 64, "valid": True, "error_count": 0,
                    "warning_count": 0, "findings": [], "coverage": [],
                    "contracts": {"block_quota": METRIC_VERSION, "programmes": "programmes-v1"}}
    for index in range(180):
        starts = date(2024, 1, 1) + timedelta(days=index * 14)
        rows.append(m.Workspace(department_id=department, name=f"Scale rota {index}", starts_on=starts,
                                ends_on=starts + timedelta(days=7), status="draft", created_by=coordinator,
                                last_edited_by=coordinator, validation=stored_check,
                                archived_at=(frozen_now if index % 11 == 0 else None)))
    with transaction(pg.app.state.engine, write=True) as db:
        db.add_all(rows)
        db.flush()
        db.add_all(m.Publication(department_id=department, workspace_id=row.id, sequence=100 + index,
                                 starts_on=row.starts_on, ends_on=row.ends_on, current=True, published_by=coordinator,
                                 snapshot={}, validation={'contracts': {'block_quota': METRIC_VERSION,
                                                                        'programmes': 'programmes-v1'}}, fingerprint="0" * 64)
                   for index, row in enumerate(rows[1:41]))

    list_times, home_times = [], []
    for _ in range(3):
        began = time.perf_counter()
        page = pg.get("coordinator", "/api/workspaces?limit=50&offset=0")
        list_times.append(time.perf_counter() - began)
        began = time.perf_counter()
        home = pg.get("coordinator", "/api/home")
        home_times.append(time.perf_counter() - began)
        assert page["total"] >= 170 and page["has_more"] and len(page["workspaces"]) == 50
        assert home["rotas"] >= 170

    # Generous measured budgets: these are API wall times, not solver budgets.
    print(f"read scale seconds: workspaces={list_times} home={home_times}")
    assert page["workspaces"][0]["starts_on"] <= "2026-10-03" <= page["workspaces"][0]["ends_on"]
    return locals()


@pytest.mark.postgres
@pytest.mark.wall_benchmark
def test_home_and_workspace_reads_wall_budget(pg, monkeypatch):
    state = test_home_and_workspace_reads_stay_bounded_at_five_year_scale(pg, monkeypatch)
    assert max(state['list_times']) < 2.0, state['list_times']
    assert max(state['home_times']) < 2.0, state['home_times']


@pytest.mark.postgres
def test_cold_home_does_not_rebuild_stale_amendments_at_department_scale(pg, monkeypatch):
    freeze_clock(monkeypatch)
    big_department(pg)
    start, end = '2026-11-01', '2026-11-08'
    draft = pg.workspace(start=start, end=end)
    for day in range(1, 8):
        draft = pg.shift(draft, f'2026-11-{day:02}T08:00:00+03:00', f'2026-11-{day:02}T12:00:00+03:00')['workspace']
    publication_id = pg.publish(draft)['publication_id']
    amendments = {pg.workspace(start=start, end=end, base=publication_id)['id'] for _ in range(3)}
    pg.command('coordinator', 'availability.record', {'person_id': pg.seed['people'][0], 'kind': 'actual_absence',
        'start': '2026-11-03T08:00:00+03:00', 'end': '2026-11-03T12:00:00+03:00', 'private_reason': 'Synthetic absence'})

    builds = []
    build = snapshots._domain_snapshot

    def counted(db, workspace, *args, **kwargs):
        if workspace.id in amendments:
            builds.append(workspace.id)
        return build(db, workspace, *args, **kwargs)

    monkeypatch.setattr(snapshots, '_domain_snapshot', counted)
    home, _ = measure(pg, 'home_cold_stale_amendments', lambda: pg.get('coordinator', '/api/home'))
    print(f'Amendment snapshot builds: {len(builds)}')
    assert not builds
    items = {item['rota_id']: item for item in home['attention'] if item['key'] == 'unchecked'}
    assert amendments <= items.keys()
    assert all(items[wid]['checked'] is False for wid in amendments)
