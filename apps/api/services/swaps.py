"""Staff consent is separate from rota review and atomic official publication."""

import copy
from collections import Counter
from datetime import date, timedelta
from zoneinfo import ZoneInfo
from sqlalchemy import Text, and_, case, cast, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import aliased, defer, load_only, object_session
from packages.contracts import schemas as s
from packages.domain.duty_runs import CAP, CODES as DUTY_RUN_CODES, ONE_DAY, REST
from packages.domain.participation import presence_intervals, replaced_participants
from packages.domain.recurrence import inactive
from packages.domain.time import aware, overlaps
from packages.domain.validation import (authority_intervals, coverage_boundary_inputs, effective_type_definition,
                                        evaluate, participation_start_day, person_active_on, qualified_supervisor,
                                        resource_sessions, workload_predecessors, workload_selected)
from apps.api import models as m
from apps.api.db import bind_organisation
from apps.api.auth import Actor, _local_today, current_roles, department_roles, require_role
from apps.api.errors import Problem, require
from apps.api.serialization import record
from apps.api.snapshots import (domain_snapshot, snapshot_hash, workspace_shifts, frozen_series_states,
                                inactive_series_shift_ids)
from .access import SWAP_AUTOMATION_ISSUER
from .leave_disclosure import staff_overlap_labels
from .organisation_pause import not_paused
from . import former_staff
from .common import scoped, expected, outbox, supersede_outbox, neutral_rota_name
from .conditional_reads import row_revision_stamp
from .organisation_pause import not_paused
from .people import active_people_on
from .person_record import require_person
from .schedule import current_ids, current_publications, is_current

OPEN_STATES = {"offered", "counteroffered", "accepted", "reviewing"}
AGREED_STATES = {"accepted", "reviewing"}
# Validator findings that depend only on the person and the duty they would take, never on other duties.
RECIPIENT_DUTY_CODES = {"NOT_ELIGIBLE", "UNAVAILABLE", "RESTRICTION", "EXTERNAL_ROTATION"}
PRIVATE_TIME_WORDS = {
    "UNAVAILABLE": "is unavailable at that time.",
    "RESTRICTION": "has protected time then.",
}
COLLEAGUE_NOT_FREE = "COLLEAGUE_NOT_FREE"
COLLEAGUE_NOT_FREE_MESSAGE = "This colleague is not free at that time."
NO_OTHER_STAFF = "There are no other active staff sign-ins in this department."
UNKNOWN_AUDIENCE_REASON = "Nobody can take this duty under the current rules."
AUDIENCE_NOTICE_TITLE = "Nobody eligible can take this duty"
# Why a swap under way ended: read by both people and by whoever decides swaps, so never a name or somebody's leave.
DUTY_CLOSED = "A duty in it is no longer in the published rota."
DUTY_CHANGED = "A duty in it changed in the published rota."
DUTY_REASSIGNED = "A duty in it now belongs to somebody else."
ALREADY_DONE = "Another change of the rota already did what was agreed. Nothing more is needed."
PARTLY_DONE = "Another change of the rota already gave one of its two duties to the other person."
DUTIES_APART = "Its two duties are now in two different rotas."
DUTY_UNAVAILABLE = "A duty in it is closed or locked."
DUTY_BEGUN = "A duty in it has begun."
NOT_POSSIBLE = "It is no longer possible in the published rota."
PERSON_UNAVAILABLE = "One of the two people can no longer take part in swaps."
ONE_NOT_FREE = "One of the two people is not free at that time."
NOT_A_PAIR = "The trainee and the supervisor on one of its duties may not be paired."
NO_SUPERVISOR = "The trainee on one of its duties would have no supervisor."
TOO_MANY_HOURS = "One of the two people would exceed the limit on working hours."
# The findings a swap can end with that need their own words here. None says who it is about.
ENDED_WORDS = {COLLEAGUE_NOT_FREE: ONE_NOT_FREE, "MAX_HOURS": TOO_MANY_HOURS, **dict.fromkeys(("SUPERVISION_RANK", "ATTACHMENT_PAIRING"), NOT_A_PAIR),
               **dict.fromkeys(("SUPERVISION_GAP", "SUPERVISION_PAIRING"), NO_SUPERVISOR)}
CONTINUED = "A new version of the rota was published. Both duties are unchanged, so the swap goes on."
NOT_DECIDED = "It was not approved and published before its first duty began."
NOT_READY = "No rota change was ready for approval before its first duty began."
STILL_WAITS = "Both people agreed. It waits for approval until its first duty begins."
ENDED_FOR_THE_OTHER = "This swap can't go ahead any more. Please ask your coordinator."
BEING_PREPARED = ("Something changed after this swap was sent, such as approved leave. Its rota change is being prepared again: "
                  "look again in a few minutes. If the swap no longer fits, it ends and both people are told.")
NOT_CHECKED = "The agreed swap could not be checked against the new version of the rota."
AUDIENCE_FAILED_TITLE = "Your open offer reached no colleagues"
AUDIENCE_FAILED_MESSAGE = ("Nobody can take it as it is. Open Requests to withdraw it, then offer the duty again or ask your "
                           "coordinator to find cover.")
_AUDIENCE_NOT_FREE = "Colleagues are not free at that time."
AUDIENCE_WORDS = {
    **dict.fromkeys((*PRIVATE_TIME_WORDS, COLLEAGUE_NOT_FREE), _AUDIENCE_NOT_FREE),
    "ALLOCATION_ORDER": "Taking this duty would fill a later place while an earlier place is open.",
    "ATTACHMENT_PAIRING": "Colleagues cannot take this duty while keeping trainee pairings.",
    "CALENDAR_CLOSED": "The clinic or location is closed for this duty.",
    "CALENDAR_DATE_SET_UNRESOLVED": "The opening dates for this duty need review.",
    "CALENDAR_TIME_UNRESOLVED": "The opening times for this duty need review.",
    "CALENDAR_UNKNOWN": "The opening calendar for this duty is unavailable.",
    "CAPABILITY_GAP": "Taking this duty would leave required skills uncovered.",
    "CAPACITY_OVERFLOW": "Taking this duty would use extra places.",
    "CATALOGUE_VALIDITY_CHANGED": "The setup for this duty has changed.",
    "CONFIGURED_DURATION_REQUIRED": "This duty must be booked for its full configured duration.",
    "CONSECUTIVE_DAYS": "Taking this duty would exceed the consecutive-day limit.",
    "CONSECUTIVE_WEEKENDS": "Taking this duty would exceed the consecutive-weekend limit.",
    "COVERAGE_GAP": "Taking this duty would leave required cover short.",
    "COVERAGE_TARGET": "Taking this duty would leave cover below its target.",
    "CUSTOM_FIELD_INVALID": "This duty has an invalid configured value.",
    "DISTINCT_PERSON_GAP": "Taking this duty would leave too few distinct qualified people.",
    "DUPLICATE_PARTICIPATION": "Colleagues cannot be counted twice on the same duty.",
    "DURATION_LIMIT": "This duty exceeds its configured duration limit.",
    "EXTERNAL_CLASSIFICATION_UNKNOWN": "External duties need classification before this transfer can be checked.",
    "EXTERNAL_LOCATION_UNKNOWN": "External duty locations need review before this transfer can be checked.",
    "EXTERNAL_ROTATION": _AUDIENCE_NOT_FREE,
    "EXTRA_COVER_NOT_OVERTIME": "This extra-cover duty requires overtime.",
    "FIXED_SESSION_UNITS_REQUIRED": "This duty needs a complete-assignment counting setup.",
    "FORBIDDEN_TRANSITION": "Taking this duty would create a forbidden next-day combination.",
    "FULL_ASSIGNMENT_REQUIRED": "Colleagues must be able to take the full duty.",
    "HANDOVER_AMBIGUOUS": "This handover needs one outgoing duty and one later incoming duty.",
    "HANDOVER_OVERLAP": "Taking this duty would leave too little time for a qualified handover.",
    "LEAD_GAP": "Taking this duty would leave its team-lead requirement unmet.",
    "LEAD_NOT_QUALIFIED": "The team-lead requirements for this duty are unmet.",
    "LEAD_TURNS_PREFERENCE": "Team lead turns could be shared more evenly.",
    "LOCATION_CLOSED": "The place for this duty is closed.",
    "LOCATION_INACTIVE": "The place for this duty is inactive at that time.",
    "LOCATION_TYPE": "This duty cannot use its configured place type.",
    "LOCATION_TYPE_INACTIVE": "The place type for this duty is inactive at that time.",
    "MAXIMUM_PARTICIPANTS": "Taking this duty would exceed the number of people allowed.",
    "MAX_DUTIES": "Taking this duty would exceed duty limits.",
    "MAX_HOURS": "Taking this duty would exceed working-hours limits.",
    "MIN_REST": "Taking this duty would leave too little rest between duties.",
    "NOT_ELIGIBLE": "Colleagues do not meet the eligibility requirements for the full duty.",
    "OPEN_EXTRA_COVER": "This duty still needs extra cover.",
    "OVERTIME_NOT_ALLOWED": "Colleagues need overtime permission for the full duty.",
    "PARTICIPATION_INVALID": "The planned attendance for this duty needs review.",
    "POOLED_RESOURCE_CAPACITY": "Taking this duty would exceed shared resource capacity.",
    "QUOTA_ABOVE_MAXIMUM": "Taking this duty would exceed duty quotas.",
    "QUOTA_ABOVE_TARGET": "Taking this duty would exceed quota targets.",
    "QUOTA_BELOW_MINIMUM": "Taking this duty would leave required quotas unmet.",
    "QUOTA_BELOW_TARGET": "Taking this duty would leave quota targets unmet.",
    "QUOTA_CONTEXT_MISSING": "The complete quota period is needed to check this transfer.",
    "QUOTA_PRESENCE_INVALID": "Attendance data needs review before quotas can be checked.",
    "QUOTA_PRORATION_UNRESOLVED": "The adjusted quotas for this duty need review.",
    "QUOTA_SCOPE_LIMIT": "This duty's quota scope is too large to check.",
    "QUOTA_TIME_AMBIGUOUS": "The quota period boundaries need review.",
    "REQUIREMENT_OUTSIDE_SHIFT": "A requirement for this duty falls outside its scheduled time.",
    "RESOURCE_CAPACITY": "There is too little space for concurrent duties at that time.",
    "RESOURCE_INACTIVE": "A resource required for this duty is inactive.",
    "RESOURCE_INTERVAL_OUTSIDE_SHIFT": "A resource is required outside this duty's scheduled time.",
    "RESOURCE_LOCATION": "A required resource cannot be used at this duty's location.",
    "RESOURCE_UNKNOWN": "A resource required for this duty is unavailable.",
    "ROTATION_LEAVE_NEEDS_APPROVAL": _AUDIENCE_NOT_FREE,
    "ROTATION_LEAVE_NOT_ALLOWED": _AUDIENCE_NOT_FREE,
    "RULE_EXCEPTION": "An approved exception applies to the duty check.",
    "SCOPED_COVERAGE_GAP": "Taking this duty would leave a required group without enough cover.",
    "SCOPED_PARTICIPANT_LIMIT": "Taking this duty would exceed a group staffing limit.",
    "SERVICE_INACTIVE": "A service for this duty is inactive at that time.",
    "SERVICE_REQUIRED": "This duty needs a service before it can be transferred.",
    "SHARED_DUTY_UNAPPROVED": "This duty is not configured for shared cover.",
    "SUPERVISION_GAP": "Taking this duty would leave too little qualified supervision.",
    "SUPERVISION_LEVEL": "Taking this duty would leave supervision unevenly distributed.",
    "SUPERVISION_PAIRING": "Taking this duty would leave required supervision pairings unmet.",
    "SUPERVISION_RANK": "Taking this duty would leave supervision rank requirements unmet.",
    "SUPERVISION_UNCONFIGURED": "Trainee supervision requirements need to be configured for this duty.",
    "SUPERVISOR_CAPACITY": "Taking this duty would exceed supervision capacity.",
    "SUPERVISOR_REQUIRED": "Duties need assigned supervisors before this limit can be checked.",
    "SUPERVISOR_SCOPED_CAPACITY": "Taking this duty would exceed supervision capacity for a group.",
    "SURPLUS_COVER": "Taking this duty would leave more cover than needed.",
    "SWAP_EXPIRY": "Consent would expire after a duty starts.",
    "SWAP_RETURN_REQUIRED": "Colleagues have no future duty to offer in return on this rota.",
    "TARGET_OVERRIDE_STALE": "A quota adjustment needs review before this duty can be transferred.",
    "TIME_OVERLAP": "Taking this duty would overlap other duties.",
    "TRAVEL_BUFFER": "Taking this duty would leave too little travel time.",
    "TYPE_INACTIVE": "This duty type is inactive at that time.",
    "TYPE_VERSION_CHANGED": "The duty type has changed and needs review.",
}
SAFE_AUDIENCE_REASONS = frozenset(AUDIENCE_WORDS.values()) | {NO_OTHER_STAFF, UNKNOWN_AUDIENCE_REASON}
# One source: a code the audience table words as "not free" is also neutral on a staff reader's row.
NOT_FREE_CODES = frozenset(code for code, words in AUDIENCE_WORDS.items() if words == _AUDIENCE_NOT_FREE)
OPTIONAL_NOTE_COMMANDS = {"swap.offer", "swap.accept", "swap.counteroffer", "swap.confirm", "swap.withdraw"}


def optional_swap_note(kind, reason):
    reason = reason.strip()
    return "" if kind == "swap.withdraw" and reason == "Routine update" else reason


def can_read_private_time(actor):
    # The pair that reads every swap in the department and a colleague's availability on their card.
    return actor is not None and actor.permits("coordinator", "approver")


def staff_refusal(value):
    """Project machine-generated refusal evidence without touching the stored event."""
    if isinstance(value, dict):
        if value.get("code") in NOT_FREE_CODES or value.get("error_code") in NOT_FREE_CODES:
            return {"code": COLLEAGUE_NOT_FREE, "message": COLLEAGUE_NOT_FREE_MESSAGE}
        return {key: staff_refusal(child) for key, child in value.items()}
    if isinstance(value, list):
        result = []
        for child in value:
            projected = staff_refusal(child)
            if not isinstance(projected, dict) or projected.get("code") != COLLEAGUE_NOT_FREE or projected not in result:
                result.append(projected)
        return result
    if isinstance(value, str):
        if value in NOT_FREE_CODES:
            return COLLEAGUE_NOT_FREE
        if value.startswith("The person taking ") and value.endswith(tuple(PRIVATE_TIME_WORDS.values())):
            return COLLEAGUE_NOT_FREE_MESSAGE
    return value


def eligibility_for_reader(actor, result):
    if result["eligible"] or can_read_private_time(actor):
        return result
    shown = staff_refusal(result)
    # The headline is the first finding's sentence, so it cannot say more than the row does.
    return {**shown, "message": shown["findings"][0]["message"]} if shown["findings"] else shown


def stored_audience_reason(message):
    if message is None:
        return None
    # Historical notices repeated the title before the explanation.
    reason = message.removeprefix(AUDIENCE_NOTICE_TITLE + ". ")
    return reason if reason in SAFE_AUDIENCE_REASONS else UNKNOWN_AUDIENCE_REASON


