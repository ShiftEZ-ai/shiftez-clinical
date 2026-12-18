"""Leavers: remove a former staff member's personal details once they have left (command person.anonymise, admins).

Scrubs what identifies or describes the person: the Directory fields (name, title, work email, phones, staff number, section,
short code, tags, colour), copied email delivery addresses, private reasons and notes on their leave, requests, patterns
and wishes, their calendar feeds, and their sign-in (display name, e-mail, username freed, sign-in service entry removed,
sessions and agent grants ended).
Kept on purpose: the person record itself (rotas, fairness and history still point at it, now as "Former staff member
<id>"), and immutable evidence by design: publications, the audit log and definition history keep what they recorded
at the time, except accidentally retained private leave reasons are removed from availability history. Unapplied
staged payloads involving the person are cleared. The change is audited; old values are not copied anywhere.
"""
from sqlalchemy import func, inspect, select
from sqlalchemy.orm import undefer
from packages.contracts import schemas as s
from packages.domain.time import aware
from apps.api import models as m
from apps.api.auth import person_access, require_role, revoke_session, session_active, session_activity_state, session_event
from apps.api.errors import require
from apps.api.identity_store import store_for
from apps.api.serialization import record
from .accounts import lock_link_account, written
from .audit_log import (AMBIGUOUS_DECISION_REASON, project_shared_decision, shared_decision_narratives,
                        shared_overtime_fact, withdrawal_wording)
from .access import keep_developer, keep_installation_admin
from .agent_grants import lock_agent_identity, revoke_grants
from .common import bump_inputs, expected, materialise_defaults
from . import tags

ANONYMISED_FIELDS = ("given_name", "family_name", "title", "work_email", "work_phone", "work_extension", "staff_number", "pager", "directory_section", "short_code", "rota_name", "colour")
AVAILABILITY_HISTORY_KINDS = ("availability", "availability.update", "availability.undo_update", "availability.restore")


def _current_rows(db, model, query, matches):
    """A deferred bulk flush must not leave personal data in new or reassigned records."""
    with db.no_autoflush:
        rows = list(db.scalars(query))
    rows = dict.fromkeys([*rows, *(row for row in [*db.new, *db.dirty] if isinstance(row, model))])
    return [row for row in rows if row in db and row not in db.deleted and matches(row)]


def _person_rows(db, model, person_id):
    query = select(model).where(model.person_id == person_id)
    if model is m.RequestRecord:
        query = query.options(undefer(m.RequestRecord.private_undo_note))
    return _current_rows(db, model, query,
                         lambda row: row.person_id == person_id)


def _scrub_availability_history(db, person_id, availability_ids):
    rows = _current_rows(db, m.DefinitionHistory, select(m.DefinitionHistory).where(
        m.DefinitionHistory.object_id.in_(availability_ids), m.DefinitionHistory.kind.in_(AVAILABILITY_HISTORY_KINDS)),
        lambda row: row.object_id in availability_ids and row.kind in AVAILABILITY_HISTORY_KINDS)
    postgres = db.get_bind().dialect.name == "postgresql"
    count = 0
    for row in rows:
        if isinstance(row.snapshot, dict) and "private_reason" in row.snapshot and (not postgres or inspect(row).pending):
            row.snapshot = {key: value for key, value in row.snapshot.items() if key != "private_reason"}
            count += 1
    for kind, row, reason, snapshot in db.info.get("bulk", {}).get("history", []):
        if kind in AVAILABILITY_HISTORY_KINDS and getattr(row, "person_id", None) == person_id:
            count += int("private_reason" in snapshot)
            snapshot.pop("private_reason", None)
    if postgres:
        # Sanitize pending inserts first; the definer then sees current ownership without granting history UPDATE.
        db.flush()
        count += db.scalar(select(func.rota_redact_person_history(person_id)))
        for row in rows:
            db.expire(row, ["snapshot"])
    return count


def _scrub_request_withdrawal(row):
    wording = withdrawal_wording(row.kind)
    if row.status != 'withdrawn' or not row.decision_reason or row.decision_reason == wording:
        return False
    approval = (row.details or {}).get('withdrawn_approval')
    if approval is not None and 'decision_reason' not in approval:
        # Older approved-leave withdrawals kept the prior approval reason in this column for Undo.
        row.details = {**row.details, 'withdrawn_approval': {**approval, 'decision_reason': row.decision_reason}}
    row.decision_reason = wording
    return True


