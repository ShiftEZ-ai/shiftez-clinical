"""Schedule downloads keep the selected source, its visible duties and its audit boundary."""
from collections import Counter
import csv
from datetime import date, datetime, timedelta, timezone
from io import BytesIO, StringIO
from urllib.parse import unquote
from xml.etree import ElementTree as ET
from zipfile import ZipFile
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import event, select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from packages.domain import schedule_export as files
from .clock_support import freeze_clock
from .conftest import TEST_PASSWORD
from .governance_support import add_department_people, identity
from .test_organisation_isolation import OTHER, tenants
from .test_postgres_roles import runtime  # noqa: F401 (used by the tenant fixture)


def draft_source(workspace):
    return {"kind": "draft", "id": workspace["id"], "revision": workspace["revision"]}


def published_source(h, publication_id):
    value = h.get("coordinator", f"/api/publications/{publication_id}")["publication"]
    return {"kind": "published", "id": publication_id, "sequence": value["sequence"], "current": value["current"],
            "in_force_until": value["effective_until"] or value["ends_on"]}


def download(h, role, source, *, status=200, **scope):
    response = h.client(role).post(s.SCHEDULE_EXPORT_PATH, json={
        "source": source, "format": "csv", "grouping": "day", **scope,
    })
    assert response.status_code == status, response.text
    if status != 200:
        assert "content-disposition" not in response.headers
        assert response.json()["error"]["code"]
    return response


def csv_rows(response):
    assert response.headers["content-type"] == "text/csv; charset=utf-8"
    assert response.content.startswith(b"\xef\xbb\xbf") and response.content.endswith(b"\r\n")
    return list(csv.DictReader(StringIO(response.content.decode("utf-8-sig"), newline="")))


def workbook_rows(content):
    # Follow the actual OPC relationships and require all strings to be inline, including hostile labels.
    with ZipFile(BytesIO(content)) as workbook:
        assert workbook.testzip() is None
        types = ET.fromstring(workbook.read("[Content_Types].xml"))
        declared = {part.attrib["PartName"] for part in types.findall("{*}Override")}
        root_links = list(ET.fromstring(workbook.read("_rels/.rels")))
        assert len(root_links) == 1 and root_links[0].attrib["Type"].endswith("/officeDocument")
        book_path = root_links[0].attrib["Target"]
        assert declared >= {"/" + book_path}
        sheets = ET.fromstring(workbook.read(book_path)).findall(".//{*}sheet")
        links = ET.fromstring(workbook.read("xl/_rels/workbook.xml.rels"))
        assert all(link.attrib["Type"].endswith("/worksheet") and "TargetMode" not in link.attrib for link in links)
        paths = {link.attrib["Id"]: "xl/" + link.attrib["Target"] for link in links}
        assert set(workbook.namelist()) == {"[Content_Types].xml", "_rels/.rels", book_path,
                                              "xl/_rels/workbook.xml.rels", *paths.values()}
        result = {}
        for sheet in sheets:
            rel_id = next(value for key, value in sheet.attrib.items() if key.endswith("}id"))
            path = paths[rel_id]
            assert "/" + path in declared
            root = ET.fromstring(workbook.read(path))
            assert not root.findall(".//{*}f") and not root.findall(".//{*}hyperlink")
            rows = []
            for row in root.findall(".//{*}row"):
                values = []
                for cell in row:
                    if cell.attrib.get("t") == "inlineStr":
                        values.append(cell.find("{*}is/{*}t").text or "")
                    else:
                        assert set(cell.attrib) == {"r"}
                        values.append(cell.find("{*}v").text)
                rows.append(values)
            result[sheet.attrib["name"]] = [dict(zip(rows[0], cells)) for cells in rows[1:]]
        return result


def events(h):
    with transaction(h.app.state.engine) as db:
        return list(db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == "schedule.export")
                               .order_by(m.AuditEvent.seq)))