def read_swap_result(actor, result):
    """Apply current reader permissions to projections, including old command receipts."""
    if not can_read_private_time(actor):
        result = {**result, "prepare_refusal": staff_refusal(result.get("prepare_refusal")),
                  "publish_refusal": staff_refusal(result.get("publish_refusal"))}
    if "no_eligible_recipients_reason" in result:
        result = {**result, "no_eligible_recipients_reason": stored_audience_reason(result["no_eligible_recipients_reason"])}
    return result


def read_command_result(actor, result):
    return {key: read_swap_result(actor, value) if key in {"swap", "undone"} and isinstance(value, dict) else value
            for key, value in result.items()}


def staff_identity(db, identity_id, person_id, department_id, cache=None):
    """A live staff sign-in whose person is active today; each duty's own dates are judged by the validator."""
    if cache is None:
        rows = db.execute(select(m.Identity, m.Person, m.Department, m.Organisation)
            .join(m.Person, m.Person.id == m.Identity.person_id)
            .join(m.Department, m.Department.id == department_id)
            .join(m.Organisation, m.Organisation.id == m.Department.organisation_id)
            .where(m.Identity.id == identity_id, m.Person.id == person_id)).first()
        if rows is None:
            return False
        # Keep the role-calendar rows in the identity map until current_roles has evaluated them.
        identity, person, department, _organisation = rows
    else:
        identity = cache[m.Identity].get(identity_id)
        person = cache[m.Person].get(person_id)
        department = cache[m.Department][department_id]
    return bool(identity and not identity.disabled and identity.person_id == person_id
                and person and person.organisation_id == department.organisation_id
                and person_active_on(person.active, person.inactive_from,
                                     cache["today"] if cache is not None else _local_today(db, department_id))
                and "staff" in (cache["roles"].get(identity_id, ()) if cache is not None
                                else current_roles(db, identity_id, department_id)))


def own_person(db, actor):
    require_role(actor, "staff")
    require(actor.person_id is not None and staff_identity(db, actor.identity_id, actor.person_id, actor.department_id),
            "STAFF_BINDING_REQUIRED", "A current staff role and active person binding are required", 403)
    return actor.person_id


def available_staff(db, person_id, department_id):
    return any(staff_identity(db, identity_id, person_id, department_id) for identity_id in db.scalars(
        select(m.Identity.id).where(m.Identity.person_id == person_id, m.Identity.disabled.is_(False))))


def assignment(db, publication, assignment_id, person_id):
    participant = db.get(m.Assignment, assignment_id)
    shift = db.get(m.Shift, participant.shift_id) if participant else None
    require(participant is not None and shift is not None and shift.workspace_id == publication.workspace_id
            and participant.person_id == person_id,
            "SWAP_ASSIGNMENT_NOT_FOUND", "Choose your own assignment from this publication", 404)
    require(not shift.cancelled and not shift.locked, "SWAP_ASSIGNMENT_UNAVAILABLE", "Closed or locked sessions cannot be offered", 409)
    require(not inactive(frozen_series_states([record(shift)], publication)[0]),
            'SWAP_ASSIGNMENT_UNAVAILABLE', 'Closed sessions cannot be offered', 409)
    require(aware(participant.start) > m.now(), "SWAP_ALREADY_STARTED", "Only future assignments can be offered", 409)
    require(in_force(db, publication, shift), "SWAP_STALE", "A later rota replaced this duty's day; start from the current rota", 409)
    return participant, shift


def in_force(db, publication, row, zone=None):
    """The duty (a Shift or Assignment row) is still on the published rota: not on a day a later rota replaced."""
    from .schedule import in_force_shifts, zone_of
    return not publication.effective_until or bool(in_force_shifts(publication, [row], zone or zone_of(db, publication.department_id)))


def first_start(db, row, cache=None):
    return min(aware((cache[m.Assignment][a] if cache is not None else db.get(m.Assignment, a)).start)
               for a in (row.first_assignment_id, row.second_assignment_id) if a)


def first_start_clause():
    S, A = m.SwapRequest, m.Assignment
    return select(func.min(A.start)).where(or_(A.id == S.first_assignment_id, A.id == S.second_assignment_id)
                                           ).correlate(S).scalar_subquery()


def waits_clause():
    """Agreed swaps that wait for their approval past the offer's deadline. The agreement records it, so that one which had
    already expired when this began does not come back to life unseen (renew)."""
    S = m.SwapRequest
    return and_(S.status.in_(AGREED_STATES), _records_waiting(S.id).correlate(S).exists())


def _records_waiting(swap_id):
    E = m.SwapEvent
    return select(E.id).where(E.swap_id == swap_id, E.detail["waits_for_approval"].as_boolean().is_(True))


def waits(db, row, cache=None):
    if row.status not in AGREED_STATES:
        return False
    if cache is not None:
        return row.id in cache["waiting"]
    # A copy that is not saved yet (carry_on, undo) has no record of its own: what the swap it goes on from says, holds.
    return db.scalar(_records_waiting(row.id or row.reopened_from_id).limit(1)) is not None


def live_until(db, row, cache=None):
    """When a swap under way ends by time: the offer's own deadline is for the answers; once both people have agreed, it
    waits for its approval until the first of its duties begins."""
    return first_start(db, row, cache) if waits(db, row, cache) else aware(row.expires_at)


def live_until_clause():
    """live_until() for a query over swap requests."""
    return case((waits_clause(), first_start_clause()), else_=m.SwapRequest.expires_at)


def effective_status(db, row, cache=None):
    if row.status not in OPEN_STATES:
        return row.status
    # The deadline is never after a duty's start: before it, nothing else needs to be read.
    if aware(row.expires_at) <= m.now() and live_until(db, row, cache) <= m.now():
        return "expired"
    pub = cache[m.Publication][row.publication_id] if cache is not None else db.get(m.Publication, row.publication_id)
    if not is_current(db, pub):
        return "stale"
    if pub.effective_until and not all(in_force(db, pub, cache[m.Assignment].get(a) if cache is not None else db.get(m.Assignment, a),
                                              cache["zone"] if cache is not None else None)
                                       for a in (row.first_assignment_id, row.second_assignment_id) if a):
        return "stale"
    if not staff_identity(db, row.proposer_id, row.proposer_person_id, row.department_id, cache):
        return "access_revoked"
    if row.recipient_id and not staff_identity(db, row.recipient_id, row.recipient_person_id, row.department_id, cache):
        return "access_revoked"
    return row.status


def assert_live(db, row):
    state = effective_status(db, row)
    require(state in OPEN_STATES, "SWAP_" + state.upper(), "This consent is no longer actionable: " + state.replace("_", " "), 409)
    pub = db.get(m.Publication, row.publication_id)
    first, one = assignment(db, pub, row.first_assignment_id, row.proposer_person_id)
    require(aware(row.expires_at) <= aware(first.start), "SWAP_EXPIRY", "Consent cannot extend beyond the offered assignment")
    if row.second_assignment_id:
        second, two = assignment(db, pub, row.second_assignment_id, row.recipient_person_id)
        require(aware(row.expires_at) <= aware(second.start), "SWAP_EXPIRY", "Consent expires before either assignment begins")
        require(one.id != two.id, "INVALID_SWAP", "Select duties from two different sessions")
    return pub


def require_unique_offer(db, department_id, assignment_id, recipient_person_id, exclude_id=None):
    query = select(m.SwapRequest).where(
        m.SwapRequest.department_id == department_id, m.SwapRequest.first_assignment_id == assignment_id,
        m.SwapRequest.recipient_person_id == recipient_person_id,
        m.SwapRequest.status.in_(OPEN_STATES), live_until_clause() > m.now())
    if exclude_id:
        query = query.where(m.SwapRequest.id != exclude_id)
    require(not any(effective_status(db, row) in OPEN_STATES for row in db.scalars(query)),
            "SWAP_DUPLICATE", "This duty is already offered to this colleague", 409)


def require_offer_capacity(db, department_id, proposer_id):
    query = select(func.count()).select_from(m.SwapRequest).where(
        m.SwapRequest.department_id == department_id, m.SwapRequest.proposer_id == proposer_id,
        m.SwapRequest.status.in_(OPEN_STATES), live_until_clause() > m.now())
    require(db.scalar(query) < db.get(m.Department, department_id).swap_open_offer_cap,
            "SWAP_LIMIT", "Close existing invitations before opening more", 409)


def public_offer(actor, row):
    return (row.open_offer and not actor.permits("coordinator", "approver")
            and actor.person_id not in {row.proposer_person_id, row.recipient_person_id})


def unclaimed_open():
    row = m.SwapRequest
    return and_(row.open_offer.is_(True), row.recipient_person_id.is_(None),
                row.status == "offered", row.expires_at > m.now())


def get_scoped(db, actor, object_id, responding=False):
    row = scoped(db, m.SwapRequest, object_id, actor)
    if not actor.permits("coordinator", "approver"):
        own_person(db, actor)
    require(actor.permits("coordinator", "approver") or (actor.permits("staff")
            and (actor.person_id in {row.proposer_person_id, row.recipient_person_id}
                 # Replies validate the exact transfer below; racing replies get a revision conflict, never thread data.
                 or (responding and row.open_offer)
                 or row.id in visible_open_ids(db, actor, row.id))),
            "NOT_FOUND", "Swap request not found", 404)
    return row


def latest_thread_id(db, actor, object_id):
    """Resolve an old Requests link; callers still apply the current row's full visibility query.

    Command targets and receipts retain their original IDs. Every traversal step stays in this department.
    """
    S = m.SwapRequest
    thread = select(S.id).where(S.id == object_id, S.department_id == actor.department_id).cte(
        'swap_thread', recursive=True)
    child = aliased(S)
    thread = thread.union(select(child.id).join(thread, child.reopened_from_id == thread.c.id).where(
        child.department_id == actor.department_id))
    later = aliased(S)
    return db.scalar(select(thread.c.id).where(~select(later.id).where(
        later.reopened_from_id == thread.c.id, later.department_id == actor.department_id).exists()).limit(1))


def summary(publication, assignment_id, index=None):
    if not assignment_id:
        return None
    match = index.get(assignment_id) if index is not None else next(
        ((shift, p) for shift in publication.snapshot["shifts"] for p in shift["participants"] if p["id"] == assignment_id), None)
    if match is None:
        return None
    shift, participant = match
    return {"assignment_id": assignment_id, "person_id": participant["person_id"],
            "person": former_staff.of_publication(object_session(publication), publication).get(participant["person_id"])
                or publication.snapshot["people"].get(participant["person_id"], {}).get("display_name", "Someone"),
            "type": shift["type_snapshot"]["name"], "location": publication.snapshot["locations"][shift["location_id"]]["name"],
            "start": participant["start"], "end": participant["end"],
            "participation": participant["participation"], "overtime": participant["overtime"],
            "segments": participant.get("segments", []),
            "publication_id": publication.id, "publication_sequence": publication.sequence}


def _viewer_swap_target(actor, item):
    """Return (received_duty, excluded_assignment_id) for the viewing staff member, never for colleagues."""
    if actor is None or not actor.person_id or not actor.permits("staff"):
        return None
    if item.get("effective_status") not in OPEN_STATES:
        return None
    viewer_id = actor.person_id
    proposer_id = item.get("proposer_person_id")
    recipient_id = item.get("recipient_person_id")
    if viewer_id != proposer_id and (
        recipient_id == viewer_id
        or (item.get("open_offer") and recipient_id is None and item.get("effective_status") == "offered")
    ):
        received = item.get("offered_assignment")
        if received and received.get("start") and received.get("end"):
            return received, item.get("second_assignment_id")
        return None
    if viewer_id == proposer_id:
        received = item.get("counteroffered_assignment")
        if received and received.get("start") and received.get("end"):
            return received, item.get("first_assignment_id")
    return None


def attach_viewer_turnarounds(db, actor, items, *, zone=None):
    """Compute exact rest gaps and resulting streak strictly from the viewing staff member's own duties."""
    targets = []
    for item in items:
        target = _viewer_swap_target(actor, item)
        if target is not None:
            targets.append((item, target[0], target[1]))
    if not targets:
        return
    from .person_workload import (
        TURNAROUND_CONTEXT_DAYS, department_min_rest_hours, own_published_duties,
        tight_turnaround_threshold, turnaround_for_candidate,
    )
    zone = zone or db.get(m.Organisation, actor.organisation_id).timezone
    tz = ZoneInfo(zone)
    starts = [aware(duty["start"]).astimezone(tz).date() for _, duty, _ in targets]
    ends = [aware(duty["end"]).astimezone(tz).date() for _, duty, _ in targets]
    pad = timedelta(days=TURNAROUND_CONTEXT_DAYS)
    lo = min(starts) - pad if min(starts) > date.min + pad else date.min
    hi = max(ends) + pad + timedelta(days=1) if max(ends) < date.max - pad - timedelta(days=1) else date.max
    own_duties = own_published_duties(db, actor.department_id, actor.person_id, lo, hi, zone)
    threshold = tight_turnaround_threshold(department_min_rest_hours(db, actor.department_id))
    for item, received, excluded_id in targets:
        exclude = (excluded_id,) if excluded_id else ()
        item["viewer_turnaround"] = turnaround_for_candidate(
            own_duties, zone, received["start"], received["end"],
            exclude_ids=exclude, tight_threshold_hours=threshold,
        )


def projection(db, row, cache=None, actor=None):
    publication = cache[m.Publication][row.publication_id] if cache is not None else db.get(m.Publication, row.publication_id)
    person = lambda pid: cache[m.Person][pid] if cache is not None else db.get(m.Person, pid)
    index = cache["assignments"][row.publication_id] if cache is not None else None
    audience = cache["audience_states"] if cache is not None else audience_states(db, [row])
    refusal = None
    if row.status == "accepted" and row.workspace_id is None:
        refusal = cache["prepare_refusals"].get(row.id) if cache is not None else db.scalar(
            select(m.SwapEvent).where(m.SwapEvent.swap_id == row.id, m.SwapEvent.action == "prepare_refused")
            .order_by(m.SwapEvent.created_at.desc(), m.SwapEvent.seq.desc()).limit(1))
    publish_refusal = None
    if row.workspace_id is not None and row.status != "published":
        publish_refusal = cache["publish_refusals"].get(row.id) if cache is not None else db.scalar(
            select(m.SwapEvent).where(m.SwapEvent.swap_id == row.id, m.SwapEvent.action == "publish_refused")
            .order_by(m.SwapEvent.created_at.desc(), m.SwapEvent.seq.desc()).limit(1))
    audience_facts = audience.get(row.id, {"audience_pending": False, "audience_failed": False})
    delivery_status = ('audience_pending' if audience_facts.get('audience_pending') else
                       'audience_failed' if audience_facts.get('audience_failed') else
                       'no_recipients' if audience_facts.get('no_eligible_recipients') else
                       'notified')
    result = {**record(row, exclude=("expected_content_hash",)), "effective_status": effective_status(db, row, cache),
            "prepare_refusal": refusal.detail if refusal else None,
            "publish_refusal": publish_refusal.detail if publish_refusal else None,
            **audience_facts, "delivery_status": delivery_status,
            "proposer_name": person(row.proposer_person_id).display_name,
            "recipient_name": person(row.recipient_person_id).display_name if row.recipient_person_id else None,
            "offered_assignment": summary(publication, row.first_assignment_id, index),
            "counteroffered_assignment": summary(publication, row.second_assignment_id, index)}
    if actor is not None:
        result = read_swap_result(actor, result)
    if actor is not None and public_offer(actor, row):
        projected = {**{key: result[key] for key in ("id", "revision", "kind", "open_offer", "status", "effective_status",
            "expires_at", "created_at", "publication_id", "proposer_person_id", "proposer_name", "offered_assignment")},
            "audience_pending": result.get("audience_pending", False), "audience_count": result.get("audience_count"),
            "no_eligible_recipients": result.get("no_eligible_recipients", False),
            "no_eligible_recipients_reason": result.get("no_eligible_recipients_reason"),
            "delivery_status": result.get("delivery_status"),
            "recipient_person_id": None, "recipient_name": None, "second_assignment_id": None, "counteroffered_assignment": None}
        if cache is None:
            attach_viewer_turnarounds(db, actor, [projected])
        return projected
    if actor is not None and cache is None:
        attach_viewer_turnarounds(db, actor, [result])
    return result


