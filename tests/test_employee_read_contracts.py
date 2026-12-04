"""Validate the employee read contracts without rewriting the wire bodies."""
import json
from datetime import datetime, timezone
from uuid import uuid4

from fastapi.routing import APIRoute
from pydantic import ValidationError
import pytest
from sqlalchemy import select
from sqlalchemy.orm.attributes import flag_modified

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import availability
from packages.contracts import schemas as s

from .clock_support import freeze_clock
from .governance_support import identity
from .test_announcement_receipts import notice, seen
from .test_event_calendar import event_row
from .test_home_team_payload import supervision_type
from .test_open_swap_requests import offer as open_offer
from .test_requests_unified import leave
from .test_scheduling_fact_approvals import propose
from .test_series_overlap_schedule import DAY, publish_synthetic_rows
from .test_series_reconciliation import materialise
from .test_source_parity_series import series
from .test_staff_swaps import offered, source_pair


DATES = {"start": "2026-10-04", "end": "2026-10-07"}
READ_MODELS = {
    "/api/calendar": s.CalendarResponse,
    "/api/schedule/sessions": s.ScheduleWindow,
    "/api/content": s.DepartmentContentPage,
    "/api/requests/all": s.RequestListPage | s.RequestListDetail,
    "/api/directory": s.DirectoryResponse,
}


@pytest.mark.parametrize("database", ["h", pytest.param("pg", marks=pytest.mark.postgres)])
def test_employee_reads_match_strict_contracts_for_each_role(request, monkeypatch, database):
    h = request.getfixturevalue(database)
    # The swap helpers set expiry one day ahead, before the first duty starts.
    freeze_clock(monkeypatch, datetime(2026, 10, 3, tzinfo=timezone.utc))
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed["department_id"])
        department.leave_reason_display = "details"
        db.get(m.Organisation, department.organisation_id).timezone = "UTC"
    publication_id, assignment_id, _, source = source_pair(h, third=True)
    offered(h, publication_id, assignment_id)
    third_assignment = source["shifts"][2]["participants"][0]["id"]
    open_swap = open_offer(h, publication_id, third_assignment, "give", "staff_three")
    staff, colleague, _ = h.seed["people"]
    leave_id = leave(h)["id"]
    absence = h.command("staff", "request.create", {"kind": "absence_report", "publication_id": publication_id,
        "assignment_id": assignment_id, "reason": "Synthetic absence report"})["record"]
    fact = propose(h)
    h.command("staff", "availability_pattern.propose", {
        "person_id": staff, "weekdays": [1], "start_time": "13:00", "end_time": "17:00", "starts_on": "2026-10-01",
    })
    wish = h.command("staff", "wish.create", {
        "person_id": staff, "first_day": "2026-11-10", "last_day": "2026-11-10", "kind": "prefer_off", "points": 2,
    })["wish"]
    recorded = h.command("coordinator", "availability.record", {
        "person_id": staff, "start": "2026-10-04T09:00:00+03:00", "end": "2026-10-04T10:00:00+03:00",
        "private_reason": "Synthetic time away", "kind": "recorded_leave",
    })["record"]
    event_row(h)
    bulletin = notice(h, {"roles": ["staff"]}, importance="must_acknowledge")
    seen(h, [bulletin["id"]])
    stored_name = "  Synthetic notice with surrounding whitespace  "
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.DepartmentContent, bulletin["id"]).name = stored_name
        outcome = db.get(m.StaffWish, wish["id"])
        outcome.outcome, outcome.publication_id = "granted", publication_id
        db.get(m.Person, colleague).work_phone = "5550100"
        mobile = db.scalar(select(m.ContactType).where(m.ContactType.department_id == h.seed["department_id"],
                                                       m.ContactType.legacy_field == "work_phone"))
        mobile.visibility = {"mode": "roles", "roles": ["coordinator"]}

    clients = {}
    for role in (*s.ROLE_NAMES, "unlinked_staff"):
        if role not in h.seed["identities"]:
            identity(h, role, ["staff" if role == "unlinked_staff" else role])
        clients[role] = h.client(role)

    routes = {route.path: route for route in h.app.routes if isinstance(route, APIRoute) and route.path in READ_MODELS}
    assert {path: route.response_model for path, route in routes.items()} == READ_MODELS
    reads = [
        ("/api/calendar", DATES),
        ("/api/schedule/sessions", DATES),
        ("/api/content", {}),
        ("/api/requests/all", {}),
        ("/api/requests/all", {"id": leave_id}),
        ("/api/directory", {}),
        ("/api/requests/all", {"id": absence["id"]}),
        ("/api/requests/all", {"id": fact["id"]}),
    ]
    adapters = {path: s.TypeAdapter(route.response_model) for path, route in routes.items()}
    responses = {}
    for role, client in clients.items():
        for index, (path, params) in enumerate(reads):
            response = client.get(path, params=params)
            assert response.status_code in {200, 403, 404}, (role, path, response.text)
            responses[role, index] = response.json()
            if response.status_code == 200:
                adapters[path].validate_json(response.content, strict=True, extra="forbid")

    staff_calendar = responses["staff", 0]
    assert staff_calendar["timezone"] == "UTC"
    assert {row["kind"] for row in staff_calendar["events"]} >= {"duty", "availability"}
    assert next(row for row in staff_calendar["events"] if row["kind"] == "duty")["start"].endswith("+00:00")
    staff_list = responses["staff", 3]
    assert {row["source"] for row in staff_list["items"]} == {"request", "availability", "pattern", "wish", "swap"}
    assert next(row for row in staff_list["items"] if row["id"] == wish["id"])["outcome"] == "granted"
    assert next(row for row in staff_list["items"] if row["id"] == open_swap["id"])["open_offer"]
    assert responses["staff", 6]["item"]["absence_progress"] == "waiting_for_approval"
    fact_item = responses["approver", 7]["item"]
    assert fact_item["source"] == "scheduling_fact"
    assert fact_item["overtime_duty_cap"] is None
    without_cap = {key: value for key, value in fact_item.items() if key != "overtime_duty_cap"}
    with pytest.raises(ValidationError) as missing:
        s.SchedulingFactRequestItem.model_validate_json(json.dumps(without_cap), strict=True)
    assert [(error["loc"], error["type"]) for error in missing.value.errors()] == [(("overtime_duty_cap",), "missing")]
    item = responses["staff", 2]["items"][0]
    assert item["receipt"]["read_at"] and item["name"] == stored_name
    assert responses["staff", 4]["history"]
    assert responses["unlinked_staff", 0]["error"]["code"] == "PERSON_REQUIRED"
    assert responses["unlinked_staff", 1]["shifts"] == []
    assert responses["unlinked_staff", 1]["people"] == {}
    assert "colleague_people" not in responses["unlinked_staff", 1]
    leave_entry = next(row for row in responses["coordinator", 0]["events"] if row["id"] == recorded["id"])
    assert leave_entry["note"] == "Synthetic time away"
    for role in ("staff", "coordinator"):
        entry = next(row for row in responses[role, 5]["people"] if row["id"] == colleague)
        assert ("work_phone" in entry) == (role == "coordinator")
        assert any(contact["legacy_field"] == "work_phone" for contact in entry.get("contacts", ())) == (role == "coordinator")
    for mode in ("type", "none"):
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Department, h.seed["department_id"]).leave_reason_display = mode
        for path in ("/api/calendar", "/api/schedule/sessions"):
            response = clients["coordinator"].get(path, params=DATES)
            assert response.status_code == 200, response.text
            adapters[path].validate_json(response.content, strict=True, extra="forbid")
            if path == "/api/calendar":
                entry = next(row for row in response.json()["events"] if row["id"] == recorded["id"])
                assert (entry["leave_type_name"] is not None) == (mode == "type")
                assert "note" not in entry