def test_workbook_and_grouped_csv_share_one_scoped_presence_projection(h):
    people = h.seed["people"]
    arabic = 'عيادة "& < >"'
    hostile = '  ＝1+1'
    with transaction(h.app.state.engine, write=True) as db:
        for pid, label in zip(people, ("Zulu", "Alpha", hostile)):
            db.get(m.Person, pid).display_name = label
            db.get(m.Person, pid).work_phone = "Synthetic private contact"
        db.get(m.Service, h.seed["services"][0]).name = arabic
        db.get(m.Service, h.seed["services"][1]).name = "Alpha service"
    duty_type = h.configure("assignment_types", {
        "name": "Synthetic shared duty", "starts_on": "2020-01-01",
        "definition": {"allow_shared_services": True, "shared_duty_reason": "Synthetic shared coverage",
                       "fields": [{"key": "note", "label": "Plan note", "kind": "text",
                                   "visibility": "planners", "export": True}]},
    })["record"]["id"]
    workspace = h.workspace('فريق " / \\ sample\r\nX-Example: value · swap Synthetic peer name')
    start, end = "2026-10-04T08:00:00+03:00", "2026-10-04T12:00:00+03:00"
    made = h.command("coordinator", "shift.create", {
        "workspace_id": workspace["id"], "assignment_type_id": duty_type,
        "location_id": h.seed["locations"][0], "service_ids": list(h.seed["services"]),
        "start": start, "end": end, "attributes": {"note": "Synthetic private custom field"}, "participants": [
            {"person_id": people[0], "start": start, "end": end, "segments": [
                {"start": start, "end": "2026-10-04T09:00:00+03:00"},
                {"start": "2026-10-04T11:00:00+03:00", "end": end},
            ]},
            {"person_id": people[1], "start": start, "end": end},
        ],
    }, revision=workspace["revision"])
    multi = made["shift_id"]
    earlier_service = h.shift(made["workspace"], "2026-10-05T08:00:00+03:00", "2026-10-05T12:00:00+03:00",
                              people=[people[2]], service=1)
    open_shift = h.shift(earlier_service["workspace"], "2026-10-06T08:00:00+03:00", "2026-10-06T12:00:00+03:00",
                         people=[])
    closed = h.shift(open_shift["workspace"], "2026-10-07T08:00:00+03:00", "2026-10-07T12:00:00+03:00")
    workspace = h.command("coordinator", "shift.action", {
        "workspace_id": workspace["id"], "action": "cancel", "shift_ids": [closed["shift_id"]],
        "reason": "Synthetic private cancellation detail",
    }, revision=closed["workspace"]["revision"])["workspace"]

    source = draft_source(workspace)
    reply = download(h, "coordinator", source, format="xlsx", grouping=None)
    assert reply.headers["content-type"] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    assert reply.headers["cache-control"] == "private, no-store"
    fallback, encoded = reply.headers["content-disposition"].split("; filename*=UTF-8''")
    assert fallback == 'attachment; filename="rota-draft.xlsx"'
    filename = unquote(encoded)
    assert "فريق-sample" in filename and not set('/\\:"\r\n') & set(filename)
    assert "Synthetic-peer-name" not in filename
    assert "x-example" not in reply.headers
    workbook = workbook_rows(reply.content)
    assert list(workbook) == ["By day", "By person", "By service"]
    day = workbook["By day"]
    assert Counter(row["Session ID"] for row in day) == Counter({
        multi: 3, earlier_service["shift_id"]: 1, open_shift["shift_id"]: 1, closed["shift_id"]: 1,
    })
    assert [row["Status"] for row in day] == ["Scheduled"] * 4 + ["Unassigned", "Cancelled"]
    assert {row["Services"] for row in day[:3]} == {"Alpha service | " + arabic}
    split = [row for row in day if row["Person"] == "Zulu"]
    zone = ZoneInfo(h.get("coordinator", "/api/me")["organisation"]["timezone"])

    def local(instant):
        return datetime.fromisoformat(instant).astimezone(zone).isoformat()

    assert [(row["Presence start"], row["Presence end"], row["Presence interval"]) for row in split] == [
        (local(start), local("2026-10-04T09:00:00+03:00"), "1"),
        (local("2026-10-04T11:00:00+03:00"), local(end), "2"),
    ]
    assert [(row["Reserved start"], row["Reserved end"]) for row in split] == [(local(start), local(end))] * 2
    assert all(row["Person"] == "" for row in day[-2:])
    assert workbook["By service"][0]["Session ID"] == earlier_service["shift_id"]
    assert workbook["By person"][0]["Person"] == hostile
    assert "Synthetic private" not in repr(workbook)

    for grouping, sheet in zip(("day", "person", "service"), workbook):
        reply = download(h, "coordinator", source, grouping=grouping)
        expected = [{**row, "Person": "'" + hostile} if row["Person"] == hostile else row for row in workbook[sheet]]
        assert csv_rows(reply) == expected
    assert [event.detail["row_count"] for event in events(h)] == [6] * 4
    assert all(event.target_id == workspace["id"] for event in events(h))
    assert "Synthetic private" not in repr([event.detail for event in events(h)])