def events_for(db, actor, row, thread=False):
    """Consent history belongs to its participants, including when Undo leads to a different recipient."""
    if public_offer(actor, row):
        return []
    reviewer = actor.permits("coordinator", "approver")
    involved = lambda item: reviewer or actor.person_id in {item.proposer_person_id, item.recipient_person_id}
    rows, at = {}, row
    while at is not None:
        if involved(at):
            rows[at.id] = at
        at = db.get(m.SwapRequest, at.reopened_from_id) if thread and at.reopened_from_id else None
    events = db.scalars(select(m.SwapEvent).where(m.SwapEvent.swap_id.in_(rows))
                       .order_by(m.SwapEvent.created_at, m.SwapEvent.seq))
    result = [record(event) for event in events if event.action != "reopened" or not rows[event.swap_id].reopened_from_id
              or involved(db.get(m.SwapRequest, rows[event.swap_id].reopened_from_id))]
    for event in result:
        if event["action"] == "ended":
            event["reason"] = reason_for(event["reason"], event["detail"], actor.person_id, reviewer)
            event["detail"] = None  # it says whom the reason is about
    if not can_read_private_time(actor):
        for event in result:
            if event["action"] in {"prepare_refused", "publish_refused"}:
                event["detail"] = staff_refusal(event["detail"])
                event["reason"] = staff_refusal(event["reason"])
    return result


def list_cache(db, actor, rows, summaries=True):
    """The same projections and live-consent checks as commands, with bounded reads for a whole list page."""
    ids = {m.Person: {pid for r in rows for pid in (r.proposer_person_id, r.recipient_person_id) if pid},
           m.Identity: {pid for r in rows for pid in (r.proposer_id, r.recipient_id) if pid},
           m.Publication: {r.publication_id for r in rows},
           m.Assignment: {aid for r in rows for aid in (r.first_assignment_id, r.second_assignment_id) if aid}}
    unread = [defer(m.Publication.validation), *([] if summaries else [defer(m.Publication.snapshot)])]
    cache = {model: {row.id: row for row in db.scalars(select(model).where(model.id.in_(keys)).options(
                *(unread if model is m.Publication else [])))}
             for model, keys in ids.items()}
    # Loads the rotas' archive state once for is_current, instead of once per row.
    cache[m.Workspace] = {row.id: row for row in db.scalars(select(m.Workspace).where(m.Workspace.id.in_(
        {pub.workspace_id for pub in cache[m.Publication].values()})).options(load_only(m.Workspace.archived_at)))}
    department = db.get(m.Department, actor.department_id)
    cache[m.Department] = {department.id: department}
    cache["zone"] = db.get(m.Organisation, actor.organisation_id).timezone
    cache["roles"] = department_roles(db, actor.department_id)
    cache["today"] = _local_today(db, actor.department_id)
    cache["waiting"] = set(db.scalars(select(m.SwapRequest.id).where(m.SwapRequest.id.in_([r.id for r in rows]), waits_clause())))
    cache["prepare_refusals"] = {event.swap_id: event for event in db.scalars(select(m.SwapEvent).where(
        m.SwapEvent.swap_id.in_([r.id for r in rows if r.status == "accepted" and r.workspace_id is None]),
        m.SwapEvent.action == "prepare_refused").order_by(m.SwapEvent.created_at, m.SwapEvent.seq))}
    cache["publish_refusals"] = {event.swap_id: event for event in db.scalars(select(m.SwapEvent).where(
        m.SwapEvent.swap_id.in_([r.id for r in rows if r.workspace_id is not None and r.status != "published"]),
        m.SwapEvent.action == "publish_refused").order_by(m.SwapEvent.created_at, m.SwapEvent.seq))}
    if summaries:
        cache["audience_states"] = audience_states(db, rows)
        cache["assignments"] = {pub.id: {p["id"]: (shift, p) for shift in pub.snapshot["shifts"] for p in shift["participants"]}
                                for pub in cache[m.Publication].values()}
    return cache


def rule_neighbours(data, shifts, changed, people, rules):
    """Keep the work influenced by a changed duty in scope for rest and next-day rules."""
    neighbours = set()
    zone = data["organisation"]["timezone"]
    rest = [p for p in rules if p["definition"]["rule"]["kind"] == "min_rest" and p["status"] == "active"]
    transitions = any(p["definition"]["rule"]["kind"] == "forbidden_transition" and p["status"] == "active" for p in rules)
    run_rest = any(p["definition"]["rule"]["kind"] == REST and p["status"] == "active" for p in rules)
    if not rest and not transitions and not run_rest:
        return neighbours
    changed_days = {participation_start_day(p, zone) for s in shifts if s["id"] in changed
                    for p in s["participants"] if p["person_id"] in people} if run_rest else set()
    run_ends = changed_days | {day - ONE_DAY for day in changed_days}
    for pid in people:
        duties = [(shift, p, aware(p["start"]), aware(p["end"])) for shift in shifts if not shift["cancelled"]
                  for p in shift["participants"] if p["person_id"] == pid]
        for policy in rest:
            selected, _ = workload_selected(data, policy, pid, duties)
            for previous, current in workload_predecessors(selected):
                if previous[0]["id"] in changed or current[0]["id"] in changed:
                    neighbours.update((previous[0]["id"], current[0]["id"]))
        if run_ends:
            # Removing the continuation or final duty can bring forward the end of the run.
            neighbours.update(s["id"] for s, p, _, _ in duties if participation_start_day(p, zone) in run_ends)
        if transitions:
            days = {participation_start_day(p, zone) for s, p, _, _ in duties if s["id"] in changed}
            neighbours.update(s["id"] for s, p, _, _ in duties
                              if any(abs((participation_start_day(p, zone) - day).days) <= 1 for day in days))
    return neighbours


class Eligibility:
    """One current, in-memory amendment context per lookup; trials use the shared incremental validator."""

    def __init__(self, db, publication, *, audience=False):
        from .rota_adjustments import inherited_adjustments
        from .schedule import in_force_snapshot
        # Judged with what was approved for this rota, as every other change to it.
        preview = m.Workspace(id=m.uid(), department_id=publication.department_id, status="draft",
            starts_on=publication.starts_on, ends_on=publication.ends_on, base_publication_id=publication.id,
            revision=1, content_revision=1, rule_adjustments=inherited_adjustments(publication, 'rule_adjustments'),
            target_overrides=inherited_adjustments(publication, 'target_overrides'))
        # Quotas count these copied duties as the candidate amendment's own work.
        own = [{**shift, 'workspace_id': preview.id} for shift in in_force_snapshot(db, publication)["shifts"]]
        self.data = domain_snapshot(db, preview, own_shifts=own, include_fairness=False)
        from packages.domain.conditions import active_rules
        if any(p['status'] == 'active'
               and p['definition'].get('severity') == 'mandatory'
               and p['definition']['rule'].get('kind') == 'balance_goal'
               and p['definition']['rule'].get('distribution') == 'share'
               and p['definition']['rule'].get('share_bound') == 'maximum'
               and p['definition']['rule'].get('period') != 'rota'
               for p in active_rules(self.data['policies'], context=self.data)):
            self.data = domain_snapshot(db, preview, own_shifts=own, include_fairness=True)
        original_focus = self.data['focus_ids']
        from .published_changes import validation_scope
        validation_scope(db, preview, self.data, own=own)
        self.data['focus_ids'] = original_focus
        self.data.pop("_published_session_checks", None)
        self.data.pop("person_rule_subjects", None)
        self.data.pop("quota_subjects", None)
        from packages.domain.recurrence import fixed_schedule_people
        fixed_people = fixed_schedule_people(self.data)
        from .staffing import people_index
        self.index = people_index(self.data)
        self.audience = audience
        self.data = {**self.index['fast'], '_person_dates_cache': self.index['dates'], '_assignment_presence_cache': {},
                     '_fixed_schedule_people': fixed_people}
        self.supervision_qualification = {**self.data, '_supervision_commitments': {}}
        from packages.domain.quotas import applicable_policies
        self.data['_quota_policies'] = applicable_policies(self.data)
        self.focus = set(self.data['focus_ids'])
        self.data['_balance_focus'] = self.focus
        self.shifts = {shift["id"]: shift for shift in self.index["live"]}
        self.assignments = {p["id"]: (shift, p) for shift in self.index["live"] for p in shift["participants"]}
        self.spans = self.index["times"]
        # Swaps never change session envelopes or locations; prepare their shared location/time index once.
        self.data['_resource_shifts'] = self.index['live']
        if self.shifts:
            first = next(iter(self.shifts.values()))
            resource_sessions(self.data, self.index['live'], first['location_id'], *self.spans[first['id']])
        self.by_span = {}
        for sid, span in self.spans.items():
            self.by_span.setdefault(span, set()).add(sid)
        self.by_person = {pid: {s["id"] for s, _, _, _ in duties} for pid, duties in self.index["duties"].items()}
        self.near = {}
        self.row_contexts = {}
        # Unchanged peers' session checks, shared by trials with the same people and focus (see `pair`).
        self.peer_checks = {}

    def pair(self, first_id, second_id, expires_at=None, recipient_id=None, *, public_only=False):
        self.offered_blocked = False  # early refusals (e.g. expiry) never evaluate the offered duty
        one, first = self.assignments[first_id]
        two, second = self.assignments[second_id] if second_id else (None, None)
        if second is not None and expires_at is not None and aware(expires_at) > aware(second["start"]):
            message = "The proposed expiry must precede both assignments"
            return s.SwapEligibility(eligible=False, message=message,
                findings=[{"code": "SWAP_EXPIRY", "message": message}]).model_dump()
        recipient_id = second["person_id"] if second is not None else recipient_id
        people = {first["person_id"], recipient_id}
        replacements = {first_id: recipient_id}
        changed = {one["id"]}
        if second is not None:
            replacements[second_id] = first["person_id"]
            changed.add(two["id"])
        # Peers remain visible to pooled cover/limits; only the exchanged sessions change their participants.
        def touching(ids):
            spans = {self.spans[sid] for sid in ids}
            for span in spans - self.near.keys():
                self.near[span] = {sid for other, keys in self.by_span.items() if overlaps(*span, *other) for sid in keys}
            return set().union(*(self.near[span] for span in spans))
        adjacent = touching(changed) & self.focus
        touched = (changed & self.focus) if self.audience else adjacent
        # Keep whole person histories and every overlapping peer needed by cover/supervision/session checks.
        context = set().union(*(self.by_person.get(pid, set()) for pid in people))
        context.update(touching(adjacent))
        shifts = []
        for sid in sorted(context):
            shift = self.shifts[sid]
            if sid in changed:
                original = shift["participants"]
                candidate = {**shift, "participants": replaced_participants(
                    original, replacements, redirect_supervision=False)}
                definition = effective_type_definition(self.data, candidate)

                def qualified_link(participant, old_person, new_person):
                    trainees = [p for p in original if p.get('supervisor_person_id') == old_person]
                    if not trainees or not definition.get('supervision'):
                        return True
                    incoming = next(p for p in candidate['participants'] if p['id'] == participant['id'])
                    return all(qualified_supervisor(self.supervision_qualification, candidate, incoming, a, b,
                                                     definition=definition)
                               for trainee in trainees for lo, hi in presence_intervals(trainee)
                               for a, b in authority_intervals(self.data, lo, hi))

                shift = {**shift, "participants": replaced_participants(
                    original, replacements, redirect_supervision=qualified_link)}
            shifts.append(shift)
        # Patch the department's reservation index for the exchanged duties only. The context holds every duty that
        # overlaps a checked session, so the other reservations a supervisor check reads are the same.
        from .staffing import _trial_supervision_commitments
        commitments = self.data['_supervision_commitments']
        for shift in shifts:
            if shift['id'] in changed:
                commitments = _trial_supervision_commitments({'_supervision_commitments': commitments},
                                                             self.shifts[shift['id']], shift['participants'])
        neighbours = rule_neighbours(self.data, shifts, changed, people, self.index["fast"]["policies"]) & self.focus
        zone = ZoneInfo(self.data["organisation"]["timezone"])
        focus = touched | neighbours
        present = frozenset(people | {p["person_id"] for shift in shifts for p in shift["participants"]})
        if present not in self.row_contexts:
            rows = {name: [r for pid in sorted(present) for r in by_person.get(pid, ())]
                    for name, by_person in self.index["rows_of"].items() if name in self.data}
            # Coverage windows split at these people's dated memberships and authority: prepare them once.
            self.row_contexts[present] = {**rows, '_trial_boundary_inputs': coverage_boundary_inputs({**self.data, **rows})}
        trial = {**self.data, "shifts": shifts, "focus_ids": sorted(focus),
            '_staffing_selection_source': self.index['fast'], '_participation_cache': {}, '_series_candidate_cache': {},
            '_categories_cache': {}, '_capabilities_cache': {},
            '_supervision_commitments': commitments, '_reuse_supervision_commitments': True,
            "_partial": {"shifts": touched, "people": people, "include_resources": True, 'reuse_sessions': True,
                         **({'coverage_focus': touched} if self.audience else {})}, "quota_subjects": people,
            **self.row_contexts[present],
            "quota_dates": (min(self.spans[s][0] for s in changed).astimezone(zone).date().isoformat(),
                            max(self.spans[s][1] for s in changed).astimezone(zone).date().isoformat())}
        # Colleagues' return duties often share one time, so every trial re-checks the same peers. A session's checks
        # are reused only while its object, participants, supervisor commitments and concurrent leads match. The peer
        # check below also reuses this trial's exchanged duties: their checks read focus only for their own duty, and
        # for a capacity error, which stops the trial here.
        peers = frozenset(adjacent | neighbours)
        checks = self.peer_checks.setdefault((present, peers), {})
        result = evaluate(trial, explain_findings=False, session_cache=checks)
        # Keep existing adjacent-session blockers, but only inspect those peers when the swap itself can pass.
        if adjacent - touched and not any(f['severity'] == 'error' for f in result['session_findings'] + result['person_findings']):
            result = evaluate({**trial, 'focus_ids': sorted(peers),
                '_partial': {'shifts': adjacent, 'people': people, 'include_resources': True, 'reuse_sessions': True}},
                explain_findings=False, session_cache=checks)
        # Staff receive the validator's messages, never private input rows or unrelated duty/person identifiers.
        errors = [f for f in result["session_findings"] + result["person_findings"] if f["severity"] == "error"]
        # The recipient cannot take the offered duty whatever they give back (see `recipient`).
        self.offered_blocked = any(f["code"] in RECIPIENT_DUTY_CODES and f.get("shift_id") == one["id"]
                                   and f.get("person_id") == recipient_id for f in errors)
        findings = [({"code": f["code"], "message": self.explain(f, {one["id"]} if public_only else changed)}, f.get("person_id"))
                    for f in staff_overlap_labels(errors)]
        self.concerned = findings  # each with the person it is about, who is never part of the answer
        findings = list({(f["code"], f["message"]): f for f, _ in findings}.values())  # Two gaps can read the same.
        return s.SwapEligibility(eligible=not findings, message=findings[0]["message"] if findings else None,
                                 findings=findings).model_dump()

    def explain(self, finding, public_ids):
        """Name only the offered duty or duties explicitly selected by the participants."""
        pid, sid = finding.get('person_id'), finding.get('shift_id')
        shift = self.shifts.get(sid) if sid in public_ids else None
        typ = shift['type_snapshot']['name'] if shift else 'a duty in this swap'
        if finding['code'] == 'NOT_ELIGIBLE':
            from packages.domain.validation import effective_type_definition, qualification_failures
            failures = qualification_failures(self.data, pid, shift, effective_type_definition(self.data, shift),
                aware(finding.get('start') or shift['start']), aware(finding.get('end') or shift['end'])) if shift else []
            clinic = next((self.data['services'][f['service_id']]['name'] for f in failures if f['code'] == 'ELIGIBILITY_MISSING'), typ)
            return f'The person taking this duty is not eligible for {clinic} for the full duty.'
        if finding['code'] in PRIVATE_TIME_WORDS:
            return f"The person taking {typ} {PRIVATE_TIME_WORDS[finding['code']]}"
        if finding['code'] == 'TIME_OVERLAP':
            start = (finding.get('start') or shift.get('start')) if shift else None
            when = aware(start).astimezone(ZoneInfo(self.data['organisation']['timezone'])).strftime('%a %d %b %H:%M') if start else ''
            return f'A person in this swap already has another duty {when}. Offer the overlapping duty in return or choose a different duty.'
        reasons = {
            'MIN_REST': 'This swap leaves too little rest between duties.',
            DUTY_RUN_CODES[REST]: 'This swap leaves too little rest after a run of duties.',
            DUTY_RUN_CODES[CAP]: 'This swap would exceed the limit on consecutive duty days.',
            'FORBIDDEN_TRANSITION': 'These duties cannot be worked on consecutive days.',
            'QUOTA_ABOVE_MAXIMUM': 'This swap would exceed a person’s duty limit.',
            'BALANCE_GOAL': 'This swap would exceed a person’s maximum duty share.',
            'MAX_DUTIES': 'This swap would exceed a person’s duty limit.',
            'QUOTA_BELOW_MINIMUM': 'This swap would leave a person below their required duty count.',
            'CAPABILITY_GAP': 'This swap would leave a duty without the required skills.',
            'SUPERVISION_PAIRING': 'This swap would leave a duty without the required supervision.',
            'RESOURCE_CAPACITY': 'Too many people would work at the same place at that time.',
            'CALENDAR_CLOSED': 'The clinic or location is closed for this duty.',
        }
        return reasons.get(finding['code'], 'This swap fails a required scheduling check. Ask the coordinator to arrange cover.')

    def recipient(self, first_id, person_id, expires_at=None, kind="exchange"):
        if kind == "give":
            return self.pair(first_id, None, expires_at, recipient_id=person_id, public_only=True)
        one, _ = self.assignments[first_id]
        failures = []
        for shift_id in sorted(self.by_person.get(person_id, set()) & self.focus):
            shift = self.shifts[shift_id]
            if shift_id == one["id"] or inactive(shift) or shift["locked"]:
                continue
            for p in shift["participants"]:
                if p["person_id"] == person_id and aware(p["start"]) > m.now():
                    result = self.pair(first_id, p["id"], expires_at, public_only=True)
                    if result["eligible"]:
                        return result
                    failures.extend(result["findings"])
                    if self.offered_blocked:
                        # One trial per such colleague instead of one per return duty they hold.
                        return s.SwapEligibility(eligible=False, message=result["message"],
                                                 findings=result["findings"]).model_dump()
        if not failures:
            failures = [{"code": "SWAP_RETURN_REQUIRED", "message": "This colleague has no future duty available to offer in return on this rota."}]
        findings = list({(f["code"], f["message"]): f for f in failures}.values())
        return s.SwapEligibility(eligible=False, message=findings[0]["message"], findings=findings).model_dump()


