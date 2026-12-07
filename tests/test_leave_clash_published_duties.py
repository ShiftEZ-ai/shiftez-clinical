"""Published-duty overlap parity between the Leave request form (/api/calendar + forms.ts) and Requests list impact."""
from datetime import date

from sqlalchemy import delete

from apps.api import models as m
from apps.api.auth import PASSWORDS
from apps.api.db import transaction
from apps.api.settings import new_department_session_limits
from .governance_support import identity
from .test_client_form_answers import run
from .test_organisation_isolation import second_organisation


def test_calendar_includes_own_published_duty_without_active_rank_membership(h):
    """A staff member with a published duty whose Membership (rank) no longer covers those dates still gets their duty
    from /api/calendar, matching /api/requests/all impact ("You're on duty")."""
    staff_id = h.seed["people"][0]
    other_id = h.seed["people"][1]
    w = h.workspace("Published rota", "2026-10-04", "2026-10-11")
    w = h.shift(w, "2026-10-06T08:00:00+02:00", "2026-10-06T12:00:00+02:00", people=[staff_id])["workspace"]
    h.publish(w)
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(delete(m.Membership).where(m.Membership.person_id == staff_id))

    created = h.command("staff", "request.create", {
        "person_id": staff_id,
        "start": "2026-10-06T00:00:00+02:00",
        "end": "2026-10-07T00:00:00+02:00",
        "private_reason": "Family matter",
        "kind": "leave",
    })["record"]
    listed = h.get("staff", f"/api/requests/all?id={created['id']}")["item"]
    assert listed["impact_count"] == 1

    cal = h.get("staff", f"/api/calendar?start=2026-10-06&end=2026-10-07&person_id={staff_id}")
    duties = [e for e in cal["events"] if e["kind"] == "duty" and e["person_id"] == staff_id]
    assert len(duties) == 1
    assert {p["id"] for p in cal["people"]} == {staff_id}

    # Coordinator filing for that staff member also sees the duty; explicit rank filter still filters by rank.
    coord = h.get("coordinator", f"/api/calendar?start=2026-10-06&end=2026-10-07&person_id={staff_id}")
    assert len([e for e in coord["events"] if e["kind"] == "duty" and e["person_id"] == staff_id]) == 1
    by_rank = h.get("coordinator", f"/api/calendar?start=2026-10-06&end=2026-10-07&person_id={staff_id}&category_id={h.seed['category']}")
    assert by_rank["events"] == []

    # Staff privacy boundary stays intact: never reads a colleague.
    h.get("staff", f"/api/calendar?start=2026-10-06&end=2026-10-07&person_id={other_id}", status=403)


def test_calendar_includes_programme_lead_own_published_duty_while_scoping_others(h):
    """A programme lead checking their own leave sees their own published duty even when not a trainee in
    ProgrammeMembership, while colleagues outside their led programme stay hidden."""
    lead_id, outside_id = h.seed["people"][0], h.seed["people"][1]
    programme = h.configure("programmes", {"name": "Lead programme", "starts_on": "2026-01-01"})["record"]
    identity(h, "scoped_lead", ["programme_lead"], person=lead_id)
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.ProgrammeMembership(
            department_id=h.seed["department_id"],
            person_id=lead_id,
            programme_id=programme["id"],
            starts_on=date(2026, 1, 1),
            ends_on=date(2026, 10, 1),  # ended before the duty window
        ))
    w = h.workspace("Lead rota", "2026-10-04", "2026-10-11")
    w = h.shift(w, "2026-10-06T08:00:00+02:00", "2026-10-06T12:00:00+02:00", people=[lead_id, outside_id])["workspace"]
    h.publish(w)

    own = h.get("scoped_lead", f"/api/calendar?start=2026-10-06&end=2026-10-07&person_id={lead_id}")
    assert len([e for e in own["events"] if e["kind"] == "duty" and e["person_id"] == lead_id]) == 1

    outside = h.get("scoped_lead", f"/api/calendar?start=2026-10-06&end=2026-10-07&person_id={outside_id}")
    assert outside["events"] == [] and outside["people"] == []


def test_calendar_includes_overnight_duty_crossing_publication_end_boundary(h):
    """An overnight published duty starting the night before a rota replacement date (effective_until == leave day)
    stays in force and overlaps the next day in both /api/requests/all impact and /api/calendar."""
    staff_id, other_id = h.seed["people"][0], h.seed["people"][1]
    w = h.workspace("Overnight rota", "2026-10-04", "2026-10-11")
    w = h.shift(w, "2026-10-05T20:00:00+02:00", "2026-10-06T08:00:00+02:00", people=[staff_id])["workspace"]
    first_pub = h.publish(w)["publication_id"]
    replacement = h.command("coordinator", "workspace.create", {
        "name": "Replacement rota",
        "starts_on": "2026-10-06",
        "ends_on": "2026-10-11",
        "replaces_publication_id": first_pub,
    })["workspace"]
    replacement = h.shift(replacement, "2026-10-07T08:00:00+02:00", "2026-10-07T12:00:00+02:00", people=[other_id])["workspace"]
    h.publish(replacement)

    created = h.command("staff", "request.create", {
        "person_id": staff_id,
        "start": "2026-10-06T00:00:00+02:00",
        "end": "2026-10-07T00:00:00+02:00",
        "private_reason": "Rest after night",
        "kind": "leave",
    })["record"]
    listed = h.get("staff", f"/api/requests/all?id={created['id']}")["item"]
    assert listed["impact_count"] == 1

    cal = h.get("staff", f"/api/calendar?start=2026-10-06&end=2026-10-07&person_id={staff_id}")
    duties = [e for e in cal["events"] if e["kind"] == "duty" and e["person_id"] == staff_id]
    assert len(duties) == 1
    assert duties[0]["start"].startswith("2026-10-05T18:00:00")
    assert duties[0]["end"].startswith("2026-10-06T06:00:00")


