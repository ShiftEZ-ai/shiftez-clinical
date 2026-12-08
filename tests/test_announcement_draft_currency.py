"""Announcement commands keep saved rota checks and avoid scheduling work."""
from collections import Counter
from time import perf_counter
import re

import pytest
from sqlalchemy import event, select

from apps.api import models as m, snapshots
from apps.api.db import transaction
from apps.api.services import catalogue_preview
from .clock_support import freeze_clock
from .governance_support import second_department
from .test_backend_scale import scale_department
from .test_bulk import REASON, preview
from .test_bulk_dev_catalogue_undo import content
from .test_resources_calendars import pool, typ


def toggle(row):
    return {"item_kind": "catalogue.update", "common": {"catalogue": "department_content"},
            "items": [{"target_id": row["id"], "expected_revision": row["revision"]}],
            "changes": [{"field": "active", "how": "set", "value": False}], "reason": REASON}


def scheduling_revisions(h):
    with transaction(h.app.state.engine) as db:
        department = db.get(m.Department, h.seed["department_id"])
        organisation = db.get(m.Organisation, department.organisation_id)
        return department.catalogue_revision, organisation.input_revision, organisation.availability_revision


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_announcement_writes_keep_draft_checks_and_content_reads_current(h):
    second_department(h)
    drafts = [h.shift(h.workspace(f"Synthetic draft {n}"))["workspace"] for n in range(2)]
    ids = {draft["id"] for draft in drafts}
    revisions = scheduling_revisions(h)

    def fresh_drafts():
        rows = h.get("coordinator", "/api/workspaces")["workspaces"]
        return {row["id"] for row in rows if row["id"] in ids and row["health"]["fresh"]}

    path = "/api/catalogues?include=department_content"
    manager = h.client("coordinator")
    catalogue = manager.get(path)

    def changed_catalogue(row):
        nonlocal catalogue
        response = manager.get(path, headers={"If-None-Match": catalogue.headers["etag"]})
        assert response.status_code == 200, response.text
        assert response.headers["etag"] != catalogue.headers["etag"]
        entry = next(part for part in response.json()["department_content"] if part["id"] == row["id"])
        assert {key: entry[key] for key in ("active", "description", "revision")} == {
            key: row[key] for key in ("active", "description", "revision")}
        assert manager.get(path, headers={"If-None-Match": response.headers["etag"]}).status_code == 304
        catalogue = response

    assert fresh_drafts() == ids
    row = h.configure("department_content", content(), role="coordinator")["record"]
    changed_catalogue(row)
    assert (scheduling_revisions(h), fresh_drafts()) == (revisions, ids)

    wording = {**content(), "description": "Updated synthetic agenda"}
    row = h.configure("department_content", wording, row["id"], row["revision"], role="coordinator")["record"]
    changed_catalogue(row)
    assert scheduling_revisions(h) == revisions
    assert fresh_drafts() == ids

    payload = toggle(row)
    assert preview(h, "separate-admin", payload)["items"][0]["issues"][0]["code"] == "NOT_FOUND"
    foreign = h.command("separate-admin", "bulk.apply", payload, status=409)
    assert foreign["error"]["code"] == "NOT_FOUND"
    assert h.command("staff", "bulk.apply", payload, status=409)["error"]["code"] == "FORBIDDEN"
    send = {**payload, "changes": [{"field": "notify", "how": "set", "value": True}]}
    assert h.command("coordinator", "bulk.apply", send, status=409)["error"]["code"] == "BULK_EXTERNAL_EFFECT"
    checked = preview(h, "coordinator", payload)
    assert checked["items"][0]["after"]["active"] is False
    assert manager.get(path, headers={"If-None-Match": catalogue.headers["etag"]}).status_code == 304
    assert scheduling_revisions(h) == revisions
    assert fresh_drafts() == ids

    result = h.command("coordinator", "bulk.apply", payload, key="synthetic-notice-toggle",
                       expected_fingerprint=checked["source_fingerprint"])
    disabled = result["items"][0]["record"]
    changed_catalogue(disabled)
    assert disabled["active"] is False
    assert row["id"] not in {part["id"] for part in h.get("staff", "/api/content")["items"]}
    replay = h.command("coordinator", "bulk.apply", payload, key="synthetic-notice-toggle",
                       expected_fingerprint=checked["source_fingerprint"])
    assert replay["receipt_id"] == result["receipt_id"]
    assert scheduling_revisions(h) == revisions
    assert fresh_drafts() == ids

    undo = h.command("coordinator", **result["undo"])
    restored = undo["items"][0]["record"]
    changed_catalogue(restored)
    assert restored["active"] is True
    assert row["id"] in {part["id"] for part in h.get("staff", "/api/content")["items"]}
    assert scheduling_revisions(h) == revisions
    assert fresh_drafts() == ids
    with transaction(h.app.state.engine) as db:
        assert list(db.scalars(select(m.DefinitionHistory.object_revision).where(
            m.DefinitionHistory.object_id == row["id"]).order_by(m.DefinitionHistory.object_revision))) == [1, 2, 3, 4]
        assert db.scalar(select(m.AuditEvent.id).where(m.AuditEvent.action == "bulk.apply",
            m.AuditEvent.detail["batch_id"].as_string() == result["receipt_id"]))

    h.publish(drafts[0])
    h.policy({"kind": "min_rest", "hours": 24})
    assert scheduling_revisions(h)[1] > revisions[1]
    assert drafts[1]["id"] not in fresh_drafts()