def require_eligible(actor, result):
    if not result["eligible"]:
        shown = eligibility_for_reader(actor, result)
        raise Problem(422, "SWAP_INELIGIBLE", shown["message"] or "This swap fails mandatory validation",
                      {"findings": shown["findings"]})


def nobody_reason(failures):
    """Use the commonest audience explanation, with no text from individual findings."""
    reasons = Counter(AUDIENCE_WORDS.get(f["code"], UNKNOWN_AUDIENCE_REASON) for f in failures)
    return max(reasons, key=lambda reason: (reasons[reason], reason)) if reasons else NO_OTHER_STAFF


def eligible_staff(db, publication, assignment_id, expires_at, kind, *, failures=None, stop_after_first=False):
    """Freeze the invitation audience once, sharing one validator context across all current staff."""
    department = db.get(m.Department, publication.department_id)
    roles, today = department_roles(db, department.id), _local_today(db, department.id)
    pairs = list(db.execute(select(m.Identity, m.Person).join(m.Person, m.Person.id == m.Identity.person_id).where(
        m.Identity.id.in_([iid for iid, names in roles.items() if "staff" in names]),
        m.Identity.disabled.is_(False), active_people_on(today),
        m.Person.organisation_id == department.organisation_id)))
    cache = {m.Department: {department.id: department}, m.Identity: {i.id: i for i, _ in pairs},
             m.Person: {p.id: p for _, p in pairs}, "roles": roles, "today": today}
    proposer = db.get(m.Assignment, assignment_id).person_id
    people = {p.id for i, p in pairs if p.id != proposer and staff_identity(db, i.id, p.id, department.id, cache)}
    if not people:
        return set()
    preview = Eligibility(db, publication, audience=True)
    eligible = set()
    for pid in sorted(people):
        result = preview.recipient(assignment_id, pid, expires_at, kind)
        if result['eligible']:
            eligible.add(pid)
            if stop_after_first:
                break
        elif failures is not None:
            failures.extend(staff_refusal(result['findings']))
    return eligible


def audience_states(db, rows):
    keys = [f"swap:{r.id}:1:{'reopened' if r.reopened_from_id else 'offered'}" for r in rows
            if r.open_offer and r.status == "offered" and r.recipient_person_id is None and aware(r.expires_at) > m.now()]
    return {payload["swap_id"]: {"audience_pending": bool(payload.get("audience_pending")),
                                 "audience_failed": bool(payload.get("audience_failed")),
                                 "audience_count": payload.get("audience_count"),
                                 'no_eligible_recipients_reason': stored_audience_reason(payload.get('no_eligible_recipients_reason')),
                                 "no_eligible_recipients": payload.get("audience_count") == 0 and not payload.get("audience_pending") and not payload.get("audience_failed")}
            for payload in db.scalars(select(m.Outbox.payload).where(m.Outbox.event_key.in_(keys)))} if keys else {}


def open_stamp(db, department_id):
    """The open offers, each with the notice that audience_states() reads: one that expires leaves without a write."""
    S, O = m.SwapRequest, m.Outbox
    key = 'swap:' + S.id + ':1:' + case((S.reopened_from_id.is_not(None), 'reopened'), else_='offered')
    # Looked up by its unique key: a join would read the whole outbox.
    notice = select(O.revision).where(O.event_key == key).scalar_subquery()
    version = cast(S.revision, Text) + '|' + func.coalesce(cast(notice, Text), '')
    return row_revision_stamp(db, select(S.id, version.label('revision')).where(
        S.department_id == department_id, S.status.in_(OPEN_STATES), live_until_clause() > m.now()))


def earlier_forms(db, row):
    """Every earlier form of a swap, newest first, back to its beginning: through publications and Undo alike."""
    while row.reopened_from_id:
        row = db.get(m.SwapRequest, row.reopened_from_id)
        yield row


def continued_offers(db, row):
    """The earlier forms of an open offer that publications carried on, newest first. An Undo keeps the publication and
    starts anew, as its colleagues heard in between that the offer was taken; one that came before anybody heard does not."""
    while row.reopened_from_id:
        earlier = db.get(m.SwapRequest, row.reopened_from_id)
        # On the same version without an Undo: its change was made anew (prepare_again).
        if earlier.publication_id == row.publication_id and db.scalar(select(m.SwapEvent.id).where(
                m.SwapEvent.swap_id == earlier.id, m.SwapEvent.action == "undo").limit(1)) and not db.scalar(select(m.Outbox.id).where(
                m.Outbox.state == "superseded",
                m.Outbox.event_key.in_([f"swap:{earlier.id}:2:{step}" for step in ("accept", "counteroffer", "withdraw", "reject")]))):
            return
        yield earlier
        row = earlier


def offer_notice(db, row):
    return db.scalar(select(m.Outbox).where(m.Outbox.event_key ==
                                            f"swap:{row.id}:1:{'reopened' if row.reopened_from_id else 'offered'}"))


def told_before(db, row):
    """Who knows of this same offer from before a publication carried it on: by its notice, or as the one who reopened it."""
    told = set()
    for earlier in continued_offers(db, row):
        notice = offer_notice(db, earlier)
        if notice is None or notice.state in {"superseded", "failed"}:
            continue
        told.update(notice.payload["person_ids"])
        if earlier.reopened_from_id:
            told.add(db.scalar(select(m.Identity.person_id).where(m.Identity.id == notice.payload.get("actor_id"))))
    return told


def tell_owner(db, row, outcome, *, reason=None):
    """One notice that nobody can take the offer now, not again while each publication ends the same way."""
    for earlier in continued_offers(db, row):
        notice = offer_notice(db, earlier)
        state = notice.payload if notice is not None else {}
        same = (state.get("audience_failed") if outcome == "audience_failed" else
                not state.get("audience_failed") and not state.get("audience_pending") and state.get("audience_count") == 0)
        if not same:
            break
        if db.scalar(select(m.Outbox.id).where(m.Outbox.event_key == f"swap:{earlier.id}:1:{outcome}")):
            return
    outbox(db, system_actor(db, row.department_id), f"swap:{row.id}:{row.revision}:{outcome}", "swap",
           {"swap_id": row.id, "person_ids": [row.proposer_person_id], "notice": outcome,
            "no_eligible_recipients_reason": reason})


def _refused_automation(columns, paused):
    """Open offers without colleagues only because their department's automation was refused as a disabled sign-in.
    One found dead once (resume_audience) is not among them again. A paused organisation's wait until it goes on."""
    S, J, I, D = m.SwapRequest, m.Job, m.Identity, m.Department
    return (select(*columns).select_from(S).join(D, D.id == S.department_id)
        .join(m.Outbox, m.Outbox.event_key == 'swap:' + S.id + ':1:reopened')
        .join(I, and_(I.issuer == SWAP_AUTOMATION_ISSUER, I.subject == S.department_id))
        .join(J, and_(J.department_id == S.department_id, J.requested_by == I.id, J.kind == "swap_audience",
                      J.status == "failed", J.error_code == "ACCESS_REVOKED",
                      J.input_snapshot["swap_id"].as_string() == S.id))
        .where(unclaimed_open(), not_paused(S.department_id), S.id.not_in(paused), m.Outbox.payload["audience_failed"].as_boolean().is_(True),
               m.Outbox.payload["audience_settled"].as_boolean().is_not(True)))


def organisations_with_refused_automation(db, *, paused=()):
    """Which organisations have such an offer: their ids and nothing of an offer, so the others cost no question."""
    return list(db.scalars(_refused_automation([m.Department.organisation_id], paused).distinct()
                           .order_by(m.Department.organisation_id)))


def refused_automation(db, organisation_id, limit, *, paused=()):
    """One organisation's offers to take up again, each with its job. The condition names the organisation: naming it for
    the transaction alone narrows nothing in tables without row security."""
    S = m.SwapRequest
    return db.execute(_refused_automation([S.id, m.Job.id], paused).where(m.Department.organisation_id == organisation_id)
                      .order_by(S.expires_at, S.id).limit(limit)).all()


def resume_audience(db, swap_id, job_id):
    """Queue the refused search again, on the same job and notice, while the offer can still be taken.

    One that cannot (its owner left, the duty changed or closed, a later rota) is settled and keeps no place among those
    still to be taken up. Its owner hears it once, while the duty is still ahead and unless an earlier notice said so.

    It trusts neither id: job and notice must be this offer's own, in the organisation this transaction names."""
    job, row = db.get(m.Job, job_id, with_for_update=True), db.get(m.SwapRequest, swap_id)
    notice = offer_notice(db, row) if row is not None else None
    department = db.get(m.Department, row.department_id) if row is not None else None
    if (job is None or notice is None or department is None or job.kind != "swap_audience" or (job.input_snapshot or {}).get("swap_id") != row.id
            or not row.department_id == job.department_id == notice.department_id
            or db.info.get("rota_organisation_id") != department.organisation_id):
        return False
    if (job.status != "failed" or not notice.payload.get("audience_failed") or notice.payload.get("audience_settled")
            or row.status != "offered" or row.recipient_person_id is not None or aware(row.expires_at) <= m.now()):
        return False
    if not audience_live(db, row):
        notice.payload = {**notice.payload, "audience_settled": True}
        duty = db.get(m.Assignment, row.first_assignment_id)
        told = db.scalar(select(m.Outbox.id).where(m.Outbox.event_key.in_(
            [f"swap:{row.id}:{row.revision}:{said}" for said in ("audience_failed", "no_recipients", "rota_changed")])).limit(1))
        if duty is not None and aware(duty.start) > m.now() and told is None:
            tell_owner(db, row, "audience_failed")
        return False
    notice.payload = {**notice.payload, "audience_pending": True, "audience_failed": False}
    notice.state = "queued"
    notice.revision += 1
    job.status, job.error_code, job.completed_at, job.result = "queued", None, None, None
    job.revision += 1
    return True


def successor(row, publication, same):
    """The same swap on a new version of the rota, with every consent given so far. A change in review is prepared anew."""
    return m.SwapRequest(kind=row.kind, open_offer=row.open_offer, department_id=row.department_id,
        publication_id=publication.id, proposer_id=row.proposer_id, proposer_person_id=row.proposer_person_id,
        recipient_id=row.recipient_id, recipient_person_id=row.recipient_person_id,
        first_assignment_id=same[row.first_assignment_id],
        second_assignment_id=same[row.second_assignment_id] if row.second_assignment_id else None,
        expires_at=row.expires_at, status="accepted" if row.status == "reviewing" else row.status, reason=row.reason,
        counteroffered_at=row.counteroffered_at, confirmed_at=row.confirmed_at, reopened_from_id=row.id)