def test_csv_typed_numbers_and_text_stay_distinct():
    values = ("\tplain", "\rfirst\nsecond", "  ＋9", "−2", "-5", -5, 'عطلة "طبيب"')
    row = files.ScheduleExportRow(datetime(2026, 10, 4, tzinfo=timezone.utc), ("", ""), (), values)
    cells = list(csv.reader(StringIO(files.schedule_csv([row], "day").decode("utf-8-sig"), newline="")))[1]
    assert cells == ["'\tplain", "'\rfirst\nsecond", "'  ＋9", "−2", "'-5", "-5", 'عطلة "طبيب"']


def issue_rota(h):
    mine, peer, _ = h.seed["people"]
    workspace = h.workspace("Synthetic published rota")
    both = h.shift(workspace, people=[mine, peer])
    other = h.shift(both["workspace"], "2026-10-06T08:00:00+03:00", "2026-10-06T12:00:00+03:00", people=[peer])
    issued = h.publish(other["workspace"])
    return published_source(h, issued["publication_id"]), issued["workspace"], both["shift_id"], other["shift_id"]


@pytest.fixture
def publication(h):
    return issue_rota(h)


@pytest.mark.parametrize("role", s.ROLE_NAMES)
def test_download_authority_by_source(h, publication, role):
    if role not in h.seed["identities"]:
        identity(h, role, [role])
    source, _, both, other = publication
    draft = h.shift(h.workspace("Synthetic shared draft"), "2026-10-07T08:00:00+03:00",
                    "2026-10-07T12:00:00+03:00")["workspace"]
    download(h, role, draft_source(draft),
             status=200 if role in ("admin", "coordinator", "approver", "programme_lead", "auditor") else 403)
    if role == "staff":
        rows = csv_rows(download(h, role, source))
        assert [row["Session ID"] for row in rows] == [both]
        screen = h.get(role, "/api/schedule/sessions?start=2026-10-04&end=2026-10-11")
        assert [row["Person"] for row in rows] == [screen["people"][h.seed["people"][0]]["display_name"]]
    elif role in ("admin", "coordinator", "approver", "programme_lead", "auditor"):
        rows = csv_rows(download(h, role, source))
        assert Counter(row["Session ID"] for row in rows) == {both: 2, other: 1}
    else:
        download(h, role, source, status=403)


