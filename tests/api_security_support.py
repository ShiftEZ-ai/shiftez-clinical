"""Shared helpers and synthetic multi-tenant fixtures for the API route security sweep."""
from __future__ import annotations

import ast
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import hashlib
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import select
from starlette.routing import Mount, Route, WebSocketRoute

from apps.api import commands as api_commands
from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from .api_command_cases import PREFERENCE
from .governance_support import identity
from .test_events import event as create_event
from .test_generation_sequence import linked, request as sequence_request
from .test_organisation_isolation import OTHER
from .test_rule_catalogue_v2_api import proposed
from .test_scheduling_facts_api import workload
from .test_series_overlap_api import candidate, reviewed
from .test_staff_wishes import wish

START = "2026-10-04"
END = "2026-10-11"
PERIOD = {"start": START, "end": END}
MISSING_ID = "00000000-0000-4000-8000-000000000001"
MISSING_TOKEN = "unused-synthetic-link-with-a-valid-length"

# Unique synthetic canaries used to assert privacy and tenant boundaries on response bodies.
LOCAL_AGENT_NAME = "SYNTHETIC_LOCAL_AGENT_CLIENT_90z"
LOCAL_LEAVE_REASON = "SYNTHETIC_LOCAL_OWN_LEAVE_REASON_91a"
PEER_LEAVE_REASON = "SYNTHETIC_PEER_PRIVATE_LEAVE_REASON_92b"
SIBLING_LEAVE_REASON = "SYNTHETIC_SIBLING_DEPT_LEAVE_REASON_93c"
ORG2_LEAVE_REASON = "SYNTHETIC_OTHER_ORG_LEAVE_REASON_94d"
COMPETING_WISH_REASON = "SYNTHETIC_COMPETING_WISH_DETAIL_95e"
PEER_PRIVATE_CONTACT = "peer-private-96f@synthetic.invalid"
ORG2_CONTACT = "org2-private-97g@synthetic.invalid"
SIBLING_NOTICE_TEXT = "SYNTHETIC_SIBLING_DEPARTMENT_NOTICE_98h"
ORG2_NOTICE_TEXT = "SYNTHETIC_OTHER_ORGANISATION_NOTICE_99i"

# Operational tables that authenticated/throttled requests legitimately update even when refused.
NON_DATA_MUTATION_TABLES = frozenset({
    "login_attempts",
    "rate_limits",
    "session_activity",
    "sessions",
})