def test_request_read_preserves_the_previous_producers_stored_projection(h, monkeypatch):
    freeze_clock(monkeypatch)
    workspace = h.workspace()
    leave(h)
    client = h.client("staff")
    initial = client.get("/api/requests/all")
    assert initial.status_code == 200, initial.text
    with transaction(h.app.state.engine, write=True) as db:
        projection = db.scalars(select(m.WorkspaceReadProjection).where(
            m.WorkspaceReadProjection.workspace_id == workspace["id"],
            m.WorkspaceReadProjection.kind == "requests",
        )).one()
        previous = projection.value
        previous["wishes"]["multiplier"] = 1
        flag_modified(projection, "value")  # The JSON column does not track nested changes.
    monkeypatch.setattr(availability, "list_all", lambda *a, **kw: pytest.fail("Stored projection was rebuilt"))
    response = client.get("/api/requests/all")
    assert response.status_code == 200, response.text
    assert response.json() == previous
    assert type(response.json()["wishes"]["multiplier"]) is int
    s.TypeAdapter(s.RequestListPage).validate_json(response.content, strict=True, extra="forbid")


def test_schedule_overlap_contract_accepts_the_occurrence_cancel_actions(h, monkeypatch):
    freeze_clock(monkeypatch)
    draft = materialise(h, series(h, usual_assignees_fixed=True))
    draft = h.shift(draft, *DAY, service=1)["workspace"]
    overlaps = [flag for row in h.detail(draft)["shifts"] for flag in row.get("double_booking_conflicts", ())]
    assert overlaps and all(flag["cancel_actions"] for flag in overlaps)
    s.TypeAdapter(list[s.ScheduleReadOverlap]).validate_json(json.dumps(overlaps), strict=True, extra="forbid")