def cannot_be_approved(db, row):
    """Whether the prepared change of this swap is refused as it is, whoever approves it: what it was checked against for
    its review has changed (a rule, somebody's leave), the rota it was made from has, or it lacks what was approved for that
    rota. The same questions as the approval asks. A draft waits for its coordinator, not for an approval."""
    if row.status != "reviewing":
        return False
    from .rota_adjustments import lost_adjustments
    publication, workspace = db.get(m.Publication, row.publication_id), db.get(m.Workspace, row.workspace_id)
    return (row.workspace_id in outdated_changes(db, [row]) or bool(lost_adjustments(workspace, publication))
            or row.expected_content_hash != expected_content(db, publication, row))


PREPARE_AGAIN_PAUSE = timedelta(minutes=10)  # between two changes made anew by the watcher for one swap


def whose_step(db, row):
    """What an agreed swap waits for now, and the sign-ins that can do it: never somebody whom the review would refuse."""
    from .reviews import deciders
    roles = department_roles(db, row.department_id)
    identities = {i.id: i for i in db.scalars(select(m.Identity).where(m.Identity.id.in_(list(roles)), m.Identity.disabled.is_(False)))}
    workspace = db.get(m.Workspace, row.workspace_id) if row.workspace_id else None
    step = ("prepare" if workspace is None else "publish" if workspace.status == "approved" else
            "send" if workspace.status != "submitted" or workspace.archived_at is not None else "approve")
    if step == "approve":
        able = deciders(db, workspace, roles, identities)
        if able:
            return step, able
        step = "nobody"
    coordinators = {iid for iid in identities if "coordinator" in roles.get(iid, ())}
    parties = {iid for iid in coordinators if identities[iid].person_id in {row.proposer_person_id, row.recipient_person_id}}
    return step, coordinators - parties or coordinators


def prepare_again(db, row):
    """The same swap on the same version of the rota, with a change made anew from the days still in force."""
    carry_on(db, row, db.get(m.Publication, row.publication_id),
             {a: a for a in (row.first_assignment_id, row.second_assignment_id) if a})


def carry_on(db, row, publication, same, reason=None):
    """A swap between two named people after a publication: on at the same step while both duties and both people are as
    they were, else ended for `reason`. The rules are checked by a job, outside the publication (settle_agreed)."""
    again = about = None
    if reason is None:
        again = successor(row, publication, same)
        try:
            assert_live(db, again)
            if again.recipient_id is None and not available_staff(db, again.recipient_person_id, again.department_id):
                reason, about = PERSON_UNAVAILABLE, [again.recipient_person_id]
        except Problem as exc:
            about = unavailable_parties(db, again) if exc.code == "SWAP_ACCESS_REVOKED" else None
            reason = {"SWAP_ACCESS_REVOKED": PERSON_UNAVAILABLE, "SWAP_ASSIGNMENT_UNAVAILABLE": DUTY_UNAVAILABLE,
                      "SWAP_ALREADY_STARTED": DUTY_BEGUN}.get(exc.code, NOT_POSSIBLE)
    if reason is not None:
        end_swap(db, row, reason, about=about)
        return
    row.status, row.revision = "withdrawn", row.revision + 1
    archive_amendment(db, row, "Automatic archive: the published rota changed and the swap goes on with a change made anew")
    db.add(again)
    actor = system_actor(db, row.department_id)
    event(db, actor, again, "reopened", CONTINUED, notify=False)
    if again.status == "accepted":
        # The kind of the open offers' search: a worker of the earlier release beside this one finds nothing to do in it
        # and leaves the swap agreed, where a kind it does not know would be run as a check of the whole rota.
        inputs = {"swap_id": again.id, "event_key": f"swap:{again.id}:{again.revision}:reopened", "agreed": True}
        db.add(m.Job(department_id=again.department_id, workspace_id=publication.workspace_id, requested_by=actor.identity_id,
                     kind="swap_audience", input_snapshot=inputs, input_fingerprint=snapshot_hash(inputs)))


def unavailable_parties(db, row):
    return [person for identity, person in ((row.proposer_id, row.proposer_person_id), (row.recipient_id, row.recipient_person_id))
            if identity and not staff_identity(db, identity, person, row.department_id)]


def without_access(db, rows):
    """Those of these agreed swaps that one of the two people can no longer take part in: a few reads for each department."""
    found = set()
    for department_id in {row.department_id for row in rows}:
        here = [row for row in rows if row.department_id == department_id]
        cache = {model: {one.id: one for one in db.scalars(select(model).where(model.id.in_(ids)))} for model, ids in (
            (m.Identity, {i for row in here for i in (row.proposer_id, row.recipient_id) if i}),
            (m.Person, {p for row in here for p in (row.proposer_person_id, row.recipient_person_id) if p}))}
        cache |= {m.Department: {department_id: db.get(m.Department, department_id)},
                  "roles": department_roles(db, department_id), "today": _local_today(db, department_id)}
        found |= {row.id for row in here for identity, person in (
            (row.proposer_id, row.proposer_person_id), (row.recipient_id, row.recipient_person_id))
            if identity and not staff_identity(db, identity, person, department_id, cache)}
    return found


def reason_for(reason, detail, person_id, reviewer):
    """The end of a swap as this reader gets it: a reason about the rota as it is, one about a person for that person and
    for whoever plans or decides, and one common sentence for everybody else."""
    about = (detail or {}).get("about")
    if about is None:
        return reason
    return detail["reason"] if reviewer or person_id in about else detail.get("own", {}).get(person_id, reason)


def end_swap(db, row, reason, *, about=None, own=None):
    """Close a swap that cannot go on. Both people and whoever decides swaps get one notice, however late it is sent.

    `about`: the people whom the reason is about, if it is not about the rota (reason_for). `own`: another reason that the
    other person has, by person."""
    detail = None if about is None else {"reason": reason, "about": [pid for pid in about if pid], **({"own": own} if own else {})}
    ended = {**ending(db, row, reason), "detail": detail}
    if detail is not None:
        ended["reason"] = reason = ENDED_FOR_THE_OTHER
    starts = min(aware(duty["start"]) for duty in ended["duties"])
    row.status, row.revision = "withdrawn", row.revision + 1
    archive_amendment(db, row)
    drop_unsent(db, row)
    if starts > m.now():
        ended["duty_start"] = starts.isoformat()  # sent after that moment, it says that the swap ended before (ended_words)
    event(db, system_actor(db, row.department_id), row, "ended", reason, detail, ended=ended)


def drop_unsent(db, row):
    """What still waits to be sent about a swap that has ended is no news any more: only its end is sent."""
    supersede_outbox(db, system_actor(db, row.department_id), (),
                     prefixes=[f"swap:{ident}:" for ident in (row.id, *(earlier.id for earlier in continued_offers(db, row)))])


def can_offer(db, row, person_id):
    """Whether this person's own duty of an ended swap can be offered again now: theirs, still to come and in no other
    agreed swap."""
    duty = db.get(m.Assignment, row.first_assignment_id if person_id == row.proposer_person_id else row.second_assignment_id or "")
    if duty is None or duty.person_id != person_id:
        return False
    A, S, P, W = m.Assignment, m.Shift, m.Publication, m.Workspace
    session = db.get(S, duty.shift_id)
    found = db.execute(select(P, A.id).join(S, S.id == A.shift_id).join(P, P.workspace_id == S.workspace_id).join(W, W.id == P.workspace_id).where(
        P.department_id == row.department_id, P.current.is_(True), W.archived_at.is_(None), A.person_id == person_id,
        A.start == duty.start, A.end == duty.end, S.assignment_type_id == session.assignment_type_id)).first()
    if found is None:
        return False
    try:
        assignment(db, found[0], found[1], person_id)
    except Problem:
        return False
    R = m.SwapRequest
    return db.scalar(select(R.id).where(R.department_id == row.department_id, R.status.in_(AGREED_STATES), live_until_clause() > m.now(),
                                        or_(R.first_assignment_id == found[1], R.second_assignment_id == found[1])).limit(1)) is None


def ending(db, row, reason):
    """What a notice about the whole swap says and whom it reaches: its duties, never a name, and the reviewers of the
    change it has or had."""
    publication = db.get(m.Publication, row.publication_id)
    duties = [summary(publication, a) for a in (row.first_assignment_id, row.second_assignment_id) if a]
    prepared = row if row.workspace_id else last_prepared(db, row)
    review = change_before_archive(db, prepared)["review_snapshot"] if prepared else None
    return {"reason": reason, "moved": reason in {ALREADY_DONE, PARTLY_DONE}, "review_route": bool(review and review["route_id"]),
            "duties": [{key: duty[key] for key in ("type", "location", "start", "end")} for duty in duties]}


def undecided():
    """Agreed swaps whose first duty has begun, each until its end is recorded, however late the worker is. Only those that
    record that they wait: one that an earlier release left ended before this was watched, and stays as it is."""
    S, now = m.SwapRequest, m.now()
    return and_(waits_clause(), first_start_clause() <= now,
                ~select(m.SwapEvent.id).where(m.SwapEvent.swap_id == S.id, m.SwapEvent.action == "expired").exists())


def end_undecided(db, row):
    """An agreed swap that nobody approved in time: its rota change is archived, and both people and whoever decides swaps
    hear it once, with the reason why nobody could if there is one. Its state is "expired" by the clock already."""
    if about := unavailable_parties(db, row):
        end_swap(db, row, PERSON_UNAVAILABLE, about=about)
        return
    reason = NOT_READY if (being_checked(db, row) or cannot_be_approved(db, row)
                           or row.workspace_id is None and prepare_refusal(db, row)) else NOT_DECIDED
    archive_amendment(db, row, "Automatic archive: the swap this rota change carried was not approved before its first duty began")
    db.flush()
    drop_unsent(db, row)
    event(db, system_actor(db, row.department_id), row, "expired", reason, ended=ending(db, row, reason))


def _agreed_ahead(db):
    """Agreed swaps on a current rota: whose first duty has begun, and all that are still ahead, as a rule or somebody's
    leave can change what they were checked against at any time."""
    S, P, W, now = m.SwapRequest, m.Publication, m.Workspace, m.now()
    return (select(S).join(P, P.id == S.publication_id).join(W, W.id == P.workspace_id).join(
                m.Department, m.Department.id == S.department_id)
            .where(P.current.is_(True), W.archived_at.is_(None), or_(undecided(), and_(
                S.status.in_(AGREED_STATES), first_start_clause() > now))))


def organisations_with_agreed(db):
    return organisations_with(db, AGREED_STATES)


def organisations_with(db, states):
    """Which organisations have swaps in these states. Nothing of a rota is read: that needs the organisation's name first."""
    S, D = m.SwapRequest, m.Department
    return list(db.scalars(select(D.organisation_id).join(S, S.department_id == D.id).where(S.status.in_(states), not_paused(D.id))
                           .distinct().order_by(D.organisation_id)))


def agreed_to_watch(db, organisation_id):
    """One organisation's agreed swaps that need something now: a change made anew, their reminder, or their end."""
    rows = list(db.scalars(_agreed_ahead(db).where(m.Department.organisation_id == organisation_id)
                           .order_by(m.SwapRequest.created_at, m.SwapRequest.seq)))
    outdated, lost = outdated_changes(db, rows), without_access(db, rows)
    return [row.id for row in rows if watched_step(db, row, outdated, lost)]


def outdated_changes(db, rows):
    """The rota changes of these swaps whose review no longer fits the current rules and people: one read for all."""
    from .reviews import read_input_status
    ids = [row.workspace_id for row in rows if row.status == "reviewing"]
    changes = list(db.scalars(select(m.Workspace).where(m.Workspace.id.in_(ids)))) if ids else []
    return read_input_status(db, changes)[1] if changes else set()


def renewable(db, row, begins, lead):
    """Whether a swap agreed before the update, whose offer deadline has passed since, may wait for its approval again.
    Nobody was told that it had ended, so each of these must still hold: both people may take part, both duties stand as
    they were agreed, no other swap touches one of them since, a change in review is still exactly this swap, and there is
    time left to decide."""
    from .rota_adjustments import lost_adjustments
    if begins <= m.now() + lead:
        return False
    if not (staff_identity(db, row.proposer_id, row.proposer_person_id, row.department_id)
            and staff_identity(db, row.recipient_id, row.recipient_person_id, row.department_id)):
        return False
    publication = db.get(m.Publication, row.publication_id)
    duties = [a for a in (row.first_assignment_id, row.second_assignment_id) if a]
    try:
        for duty, person in zip(duties, (row.proposer_person_id, row.recipient_person_id)):
            assignment(db, publication, duty, person)
    except Problem:
        return False
    S = m.SwapRequest
    if db.scalar(select(S.id).where(S.department_id == row.department_id, S.id != row.id,
            or_(S.first_assignment_id.in_(duties), S.second_assignment_id.in_(duties)),
            or_(S.created_at > row.confirmed_at, S.confirmed_at > row.confirmed_at, and_(S.status.in_(OPEN_STATES), or_(
                S.status.in_(AGREED_STATES), S.expires_at > m.now())))).limit(1)):
        return False
    if row.workspace_id is None:
        return True
    workspace = db.get(m.Workspace, row.workspace_id)
    return (workspace.archived_at is None and workspace.status in {"draft", "submitted", "approved"}
            and row.expected_content_hash == expected_content(db, publication, row)
            == semantic_content(workspace_shifts(db, workspace.id))
            # Prepared without what was approved for this rota, it could only be declined (validate_publication).
            and not lost_adjustments(workspace, publication))


def watched_step(db, row, outdated=None, lost=None):
    begins, now = first_start(db, row), m.now()
    if not all(in_force(db, db.get(m.Publication, row.publication_id), db.get(m.Assignment, a))
               for a in (row.first_assignment_id, row.second_assignment_id) if a):
        return None
    if begins <= now:
        return "end"
    # The department's lead times for a duty that needs somebody's action.
    leads = [timedelta(hours=hours) for hours in db.get(m.Department, row.department_id).cover_alert_lead_hours]
    if being_checked(db, row):
        return None  # its change is prepared in a moment (settle_agreed): then it is clear whose step is next
    waiting = waits(db, row)
    if (waiting or aware(row.expires_at) > now) and row.id in (without_access(db, [row]) if lost is None else lost):
        return "unavailable"
    if not waiting:
        if aware(row.expires_at) > now:
            return "prepare_again" if cannot_be_approved(db, row) else "record"
        return "renew" if renewable(db, row, begins, max(leads)) else None
    # Never a swap that waits for an approval nobody can give. Only what can change without a publication is asked each
    # round (continue_swaps sees to the rest), and all of it before a reminder.
    again = "prepare_again" if row.reopened_from_id is None or aware(row.created_at) <= now - PREPARE_AGAIN_PAUSE else None
    if row.status == "reviewing" and row.workspace_id in (outdated_changes(db, [row]) if outdated is None else outdated):
        return again
    # One reminder, at the longest lead time the agreement was in time for.
    lead = max((lead for lead in leads if aware(row.confirmed_at) + lead < begins), default=None)
    due = lead is not None and begins <= now + lead
    if not (due or row.reopened_from_id) or effective_status(db, row) not in AGREED_STATES:
        return None
    # One of an earlier form that was never sent (swap_notice_outdated) told nobody. If it was to say that an expired swap
    # waits again, both people still have to hear it: now, for the form that goes on.
    said = dict(db.execute(select(m.Outbox.event_key, m.Outbox.state).where(m.Outbox.event_key.in_(
        [f"swap:{form.id}:{notice}" for form in (row, *continued_offers(db, row)) for notice in ("approval_due", "still_waits")]))).all())
    if any(state != "superseded" or key.startswith(f"swap:{row.id}:") for key, state in said.items()):
        return None
    renew = any(key.endswith(":still_waits") for key in said)
    return None if not (due or renew) else again if cannot_be_approved(db, row) else "renew" if renew else "remind"