# Prefix-dispatched command families whose sub-commands live in service modules.
_PREFIX_COMMAND_KINDS: frozenset[str] = frozenset({
    "account.end_other_sessions",
    "account.end_sessions",
    "account.invite",
    "account.resend",
    "account.reset_link",
    "account.revoke_invite",
    "account.test_classification",
    "ai_provider.delete",
    "ai_provider.enabled",
    "ai_provider.key",
    "ai_provider.restore",
    "ai_provider.save",
    "ai_provider.test",
    "date_set.adjust",
    "date_set.copy_next_year",
    "date_set.delete",
    "date_set.entry.create",
    "date_set.entry.delete",
    "date_set.entry.update",
    "date_set.import",
    "identity.bind",
    "identity.disable",
    "identity.enable",
    "identity.link_person",
    "integration.github.connect",
    "integration.github.disconnect",
    "integration.github.test",
    "planner_view.create",
    "planner_view.delete",
    "planner_view.update",
    "planning_group.create",
    "planning_group.rollback",
    "planning_group.update",
    "publication.change",
    "publication.change.undo",
    "publication.changes.prepare",
    "publication.changes.submit",
    "publication.changes.withdraw",
    "review_delegation.create",
    "review_delegation.restore",
    "review_delegation.revoke",
    "review_route.activate",
    "review_route.create",
    "review_route.retire",
    "review_route.update",
    "role.grant",
    "role.restore",
    "role.revoke",
    "rotation.copy",
    "rotation.import_reference",
    "rotation.plan",
    "rotation.remove",
    "rotation.request_change",
    "rotation.restore",
    "rotation.swap",
    "rotation.undo_plan",
    "rule.catalogue.activate",
    "rule.catalogue.check",
    "rule.catalogue.decline",
    "rule.catalogue.retire",
    "rule.catalogue.undo",
    "score_check.auto",
    "score_check.benchmark",
    "score_check.check",
    "score_check.decide",
    "score_check.save",
    "score_check.undo",
    "score_check.update",
    "score_check.upload",
    "score_import.add_files",
    "score_import.check",
    "score_import.decide",
    "score_import.discard",
    "score_import.profile",
    "score_import.remove_source",
    "score_import.restore",
    "score_import.restore_source",
    "score_import.save",
    "score_import.time",
    "score_import.update_source",
    "score_import.upload",
    "self_approval.grant",
    "self_approval.restore",
    "self_approval.revoke",
    "staff_import.apply",
    "staff_import.preview",
    "staff_import.undo",
    "swap.accept",
    "swap.confirm",
    "swap.counteroffer",
    "swap.offer",
    "swap.prepare",
    "swap.reject",
    "swap.undo",
    "swap.withdraw",
    "table_view.create",
    "table_view.delete",
    "table_view.set_default",
    "table_view.set_tabs",
    "table_view.update",
    "trainee_note.create",
    "trainee_note.delete",
    "trainee_note.restore",
    "trainee_note.update",
    "workspace.baseline.refresh.preview",
    "workspace.input.preview",
})


def enumerate_routes(app) -> list[tuple[str, str, Any]]:
    """Return every registered (method, path_template, route) from the running FastAPI app."""
    entries: list[tuple[str, str, Any]] = []
    for route in app.routes:
        if isinstance(route, Mount):
            entries.append(("MOUNT", route.path, route))
        elif isinstance(route, WebSocketRoute):
            entries.append(("WS", route.path, route))
        elif isinstance(route, Route):
            raw = set(route.methods or {"GET"})
            # FastAPI automatically adds HEAD to GET routes; keep explicit HEAD-only routes such as /auth/session.
            methods = sorted(m for m in raw if m != "OPTIONS" and not (m == "HEAD" and "GET" in raw))
            for method in methods:
                entries.append((method, route.path, route))
        else:
            raise AssertionError(f"Unclassified router entry: {type(route)!r} ({getattr(route, 'path', None)})")
    return sorted(entries, key=lambda item: (item[1], item[0]))


def enumerate_command_kinds() -> frozenset[str]:
    """Extract every command kind handled by apps/api/commands.py plus declared permission/bulk registries."""
    source = Path(api_commands.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    dispatch_node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "dispatch")
    direct: set[str] = set()
    for node in ast.walk(dispatch_node):
        if isinstance(node, ast.Compare) and ast.unparse(node.left) in ("kind", "command.kind"):
            for comp in node.comparators:
                if isinstance(comp, ast.Constant) and isinstance(comp.value, str):
                    direct.add(comp.value)
                elif isinstance(comp, (ast.Set, ast.Tuple, ast.List)):
                    for el in comp.elts:
                        if isinstance(el, ast.Constant) and isinstance(el.value, str):
                            direct.add(el.value)
    return frozenset(direct | set(api_commands.COMMAND_PERMISSIONS) | set(s.BULK_ITEM_KINDS) | _PREFIX_COMMAND_KINDS)


def db_digest(engine) -> dict[str, str]:
    """Hash every domain/config table in the database to prove refused writes mutate nothing."""
    out: dict[str, str] = {}
    with engine.connect() as conn:
        for name, table in sorted(m.Base.metadata.tables.items()):
            if name in NON_DATA_MUTATION_TABLES:
                continue
            order = list(table.primary_key.columns) if table.primary_key.columns else list(table.columns)[:1]
            rows = conn.execute(select(table).order_by(*order)).all()
            out[name] = hashlib.sha256(repr(rows).encode()).hexdigest()
    return out


