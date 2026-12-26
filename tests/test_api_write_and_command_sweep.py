"""The reviewed role table of every command kind and write route, and the answer to a malformed body (Refs #109).

The tables are written out from ROLE_NAMES and compared with command_roles(). What they allow and refuse is proven
with valid requests in test_api_command_sweep_*.py and test_api_valid_write_route_sweep.py.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import uuid

from apps.api import commands as api_commands
from packages.contracts import schemas as s
from .api_reviewed_roles import ADMIN, ALL, APPROVER, BILLING, CAT_READ, COORD, CRED, INST_ADMIN, OPERATOR, SCHEDULE, TEAM, roles
from .api_security_support import (
    db_digest,
    enumerate_command_kinds,
    enumerate_routes,
    seed_security_world,
    shared_test_client,
)
from .test_api_route_signed_out_sweep import PUBLIC_ROUTES
from .test_organisation_isolation import tenants  # noqa: F401
from .test_postgres_roles import runtime  # noqa: F401


# Reviewed, independently pinned command-kind -> effective allowed roles table built from ROLE_NAMES.
# Never derived at test time from command_roles(); test_command_roles_matches_pinned_expectations
# fails with a clear diff if any command's authority is widened, narrowed, added, or removed.
COMMAND_ROLE_EXPECTATIONS: dict[str, frozenset[str]] = {
    **dict.fromkeys((
        "availability.undo_update", "availability.update", "availability_pattern.decide",
        "availability_pattern.undo", "calendar.protection.propose", "closure.create", "closure.remove", "closure.update",
        "department_content.remind", "draft.move", "draft.swap", "email.microsoft.connect",
        "email.microsoft.disconnect", "event.occurrence.update", "exception.create",
        "exception.create_many", "generation.apply", "generation.sequence.start",
        "import.apply", "import.preview", "import.reference_preview", "import.refresh",
        "issues.resolve", "job.add_time", "job.attach", "job.continue", "job.create",
        "job.dismiss", "job.release", "job.stop_keep_best", "membership.bulk_create",
        "membership.create", "membership.end", "membership.restore", "membership.undo_create",
        "membership.update_dates", "membership.withdraw", "person.overtime.propose",
        "person.workload.propose", "policy.create", "policy.group", "publication.change",
        "publication.change.undo", "publication.changes.prepare", "publication.changes.submit",
        "publication.changes.withdraw", "request.link_rota", "rule.acknowledge",
        "rule.migrate_to_catalogue", "rule.propose",
        "rule.unacknowledge", "score_check.upload",
        "score_check.auto", "score_check.benchmark", "score_check.check", "score_check.decide",
        "score_check.save", "score_check.undo", "score_check.update",
        "score_import.add_files", "score_import.check", "score_import.decide", "score_import.discard",
        "score_import.profile", "score_import.remove_source", "score_import.restore",
        "score_import.restore_source", "score_import.save", "score_import.time",
        "score_import.update_source", "score_import.upload", "series.expand", "series.reconcile",
        "shift.action", "shift.copy", "shift.create", "shift.undo_batch", "shift.update",
        "swap.prepare", "tag.members", "workspace.archive", "workspace.archive_due",
        "workspace.baseline.capture", "workspace.baseline.refresh.apply",
        "workspace.baseline.refresh.preview", "workspace.input.preview", "workspace.context",
        "workspace.create", "workspace.delete_draft", "workspace.designate",
        "workspace.input.keep", "workspace.input.use_all_defaults", "workspace.input.use_default",
        "workspace.merge.apply", "workspace.merge.preview", "workspace.reconcile_closures",
        "workspace.redo", "workspace.resolve_overlap", "workspace.restore",
        "workspace.rule_adjust", "workspace.share", "workspace.submit",
        "workspace.target_override", "workspace.undo", "workspace.validate",
    ), COORD),
    **dict.fromkeys((
        "absence_report.settings", "account.end_sessions", "account.invite", "account.resend",
        "account.reset_link", "account.revoke_invite", "account.test_classification",
        "catalogue.bulk_update", "catalogue.create", "catalogue.undo_create", "catalogue.update",
        "date_set.adjust", "date_set.copy_next_year", "date_set.delete", "date_set.entry.create",
        "date_set.entry.delete", "date_set.entry.update", "date_set.import",
        "department.bulk_settings", "department.display", "department.display.restore",
        "department.leave_balance_settings", "department.sessions", "department.settings",
        "email.settings", "event_types.import_defaults", "identity.bind", "identity.disable",
        "identity.enable", "identity.link_person", "notification.policy.undo",
        "notification.policy.update", "organisation.settings", "person.anonymise", "planning.settings",
        "planning.settings.rollback", "planning_group.create", "planning_group.rollback",
        "planning_group.update", "review_route.create", "review_route.update",
        "score.settings", "score.settings.rollback", "self_approval.grant",
        "self_approval.restore", "self_approval.revoke", "series.occurrence.cancel",
    ), ADMIN),
    **dict.fromkeys((
        "account.end_other_sessions", "agent_grant.revoke", "bulk.apply", "bulk.staged.drop",
        "calendar_feed.create", "calendar_feed.revoke", "calendar_feed.settings",
        "department_content.seen", "event.rsvp", "feedback.create", "notification.ack",
        "notification.ack_all", "notification.acknowledge", "notification.preferences.undo",
        "notification.preferences.update", "notification.unack", "person.contact.set",
        "push.rotate", "push.subscribe", "push.test", "push.unsubscribe", "request.undo",
        "session.revoke", "table_view.create", "table_view.delete", "table_view.set_default",
        "table_view.set_tabs", "table_view.update",
    ), ALL),
    **dict.fromkeys((
        "calendar.protection.decline", "calendar.protection.restore_proposal",
        "calendar.protection.undo", "exception.end", "exception.undo", "person.overtime.decline",
        "person.overtime.restore_proposal", "person.overtime.undo", "person.workload.decline",
        "person.workload.restore_proposal", "person.workload.undo", "policy.decline",
        "policy.restore_proposal", "rule.catalogue.check", "rule.catalogue.decline",
        "swap.reject", "workspace.publish",
    ), roles("coordinator", "approver")),
    **dict.fromkeys((
        "calendar.protection.activate", "calendar.protection.retire", "exception.approve",
        "person.overtime.activate", "person.overtime.retire", "person.workload.activate",
        "person.workload.retire", "policy.activate", "policy.activate_many", "policy.restore",
        "policy.retire", "policy.withdraw_approval", "review_route.activate",
        "review_route.retire", "rule.catalogue.activate", "rule.catalogue.retire", "rule.catalogue.undo",
    ), APPROVER),
    **dict.fromkeys((
        "ai_provider.delete", "ai_provider.enabled", "ai_provider.key", "ai_provider.restore",
        "ai_provider.save", "ai_provider.test", "department.create", "feedback.export_github",
        "feedback.undo", "feedback.update", "integration.github.connect",
        "integration.github.disconnect", "integration.github.test", "outbox.retry",
        "pwa.provider.resume", "pwa.system.update",
    ), OPERATOR),
    **dict.fromkeys((
        "eligibility.bulk_create", "eligibility.create", "eligibility.end", "eligibility.extend",
        "eligibility.programme", "eligibility.restore", "eligibility.undo_create",
        "eligibility.update_dates", "eligibility.withdraw", "grant.bulk_create", "grant.create",
        "grant.restore", "grant.revoke", "grant.undo_create", "grant.update_dates",
    ), CRED),
    **dict.fromkeys((
        "availability.record", "availability.restore", "availability.retract",
        "availability.undo_create", "programme_membership.restore",
        "programme_membership.withdraw", "rotation.copy", "rotation.import_reference",
        "rotation.plan", "rotation.remove", "rotation.restore", "rotation.undo_plan",
    ), roles("coordinator", "programme_lead")),
    **dict.fromkeys((
        "availability_pattern.end", "availability_pattern.propose",
        "availability_pattern.restore", "request.create", "request.edit", "request.undo_edit",
        "wish.create", "wish.override", "wish.restore", "wish.update", "wish.withdraw",
    ), roles("staff", "coordinator")),
    **dict.fromkeys((
        "swap.accept", "swap.confirm", "swap.counteroffer", "swap.offer", "swap.withdraw",
    ), roles("staff")),
    **dict.fromkeys((
        "trainee_note.create", "trainee_note.delete", "trainee_note.restore", "trainee_note.update",
    ), roles("programme_lead")),
    **dict.fromkeys((
        "review_delegation.create", "review_delegation.restore", "review_delegation.revoke",
        "workspace.approve",
    ), roles("approver", "programme_lead")),
    **dict.fromkeys(("role.grant", "role.restore", "role.revoke"), roles("admin", "operator", "installation_admin")),
    **dict.fromkeys(("planner_view.create", "planner_view.delete", "planner_view.update"), TEAM),
    **dict.fromkeys(("request.decide", "request.decide_many", "workspace.reopen"), roles("coordinator", "approver", "programme_lead")),
    **dict.fromkeys(("staff_import.apply", "staff_import.preview", "staff_import.undo"), roles("coordinator", "credentialer")),
    **dict.fromkeys(("rotation.request_change", "rotation.swap", "timeline.rotation"), roles("staff", "coordinator", "programme_lead")),
    "billing.plan.save": OPERATOR,
    **dict.fromkeys(("billing.plan.choose", "billing.subscription.end", "billing.subscription.resume"), BILLING),
    **dict.fromkeys(("branding.undo", "branding.update"), INST_ADMIN),
    "job.cancel": roles("coordinator", "operator"),
    "bulk.stage": roles("coordinator", "approver", "credentialer", "programme_lead", "operator"),
    "swap.undo": roles("staff", "coordinator", "approver"),
}

@dataclass(frozen=True)
class WriteRouteSpec:
    allowed: frozenset[str]
    csrf: bool = True
    mutates: bool = False
    path_id_map: dict[str, str] = field(default_factory=dict)


# Explicit expectation for EVERY authenticated non-GET route in apps/api/main.py.
WRITE_ROUTE_EXPECTATIONS: dict[tuple[str, str], WriteRouteSpec] = {
    ("HEAD", "/auth/session"): WriteRouteSpec(ALL, csrf=True, mutates=False),
    ("POST", "/auth/logout"): WriteRouteSpec(ALL, csrf=True, mutates=True),
    ("POST", "/auth/refresh"): WriteRouteSpec(ALL, csrf=True, mutates=False),
    ("POST", "/api/account/password"): WriteRouteSpec(ALL, csrf=True, mutates=True),
    ("POST", "/api/account-onboarding/apply"): WriteRouteSpec(ADMIN, csrf=True, mutates=True),
    ("POST", "/api/account-onboarding/preview"): WriteRouteSpec(ADMIN, csrf=True, mutates=False),
    ("PUT", "/api/admin/auth-config"): WriteRouteSpec(INST_ADMIN, csrf=True, mutates=True),
    ("DELETE", "/api/admin/auth-config"): WriteRouteSpec(INST_ADMIN, csrf=True, mutates=True),
    ("POST", "/api/admin/auth-config/test-connection"): WriteRouteSpec(INST_ADMIN, csrf=True, mutates=False),
    ("POST", "/api/admin/auth-config/undo"): WriteRouteSpec(INST_ADMIN, csrf=True, mutates=True),
    ("POST", "/api/admin/branding/images"): WriteRouteSpec(INST_ADMIN, csrf=True, mutates=True),
    ("POST", "/api/bulk/leave-file"): WriteRouteSpec(COORD, csrf=True, mutates=False),
    ("POST", "/api/bulk/leave-file/check"): WriteRouteSpec(COORD, csrf=True, mutates=False),
    ("POST", "/api/bulk/resolve"): WriteRouteSpec(ALL, csrf=True, mutates=False),
    ("POST", "/api/bulk/rows"): WriteRouteSpec(ALL, csrf=True, mutates=False),
    ("POST", "/api/bulk/staged/{staged_id}/reopen"): WriteRouteSpec(ALL, csrf=True, mutates=False),
    ("POST", "/api/catalogue/preview"): WriteRouteSpec(CAT_READ, csrf=True, mutates=False),
    ("POST", "/api/commands"): WriteRouteSpec(ALL, csrf=True, mutates=True),
    ("POST", "/api/commands/preview"): WriteRouteSpec(ALL, csrf=True, mutates=False),
    ("POST", "/api/conditions/parse-date"): WriteRouteSpec(ALL, csrf=True, mutates=False),
    ("POST", "/api/conditions/resolve-operand"): WriteRouteSpec(ALL, csrf=True, mutates=False),
    ("POST", "/api/conditions/resolve-operands"): WriteRouteSpec(ALL, csrf=True, mutates=False),
    ("POST", "/api/eligibilities/{credential_id}/published-impact"): WriteRouteSpec(roles("coordinator", "credentialer", "approver", "auditor"), csrf=False, mutates=False),
    ("POST", "/api/fairness/preview"): WriteRouteSpec(roles("coordinator", "approver"), csrf=False, mutates=False),
    ("POST", "/api/feedback"): WriteRouteSpec(ALL, csrf=True, mutates=True),
    ("POST", "/api/people/properties"): WriteRouteSpec(ALL, csrf=False, mutates=False),
    ("POST", "/api/planner/continuation-preview"): WriteRouteSpec(COORD, csrf=True, mutates=False),
    ("POST", "/api/planner/fill-options"): WriteRouteSpec(COORD, csrf=True, mutates=False),
    ("POST", "/api/planner/issues/replace-preview"): WriteRouteSpec(COORD, csrf=True, mutates=False),
    ("POST", "/api/planner/preview"): WriteRouteSpec(COORD, csrf=True, mutates=False),
    ("POST", "/api/planner/selection-preview"): WriteRouteSpec(COORD, csrf=True, mutates=False),
    ("POST", "/api/planner/staffing-suggestions"): WriteRouteSpec(COORD, csrf=True, mutates=False),
    ("POST", "/api/planner/supervisor-options"): WriteRouteSpec(COORD, csrf=True, mutates=False),
    ("POST", "/api/planner/why"): WriteRouteSpec(TEAM, csrf=False, mutates=False),
    ("POST", "/api/policies/check"): WriteRouteSpec(roles("coordinator", "approver"), csrf=False, mutates=False),
    ("POST", "/api/policies/{policy_id}/promote-adjustment"): WriteRouteSpec(COORD, csrf=False, mutates=False),
    ("POST", "/api/policies/{policy_id}/relax"): WriteRouteSpec(COORD, csrf=False, mutates=False),
    ("POST", "/api/policies/{policy_id}/review"): WriteRouteSpec(roles("coordinator", "approver"), csrf=False, mutates=False),
    ("POST", "/api/rotation-board/reference-preview"): WriteRouteSpec(COORD, csrf=True, mutates=False),
    ("POST", "/api/rules/catalogue/{catalogue_id}/check"): WriteRouteSpec(roles("coordinator", "approver"), csrf=False, mutates=False),
    ("POST", "/api/rules/catalogue/{catalogue_id}/effect"): WriteRouteSpec(roles("coordinator", "approver"), csrf=True, mutates=False),
    ("POST", "/api/schedule/export"): WriteRouteSpec(SCHEDULE, csrf=True, mutates=False),
    ("POST", "/api/score-imports"): WriteRouteSpec(COORD, csrf=True, mutates=True),
    ("POST", "/api/score-imports/{import_id}/sources"): WriteRouteSpec(COORD, csrf=True, mutates=True, path_id_map={"import_id": "score_import_id"}),
    ("POST", "/api/series/preview"): WriteRouteSpec(roles("admin", "coordinator", "approver"), csrf=False, mutates=False),
    ("DELETE", "/api/feature-rollouts/{flag_key}"): WriteRouteSpec(OPERATOR, csrf=True, mutates=True),
    ("PUT", "/api/feature-rollouts/{flag_key}"): WriteRouteSpec(OPERATOR, csrf=True, mutates=True),
    ("PUT", "/api/releases/{version}"): WriteRouteSpec(OPERATOR, csrf=True, mutates=True),
    ("PUT", "/api/organisation/feature-flags/{flag_key}"): WriteRouteSpec(ADMIN | {"installation_admin"}, csrf=True, mutates=True),
    **dict.fromkeys((("POST", "/api/platform/organisations"), *(("POST", "/api/platform/organisations/{organisation_id}/" + step)
                      for step in ("pause", "reactivate", "invitation"))), WriteRouteSpec(OPERATOR, csrf=True, mutates=True)),
    ("PUT", "/api/system/monitor-integration"): WriteRouteSpec(OPERATOR, csrf=True, mutates=True),
    ("POST", "/api/tags/{tag_id}/preview"): WriteRouteSpec(COORD, csrf=False, mutates=False),
    ("POST", "/api/time/resolve"): WriteRouteSpec(ALL, csrf=True, mutates=False),
    ("POST", "/api/timeline/preview"): WriteRouteSpec(roles("staff", "coordinator", "programme_lead"), csrf=True, mutates=False),
    ("POST", "/api/workspaces/{workspace_id}/adjustment-effect"): WriteRouteSpec(COORD, csrf=True, mutates=False),
    ("POST", "/api/workspaces/{workspace_id}/lead-context"): WriteRouteSpec(TEAM, csrf=False, mutates=False),
    ("POST", "/api/workspaces/{workspace_id}/observations/{observation_id}/evidence"): WriteRouteSpec(TEAM, csrf=False, mutates=False),
    ("POST", "/api/workspaces/{workspace_id}/readiness"): WriteRouteSpec(TEAM, csrf=False, mutates=False),
    ("POST", "/api/workspaces/{workspace_id}/reconcile-closures"): WriteRouteSpec(COORD, csrf=True, mutates=True, path_id_map={"workspace_id": "other_workspace_id"}),
}

def _resolve_path(template: str, world, spec: WriteRouteSpec) -> str:
    values = dict(world.ids)
    for param, key in spec.path_id_map.items():
        values[param] = world.ids[key]
    return template.format_map(values)


def test_command_roles_matches_pinned_expectations():
    """Fail with a clear diff if any command kind's allowed roles drift from the reviewed pinned table."""
    enumerated = enumerate_command_kinds()
    missing = sorted(enumerated - set(COMMAND_ROLE_EXPECTATIONS))
    stale = sorted(set(COMMAND_ROLE_EXPECTATIONS) - enumerated)
    assert not missing, f"Unclassified command kind(s) missing from COMMAND_ROLE_EXPECTATIONS: {missing}"
    assert not stale, f"Stale COMMAND_ROLE_EXPECTATIONS entries no longer in commands.py: {stale}"

    diffs: list[str] = []
    for kind in sorted(enumerated):
        raw = set(api_commands.command_roles(s.Command(kind=kind, payload={})))
        if raw - s.EXPLICIT_ROLES:
            raw.add("admin")
        expected = COMMAND_ROLE_EXPECTATIONS[kind]
        if frozenset(raw) != expected:
            diffs.append(f"{kind}: server={sorted(raw)} != pinned={sorted(expected)}")
    assert not diffs, "Command role authority drifted from pinned table:\n" + "\n".join(diffs)


