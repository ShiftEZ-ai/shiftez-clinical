"""Draft working-day settings change only when their captured defaults are refreshed."""
import pytest

from apps.api import models as m, snapshots
from apps.api.db import transaction
from .test_department_quota_calendar import settings
from .test_quota_proration_api import partial_rota, rows_for
from .test_resources_calendars import calendar
from .test_workspace_baselines_live import BACKENDS


SETTINGS = pytest.mark.parametrize("setting", ["weekend_days", "operating_calendar_id"])


def fixture(h, setting):
    replacement = [5, 6] if setting == "weekend_days" else calendar(h, week=[
        {"weekday": 4, "windows": [{"start_time": "00:00", "end_time": "24:00"}]}])["id"]
    draft, policy, _, _ = partial_rota(h, selected=False)
    return draft, policy, replacement


@BACKENDS
@SETTINGS
def test_refreshed_working_days_change_the_draft_prorated_minimum(request, backend, setting):
    h = request.getfixturevalue(backend)
    draft, policy, replacement = fixture(h, setting)
    settings(h, **{setting: replacement})
    checked = h.lifecycle(draft, "validate")["validation"]
    assert rows_for(checked, policy)["minimum"]["amount"] == 2
    checked = h.lifecycle(h.refresh_draft_baseline(draft), "validate")["validation"]
    assert rows_for(checked, policy)["minimum"]["amount"] == (3 if setting == "weekend_days" else 6)


@BACKENDS
@SETTINGS
def test_refreshed_working_days_change_the_draft_fingerprint(request, backend, setting):
    h = request.getfixturevalue(backend)
    draft, _, replacement = fixture(h, setting)
    before = h.detail(draft)["current_fingerprint"]
    settings(h, **{setting: replacement})
    assert h.detail(draft)["current_fingerprint"] == before
    assert h.detail(h.refresh_draft_baseline(draft))["current_fingerprint"] != before


@BACKENDS
@SETTINGS
def test_working_day_defaults_drift_only_in_calendars(request, backend, setting):
    h = request.getfixturevalue(backend)
    draft, _, replacement = fixture(h, setting)
    settings(h, **{setting: replacement})
    preview = h.command("coordinator", "workspace.baseline.refresh.preview", {}, draft["id"], draft["revision"])
    assert [(row["source"], row["status"]) for row in preview["changes"]] == [("calendars", "department")]


@BACKENDS
@SETTINGS
def test_refreshed_working_days_make_a_warm_draft_check_stale(request, backend, setting, monkeypatch):
    h = request.getfixturevalue(backend)
    draft, _, replacement = fixture(h, setting)
    draft = h.lifecycle(draft, "validate")["workspace"]
    assert h.detail(draft)["workspace"]["validation_current"]
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, draft["id"])
        token = workspace.validation["fingerprint"]
        with monkeypatch.context() as warm:
            warm.setattr(snapshots, "domain_snapshot", lambda *a, **kw: pytest.fail("Warm check rebuilt its snapshot"))
            assert snapshots.fingerprints(db, [workspace])[workspace.id] == token
    settings(h, **{setting: replacement})
    assert h.detail(draft)["workspace"]["validation_current"]
    assert not h.detail(h.refresh_draft_baseline(draft))["workspace"]["validation_current"]