def text_body(response) -> str:
    ctype = response.headers.get("content-type", "")
    if ctype.startswith(("application/json", "application/x-ndjson", "text/", "application/manifest+json", "message/rfc822")):
        return response.text
    return ""


class ActorClient:
    """Thin request wrapper sharing one entered TestClient portal so loops don't spawn a thread per request."""

    def __init__(self, tc: TestClient, session_cookie: str, csrf_cookie: str):
        self._tc = tc
        self._cookie_header = f"rota_session={session_cookie}; rota_csrf={csrf_cookie}"
        self.cookies = {"rota_session": session_cookie, "rota_csrf": csrf_cookie}

    def request(self, method: str, url: str, *, headers: dict[str, str] | None = None, **kwargs):
        merged = {"cookie": self._cookie_header, **(headers or {})}
        return self._tc.request(method, url, headers=merged, **kwargs)

    def get(self, url: str, **kwargs):
        return self.request("GET", url, **kwargs)

    def head(self, url: str, **kwargs):
        return self.request("HEAD", url, **kwargs)

    def post(self, url: str, **kwargs):
        return self.request("POST", url, **kwargs)


@contextmanager
def shared_test_client(h):
    """Enter one TestClient portal for the whole sweep and expose a factory for ActorClient wrappers."""
    with TestClient(h.app, base_url=h.settings.public_origin, follow_redirects=False) as tc:
        def wrap(existing_client) -> ActorClient:
            return ActorClient(
                tc,
                existing_client.cookies.get("rota_session", ""),
                existing_client.cookies.get("rota_csrf", ""),
            )
        yield tc, wrap


@dataclass
class SecurityWorld:
    h: Any
    owner: Any
    other: dict[str, Any]
    sibling: dict[str, Any]
    nonmember: Any
    ids: dict[str, str]
    sibling_ids: dict[str, str]
    org2_ids: dict[str, str]
    all_roles: tuple[str, ...]
    sibling_coordinator: str
    sibling_staff: str
    org2_admin: str
    org2_coordinator: str
    org2_staff: str