def test_mixed_bulk_keeps_mandatory_impact_checks_and_rolls_back_the_notice(h):
    resource = pool(h, capacity=2)
    duty = typ(h, resource, resources=[{"resource_pool_id": resource["id"], "units": 2}])
    h.shift(h.workspace(), typ=duty["id"])
    row = h.configure("department_content", content(), role="coordinator")["record"]
    toggle_payload = toggle(row)
    payload = {"item_kind": "catalogue.update", "reason": REASON, "items": [
        {**toggle_payload["items"][0], "payload": toggle_payload["common"], "changes": toggle_payload["changes"]},
        {"payload": {"catalogue": "resource_pools"}, "target_id": resource["id"],
         "expected_revision": resource["revision"], "changes": [{"field": "capacity", "value": 1}]},
    ]}
    checked = preview(h, "admin", payload)
    assert checked["items"][0]["result"] == "ready"
    assert {issue["code"] for issue in checked["items"][1]["issues"]} == {"POOLED_RESOURCE_CAPACITY"}
    refused = h.command("admin", "bulk.apply", payload, status=409)
    assert refused["error"]["code"] == "POOLED_RESOURCE_CAPACITY"
    with transaction(h.app.state.engine) as db:
        unchanged = db.get(m.DepartmentContent, row["id"])
        assert unchanged.revision == row["revision"] and unchanged.active is True
        assert db.get(m.ResourcePool, resource["id"]).capacity == 2


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_home_acknowledgements_follow_announcement_writes_at_the_same_time(h, monkeypatch):
    freeze_clock(monkeypatch)
    h.workspace()
    value = {**content(), "importance": "must_acknowledge"}
    notice = h.configure("department_content", value, role="coordinator")["record"]
    attention = h.get("staff", "/api/home")["attention"]
    assert any(entry["key"] == "acknowledgements" and entry["sample"][0]["content_id"] == notice["id"]
               for entry in attention)

    h.configure("department_content", {**value, "active": False}, notice["id"], notice["revision"], role="coordinator")
    assert not any(entry["key"] == "acknowledgements" for entry in h.get("staff", "/api/home")["attention"])


@pytest.mark.postgres
def test_one_row_announcement_toggle_avoids_rota_work_at_department_scale(pg, monkeypatch):
    scale_department(pg)
    pg.shift(pg.workspace("Second synthetic draft"))
    work = Counter()
    rota_tables = {"workspaces", "shifts", "publications", "assignments", "publication_change_lists"}

    def sql(_connection, _cursor, statement, _parameters, _context, _many):
        tokens = statement.lower().split()
        work[tokens[0]] += 1
        tables = set(re.findall(r"\b(?:from|join|update|into) (\w+)\b", " ".join(tokens)))
        work.update(rota_tables & tables)

    def count(module, name):
        original = getattr(module, name)

        def counted(*args, **kwargs):
            work[name] += 1
            return original(*args, **kwargs)

        monkeypatch.setattr(module, name, counted)

    for module, name in ((catalogue_preview, "candidates"), (snapshots, "snapshot_inputs"),
                         (snapshots, "domain_snapshot"), (catalogue_preview, "evaluate")):
        count(module, name)

    def measure(label, operation):
        work.clear()
        started = perf_counter()
        reply = operation()
        print(f"announcement {label}: {perf_counter() - started:.3f}s {dict(work)}")
        return reply, work.copy()

    engine = pg.app.state.engine
    event.listen(engine, "before_cursor_execute", sql)
    try:
        created, create_work = measure("create", lambda: pg.configure("department_content", content(), role="coordinator"))
        row = created["record"]
        updated, update_work = measure("update", lambda: pg.configure("department_content",
            {**content(), "description": "Updated scale notice"}, row["id"], row["revision"], role="coordinator"))
        payload = toggle(updated["record"])
        checked, preview_work = measure("preview", lambda: preview(pg, "coordinator", payload))
        applied, apply_work = measure("apply", lambda: pg.command("coordinator", "bulk.apply", payload,
            expected_fingerprint=checked["source_fingerprint"]))
        undone, undo_work = measure("undo", lambda: pg.command("coordinator", **applied["undo"]))
    finally:
        event.remove(engine, "before_cursor_execute", sql)

    assert checked["counts"]["ready"] == applied["counts"]["changed"] == undone["counts"]["changed"] == 1
    scheduling_work = rota_tables | {"candidates", "snapshot_inputs", "domain_snapshot", "evaluate"}
    for observed in (create_work, update_work, preview_work, apply_work, undo_work):
        assert scheduling_work.isdisjoint(observed), observed
        assert observed["select"] <= 45, observed