def being_checked(db, row):
    J = m.Job
    return row.status == "accepted" and db.scalar(select(J.id).where(
        J.department_id == row.department_id, J.kind == "swap_audience", J.status.in_(("queued", "running")),
        J.input_snapshot["swap_id"].as_string() == row.id).limit(1)) is not None


def watch_agreed(db, swap_id):
    """Remind whoever has the next step of an agreed swap once, or end it when its first duty has begun or one of the two
    people can no longer take part. One agreed under the earlier release is recorded as waiting: quietly while its offer
    still runs, else with one notice to all (renew)."""
    row = bound_swap(db, swap_id)
    if row is None or row.status not in AGREED_STATES or not is_current(db, db.get(m.Publication, row.publication_id)):
        return None
    step = watched_step(db, row)
    if step == "end":
        if db.scalar(select(m.SwapRequest.id).where(m.SwapRequest.id == row.id, undecided())) is None:
            return None
        end_undecided(db, row)
    elif step == "unavailable":
        end_swap(db, row, PERSON_UNAVAILABLE, about=unavailable_parties(db, row))
    elif step == "prepare_again":
        prepare_again(db, row)
    elif step in {"record", "renew"}:
        actor = system_actor(db, row.department_id)
        db.add(m.SwapEvent(swap_id=row.id, actor_id=actor.identity_id, action="still_waits", pair_hash=pair_hash(row),
                           reason=STILL_WAITS, detail={"waits_for_approval": True}))
        if step == "renew":
            about = ending(db, row, None)
            outbox(db, actor, f"swap:{row.id}:still_waits", "swap", {
                "swap_id": row.id, "person_ids": [row.proposer_person_id, row.recipient_person_id], "notice": "still_waits",
                "duty_start": first_start(db, row).isoformat(), "duties": about["duties"], "review_route": about["review_route"]})
    elif step == "remind":
        # Who gets it and what it asks for is worked out when it is sent (whose_step).
        about = ending(db, row, None)
        outbox(db, system_actor(db, row.department_id), f"swap:{row.id}:approval_due", "swap", {
            "swap_id": row.id, "person_ids": [], "notice": "approval_due", "duty_start": live_until(db, row).isoformat(),
            "duties": about["duties"], "review_route": about["review_route"]})
    return step


def watch_before_publication(db, department_id):
    """What the worker's next look would do for an agreed swap whose first duty has begun, or which was agreed before the
    update and whose offer deadline has passed (renew). On the version that is replaced now, nobody would look at it any
    more, and why it could not be approved would be asked against the new one."""
    S, P, now = m.SwapRequest, m.Publication, m.now()
    for swap_id in list(db.scalars(select(S.id).join(P, P.id == S.publication_id).where(
            S.department_id == department_id, P.current.is_(True), or_(undecided(), and_(
                S.status.in_(AGREED_STATES), S.expires_at <= now, first_start_clause() > now, ~waits_clause()))
            ).order_by(S.created_at, S.seq))):
        watch_agreed(db, swap_id)


def last_prepared(db, row):
    """The form of an agreed swap that already had a rota change before publications carried it on, unless the change could
    not be prepared again since."""
    for earlier in continued_offers(db, row):
        if earlier.workspace_id:
            return earlier
        if prepare_refusal(db, earlier):
            return None
    return None


def prepare_refusal(db, row):
    return db.scalar(select(m.SwapEvent).where(m.SwapEvent.swap_id == row.id, m.SwapEvent.action == "prepare_refused")
                     .order_by(m.SwapEvent.created_at.desc(), m.SwapEvent.seq.desc()).limit(1))


def change_before_archive(db, row):
    """The review a prepared swap's rota change had: an archived change keeps it aside, one that stayed still has it."""
    workspace = db.get(m.Workspace, row.workspace_id)
    return workspace.archive_state or {key: getattr(workspace, key) for key in ("status", "content_revision", "review_snapshot")}


def bound_swap(db, swap_id):
    """The swap, with every further read of this transaction bound to its organisation."""
    row = db.get(m.SwapRequest, swap_id)
    if row is not None:
        bind_organisation(db, db.get(m.Department, row.department_id).organisation_id)
    return row


def check_agreed(db, swap_id):
    """Why a swap carried on by a publication cannot go ahead under the current rules, or None. Read outside the writer."""
    row = bound_swap(db, swap_id)
    state = effective_status(db, row) if row is not None else None
    if state == "access_revoked":
        return {"refusal": PERSON_UNAVAILABLE, "about": unavailable_parties(db, row)}
    if state != "accepted":
        return {"refusal": None}
    preview = Eligibility(db, db.get(m.Publication, row.publication_id))
    result = preview.pair(
        row.first_assignment_id, row.second_assignment_id, recipient_id=row.recipient_person_id)
    if result["eligible"]:
        return {"refusal": None}
    found = [(staff_refusal(f), pid) for f, pid in preview.concerned]
    # What has words of its own here comes first, else the order of the check.
    found = [(ENDED_WORDS.get(f["code"], f["message"]), pid) for f, pid in sorted(found, key=lambda one: one[0]["code"] not in ENDED_WORDS)]
    refusal = found[0][0]
    about = sorted({pid for words, pid in found if pid and words == refusal})
    own = {pid: words for words, pid in reversed(found) if pid in {row.proposer_person_id, row.recipient_person_id} - set(about)}
    return {"refusal": refusal, "about": about or None, "own": own}


def settle_agreed(db, swap_id, result, error=None):
    """Bring a swap carried on by a publication back to the step it had: agreed, prepared or in review. One that the
    current rules refuse ends. Nothing is done if somebody moved it on or another version was published meanwhile."""
    # A failed job reads no rule, and it can be ended among those of other organisations.
    row = db.get(m.SwapRequest, swap_id) if error else bound_swap(db, swap_id)
    if row is None or row.status != "accepted" or effective_status(db, row) not in {"accepted", "access_revoked"}:
        return
    if not error and result["refusal"]:
        end_swap(db, row, result["refusal"], about=result.get("about"), own=result.get("own"))
        return
    prepared = last_prepared(db, row)
    if prepared is None and not db.get(m.Department, row.department_id).swap_auto_prepare:
        return  # a coordinator prepares it, and it is checked then
    if error:
        event(db, system_actor(db, row.department_id), row, "prepare_refused", NOT_CHECKED,
              {"code": "SWAP_NOT_CHECKED", "message": NOT_CHECKED})
        return
    if prepared is None:
        automatically_prepare(db, row)
        return
    before, workspace = change_before_archive(db, prepared), db.get(m.Workspace, prepared.workspace_id)
    archive_amendment(db, prepared)  # nothing to do unless a running check kept it from being archived before
    # An approval names one exact version of the rota, so it never moves to another: its approver is asked again.
    decided = db.scalar(select(m.ReviewDecision.id).where(m.ReviewDecision.workspace_id == workspace.id,
        m.ReviewDecision.content_revision == before["content_revision"]).limit(1)) is not None
    automatically_prepare(db, row, again=True, submit=before["status"] != "draft", notify=decided,
                          urgency=workspace.urgency, urgency_reason=workspace.urgency_reason)


def audience_live(db, row):
    if not row or not row.open_offer or row.recipient_person_id is not None or effective_status(db, row) != "offered":
        return False
    try:
        assert_live(db, row)
    except Problem:
        return False
    return True


def compute_audience(db, inputs):
    """Read/validate outside the shared writer lock; responses always validate current facts again."""
    if inputs.get("agreed"):
        return check_agreed(db, inputs["swap_id"])
    row = db.get(m.SwapRequest, inputs["swap_id"])
    if not audience_live(db, row):
        return {"person_ids": []}
    publication = db.get(m.Publication, row.publication_id)
    failures = []
    people = eligible_staff(db, publication, row.first_assignment_id, aware(row.expires_at), row.kind, failures=failures)
    return {'person_ids': sorted(people), 'no_eligible_recipients_reason': nobody_reason(failures) if not people else None}


def store_audience(db, inputs, result, error=None):
    """Commit membership, completion (including an empty audience), and notification recipients together."""
    if inputs.get("agreed"):
        settle_agreed(db, inputs["swap_id"], result, error)
        return {"audience_count": 0}
    row = db.get(m.SwapRequest, inputs["swap_id"])
    notice = db.scalar(select(m.Outbox).where(m.Outbox.event_key == inputs["event_key"]))
    if not notice.payload.get("audience_pending"):
        return {"audience_count": 0}
    standing = audience_live(db, row)
    live = standing and not error
    people = set(result["person_ids"]) if live else set()
    computed_at = m.now()
    db.add_all(m.SwapOfferAudience(swap_id=row.id, person_id=pid, computed_at=computed_at) for pid in sorted(people))
    notified = (people | set(notice.payload["person_ids"])) - {inputs.get("exclude_person_id")} - told_before(db, row)
    notice.payload = {**notice.payload, "audience_pending": False, "audience_failed": bool(error),
                      'no_eligible_recipients_reason': result.get('no_eligible_recipients_reason') if live else None,
                      "person_ids": sorted(notified), "audience_count": len(people),
                      **({"audience_computed_at": computed_at.isoformat()} if not error else {})}
    if live and not people and not error:
        tell_owner(db, row, 'no_recipients', reason=result.get('no_eligible_recipients_reason'))
    if standing and error:
        tell_owner(db, row, 'audience_failed')
    if not live:
        notice.state = "superseded"
    notice.revision += 1
    return {"audience_count": len(people)}


def visible_open_ids(db, actor, swap_id=None):
    """Indexed invitation membership, filtered for live consent before pagination; no eligibility trials."""
    if not actor.person_id or not actor.permits("staff") or not staff_identity(
            db, actor.identity_id, actor.person_id, actor.department_id):
        return set()
    query = select(m.SwapRequest).join(m.SwapOfferAudience, m.SwapOfferAudience.swap_id == m.SwapRequest.id)
    query = query.join(m.Assignment, m.Assignment.id == m.SwapRequest.first_assignment_id)
    query = query.join(m.Shift, m.Shift.id == m.Assignment.shift_id)
    query = query.where(m.SwapOfferAudience.person_id == actor.person_id,
               m.SwapRequest.department_id == actor.department_id, unclaimed_open(),
               m.SwapRequest.proposer_person_id != actor.person_id, m.Assignment.start > m.now(),
               m.Shift.cancelled.is_(False), m.Shift.locked.is_(False),
               m.SwapRequest.publication_id.in_(current_ids(db, actor.department_id)))
    if swap_id:
        query = query.where(m.SwapRequest.id == swap_id)
    rows = list(db.scalars(query))
    cache = list_cache(db, actor, rows, summaries=False) if rows else None
    return {row.id for row in rows if effective_status(db, row, cache) == "offered"}


def options(db, actor, assignment_id=None, swap_id=None, recipient_id=None, kind=None):
    person_id = own_person(db, actor)
    require(not (assignment_id and swap_id), "INVALID_SWAP", "Choose an offered duty or a received offer, not both")
    require(not recipient_id or (assignment_id and not swap_id), "INVALID_SWAP", "Choose your offered duty before a recipient")
    department = db.get(m.Department, actor.department_id)
    row = get_scoped(db, actor, swap_id) if swap_id else None
    if row:
        require(person_id == row.recipient_person_id or (row.open_offer and row.recipient_person_id is None
                and person_id != row.proposer_person_id),
                "FORBIDDEN", "Only an eligible recipient can choose a return duty", 403)
        publication = assert_live(db, row)
        require(kind is None or kind == row.kind, "INVALID_SWAP", "Use the offer's swap kind")
    kind = row.kind if row else kind or next(iter(department.swap_kinds_allowed), None)
    if not row:
        require(kind is None or kind in department.swap_kinds_allowed,
                "SWAP_KIND_DISABLED", "This swap kind is not allowed by the department", 409)
        if kind is None:
            return {"assignments": [], "recipients": [], "assignment_id": assignment_id, "swap_id": swap_id,
                    "recipient_id": recipient_id, "kind": None, "allowed_kinds": [],
                    "assignments_partial": False, "recipients_partial": False,
                    "basis": "The department does not currently allow swap offers"}
    # Fetch each issued snapshot once, not once per offered assignment in the join.
    query = select(m.Assignment, m.Publication.id).join(m.Shift, m.Shift.id == m.Assignment.shift_id)
    query = query.join(m.Publication, m.Publication.workspace_id == m.Shift.workspace_id).where(
                m.Publication.id.in_(current_ids(db, actor.department_id)),
                m.Assignment.person_id == person_id, m.Assignment.start > m.now(),
                m.Shift.cancelled.is_(False), m.Shift.locked.is_(False))
    if row:
        first = db.get(m.Assignment, row.first_assignment_id)
        query = query.where(m.Publication.id == publication.id, m.Shift.id != first.shift_id)
    inactive_ids = inactive_series_shift_ids(db, query.with_only_columns(m.Shift.id, maintain_column_froms=True))
    if inactive_ids:
        query = query.where(m.Shift.id.not_in(inactive_ids))
    selected = list(db.execute(query.order_by(m.Assignment.start, m.Assignment.id).limit(201)))
    publications = {pub.id: pub for pub in db.scalars(select(m.Publication).where(
        m.Publication.id.in_({pid for _, pid in selected})).options(defer(m.Publication.validation)))} if selected else {}
    entries = [(assignment, publications[pid]) for assignment, pid in selected]
    indexes = {pid: {p['id']: (shift, p) for shift in pub.snapshot['shifts'] for p in shift['participants']}
               for pid, pub in publications.items()}
    roles = department_roles(db, actor.department_id)
    bindings = list(db.execute(select(m.Identity, m.Person).join(m.Person, m.Person.id == m.Identity.person_id)
                    .where(m.Identity.id.in_(roles), m.Person.id != person_id)
                    .order_by(m.Person.display_name, m.Person.id)))
    cache = {m.Identity: {identity.id: identity for identity, _ in bindings},
             m.Person: {person.id: person for _, person in bindings},
             m.Department: {actor.department_id: department}, "roles": roles,
             "today": _local_today(db, actor.department_id)}
    # Apply the command's eligibility predicate before limiting; one role/identity read for the whole department.
    people = list({person.id: person for identity, person in bindings
                   if staff_identity(db, identity.id, person.id, actor.department_id, cache)}.values())[:501]
    entries = [(a, pub) for a, pub in entries if in_force(db, pub, a)]
    # The unqualified read is used by Home and to open the offer sheet. It only needs the
    # person's duties and the linked staff directory; eligibility is specific to a selected
    # duty and is checked by the command, so do not run one validator trial per colleague here.
    if not row and assignment_id is None:
        return {"assignments": [summary(pub, a.id, indexes[pub.id]) for a, pub in entries[:200]],
                "recipients": [{"id": person.id, "display_name": person.display_name,
                                "eligible": None, "message": None, "findings": []}
                               for person in people[:500] if entries],
                "assignment_id": entries[0][0].id if entries else None, "swap_id": swap_id,
                "recipient_id": recipient_id, "kind": kind,
                "allowed_kinds": department.swap_kinds_allowed,
                "assignments_partial": len(entries) > 200, "recipients_partial": bool(entries) and len(people) > 500,
                "basis": "Own future published duties and linked staff names only; choose a duty to check eligibility"}
    if row:
        preview = Eligibility(db, publication)
        assignments = ([{**summary(pub, a.id, indexes[pub.id]), **eligibility_for_reader(
                            actor, preview.pair(row.first_assignment_id, a.id, row.expires_at))}
                       for a, pub in entries[:200]] if kind == "exchange" else [])
        offered_duty = summary(publication, row.first_assignment_id)
        if offered_duty and offered_duty.get("start") and offered_duty.get("end"):
            from .person_workload import (
                TURNAROUND_CONTEXT_DAYS, department_min_rest_hours, own_published_duties,
                tight_turnaround_threshold, turnaround_for_candidate,
            )
            zone = db.get(m.Organisation, actor.organisation_id).timezone
            tz = ZoneInfo(zone)
            pad = timedelta(days=TURNAROUND_CONTEXT_DAYS)
            offered_start = aware(offered_duty["start"]).astimezone(tz).date()
            offered_end = aware(offered_duty["end"]).astimezone(tz).date()
            lo = offered_start - pad if offered_start > date.min + pad else date.min
            hi = offered_end + pad + timedelta(days=1) if offered_end < date.max - pad - timedelta(days=1) else date.max
            own_duties = own_published_duties(db, actor.department_id, person_id, lo, hi, zone)
            threshold = tight_turnaround_threshold(department_min_rest_hours(db, actor.department_id))
            for item in assignments:
                item["viewer_turnaround"] = turnaround_for_candidate(
                    own_duties, zone, offered_duty["start"], offered_duty["end"],
                    exclude_ids=(item["assignment_id"],), tight_threshold_hours=threshold,
                )
            give_turnaround = turnaround_for_candidate(
                own_duties, zone, offered_duty["start"], offered_duty["end"],
                tight_threshold_hours=threshold,
            ) if kind == "give" else None
        else:
            give_turnaround = None
        recipients = []
    else:
        give_turnaround = None
        if assignment_id:
            participant = db.get(m.Assignment, assignment_id)
            shift = db.get(m.Shift, participant.shift_id) if participant else None
            publication = db.scalar(current_publications(db, [actor.department_id], workspace_ids=[shift.workspace_id],
                                                         as_query=True)) if shift else None
            require(publication is not None, "SWAP_ASSIGNMENT_NOT_FOUND", "Choose your own current published duty", 404)
            assignment(db, publication, assignment_id, person_id)
        elif entries:
            participant, publication = entries[0]
            assignment_id = participant.id
        assignments = [summary(pub, a.id, indexes[pub.id]) for a, pub in entries[:200]]
        preview = Eligibility(db, publication, audience=True) if assignment_id else None
        recipients = [{"id": person.id, "display_name": person.display_name,
                       **eligibility_for_reader(actor, preview.recipient(assignment_id, person.id, kind=kind))}
                      for person in people[:500] if assignment_id]
        if recipient_id:
            recipient = next((person for person in recipients if person["id"] == recipient_id), None)
            require(recipient is not None, "NOT_FOUND", "Choose an active departmental staff recipient", 404)
    return {"assignments": assignments, "recipients": recipients, "assignment_id": assignment_id, "swap_id": swap_id,
            "recipient_id": recipient_id, "kind": kind, "allowed_kinds": department.swap_kinds_allowed,
            **(eligibility_for_reader(actor, preview.recipient(row.first_assignment_id, person_id, row.expires_at, kind))
               if row and kind == "give" else {}),
            **({"viewer_turnaround": give_turnaround} if row and kind == "give" and give_turnaround is not None else {}),
            # Why nobody can take the chosen duty, from the checks above (never a second rule in the client).
            "no_eligible_recipients_reason": nobody_reason([f for r in recipients for f in staff_refusal(r["findings"])])
                if assignment_id and not row and not any(r["eligible"] for r in recipients) else None,
            "assignments_partial": len(entries) > 200 and not (row and kind == "give"),
            "recipients_partial": not row and len(people) > 500,
            "basis": "Own future published duties and active staff names only; no colleague schedules or private attributes"}