def test_every_non_get_route_has_a_declared_expectation(h):
    enumerated = {
        (method, path) for method, path, _ in enumerate_routes(h.app)
        if method not in {"GET", "MOUNT", "WS"} and (method, path) not in PUBLIC_ROUTES
    }
    missing = sorted(enumerated - set(WRITE_ROUTE_EXPECTATIONS))
    stale = sorted(set(WRITE_ROUTE_EXPECTATIONS) - enumerated)
    assert not missing, f"Unclassified non-GET route(s) missing security expectation: {missing}"
    assert not stale, f"Stale WRITE_ROUTE_EXPECTATIONS entries no longer in app: {stale}"


def test_malformed_bodies_are_refused_without_a_server_error_or_a_change(tenants):
    """A body no route understands gets a client error with its code from the role the route admits, never a 5xx."""
    h, owner, other, sibling = tenants
    world = seed_security_world(h, owner, other, sibling)
    before = db_digest(owner)
    raw_roles = {role: h.client(role) for role in s.ROLE_NAMES}
    failures = []
    # The rule checks report what is wrong with a draft line in a 200 answer; sign-out and refresh read no body.
    reports = {"/api/policies/check", "/api/rules/catalogue/{catalogue_id}/check"}
    with shared_test_client(h) as (_tc, wrap):
        clients = {role: wrap(client) for role, client in raw_roles.items()}
        for (method, template), spec in sorted(WRITE_ROUTE_EXPECTATIONS.items()):
            if template in {"/auth/session", "/auth/logout", "/auth/refresh"}:
                continue
            client = clients[next(role for role in s.ROLE_NAMES if role in spec.allowed)]
            reply = client.request(method, _resolve_path(template, world, spec), content=b'{"__malformed__": [1, 2, 3]}', headers={
                "origin": h.settings.public_origin, "x-csrf-token": client.cookies["rota_csrf"],
                "idempotency-key": str(uuid.uuid4()), "content-type": "application/json"})
            if template in reports and reply.status_code == 200:
                continue
            if not 400 <= reply.status_code < 500 or not reply.json()["error"]["code"]:
                failures.append(f"{method} {template}: {reply.status_code} {reply.text[:160]}")
    assert not failures, "\n".join(failures)
    after = db_digest(owner)
    changed = {table for table in after if after[table] != before[table]} - {"audit_events", "auth_login_events", "identities", "record_insertions"}
    assert not changed, f"a malformed request changed {sorted(changed)}"