def anonymise(db, actor, command, settings):
    require_role(actor, "admin")
    s.Decision.model_validate(command.payload)  # the reason goes to the audit log
    person = person_access(db, actor, command.target_id)
    expected(person, command.expected_revision)
    require(not person.active, "PERSON_ACTIVE", "Mark the person as left (inactive) first, then remove their details", 409)
    identities = sorted(_person_rows(db, m.Identity, person.id), key=lambda identity: identity.id)
    identity_ids = {identity.id for identity in identities}
    if identities:
        keep_developer(db, identity_ids)
        keep_installation_admin(db, actor, identity_ids=identity_ids)
    # Account and identity locks precede person and session writes, as in credential edits and consent.
    for identity in identities:
        lock_link_account(db, identity.id)
    for identity in identities:
        lock_agent_identity(db, identity.id)
    affected = 1
    name = f"Former staff member {person.id[:8]}"
    person.display_name, person.tags, person.rota_aliases = name, [], []
    for row in tags.members(db, kind="people", member_id=person.id):
        tags.remove_member(db, actor, row, "Former staff member: details removed")
        affected += 1
    for field in ANONYMISED_FIELDS:
        setattr(person, field, "")
    person.revision += 1
    erased = db.info.setdefault("anonymised_records", {}) if db.info.get("bulk") else {}
    erased[person.id] = record(person)
    scrubbed = {}
    availability_ids = set()
    shared = shared_decision_narratives(db, erased_subject=person.id)
    for model, fields in ((m.Availability, {"private_reason": ""}),
                          (m.RequestRecord, {"private_reason": "", "private_undo_note": None}),
                          (m.AvailabilityPattern, {"note": ""}), (m.StaffWish, {"note": ""})):
        rows = _person_rows(db, model, person.id)
        if model is m.RequestRecord and shared:
            copied = _current_rows(db, model, select(model).where(model.id.in_(shared)).options(
                undefer(m.RequestRecord.private_undo_note)), lambda row: row.id in shared)
            rows = list(dict.fromkeys([*rows, *copied]))
        if model is m.Availability:
            availability_ids = {row.id for row in rows}
        changed = []
        for row in rows:
            own = row.person_id == person.id
            withdrawal = model is m.RequestRecord and own and _scrub_request_withdrawal(row)
            if model is m.RequestRecord and (own or row.id in shared):
                proof = shared.get(row.id)
                fields_before = {key: getattr(row, key) for key in ('decision_reason', 'details', 'overtime')}
                projected = project_shared_decision(fields_before, proof, status=row.status, revision=row.revision,
                                                    source={'kind': row.kind})
                for key in fields_before:
                    if projected[key] != fields_before[key]:
                        setattr(row, key, projected[key])
                        withdrawal = True
            if withdrawal or (own and any(getattr(row, field) for field in fields)):
                changed.append(row)
                if own:
                    for field, empty in fields.items():
                        setattr(row, field, empty)
        erased.update((row.id, record(row, exclude=("private_reason",))) for row in rows
                      if row.person_id == person.id or row in changed)
        scrubbed[model.__tablename__] = len(changed)
        affected += len(changed)
    fact = m.SchedulingFact
    offers = list(db.scalars(select(fact).where(shared_overtime_fact(db, fact, erased_subject=person.id))))
    for offer in offers:
        offer.reason = AMBIGUOUS_DECISION_REASON
    scrubbed["scheduling_facts"] = len(offers)
    affected += len(offers)
    scrubbed["availability_history"] = _scrub_availability_history(db, person.id, availability_ids)
    from .bulk_staged import scrub_for_person
    scrubbed["bulk_staged"] = scrub_for_person(db, person.id)
    from . import leave_balances, review_inputs
    scrubbed["review_checkpoints"] = review_inputs.scrub_for_person(db, actor.organisation_id, person.id)
    affected += scrubbed["review_checkpoints"]
    scrubbed["leave_allowances"] = leave_balances.scrub_for_person(db, actor.organisation_id, person.id)
    affected += scrubbed["bulk_staged"] + scrubbed["leave_allowances"]
    feeds = [row for row in _person_rows(db, m.CalendarFeed, person.id) if not row.revoked]
    for row in feeds:
        row.revoked = True
    scrubbed["calendar_feeds"] = len(feeds)
    affected += len(feeds)
    deliveries = _current_rows(db, m.EmailDelivery, select(m.EmailDelivery).where(
        (m.EmailDelivery.person_id == person.id) | m.EmailDelivery.identity_id.in_(identity_ids)),
        lambda row: bool(row.address) and (row.person_id == person.id or row.identity_id in identity_ids))
    for row in deliveries:
        materialise_defaults(row)
        row.address, row.revision = "", row.revision + 1
    scrubbed["email_deliveries"] = len(deliveries)
    affected += len(deliveries)
    users = store_for(settings)
    # Stage all sign-in removals before touching the file so rollback can preserve the final recovery admin.
    for identity in identities:
        identity.disabled = True
    from .auth_configuration import protect_break_glass, remove_identity_bindings
    protect_break_glass(db, settings)
    remove_identity_bindings(db, actor, identity_ids, command.payload["reason"])
    G = m.AgentGrant
    # End grants and sessions before rewriting identity.subject, whose unique-key update takes FOR UPDATE on identities.
    scrubbed["agent_grants"] = revoke_grants(db, G.organisation_id == actor.organisation_id,
        (G.person_id == person.id) | G.identity_id.in_(identity_ids), acted_by=actor.identity_id,
        reason="Former staff member: details removed")
    affected += scrubbed["agent_grants"]
    usernames = []
    for identity in identities:
        moment = m.now()
        sessions = _current_rows(db, m.Session, select(m.Session).where(m.Session.identity_id == identity.id),
            lambda row: row.identity_id == identity.id and
                session_active(session_activity_state(db, row), moment))
        for session in sessions:
            materialise_defaults(session)
            revoke_session(session)
            session_event(db, session, person.id, "auth.session_revoke", actor_id=actor.identity_id)
        accounts = _current_rows(db, m.Account, select(m.Account).where(m.Account.identity_id == identity.id),
                                 lambda row: row.identity_id == identity.id)
        affected += 1 + len(sessions) + len(accounts)
        for account in accounts:
            materialise_defaults(account)
            usernames.append(account.username)
            account.username, account.email, account.revision = f"former-{identity.id[:8]}", "", account.revision + 1
    for identity in identities:
        materialise_defaults(identity)
        identity.display_name, identity.disabled, identity.revision = name, True, identity.revision + 1
        identity.subject = f"former:{identity.id}"
        erased[identity.id] = record(identity, exclude=("password_hash",))
    if users is not None:
        for username in usernames:
            written(lambda: users.remove(username))
    bump_inputs(db, actor)
    return {"record": record(person), "scrubbed": scrubbed, "affected_count": affected}