def test_selection_empty_dates_stale_and_staff_id_probes(h, publication):
    source, _, both, other = publication
    mine, peer, unassigned = h.seed["people"]
    limited = download(h, "coordinator", source, shift_ids=[both], person_id=peer,
                       range={"start": "2026-10-04", "end": "2026-10-05"})
    assert [row["Session ID"] for row in csv_rows(limited)] == [both]
    assert csv_rows(download(h, "coordinator", source, shift_ids=[])) == []
    assert csv_rows(download(h, "coordinator", source, person_id=unassigned)) == []
    failures = [
        ("staff", source, {"person_id": peer}, 403),
        ("staff", source, {"shift_ids": [other], "person_id": mine}, 404),
        ("coordinator", source, {"range": {"start": "2026-10-04", "end": "2026-10-05"}, "shift_ids": [other]}, 404),
        ("coordinator", source, {"range": {"start": "2026-10-03", "end": "2026-10-06"}}, 422),
        ("coordinator", source, {"shift_ids": None}, 422),
        ("coordinator", source, {"shift_ids": [both, both]}, 422),
        ("coordinator", source, {"grouping": "list"}, 422),
        ("coordinator", source, {"format": "xlsx"}, 422),
        ("coordinator", source, {"include_colleagues": True}, 422),
        ("staff", {**source, "sequence": source["sequence"] + 1}, {}, 409),
    ]
    for role, target, arguments, status in failures:
        download(h, role, target, status=status, **arguments)
    identity(h, "unlinked", ["staff"])
    download(h, "unlinked", source, status=403)
    identity(h, "unassigned", ["staff"], person=unassigned)
    download(h, "unassigned", {**source, "sequence": source["sequence"] + 1}, status=404)
    assert len(events(h)) == 3


def test_private_draft_and_archived_sources_fail_closed(h, publication):
    published, issued, _, _ = publication
    private = h.command("coordinator", "workspace.create", {
        "name": "Synthetic private rota", "starts_on": "2026-10-12", "ends_on": "2026-10-19",
        "visibility": "private", "purpose": "sandbox",
    })["workspace"]
    identity(h, "other-coordinator", ["coordinator"])
    for role in ("other-coordinator", "approver", "auditor"):
        download(h, role, draft_source(private), status=404)
    download(h, "coordinator", {**draft_source(private), "revision": private["revision"] + 1}, status=409)
    download(h, "coordinator", draft_source(private), status=200)
    event, = events(h)
    assert event.target_id is None and event.detail == {"private": True}
    h.lifecycle(issued, "archive")
    for role in ("staff", "coordinator"):
        download(h, role, published, status=404)
    assert len(events(h)) == 1


def test_trimmed_and_superseded_publications_use_the_pinned_effective_range(h, publication):
    source, _, both, other = publication
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Publication, source["id"]).effective_until = date(2026, 10, 6)
    download(h, "coordinator", source, status=409)
    trimmed = {**source, "in_force_until": "2026-10-06"}
    assert {row["Session ID"] for row in csv_rows(download(h, "admin", trimmed))} == {both}
    download(h, "coordinator", trimmed, shift_ids=[other], status=404)
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Publication, source["id"]).current = False
    download(h, "coordinator", trimmed, status=409)
    history = {**trimmed, "current": False}
    assert {row["Session ID"] for row in csv_rows(download(h, "auditor", history))} == {both}
    for role in ("staff", "programme_lead"):
        if role not in h.seed["identities"]:
            identity(h, role, [role])
        download(h, role, history, status=404)
    assert len(events(h)) == 2


def test_other_department_and_organisation_cannot_download_either_source(tenants):
    h, owner, _, sibling = tenants
    published, _, both, _ = issue_rota(h)
    draft = h.workspace("Synthetic shared draft")
    with transaction(owner, write=True) as db:
        db.add(m.RoleBinding(identity_id=h.seed["identities"]["admin"], department_id=sibling["id"],
                             role="coordinator", starts_on=date(2020, 1, 1)))
    with TestClient(h.app, base_url=h.settings.public_origin, headers={"origin": h.settings.public_origin}) as client:
        logged_in = client.post("/auth/login", json={
            "username": "admin", "password": TEST_PASSWORD, "department_id": sibling["id"],
        })
        assert logged_in.status_code == 200
        client.headers["x-csrf-token"] = client.cookies["rota_csrf"]
        for source in (draft_source(draft), published):
            assert client.post(s.SCHEDULE_EXPORT_PATH, json={
                "source": source, "format": "csv", "grouping": "day",
            }).status_code == 404
    download(h, OTHER + "coordinator", draft_source(draft), status=404)
    download(h, OTHER + "coordinator", published, shift_ids=[both], status=404)
    with transaction(owner) as db:
        assert db.scalar(select(m.AuditEvent.id).where(m.AuditEvent.action == "schedule.export")) is None
    assert csv_rows(download(h, "coordinator", draft_source(draft))) == []
    assert len(csv_rows(download(h, "coordinator", published, shift_ids=[both]))) == 2