def test_calendar_isolates_unknown_or_cross_department_person_id(h):
    """Requesting a person_id from another department, another organisation, or an unknown UUID returns no people/events."""
    with transaction(h.app.state.engine, write=True) as db:
        other_dept = m.Department(
            organisation_id=h.seed["organisation_id"],
            name="Other department (test)",
            **new_department_session_limits(),
        )
        db.add(other_dept)
        db.flush()
        other_cat = m.Category(department_id=other_dept.id, name="Other rank", sort_order=1, starts_on=date(2020, 1, 1))
        other_dept_person = m.Person(organisation_id=h.seed["organisation_id"], display_name="Fictional member D2")
        db.add_all([other_cat, other_dept_person])
        db.flush()
        db.add(m.Membership(
            department_id=other_dept.id,
            person_id=other_dept_person.id,
            category_id=other_cat.id,
            starts_on=date(2026, 1, 1),
        ))
        other_org = second_organisation(db, PASSWORDS.hash("Not-a-real-secret-1!"))
        other_dept_person_id = other_dept_person.id
        other_org_person_id = other_org["people"][0]

    for target_id in (other_dept_person_id, other_org_person_id, "00000000-0000-4000-8000-000000000999"):
        res = h.get("coordinator", f"/api/calendar?start=2026-10-06&end=2026-10-07&person_id={target_id}")
        assert res["people"] == [] and res["events"] == []


def test_calendar_near_date_max_does_not_overflow(h):
    """Widening the publication lookup lower bound never overflows date.max on valid end-of-calendar ranges."""
    for query in ("start=9999-12-30&end=9999-12-31", "start=9999-12-30&end=9999-12-30"):
        res = h.get("staff", f"/api/calendar?{query}")
        assert res["events"] == []


def test_client_calendar_windows_and_overlapping_published_duties(client_modules):
    """Client helpers in forms.ts split >31-day leave spans into bounded calendar windows, compare overlap by epoch
    timestamps (independent of Z vs +00:00/offset formatting), deduplicate chunk boundaries, and exclude non-matches."""
    got = run(client_modules, r"""
const {calendarWindows, overlappingPublishedDuties} = await import(FORMS);
const singleAllDay = calendarWindows('2026-10-08T00:00', '2026-10-09T00:00', true);
const singleTimed = calendarWindows('2026-10-08T08:00', '2026-10-08T16:00', false);
const longLeave = calendarWindows('2026-10-01T00:00', '2026-11-10T00:00', true);
const emptySpan = calendarWindows('2026-10-09T00:00', '2026-10-08T00:00', true);

const events = [
  // Duplicate across chunk boundary with mixed ISO Z vs +00:00 representation
  {id: 'd2', source_id: 'pub1', kind: 'duty', person_id: 'p1', label: 'Late', location_name: 'Room B',
   start: '2026-10-08T14:00:00Z', end: '2026-10-08T18:00:00Z'},
  {id: 'd2', source_id: 'pub1', kind: 'duty', person_id: 'p1', label: 'Late', location_name: 'Room B',
   start: '2026-10-08T14:00:00+00:00', end: '2026-10-08T18:00:00+00:00'},
  // Overnight duty starting previous day in +02:00 format
  {id: 'd1', source_id: 'pub0', kind: 'duty', person_id: 'p1', label: 'Night', location_name: 'Room A',
   start: '2026-10-07T20:00:00+02:00', end: '2026-10-08T08:00:00+02:00'},
  // Adjacent non-overlapping duty ending right at leave start
  {id: 'd-adj', source_id: 'pub0', kind: 'duty', person_id: 'p1', label: 'Before', location_name: 'Room A',
   start: '2026-10-07T16:00:00+02:00', end: '2026-10-08T00:00:00+02:00'},
  // Cancelled duty, colleague duty, and rotation event must all be ignored
  {id: 'd-cancel', source_id: 'pub1', kind: 'duty', person_id: 'p1', cancelled: true, label: 'Cancelled', location_name: 'Room A',
   start: '2026-10-08T08:00:00+02:00', end: '2026-10-08T12:00:00+02:00'},
  {id: 'd-other', source_id: 'pub1', kind: 'duty', person_id: 'p2', label: 'Other', location_name: 'Room A',
   start: '2026-10-08T08:00:00+02:00', end: '2026-10-08T12:00:00+02:00'},
  {id: 'rot1', source_id: 'r1', kind: 'rotation', person_id: 'p1', label: 'Away',
   start: '2026-10-08T00:00:00+02:00', end: '2026-10-09T00:00:00+02:00'},
];
const matched = overlappingPublishedDuties(events, 'p1', '2026-10-07T22:00:00+00:00', '2026-10-08T22:00:00+00:00');
console.log(JSON.stringify({
  singleAllDay,
  singleTimed,
  longLeave,
  emptySpan,
  matchedIds: matched.map(d => d.id),
}));
""")
    assert got["singleAllDay"] == [{"start": "2026-10-08", "end": "2026-10-09"}]
    assert got["singleTimed"] == [{"start": "2026-10-08", "end": "2026-10-09"}]
    assert got["longLeave"] == [
        {"start": "2026-10-01", "end": "2026-11-01"},
        {"start": "2026-11-01", "end": "2026-11-10"},
    ]
    assert got["emptySpan"] == []
    assert got["matchedIds"] == ["d1", "d2"]