def list_requests(db, actor, limit=50, offset=0, person_id=None):
    require_role(actor, "staff", "coordinator", "approver")
    query = select(m.SwapRequest).where(m.SwapRequest.department_id == actor.department_id)
    if person_id:
        require_person(db, actor, person_id, ("coordinator", "approver"))
        query = query.where(or_(m.SwapRequest.proposer_person_id == person_id,
                                m.SwapRequest.recipient_person_id == person_id))
    if not actor.permits("coordinator", "approver"):
        own_person(db, actor)
        query = query.where(or_(m.SwapRequest.proposer_person_id == actor.person_id,
                                m.SwapRequest.recipient_person_id == actor.person_id,
                                and_(m.SwapRequest.id.in_(visible_open_ids(db, actor)), unclaimed_open())))
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = list(db.scalars(query.order_by(m.SwapRequest.created_at.desc(), m.SwapRequest.seq.desc()).offset(offset).limit(limit)))
    cache = list_cache(db, actor, rows) if rows else None
    swaps_list = [{**projection(db, row, cache, actor),
                   **({"direction": "offered" if row.proposer_person_id == person_id else "received"} if person_id else {})}
                  for row in rows]
    attach_viewer_turnarounds(db, actor, swaps_list, zone=cache["zone"] if cache else None)
    return {"swaps": swaps_list, "total": total, "limit": limit,
            "offset": offset, "has_more": offset + len(rows) < total}


def pair_hash(row):
    return snapshot_hash({"publication_id": row.publication_id, "first": row.first_assignment_id,
                          "second": row.second_assignment_id, "proposer": row.proposer_id,
                          "recipient": row.recipient_id, "expires_at": aware(row.expires_at).isoformat(),
                          **({"kind": row.kind} if row.kind == "give" else {})})


def event(db, actor, row, action, reason, detail=None, *, notify=True, ended=None):
    db.flush()
    if action in {"confirm", "reopened"} and row.status == "accepted":
        detail = {**(detail or {}), "waits_for_approval": True}
    event_id = m.uid()
    db.add(m.SwapEvent(id=event_id, swap_id=row.id, actor_id=actor.identity_id, action=action,
                       pair_hash=pair_hash(row), reason=reason, detail=detail))
    payload = {"swap_id": row.id, "person_ids": [pid for pid in (row.proposer_person_id, row.recipient_person_id) if pid]}
    if ended:
        # Each key is written out: which records a notice names decides who may get it (notification_audience).
        payload.update(notice="ended", reason=ended["reason"], detail=ended.get("detail"), moved=ended["moved"],
                       review_route=ended["review_route"], duties=ended["duties"], duty_start=ended.get("duty_start"))
    pending = row.open_offer and row.recipient_person_id is None and action in {"offered", "reopened"}
    # Publication can be refused again after reapproval without changing protected consent.
    key = f"swap:{row.id}:{event_id if action == 'publish_refused' else row.revision}:{action}"
    if pending:
        payload.update(person_ids=[row.proposer_person_id] if action == "reopened" else [],
                       open_offer_step="offered", audience_pending=True)
        inputs = {"swap_id": row.id, "event_key": key,
                  "exclude_person_id": actor.person_id if action == "reopened" else None}
        db.add(m.Job(department_id=row.department_id,
            workspace_id=db.get(m.Publication, row.publication_id).workspace_id, requested_by=actor.identity_id,
            kind="swap_audience", input_snapshot=inputs, input_fingerprint=snapshot_hash(inputs)))
    elif row.open_offer and action in {"accept", "counteroffer"}:
        audience = set(db.scalars(select(m.SwapOfferAudience.person_id).where(m.SwapOfferAudience.swap_id == row.id)))
        payload.update(person_ids=sorted(set(payload["person_ids"]) | audience),
                       open_offer_step="taken")
    if action == "reopened":
        payload["person_ids"] = [pid for pid in payload["person_ids"] if pid != actor.person_id]
    notice = outbox(db, actor, key, "swap", payload, undoable=action in UNDOABLE)
    if not notify:
        notice.state = "superseded"


def semantic_content(shifts):
    """Ignore clone IDs/revisions only, never times, people, locks or type/attribute values."""
    cleaned = []
    for shift in shifts:
        # Only hashed, never mutated: no copy.
        item = {key: shift[key] for key in ("assignment_type_id", "type_revision", "type_snapshot",
                "location_id", "cancelled", "locked", "attributes", "series_id")}
        item.update({key: aware(shift[key]).isoformat() for key in ("start", "end")})
        item["service_ids"] = sorted(shift["service_ids"])
        item["participants"] = sorted([{
            "person_id": p["person_id"], "start": aware(p["start"]).isoformat(), "end": aware(p["end"]).isoformat(),
            "participation": p["participation"], "overtime": p["overtime"],
            "supervisor_person_id": p.get('supervisor_person_id'), "team_lead": p.get('team_lead', False),
            **({"segments": [{key: aware(part[key]).isoformat() for key in ("start", "end")}
                             for part in p["segments"]]} if p.get("segments") else {})}
            for p in shift["participants"]], key=snapshot_hash)
        cleaned.append(item)
    return snapshot_hash(sorted(cleaned, key=snapshot_hash))


def expected_content(db, publication, row):
    from .schedule import in_force_snapshot
    shifts = copy.deepcopy(in_force_snapshot(db, publication)["shifts"])
    replacements = {row.first_assignment_id: row.recipient_person_id}
    if row.kind == 'exchange':
        replacements[row.second_assignment_id] = row.proposer_person_id
    for shift in shifts:
        shift['participants'] = replaced_participants(shift['participants'], replacements)
    return semantic_content(shifts)


def swap_rota_name(db, publication, row):
    """Keep swap identities in the scoped request/audit, never in a shared rota label."""
    base = db.get(m.Workspace, publication.workspace_id)
    return neutral_rota_name(base.name if base else f"Rota version {publication.sequence}")[:160]


def prepare(db, actor, row, value):
    from . import planning
    from .rota_adjustments import inherited_adjustments
    publication = assert_live(db, row)
    require(row.status == "accepted", "SWAP_STATE", "Both staff confirmations are required before preparation", 409)
    workspace = m.Workspace(department_id=actor.department_id, created_by=actor.identity_id,
                            last_edited_by=actor.identity_id, name=swap_rota_name(db, publication, row),
                            starts_on=publication.starts_on, ends_on=publication.ends_on, base_publication_id=publication.id,
                            urgency=value.urgency, urgency_reason=value.reason if value.urgency == "urgent" else "",
                            target_overrides=inherited_adjustments(publication, 'target_overrides'),
                            rule_adjustments=inherited_adjustments(publication, 'rule_adjustments'))
    db.add(workspace)
    db.flush()
    from apps.api.workspace_baselines import capture_draft_baseline
    capture_draft_baseline(db, workspace, actor.identity_id,
                           reason="Captured draft baseline for swap workspace")
    desired = expected_content(db, publication, row)
    row.workspace_id, row.expected_content_hash, row.status = workspace.id, desired, "reviewing"
    row.revision += 1
    db.flush()
    # Reject unconfigured urgency immediately; ordinary submit will pin the route again.
    if value.urgency == "urgent":
        from .reviews import resolve_route
        resolve_route(db, workspace)
    from .schedule import in_force_snapshot
    mapping = planning.copy_snapshot_into(db, actor, workspace, in_force_snapshot(db, publication))
    if row.kind == "give":
        before = planning.workspace_content(db, workspace)
        participant = db.get(m.Assignment, mapping[row.first_assignment_id])
        participant.person_id = row.recipient_person_id
        for key, field in planning.assignment_source(actor, 'swap').items():
            setattr(participant, key, field)
        participant.revision += 1
        shift = db.get(m.Shift, participant.shift_id)
        if shift.series_id:
            shift.series_modified = True
        result = planning.changed(db, actor, workspace, before, value.reason)
        require(result["validation"]["valid"], "SWAP_INVALID", "The complete duty transfer failed validation; no change was saved",
                422, result["validation"])
    else:
        result = planning.swap(db, actor, s.Command(kind="draft.swap", expected_revision=workspace.revision,
            payload={"workspace_id": workspace.id, "first_assignment_id": mapping[row.first_assignment_id],
                     "second_assignment_id": mapping[row.second_assignment_id], "reason": value.reason}))
    require(semantic_content(workspace_shifts(db, workspace.id)) == desired,
            "SWAP_CONTENT_CHANGED", "Prepared amendment differs from the consented duties", 409)
    return result


def system_actor(db, department_id):
    """An internal department principal with no sign-in, staff binding or review authority."""
    department = db.get(m.Department, department_id)
    query = select(m.Identity).where(m.Identity.issuer == SWAP_AUTOMATION_ISSUER,
                                     m.Identity.subject == department_id)
    identity = db.scalar(query)
    if identity is None:
        try:
            with db.begin_nested():
                identity = m.Identity(issuer=SWAP_AUTOMATION_ISSUER, subject=department_id,
                                      display_name="Department swap automation", disabled=True)
                db.add(identity)
                db.flush()
        except IntegrityError:
            identity = db.scalar(query)
            if identity is None:
                raise
    return Actor(identity.id, department.id, department.organisation_id, identity.display_name,
                 frozenset({"coordinator"}), None, "")


def automatic_lifecycle(db, actor, row, action, *, notify=True):
    from . import planning
    workspace = db.get(m.Workspace, row.workspace_id)
    # Shown to the approver and in the history: what happened, in words that nobody could take for a person's own.
    reason = {"submit": "Both colleagues agreed. Sent for approval automatically.",
              "publish": "Approved. Published automatically."}.get(action, f"Swap agreed by both colleagues: automatic {action}.")
    result = planning.lifecycle(db, actor, s.Command(kind="workspace." + action, target_id=workspace.id,
                                expected_revision=workspace.revision, payload={"reason": reason}))
    if notify and action == "submit" and workspace.review_snapshot["route_id"]:
        outbox(db, actor, f"review:{workspace.id}:{workspace.content_revision}:submitted", "review",
               {"workspace_id": workspace.id, "action": "submitted"})
    db.add(m.AuditEvent(department_id=actor.department_id, actor_id=actor.identity_id,
                       action="workspace." + action, target_id=workspace.id, reason=reason,
                       detail={"swap_id": row.id, "automatic": True},
                       correlation_id=db.info.get("correlation_id", "swap-automation")))
    return result


def automatically_prepare(db, row, *, again=False, submit=True, notify=True, urgency="routine", urgency_reason=""):
    """`again`: a change prepared again after a publication stands where it stood (`submit`, the urgency), and nobody hears
    twice that it is in review (`notify`: its approver has to decide again) or, for the same cause, could not be prepared."""
    actor = system_actor(db, row.department_id)
    reason = "Department automatically prepares the agreed swap for independent review"
    try:
        # Consent is already saved; a refused preparation must leave no partial amendment or notifications.
        with db.begin_nested():
            result = prepare(db, actor, row, s.SwapPrepareInput(reason=urgency_reason or reason, urgency=urgency))
            event(db, actor, row, "prepare_again" if again else "prepare", reason, notify=notify)
            if submit:
                result = automatic_lifecycle(db, actor, row, "submit", notify=notify)
    except Problem as exc:
        earlier = next(continued_offers(db, row), None)
        known = prepare_refusal(db, earlier) if earlier is not None else None
        event(db, actor, row, "prepare_refused", exc.message, {"code": exc.code, "message": exc.message},
              notify=known is None or (known.detail or {}).get("code") != exc.code)
        return {}
    return result