def seed_security_world(h, owner, other, sibling) -> SecurityWorld:
    """Seed one rich synthetic dataset across local dept, sibling dept, and second org."""
    dept_id = h.seed["department_id"]
    person, peer = h.seed["people"][:2]

    # Ensure every role in ROLE_NAMES has an active sign-in in the local department.
    identity(h, "programme_lead", ["programme_lead"], person=person)
    for role in (s.INSTALLATION_ADMIN_ROLE, s.BILLING_ROLE):
        if role not in h.seed["identities"]:
            identity(h, role, [role])

    # Non-member: live signed-in session whose only binding is subsequently revoked.
    nonmember_id = identity(h, "sec_sweep_nonmember", ["staff"], person=peer)
    nonmember = h.client("sec_sweep_nonmember")
    assert nonmember.get("/api/me").status_code == 200

    # Sibling department actors (same organisation, different department).
    sibling_coord = "sec_sweep_sibling_coordinator"
    sibling_staff = "sec_sweep_sibling_staff"
    with transaction(owner, write=True) as db:
        neighbour = m.Person(organisation_id=h.seed["organisation_id"], display_name="Fictional sibling member")
        rank = m.Category(department_id=sibling["id"], name="Synthetic sibling rank", starts_on=date(2020, 1, 1))
        db.add_all([neighbour, rank])
        db.flush()
        db.add(m.Membership(department_id=sibling["id"], person_id=neighbour.id, category_id=rank.id, starts_on=date(2020, 1, 1)))
        sibling_person = neighbour.id
    for role in s.ROLE_NAMES:
        identity(h, f"sec_sweep_sibling_{role}", [role], person=sibling_person if role == "staff" else None, department=sibling["id"])
        if OTHER + role not in h.seed["identities"]:
            identity(h, OTHER + role, [role], department=other["department_id"])

    with transaction(owner, write=True) as db:
        db.scalar(select(m.RoleBinding).where(m.RoleBinding.identity_id == nonmember_id)).revoked = True
        db.get(m.Department, dept_id).leave_reason_display = "details"
        db.get(m.Department, sibling["id"]).leave_reason_display = "details"
        db.get(m.Department, other["department_id"]).leave_reason_display = "details"
        # Optional features are on everywhere: a refusal then comes from the caller's scope, not from a switched-off feature.
        for scope in (dept_id, sibling["id"], other["department_id"]):
            db.get(m.Department, scope).score_check_enabled = True
            db.get(m.Department, scope).agent_access_enabled = True
    object.__setattr__(h.settings, "agent_access_enabled", True)

    # A reviewed conversion of the first rule, then an average-duty rule that every rota below is made under.
    h.policy({"kind": "max_duties", "maximum": 5, "window": "week"})
    conversion = proposed(h)
    h.command("approver", "rule.catalogue.decline", {"reason": "Synthetic review"}, conversion["id"], conversion["revision"])
    h.policy({"kind": "block_quota", "starts_on": START, "ends_on": "2026-11-01", "metric": "duties",
              "comparison": "maximum", "amount": 20}, {"person_id": person})

    policy = h.policy({"kind": "max_hours", "hours": 60, "window_days": 7}, exception=True)
    policy_exc = h.command("coordinator", "exception.create", {
        "policy_id": policy["id"], "person_id": person, "starts_on": START, "ends_on": END, "reason": "Synthetic exception"})["record"]
    retired_policy = h.policy(PREFERENCE, severity="advisory")
    h.command("approver", "policy.retire", {"reason": "Synthetic retirement"}, retired_policy["id"], retired_policy["revision"])

    # Workspaces, shifts, publication, job.
    workspace = h.shift(h.workspace("Synthetic security rota"), people=[person])["workspace"]
    shift_id = h.detail(workspace)["shifts"][0]["id"]
    other_draft = h.workspace("Synthetic comparison rota")
    publication_id = h.publish(workspace)["publication_id"]

    sibling_ws = h.command(sibling_coord, "workspace.create", {
        "name": "Synthetic sibling rota", "starts_on": START, "ends_on": END,
    })["workspace"]
    org2_ws = h.command(OTHER + "coordinator", "workspace.create", {
        "name": "Synthetic org2 rota", "starts_on": START, "ends_on": END,
    })["workspace"]

    # An imported rota and one waiting to be published, each in a period without a published rota.
    later = {"start": "2026-11-08T08:00:00+02:00", "end": "2026-11-08T12:00:00+02:00"}
    imported = h.shift(h.workspace("Synthetic imported rota", "2026-11-08", "2026-11-15"), **later)["workspace"]
    approved = h.shift(h.workspace("Synthetic approved rota", "2026-11-15", "2026-11-22"),
                       start="2026-11-15T08:00:00+02:00", end="2026-11-15T12:00:00+02:00")["workspace"]
    approved = h.lifecycle(h.lifecycle(approved, "submit")["workspace"], "approve", "approver")["workspace"]
    job_draft = h.workspace("Synthetic job draft", start="2026-10-18", end="2026-10-25")
    job_draft = h.shift(job_draft, start="2026-10-18T08:00:00+02:00", end="2026-10-18T12:00:00+02:00")["workspace"]
    job = h.command("coordinator", "job.create", {"kind": "generation", "workspace_id": job_draft["id"]},
                    revision=job_draft["revision"])["job"]

    # Wishes with competing wish detail on own_wish.
    own_wish = wish(h, "2026-10-12")["wish"]
    peer_wish = wish(h, "2026-10-13", role="coordinator", person=peer)["wish"]
    wish(h, "2026-10-12", role=sibling_staff, person=sibling_person)
    wish(h, "2026-10-12", role=OTHER + "staff", person=other["people"][0])

    # Recorded leave with unique private reasons.
    local_leave = h.command("coordinator", "availability.record", {
        "person_id": person, "kind": "recorded_leave", "leave_type": "Annual leave",
        "start": "2026-10-06T00:00:00+02:00", "end": "2026-10-06T18:00:00+02:00",
        "private_reason": LOCAL_LEAVE_REASON,
    })["record"]
    peer_leave = h.command("coordinator", "availability.record", {
        "person_id": peer, "kind": "recorded_leave", "leave_type": "Annual leave",
        "start": "2026-10-07T00:00:00+02:00", "end": "2026-10-07T18:00:00+02:00",
        "private_reason": PEER_LEAVE_REASON,
    })["record"]
    sibling_leave = h.command(sibling_coord, "availability.record", {
        "person_id": sibling_person, "kind": "recorded_leave", "leave_type": "Annual leave",
        "start": "2026-10-06T00:00:00+02:00", "end": "2026-10-06T18:00:00+02:00",
        "private_reason": SIBLING_LEAVE_REASON,
    })["record"]
    org2_leave = h.command(OTHER + "coordinator", "availability.record", {
        "person_id": other["people"][0], "kind": "recorded_leave", "leave_type": "Annual leave",
        "start": "2026-10-06T00:00:00+00:00", "end": "2026-10-06T18:00:00+00:00",
        "private_reason": ORG2_LEAVE_REASON,
    })["record"]

    # Announcements (department_content) across all three scopes.
    local_notice = h.configure("department_content", {
        "name": "Synthetic local notice", "description": "Synthetic local notice body",
        "starts_on": "2020-01-01", "audience": {"everyone": True}, "notify": False,
    }, role="coordinator")["record"]
    h.configure("department_content", {
        "name": SIBLING_NOTICE_TEXT, "description": SIBLING_NOTICE_TEXT,
        "starts_on": "2020-01-01", "audience": {"everyone": True}, "notify": False,
    }, role=sibling_coord)
    h.configure("department_content", {
        "name": ORG2_NOTICE_TEXT, "description": ORG2_NOTICE_TEXT,
        "starts_on": "2020-01-01", "audience": {"everyone": True}, "notify": False,
    }, role=OTHER + "coordinator")

    # Real event (creates EventOccurrence with valid type/audience data) and real scheduling fact.
    created_event = create_event(h)
    created_fact = h.command("coordinator", "person.workload.propose", workload(h))["fact"]

    # A recurring series, linked scheduling and an average-duty rule are made by their own commands.
    series = reviewed(h, candidate(h))
    engine_setting = h.settings.generation_engine
    object.__setattr__(h.settings, "generation_engine", "cp_sat")
    sequence_id = h.command("coordinator", "generation.sequence.start", sequence_request(linked(h)))["sequence_id"]
    object.__setattr__(h.settings, "generation_engine", engine_setting)

    # Seed remaining object families directly in the owner DB for speed.
    now_utc = datetime(2026, 10, 3, 7, 0, 0, tzinfo=timezone.utc)
    coord_id = h.seed["identities"]["coordinator"]
    staff_id = h.seed["identities"]["staff"]
    service_id = h.seed["services"][0]
    location_id = h.seed["locations"][0]

    with transaction(owner, write=True) as db:
        assignment_type_id = db.scalar(select(m.AssignmentType.id).where(m.AssignmentType.department_id == dept_id))
        # Attach competing wish reason to own_wish.
        db.get(m.StaffWish, own_wish["id"]).outcome_reasons = [{
            "day": "2026-10-12", "kind": "competing_wishes", "message": COMPETING_WISH_REASON,
            "competing_wishes": [{"wish_id": peer_wish["id"], "person_id": peer}],
        }]

        # Private contact on peer (dedicated self_and_admins contact type) and on org2 person.
        private_ct = m.ContactType(
            department_id=dept_id, name="Synthetic private mobile", kind="phone",
            visibility={"mode": "self_and_admins"}, person_may_change=True,
            starts_on=date(2020, 1, 1), sort_order=99,
        )
        db.add(private_ct)
        db.flush()
        db.add(m.PersonContact(
            department_id=dept_id, person_id=peer, contact_type_id=private_ct.id,
            value=PEER_PRIVATE_CONTACT, visibility_override={"mode": "self_and_admins"},
        ))
        ct2 = db.scalar(select(m.ContactType).where(m.ContactType.department_id == other["department_id"]))
        if ct2 is not None:
            db.add(m.PersonContact(
                department_id=other["department_id"], person_id=other["people"][0], contact_type_id=ct2.id,
                value=ORG2_CONTACT, visibility_override={"mode": "everyone"},
            ))

        # Look up the occurrence created for created_event.
        occurrence = db.scalar(select(m.EventOccurrence).where(m.EventOccurrence.event_id == created_event["id"]))

        # Outbox + Notification for staff.
        outbox = m.Outbox(department_id=dept_id, event_key=m.uid(), kind="announcement",
                          payload={"content_id": local_notice["id"], "revision": local_notice["revision"]})
        db.add(outbox)
        db.flush()
        notification = m.Notification(
            outbox_id=outbox.id, identity_id=staff_id,
            title="Synthetic staff notification", message="Synthetic body",
            source_kind="department_content", source_id=local_notice["id"],
        )
        db.add(notification)

        # Feedback report.
        feedback = m.FeedbackReport(
            department_id=dept_id, reporter_identity_id=staff_id, kind="problem",
            message="Synthetic feedback", route="/home", environment="dev",
            viewport={"w": 1280, "h": 800}, fingerprint="synthetic-fp-1",
            screenshot=b"\x89PNG\r\n\x1a\n" + b"\x00" * 16,
            screenshot_media_type="image/png",
        )
        db.add(feedback)

        # Import batches (leave, staff, reference, score-check).
        imp_batch = m.ImportBatch(
            department_id=dept_id, workspace_id=workspace["id"], source_name="synthetic.csv",
            source_hash="a" * 64, rows=[], created_by=coord_id, workspace_revision=1,
        )
        staff_imp = m.StaffImportBatch(
            department_id=dept_id, source_name="synthetic-staff.csv", source_hash="b" * 64,
            rows=[], created_by=coord_id,
        )
        ref_imp = m.ReferenceImport(
            department_id=dept_id, archive_sha256="c" * 64, source_name="synthetic-ref.zip",
            manifest={"files": [{"path": "synthetic/sample.json"}]},
        )
        score_imp = m.ScoreCheckImportBatch(department_id=dept_id, created_by=coord_id)
        db.add_all([imp_batch, staff_imp, ref_imp, score_imp])

        # AI provider + score extraction job + benchmark result.
        ai_profile = m.AiProviderProfile(
            department_id=dept_id, name="Synthetic provider", kind="openai_chat",
            base_url="https://ai.test/v1", model="gpt-synthetic", created_by=coord_id,
        )
        db.add(ai_profile)
        db.flush()
        extraction_job = m.ScoreCheckExtractionJob(
            department_id=dept_id, profile_id=ai_profile.id, requested_by=coord_id, kind="extraction",
        )
        benchmark = m.BenchmarkResult(
            department_id=dept_id, starts_on=date(2026, 10, 4), ends_on=date(2026, 10, 11),
            created_by=coord_id, workspace_ids=[workspace["id"]], report={"summary": {}},
        )
        db.add_all([extraction_job, benchmark])

        db.get(m.Workspace, imported["id"]).origin = "import"

        # The run finished with evidence to read.
        finished = db.get(m.Job, job["id"])
        finished.status = "succeeded"
        finished.result = {"status": "candidate_with_gaps", "additions": [], "removals": [], "candidate_evidence": [
            {"person_id": person, "shift_id": shift_id, "exclusions": []}]}

        # Programme + calendar entry.
        programme = db.scalar(select(m.Programme).where(m.Programme.department_id == dept_id))
        if programme is None:
            programme = m.Programme(department_id=dept_id, name="Synthetic programme", starts_on=date(2020, 1, 1))
            db.add(programme)
            db.flush()
        prog_entry = m.ProgrammeCalendarEntry(
            department_id=dept_id, programme_id=programme.id, name="Synthetic block",
            kind="academic_block", starts_on=date(2026, 10, 4), ends_on=date(2026, 10, 11),
        )
        db.add(prog_entry)

        # Tag, Eligibility, Request, BulkStaged.
        tag = db.scalar(select(m.Tag).where(m.Tag.department_id == dept_id))
        if tag is None:
            tag = m.Tag(department_id=dept_id, name="Synthetic tag", labels={"people": True})
            db.add(tag)
        elif not (tag.labels or {}).get("people"):
            tag.labels = {**(tag.labels or {}), "people": True}
        elig = db.scalar(select(m.Eligibility).where(m.Eligibility.department_id == dept_id))
        if elig is None:
            elig = m.Eligibility(
                department_id=dept_id, person_id=person, service_id=service_id, starts_on=date(2020, 1, 1),
            )
            db.add(elig)
        req_rec = m.RequestRecord(
            department_id=dept_id, person_id=person, kind="leave",
            start=now_utc + timedelta(days=5), end=now_utc + timedelta(days=6),
            private_reason="Synthetic leave request", created_by=staff_id,
        )
        db.add(req_rec)

        # SwapRequest on published assignment.
        assignment = db.scalar(select(m.Assignment).join(m.Shift).where(m.Shift.workspace_id == workspace["id"]))
        swap_id = MISSING_ID
        if assignment is not None:
            swap = m.SwapRequest(
                department_id=dept_id, publication_id=publication_id,
                proposer_id=staff_id, proposer_person_id=person,
                recipient_person_id=peer,
                first_assignment_id=assignment.id,
                expires_at=now_utc + timedelta(days=3), reason="Synthetic swap",
            )
            db.add(swap)
            db.flush()
            swap_id = swap.id

        # One agent call per department, each made by a client whose name only its own department may read.
        for organisation_id, department_id, username, holder, client_name in (
                (h.seed["organisation_id"], dept_id, "staff", person, LOCAL_AGENT_NAME),
                (h.seed["organisation_id"], sibling["id"], sibling_staff, sibling_person, SIBLING_NOTICE_TEXT),
                (other["organisation_id"], other["department_id"], OTHER + "staff", other["people"][0], ORG2_NOTICE_TEXT)):
            client = m.AgentClient(id=f"https://{department_id}.agent.test/client", name=client_name,
                                   redirect_uris=["http://127.0.0.1:32180/cb"])
            db.add(client)
            db.flush()
            grant = m.AgentGrant(
                organisation_id=organisation_id, department_id=department_id, identity_id=h.seed["identities"][username],
                person_id=holder, client_id=client.id, resource="https://app.example.test/mcp", scopes=["employee.read"],
                last_refresh_at=m.now(), last_used_at=m.now(),
            )
            db.add(grant)
            db.flush()
            db.add(m.AgentCall(organisation_id=organisation_id, grant_id=grant.id, client_id=client.id,
                               tool="list_my_duties", outcome="OK", correlation_id=m.uid()))

        # A refused sign-in, for the installation-wide sign-in summary.
        db.add(m.AuthLoginEvent(account_hash="f" * 64, peer_hash="f" * 64, outcome="INVALID_LOGIN", correlation_id=m.uid()))

        # CommandReceipt for /api/commands/{operation_key}.
        op_key = f"sec-sweep-op-{m.uid()}"
        db.add(m.CommandReceipt(
            department_id=dept_id, key=op_key, payload_hash="e" * 64, actor_id=coord_id,
            command_kind="workspace.create", required_roles=["coordinator"],
            result={"ok": True},
        ))
        db.flush()

        ids = {
            "workspace_id": workspace["id"],
            "other_workspace_id": other_draft["id"],
            "imported_workspace_id": imported["id"],
            "approved_workspace_id": approved["id"],
            "shift_id": shift_id,
            "publication_id": publication_id,
            "job_id": job["id"],
            "extraction_job_id": extraction_job.id,
            "person_id": person,
            "peer_id": peer,
            "service_id": service_id,
            "location_id": location_id,
            "assignment_type_id": assignment_type_id,
            "policy_id": policy["id"],
            "retired_policy_id": retired_policy["id"],
            "exception_id": policy_exc["id"],
            "series_id": series["id"],
            "event_id": created_event["id"],
            "occurrence_id": occurrence.id if occurrence is not None else MISSING_ID,
            "content_id": local_notice["id"],
            "notification_id": notification.id,
            "report_id": feedback.id,
            "fact_id": created_fact["id"],
            "import_batch_id": imp_batch.id,
            "staff_import_batch_id": staff_imp.id,
            "score_import_id": score_imp.id,
            "result_id": benchmark.id,
            "conversion_id": conversion["id"],
            "entry_id": prog_entry.id,
            "tag_id": tag.id,
            "credential_id": elig.id,
            "request_id": req_rec.id,
            "staged_id": MISSING_ID,
            "swap_id": swap_id,
            "operation_key": op_key,
            "local_leave_id": local_leave["id"],
            "peer_leave_id": peer_leave["id"],
            "own_wish_id": own_wish["id"],
            "peer_wish_id": peer_wish["id"],
            "catalogue_id": "people_per_session",
            "sequence_id": sequence_id,
            "consent_id": MISSING_ID,
            "image_id": MISSING_ID,
            "observation_id": MISSING_ID,
            "token": MISSING_TOKEN,
            "kind": "services",
            "flag_key": "pilot_planner",
            "version": "0.0.1",
            "object_id": service_id,
        }

    staged_row = h.command("coordinator", "bulk.stage", {
        "reason": "Synthetic staged bulk absence",
        "payload": {
            "item_kind": "availability.record",
            "reason": "Synthetic staged bulk absence",
            "items": [{
                "payload": {
                    "person_id": peer, "kind": "recorded_leave", "leave_type": "Annual leave",
                    "start": "2026-10-16T00:00:00+02:00", "end": "2026-10-16T18:00:00+02:00",
                    "private_reason": "Synthetic staged note",
                },
            }],
        },
    })["staged"]
    ids["staged_id"] = staged_row["id"]
    ids["organisation_id"] = h.seed["organisation_id"]

    return SecurityWorld(
        h=h,
        owner=owner,
        other=other,
        sibling=sibling,
        nonmember=nonmember,
        ids=ids,
        sibling_ids={
            "workspace_id": sibling_ws["id"],
            "department_id": sibling["id"],
            "leave_id": sibling_leave["id"],
            "person_id": sibling_person,
        },
        org2_ids={
            "workspace_id": org2_ws["id"],
            "department_id": other["department_id"],
            "organisation_id": other["organisation_id"],
            "person_id": other["people"][0],
            "leave_id": org2_leave["id"],
        },
        all_roles=s.ROLE_NAMES,
        sibling_coordinator=sibling_coord,
        sibling_staff=sibling_staff,
        org2_admin=OTHER + "admin",
        org2_coordinator=OTHER + "coordinator",
        org2_staff=OTHER + "staff",
    )