def test_csrf_rate_limit_and_serialization_failure_leave_no_audit(h, monkeypatch):
    from apps.api import main

    draft = h.workspace("Synthetic audit fixture")
    value = {"source": draft_source(draft), "format": "csv", "grouping": "day"}
    anonymous = TestClient(h.app, base_url=h.settings.public_origin, headers={"origin": h.settings.public_origin})
    assert anonymous.post(s.SCHEDULE_EXPORT_PATH, json=value).status_code == 401
    client = h.client("coordinator")
    assert client.post(s.SCHEDULE_EXPORT_PATH, json=value, headers={"x-csrf-token": ""}).status_code == 403
    assert client.post(s.SCHEDULE_EXPORT_PATH + "?include_colleagues=true", json=value).status_code == 422

    def fail(*args):
        raise ValueError("Synthetic serialization failure")

    with monkeypatch.context() as patch:
        patch.setattr(files, "schedule_csv", fail)
        download(h, "coordinator", value["source"], status=422)
    assert events(h) == []

    freeze_clock(monkeypatch)
    real = main.enforce
    monkeypatch.setattr(main, "enforce", lambda engine, scope, keys, limit, window, message:
                        real(engine, scope, keys, 1 if scope == "exports" else limit, window, message))
    h.get("approver", f'/api/reports/{m.uid()}', status=404)
    reply = download(h, "approver", value["source"], status=429)
    assert reply.headers["retry-after"]
    assert events(h) == []


def test_export_limit_rejects_full_scope_and_accepts_an_explicit_subset(h, publication, monkeypatch):
    from apps.api.services import schedule_export

    source, _, _, other = publication
    monkeypatch.setattr(schedule_export, "MAX_ROWS", 2)
    refused = download(h, "coordinator", source, status=422)
    assert refused.json()["error"]["code"] == "EXPORT_LIMIT"
    assert events(h) == []
    assert [row["Session ID"] for row in csv_rows(download(h, "coordinator", source, shift_ids=[other]))] == [other]


def test_month_export_has_batched_database_reads(h):
    workspace = h.workspace("Synthetic month", start="2026-10-01", end="2026-11-01")
    h.client("coordinator")
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        people = [m.Person(organisation_id=h.seed["organisation_id"], display_name=f"Staff {i:03} (test)")
                  for i in range(150)]
        add_department_people(h, db, people)
        duty = db.get(m.AssignmentType, h.seed["type"])
        first = datetime(2026, 10, 1, 6, tzinfo=timezone.utc)
        shifts = []
        for i in range(500):
            start = first + timedelta(days=i // 20, minutes=30 * (i % 20))
            end = start + timedelta(minutes=30)
            shifts.append(m.Shift(id=m.uid(), workspace_id=workspace["id"], assignment_type_id=duty.id,
                type_revision=duty.revision, type_snapshot={"name": duty.name, "definition": duty.definition},
                location_id=h.seed["locations"][0], start=start, end=end, attributes={}))
        db.add_all(shifts)
        db.flush()
        for i, shift in enumerate(shifts):
            db.add(m.ShiftService(shift_id=shift.id, service_id=h.seed["services"][i % 2]))
            db.add_all(m.Assignment(shift_id=shift.id, person_id=people[(i * 4 + j) % len(people)].id,
                                   start=shift.start, end=shift.end) for j in range(4))
    statements = []

    def observe(conn, cursor, sql, bindings, context, executemany):
        statements.append(sql)

    event.listen(engine, "before_cursor_execute", observe)
    try:
        response = download(h, "coordinator", draft_source(workspace), format="xlsx", grouping=None)
    finally:
        event.remove(engine, "before_cursor_execute", observe)
    assert len(statements) < 80, f"One rota download made {len(statements)} SQL statements"
    assert len(response.content) < 1_000_000
    assert [len(rows) for rows in workbook_rows(response.content).values()] == [2000] * 3