def automatically_publish(db, row):
    actor = system_actor(db, row.department_id)
    try:
        # Keep the human approval even when automatic publication is refused.
        with db.begin_nested():
            return automatic_lifecycle(db, actor, row, "publish")
    except Problem as exc:
        detail = {"code": exc.code, "message": exc.message}
        if isinstance(exc.details, dict) and exc.details.get('stale_approval'):
            detail['stale_approval'] = True
        event(db, actor, row, "publish_refused", exc.message, detail)
        return {}


def archive_amendment(db, row, reason=None):
    """A closed swap takes its unpublished rota change with it (issue 2740): archived with its review withdrawn and
    evidence kept, so it never lingers as a live draft that overlaps the next swap. Restore brings it back.

    Closing the swap never depends on it: a refused archive (a check queued or running on the change, say) rolls back
    alone and is audited; the change stays, and publication refuses it because its consent is closed."""
    from . import planning
    from .workspace_access import access_record
    workspace = db.get(m.Workspace, row.workspace_id) if row.workspace_id else None
    if workspace is None or workspace.archived_at is not None or workspace.status not in {"draft", "submitted", "approved"}:
        return
    actor = system_actor(db, row.department_id)
    # A fixed reason: the participants' own notes stay on the swap, never on the rota.
    reason = reason or f"Automatic archive: the swap this rota change carried was {row.status}"
    audit = dict(department_id=row.department_id, actor_id=actor.identity_id, target_id=workspace.id,
                 correlation_id=db.info.get("correlation_id", "swap-automation"))
    try:
        with db.begin_nested():
            planning.archive_workspace(db, actor, workspace, access_record(db, workspace), reason)
            db.add(m.AuditEvent(action="workspace.archive", reason=reason, detail={"swap_id": row.id, "automatic": True},
                                **audit))
    except Problem as exc:
        # The same evidence shape as a refused command (services/command_refusals.py).
        db.add(m.AuditEvent(action="command.refused", reason="Automatic archive skipped: " + exc.message,
                            detail={"error_code": exc.code, "command_kind": "workspace.archive", "status": exc.status,
                                    "target_id": workspace.id, "target_kind": "workspace", "roles": [],
                                    "swap_id": row.id, "automatic": True}, **audit))


def swap_command(db, actor, command):
    kind = command.kind
    if kind == "swap.offer":
        person_id = own_person(db, actor)
        value = s.SwapOfferInput.model_validate(command.payload)
        department = db.get(m.Department, actor.department_id)
        require(value.kind in department.swap_kinds_allowed,
                "SWAP_KIND_DISABLED", "This swap kind is not allowed by the department", 409)
        require(value.recipient_person_id is not None or department.swap_open_offers,
                "SWAP_OPEN_DISABLED", "Open swap offers are not allowed by the department", 409)
        publication = scoped(db, m.Publication, value.publication_id, actor, options=[defer(m.Publication.validation)])
        require(is_current(db, publication), "SWAP_STALE", "Start from the current publication", 409)
        first, _ = assignment(db, publication, value.assignment_id, person_id)
        require(value.recipient_person_id != person_id, "INVALID_SWAP", "Choose another person")
        require(value.recipient_person_id is None or available_staff(db, value.recipient_person_id, actor.department_id),
                "RECIPIENT_UNAVAILABLE", "Recipient is not an active staff member in this department", 404)
        department, moment = db.get(m.Department, actor.department_id), m.now()
        # Compare durations instead of adding a potentially huge configured window to a date.
        require(moment < value.expires_at <= aware(first.start)
                and (value.expires_at - moment).total_seconds() <= department.swap_offer_window_days * 86400,
                "SWAP_EXPIRY", f"Consent expires within {department.swap_offer_window_days} days and before the offered assignment begins")
        require_unique_offer(db, actor.department_id, first.id, value.recipient_person_id)
        if value.recipient_person_id:
            require_eligible(actor, Eligibility(db, publication).recipient(first.id, value.recipient_person_id, value.expires_at, value.kind))
        else:
            failures = []
            recipients = eligible_staff(db, publication, first.id, value.expires_at, value.kind,
                                        failures=failures, stop_after_first=True)
            if not recipients:
                reason = 'Nobody can take this duty — ask your coordinator. ' + nobody_reason(failures)
                require(False, 'SWAP_NO_RECIPIENTS', reason, 422,
                        {'audience_count': 0, 'no_eligible_recipients': True,
                         'no_eligible_recipients_reason': reason})
        require_offer_capacity(db, actor.department_id, actor.identity_id)
        row = m.SwapRequest(kind=value.kind, open_offer=value.recipient_person_id is None,
                            department_id=actor.department_id, publication_id=publication.id,
                            proposer_id=actor.identity_id, proposer_person_id=person_id,
                            recipient_person_id=value.recipient_person_id, first_assignment_id=first.id,
                            expires_at=value.expires_at, reason=value.reason)
        db.add(row)
        event(db, actor, row, "offered", value.reason)
        return {"swap": projection(db, row)}
    row = get_scoped(db, actor, command.target_id, responding=kind in {"swap.accept", "swap.counteroffer"})
    expected(row, command.expected_revision)
    result = {}
    if kind == "swap.undo":
        value = s.Decision.model_validate(command.payload)
        if not actor.permits("coordinator", "approver"):
            own_person(db, actor)
        again = undo(db, actor, row, value.reason)
        return {"swap": projection(db, again), "undone": projection(db, row)}
    if kind in {"swap.withdraw", "swap.reject"}:
        # The one required reason: a coordinator's or approver's refusal of a swap both people agreed to.
        value = (s.Decision if kind == "swap.reject" else s.SwapNote).model_validate(command.payload)
        require(row.status in OPEN_STATES, "SWAP_STATE", "This swap is already closed", 409)
        if kind == "swap.withdraw":
            own_person(db, actor)
            require(actor.identity_id == row.proposer_id or
                    (actor.person_id == row.recipient_person_id and row.recipient_id in {None, actor.identity_id}),
                    "FORBIDDEN", "Only the bound participants can withdraw consent", 403)
            row.status = "withdrawn"
        else:
            require_role(actor, "coordinator", "approver")
            row.status = "rejected"
    else:
        if kind in {"swap.accept", "swap.counteroffer"}:
            person_id = own_person(db, actor)
            require(person_id != row.proposer_person_id, "FORBIDDEN", "You cannot respond to your own offer", 403)
            require(row.recipient_person_id in {None, person_id}, "FORBIDDEN", "Only an eligible recipient can respond to this offer", 403)
        publication = assert_live(db, row)
        if kind == "swap.accept":
            value = s.SwapNote.model_validate(command.payload)
            require(row.kind == "give", "SWAP_KIND", "An exchange requires a duty in return", 409)
            require(row.status == "offered", "SWAP_STATE", "Only an unanswered give-away can be accepted", 409)
            require_eligible(actor, Eligibility(db, publication).recipient(row.first_assignment_id, person_id, row.expires_at, row.kind))
            require_unique_offer(db, row.department_id, row.first_assignment_id, person_id, row.id)
            row.recipient_person_id, row.recipient_id = person_id, actor.identity_id
            row.counteroffered_at, row.status = m.now(), "counteroffered"
        elif kind == "swap.counteroffer":
            value = s.SwapCounterofferInput.model_validate(command.payload)
            require(row.kind == "exchange", "SWAP_KIND", "A give-away is accepted without a return duty", 409)
            require(row.status == "offered", "SWAP_STATE", "A counteroffer can be made only once; otherwise start a new request", 409)
            second, shift = assignment(db, publication, value.assignment_id, person_id)
            first = db.get(m.Assignment, row.first_assignment_id)
            require(shift.id != first.shift_id, "INVALID_SWAP", "Choose a different session")
            require(aware(row.expires_at) <= aware(second.start), "SWAP_EXPIRY", "The proposed expiry must precede both assignments")
            require_eligible(actor, Eligibility(db, publication).pair(row.first_assignment_id, second.id))
            require_unique_offer(db, row.department_id, row.first_assignment_id, person_id, row.id)
            row.second_assignment_id, row.recipient_id, row.recipient_person_id = second.id, actor.identity_id, person_id
            row.counteroffered_at, row.status = m.now(), "counteroffered"
        elif kind == "swap.confirm":
            own_person(db, actor)
            value = s.SwapNote.model_validate(command.payload)
            require(row.status == "counteroffered", "SWAP_STATE", "The recipient must acknowledge the offer before confirmation", 409)
            require(actor.identity_id == row.proposer_id, "FORBIDDEN", "Only the original proposer can confirm this swap", 403)
            require_eligible(actor, Eligibility(db, publication).pair(row.first_assignment_id, row.second_assignment_id,
                                                           recipient_id=row.recipient_person_id))
            row.confirmed_at, row.status = m.now(), "accepted"
        elif kind == "swap.prepare":
            require_role(actor, "coordinator")
            value = s.SwapPrepareInput.model_validate(command.payload)
            result = prepare(db, actor, row, value)
        else:
            require(False, "UNKNOWN_COMMAND", "Unsupported swap command")
    if kind != "swap.prepare":
        row.revision += 1
    if kind in {"swap.withdraw", "swap.reject"}:
        archive_amendment(db, row)  # after the revision: the swap row's guard takes status and revision in one write
    reason = optional_swap_note(kind, value.reason) if kind in OPTIONAL_NOTE_COMMANDS else value.reason
    event(db, actor, row, kind.removeprefix("swap."), reason)
    if kind == "swap.confirm" and db.get(m.Department, actor.department_id).swap_auto_prepare:
        automatically_prepare(db, row)
    return {**result, "swap": projection(db, row)}


UNDOABLE = {"reject", "withdraw", "counteroffer", "accept", "confirm"}


def undo(db, actor, row, reason):
    """Undo this person's latest step (decline, withdraw, offer in return, confirm) as a compensating, forward-only
    action: the swap is closed (already, for decline and withdraw; withdrawn otherwise) and a NEW swap is inserted at the
    earlier stage, carrying exactly the consent that was valid then and linked to this one. Nothing is moved backwards
    (the 0005 guard). Only before the swap was prepared into a rota change, and only while it could still go ahead."""
    last = db.scalar(select(m.SwapEvent).where(m.SwapEvent.swap_id == row.id)
                     .where(m.SwapEvent.action.not_in(("prepare_refused", "still_waits")))
                     .order_by(m.SwapEvent.created_at.desc(), m.SwapEvent.seq.desc()).limit(1))
    require(last is not None and last.action in UNDOABLE and last.actor_id == actor.identity_id, "SWAP_UNDO_UNAVAILABLE",
            "Only your own latest step on this swap can be undone", 409)
    require(row.workspace_id is None, "SWAP_UNDO_UNAVAILABLE", "The rota change is already prepared; withdraw or decline it instead", 409)
    require(not db.scalar(select(m.SwapRequest.id).where(m.SwapRequest.reopened_from_id == row.id)), "SWAP_UNDO_UNAVAILABLE",
            "This step was already undone", 409)
    if last.action in {"reject", "withdraw"}:
        require(row.status in {"rejected", "withdrawn"}, "SWAP_UNDO_UNAVAILABLE", "This swap has moved on since", 409)
        stage = "accepted" if row.confirmed_at else "counteroffered" if row.counteroffered_at else "offered"
    elif last.action == "confirm":
        require(row.status == "accepted", "SWAP_UNDO_UNAVAILABLE", "This swap has moved on since", 409)
        stage = "counteroffered"
    else:
        require(row.status == "counteroffered", "SWAP_UNDO_UNAVAILABLE", "The duty transfer has already been confirmed"
                if row.kind == "give" else "The pair has already been confirmed", 409)
        stage = "offered"
    later = stage in {"counteroffered", "accepted"}
    recipient_person_id = None if row.open_offer and not later else row.recipient_person_id
    again = m.SwapRequest(kind=row.kind, open_offer=row.open_offer,
                          department_id=row.department_id, publication_id=row.publication_id, proposer_id=row.proposer_id,
                          proposer_person_id=row.proposer_person_id, recipient_person_id=recipient_person_id,
                          first_assignment_id=row.first_assignment_id, expires_at=row.expires_at, reason=row.reason, status=stage,
                          recipient_id=row.recipient_id if later else None,
                          second_assignment_id=row.second_assignment_id if later else None,
                          counteroffered_at=row.counteroffered_at if later else None,
                          confirmed_at=row.confirmed_at if stage == "accepted" else None, reopened_from_id=row.id)
    publication = assert_live(db, again)  # unexpired, current publication, both people still on staff, both duties still offerable
    require_unique_offer(db, row.department_id, row.first_assignment_id, recipient_person_id, row.id)
    if row.status not in OPEN_STATES:
        require_offer_capacity(db, row.department_id, row.proposer_id)
    if recipient_person_id is not None:
        preview = Eligibility(db, publication)
        require_eligible(actor, preview.pair(again.first_assignment_id, again.second_assignment_id,
                                    recipient_id=recipient_person_id) if later else
                         preview.recipient(again.first_assignment_id, recipient_person_id, aware(again.expires_at), again.kind))
    notice_key = f"swap:{row.id}:{row.revision}:{last.action}"
    if row.status in OPEN_STATES:  # an offer in return or a confirmation: this swap closes forward
        row.status = "withdrawn"
        row.revision += 1
    db.flush()
    db.add(m.SwapEvent(swap_id=row.id, actor_id=actor.identity_id, action="undo", pair_hash=pair_hash(row), reason=reason))
    db.add(again)
    db.flush()
    event(db, actor, again, "reopened", reason, notify=not supersede_outbox(db, actor, notice_key))
    return again


def validate_publication(db, workspace):
    row = db.scalar(select(m.SwapRequest).where(m.SwapRequest.workspace_id == workspace.id))
    if row is None:
        return None
    publication = assert_live(db, row)
    require(row.status == "reviewing" and row.confirmed_at is not None and row.counteroffered_at is not None,
            "SWAP_CONSENT_REQUIRED", "Both unexpired staff consents must remain active through publication", 409)
    require(workspace.base_publication_id == publication.id and row.expected_content_hash == expected_content(db, publication, row)
            and row.expected_content_hash == semantic_content(workspace_shifts(db, workspace.id)),
            "SWAP_CONTENT_CHANGED", "Candidate no longer contains only the exact consented duties; start a new request", 409)
    # A change that an earlier release prepared has none of them: every check of it asked too little, and so would the
    # version it publishes. Both people agree again and it is prepared anew.
    from .rota_adjustments import lost_adjustments
    require(not lost_adjustments(workspace, publication), "SWAP_RULES_MISSING",
            "This swap's change does not hold the limits and targets exactly as they were approved for this rota. "
            "A coordinator or approver can decline it in Requests; then both people can agree again. "
            "Change limits or targets in a change of their own.", 409)
    return row


def published(db, actor, row, publication_id, reason):
    if row is not None:
        row.status, row.result_publication_id = "published", publication_id
        row.revision += 1
        event(db, actor, row, "published", reason)