def test_calendar_duty_id_filters_sessions_inside_the_viewers_scope(h, monkeypatch):
    freeze_clock(monkeypatch)
    staff, supervisor, unrelated = h.seed["people"]
    start, end = "2026-10-04T08:00:00+03:00", "2026-10-04T12:00:00+03:00"
    participants = [
        {"person_id": staff, "start": start, "end": end, "participation": "trainee", "supervisor_person_id": supervisor},
        {"person_id": supervisor, "start": start, "end": end, "participation": "supervisor"},
        {"person_id": unrelated, "start": start, "end": end},
    ]
    rota = h.shift(h.workspace(), start, end, people=participants, typ=supervision_type(h))["workspace"]
    rota = h.shift(rota, "2026-10-05T08:00:00+03:00", "2026-10-05T12:00:00+03:00", people=[unrelated])["workspace"]
    h.publish(rota)
    draft = h.shift(h.workspace("Synthetic draft"), start, end, people=[unrelated])
    foreign = h.shift(h.workspace("Synthetic separate rota"), start, end, people=[unrelated])
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed["department_id"])
        another = m.Department(organisation_id=department.organisation_id, name="Synthetic separate department")
        db.add(another)
        db.flush()
        db.get(m.Workspace, foreign["workspace"]["id"]).department_id = another.id
    publish_synthetic_rows(h, foreign["workspace"])
    h.command("coordinator", "availability.record", {
        "person_id": unrelated, "start": "2026-10-05T08:00:00+03:00", "end": "2026-10-05T12:00:00+03:00",
        "private_reason": "Synthetic later absence", "kind": "off_duty",
    })
    client = h.client("staff")
    calendar = client.get("/api/calendar", params=DATES).json()
    duty, = [row for row in calendar["events"] if row["kind"] == "duty"]
    assert duty["supervisor_person_id"] == supervisor
    window = client.get("/api/schedule/sessions", params=DATES)
    requested = {**DATES, "session_id": duty["shift_id"]}
    selected = client.get("/api/schedule/sessions", params=requested, headers={"If-None-Match": window.headers["etag"]})
    assert selected.status_code == 200, selected.text
    assert selected.headers["etag"] != window.headers["etag"]
    s.TypeAdapter(s.ScheduleWindow).validate_json(selected.content, strict=True, extra="forbid")
    selected_body = selected.json()
    shown, = selected_body["shifts"]
    assert shown["id"] == duty["shift_id"] != duty["id"]
    assert shown in window.json()["shifts"]
    assert {person["person_id"] for person in shown["participants"]} == {staff, supervisor}
    assert set(selected_body["people"]) == {staff, supervisor}
    assert set(selected_body["colleague_people"]) == {unrelated}
    assert [person["person_id"] for person in shown["colleagues"]] == [unrelated]
    assert client.get("/api/schedule/sessions", params=requested,
                      headers={"If-None-Match": selected.headers["etag"]}).status_code == 304
    assert client.get("/api/schedule/sessions", params={
        "start": "2026-10-05", "end": "2026-10-06", "session_id": duty["shift_id"],
    }).json()["shifts"] == []
    coordinator = h.client("coordinator")
    team = coordinator.get("/api/schedule/sessions", params=DATES).json()
    hidden, = [row for row in team["shifts"] if row["id"] != duty["shift_id"]]
    assert client.get("/api/schedule/sessions", params={**DATES, "session_id": hidden["id"]}).json()["shifts"] == []
    warnings = [item for source in team["sources"] for item in source["operational"]["warnings"]]
    assert {item["shift_id"] for item in warnings} == {hidden["id"]}
    filtered = coordinator.get("/api/schedule/sessions", params=requested).json()
    assert all(not source["operational"]["warnings"] for source in filtered["sources"])
    for session_id in (draft["shift_id"], foreign["shift_id"], str(uuid4())):
        empty = coordinator.get("/api/schedule/sessions", params={**DATES, "session_id": session_id})
        assert empty.status_code == 200, empty.text
        assert empty.json()["shifts"] == [] and empty.json()["people"] == {}
    malformed = coordinator.get("/api/schedule/sessions", params={**DATES, "session_id": "invalid-id"})
    assert malformed.status_code == 422
    assert "shifts" not in malformed.json()
