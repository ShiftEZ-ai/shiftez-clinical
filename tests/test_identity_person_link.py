"""An existing sign-in is linked to a person of its organisation, changed or unlinked, with a reason, audit and Undo."""
from datetime import datetime, timezone

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from .clock_support import freeze_clock
from .governance_support import identity

WINDOW = {"start": "2026-10-04", "end": "2026-10-07"}


def link(h, target, person_id, reason="Synthetic link repair", role="admin", status=200):
    row = next(i for i in h.get("admin", "/api/access")["identities"] if i["id"] == target)
    return h.command(role, "identity.link_person", {"person_id": person_id, "reason": reason}, target, row["revision"],
                     status=status)


def audit_rows(h, target):
    with transaction(h.app.state.engine) as db:
        return [(e.reason, e.detail.get("person_id"), e.detail.get("previous_person_id")) for e in db.scalars(
            select(m.AuditEvent).where(m.AuditEvent.action == "identity.link_person", m.AuditEvent.target_id == target)
            .order_by(m.AuditEvent.created_at, m.AuditEvent.seq))]


def test_a_staff_sign_in_gains_its_own_duties_after_the_link_and_loses_them_on_undo(h, monkeypatch):
    freeze_clock(monkeypatch, datetime(2026, 10, 1, 9, tzinfo=timezone.utc))
    _, _, person = h.seed["people"]
    target = identity(h, "unlinked_staff", ["staff"])
    published = h.shift(h.workspace(), people=[person])
    h.publish(published["workspace"])
    client = h.client("unlinked_staff")
    assert client.get("/api/schedule/sessions", params=WINDOW).json()["shifts"] == []
    assert h.get("unlinked_staff", "/api/me")["person_id"] is None

    result = link(h, target, person, "Invited without a staff profile")
    assert result["record"]["person_id"] == person and result["previous_person_id"] is None
    assert h.get("unlinked_staff", "/api/me")["person_id"] == person
    session, = client.get("/api/schedule/sessions", params=WINDOW).json()["shifts"]
    assert session["id"] == published["shift_id"]

    # Undo is the same command with the person before; the duty view follows at once.
    h.command("admin", "identity.link_person", {"person_id": result["previous_person_id"], "reason": "Undo"},
              target, result["record"]["revision"])
    assert h.get("unlinked_staff", "/api/me")["person_id"] is None
    assert client.get("/api/schedule/sessions", params=WINDOW).json()["shifts"] == []
    assert audit_rows(h, target) == [("Invited without a staff profile", person, None), ("Undo", None, person)]


def test_a_link_changes_to_another_person_and_refuses_a_repeat(h):
    _, first, second = h.seed["people"]
    target = identity(h, "relinked_staff", ["staff"])
    link(h, target, first, "Linked to the wrong profile")
    changed = link(h, target, second, "Corrected the staff profile")
    assert changed["record"]["person_id"] == second and changed["previous_person_id"] == first
    assert link(h, target, second, status=409)["error"]["code"] == "IDENTITY_STATE"
    removed = link(h, target, None, "Not on rotas")
    assert removed["record"]["person_id"] is None and removed["previous_person_id"] == second
    assert link(h, target, None, status=409)["error"]["code"] == "IDENTITY_STATE"
    assert [row[1:] for row in audit_rows(h, target)] == [(first, None), (second, first), (None, second)]


def test_a_person_linked_to_another_sign_in_is_refused_until_that_link_is_removed(h):
    staff_person = h.get("staff", "/api/me")["person_id"]
    target = identity(h, "second_staff", ["staff"])
    refused = link(h, target, staff_person, status=409)["error"]
    assert refused["code"] == "PERSON_LINKED" and "already linked to another sign-in" in refused["message"]
    assert next(i for i in h.get("admin", "/api/access")["identities"] if i["id"] == target)["person_id"] is None
    # A disabled sign-in still holds the person, so enabling it again can never give the person two working sign-ins.
    staff = h.seed["identities"]["staff"]
    h.command("admin", "identity.disable", {"reason": "Left the department"}, staff, 1)
    assert link(h, target, staff_person, status=409)["error"]["code"] == "PERSON_LINKED"
    # Removing that link first frees the person.
    assert link(h, staff, None, "Wrong sign-in for this person")["record"]["person_id"] is None
    assert link(h, target, staff_person)["record"]["person_id"] == staff_person


def test_a_person_of_another_organisation_is_refused(h):
    with transaction(h.app.state.engine, write=True) as db:
        organisation = m.Organisation(name="Other synthetic organisation", timezone="UTC")
        db.add(organisation)
        db.flush()
        outsider = m.Person(organisation_id=organisation.id, display_name="Synthetic outsider")
        db.add(outsider)
        db.flush()
        outsider_id = outsider.id
    target = identity(h, "unlinked_staff", ["staff"])
    assert link(h, target, outsider_id, status=404)["error"]["code"] == "NOT_FOUND"
    assert audit_rows(h, target) == []


def test_only_admins_change_a_link_and_never_their_own(h):
    _, person, _ = h.seed["people"]
    target = identity(h, "unlinked_staff", ["staff"])
    for role in ("coordinator", "staff", "approver", "auditor"):
        link(h, target, person, role=role, status=403)
    admin = h.seed["identities"]["admin"]
    assert link(h, admin, person, status=409)["error"]["code"] == "OWN_SIGN_IN"
    assert audit_rows(h, target) == []


def test_unlinking_ends_the_calendar_feed_and_own_views(h):
    staff, staff_person = h.seed["identities"]["staff"], h.get("staff", "/api/me")["person_id"]
    path = h.command("staff", "calendar_feed.create", {})["path"]
    with TestClient(h.app, base_url=h.settings.public_origin) as calendar_app:
        assert calendar_app.get(path).status_code == 200
        link(h, staff, None, "Linked to the wrong profile")
        assert calendar_app.get(path).status_code == 404
        assert h.get("staff", "/api/me")["person_id"] is None
        # Linking back (Undo) serves the same person's feed again.
        link(h, staff, staff_person, "Undo")
        assert calendar_app.get(path).status_code == 200
