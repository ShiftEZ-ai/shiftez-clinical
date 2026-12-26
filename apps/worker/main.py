"""Durable inbox/email outboxes and bounded validation/generation worker."""
from collections import deque
from collections.abc import Mapping
import argparse
import copy
import json
import os
import sys
import socket
from datetime import timedelta
import logging
from pathlib import Path
import time
import threading
import zlib
from types import SimpleNamespace
from weakref import WeakKeyDictionary
from zoneinfo import ZoneInfo
import httpx
import apps.api.services.catalogue_proof_identity as proof_identity
from sqlalchemy import Text, and_, case, cast, delete, event, func, inspect, literal, literal_column, or_, select, text, tuple_, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import OperationalError, SQLAlchemyError
from sqlalchemy.orm import defer, load_only
from sqlalchemy.orm.attributes import set_committed_value
from apps.api import models as m
from apps.api.auth import Actor, current_roles, department_roles, roles_of
from apps.api.services import duty_reminders, generation_sequence, published_cover_alerts
from apps.api.services.common import may_name_swap
from apps.api.services.hand_over import entry_of as handed_over_entry, handed_over_since, noted as with_hand_over
from apps.api.services.organisation_pause import not_paused
from apps.api.services.recovery_wait import KEY as RECOVERY_WAIT, recovery_wait
from apps.api import live
from apps.api.db import (DatabaseCommitUnconfirmed, DatabaseWriteDeferred, DatabaseWriteTimeout, allow_long_idle,
                         bind_organisation, is_transient_database_error, make_engine, organisation_engine, retry_write,
                         transaction)
from apps.api.logging_setup import configure_logging
from apps.api.settings import Settings, env_alias
from apps.api.schema import require_current_schema
from apps.api.serialization import (CANDIDATE_EVIDENCE_REF, GENERATION_RECOVERY_MARKER, JOB_GENERATION_CURRENCY, JOB_RESULT_VISIBILITY,
                                    VALIDATION_PRIORITY_KEY,
                                    clear_generation_recovery_marker, damaged_generation_context, generation_currency_inputs,
                                    job_progress_record, progress_mapping, progress_stage,
                                    job_read_metadata, json_value)
from apps.api.snapshots import currency_hint, fingerprint
from apps.api.version import build
from apps.api.errors import Problem
from apps.api.services.generation_resume import (clear_candidate_evidence, clear_generation_resume,
                                                 prune_generation_resume, resume_current,
                                                 resume_expired, has_generation_checkpoint, generation_resume_available, may_run,
                                                 requester_refused,
                                                 GENERATION_RUN_ERROR_RESULTS, RESUMABLE_GENERATION_RESULTS,
                                                 damaged_checkpoint, damaged_generation_result, damaged_generation_resume,
                                                 attempts_left, damaged_search_control,
                                                 generation_search_receipt, search_seconds, checkpoint_belongs, proposal_digest)
from apps.api.services.generation_scope import require_generation_sessions_in_scope
from apps.api.services.job_slots import (CHECK_KINDS, INTERACTIVE_KINDS, check_slot_limit, expire_validation, expired_lease,
                                         queued_job_admission)
from packages.domain.generation import generate
from packages.domain.generation_outcome import DIAGNOSTIC_PROPOSAL_MESSAGE, generation_outcome, unvalidated_checkpoint
from packages.domain.input_manifest import digest
from packages.domain.validation import evaluate
from packages.domain.time import aware
from packages.domain.solver_resume import paused_cycle_collection
from packages.domain.worker_contract import JOB_LEASE_SECONDS
from packages.contracts import schemas as s
from packages.contracts.schemas import AutoscheduleBestScore, FEEDBACK_LIMITS, REQUEST_STAGE_LABELS, RecoveryWait
from apps.process_memory import memory_probe as _memory_probe, release_memory
from . import organisation_faults
from .failure_logging import failure_code, job_exception_fields
from .orderly_stop import HandedOver, OrderlyStop

log = logging.getLogger("rota.worker")

_GENERATION_STAGE_KEYS = tuple(s.GENERATION_PROGRESS_STAGES)
_GENERATION_SEARCH_STAGE_START = _GENERATION_STAGE_KEYS.index('finding')
_GENERATION_SCORING_STAGE_START = _GENERATION_STAGE_KEYS.index('scoring')


def _generation_stage_index(stage):
    try:
        index = _GENERATION_STAGE_KEYS.index(stage)
    except ValueError:
        return None
    return (_GENERATION_SEARCH_STAGE_START
            if _GENERATION_SEARCH_STAGE_START <= index < _GENERATION_SCORING_STAGE_START else index)


def _preserve_generation_stage(previous, progress, *, live=False):
    previous_stage = progress_stage(previous)
    current_stage = progress_stage(progress)
    display = progress_mapping(progress, live=live)
    previous_index = _generation_stage_index(previous_stage)
    current_index = _generation_stage_index(current_stage)
    if previous_index is not None and (current_index is None or current_index < previous_index):
        current_stage = previous_stage
    if display is None:
        return {'stage': current_stage} if current_stage is not None else None
    if current_stage is not None and current_stage != display.get('stage'):
        return {**display, 'stage': current_stage}
    return display


class InteractiveWriteRefused(Problem):
    def __init__(self):
        super().__init__(500, 'INTERACTIVE_WRITE_REFUSED', 'An interactive job may record only its own result')


def _refuse_rota_writes(db, *, preview_savepoint=False):
    """An interactive-lane session may write only job rows; planner_preview's savepoint is always rolled back."""
    @event.listens_for(db, 'before_flush')
    def refuse(session, _context, _instances):
        # Only planner_tools.preview's own savepoint, which it always rolls back, may flush rota rows.
        if preview_savepoint and session.info.get('_planner_preview') and session.in_nested_transaction():
            return
        rows = (*session.new, *session.deleted, *(row for row in session.dirty if session.is_modified(row)))
        if any(not isinstance(row, m.Job) for row in rows):
            raise InteractiveWriteRefused()


def _release_job_memory(claim=None):
    release_memory()
    _memory_probe('after_job', claim)


def _name(db, person_id):
    person = db.get(m.Person, person_id) if person_id else None
    return person.display_name if person else "someone"


def publication_wishes(db, publication):
    """Index the publication's in-force wish decisions once for the whole recipient batch."""
    from collections import defaultdict
    outcomes = defaultdict(list)
    if 'wishes' in publication.snapshot:
        from apps.api.services.schedule import in_force_snapshot
        rows = ((w['person_id'], w['outcome']) for w in in_force_snapshot(db, publication)['wishes'])
    else:
        rows = db.execute(select(m.StaffWish.person_id, m.StaffWish.outcome).where(m.StaffWish.publication_id == publication.id))
    for person_id, outcome in rows:
        outcomes[person_id].append(outcome)
    return outcomes


def wish_line(db, publication, identity, outcomes_by_person=None):
    """How this publication decided the reader's own wishes (the words the Requests page uses), or nothing."""
    if not identity.person_id:
        return ""
    outcomes = (publication_wishes(db, publication) if outcomes_by_person is None else outcomes_by_person).get(identity.person_id, [])
    if not outcomes:
        return ""
    words = [f"{outcomes.count(k)} {label}" for k, label in (("granted", "granted"), ("partly", "partly granted"), ("declined", "not granted")) if k in outcomes]
    return f" Your preferences: {', '.join(words)}. Open Requests for each one."


def _get(db, model, ident):
    return db.get(model, ident) if ident is not None else None


def describe(db, event, publication, identity, *, wishes=None, rota_label=None, cover_duty=None):
    """Plain notification text: what happened, to whom, and where to look. Never private reasons."""
    own = identity.person_id and identity.person_id == event.payload.get("person_id")
    if event.kind == "rule":
        return "Rule proposal or decision", "Open Rules to review the current version."
    if event.kind == "bulk_review":
        return "Bulk changes need an independent reviewer", "Open Bulk editor to review the pending changes."
    if event.kind == duty_reminders.KIND:
        # Stored text names no time: a moved or lost duty never leaves a stale start in the Inbox. Current
        # clients show the live start from the Inbox link; predecessor tabs never receive this row.
        return 'Duty reminder', 'Your published duty starts soon. Open it for the current time and details.'
    if event.kind == published_cover_alerts.KIND:
        return published_cover_alerts.describe(cover_duty, event.payload.get('duties', 1))
    if event.kind == "generation_finished":
        title = {
            'complete': 'Auto-schedule result ready',
            'partial': 'Auto-schedule finished with gaps',
            'needs_more_time': 'Auto-schedule needs more time',
            'infeasible': 'Auto-schedule found conflicting requirements',
            'failed': 'Auto-schedule could not finish',
        }[event.payload['outcome']]
        # An event written before its cause was kept has no advice to give.
        stop = event.payload.get('stop_code')
        return title, s.job_stop('generation', stop)['message'] if stop else 'Open Auto-schedule to review the run.'
    if event.kind == "feedback":
        status = event.payload["status"]
        message = f"Your report {event.payload['feedback_id']} is {status.replace('_', ' ')}"
        if status == "fixed" and event.payload.get("resolved_in"):
            message += f" in {event.payload['resolved_in']}"
        return "Your feedback was updated", message + ". Open My feedback for the details."
    if publication:
        changes = (event.payload.get('person_changes') or {}).get(identity.person_id)
        if changes:
            zone = publication.snapshot.get('timezone', 'UTC')
            was = '; '.join(duty_text(d, zone) for d in changes['removed']) or 'No duty'
            now = '; '.join(duty_text(d, zone) for d in changes['added']) or 'No duty'
            suffix = ' A newer rota has since replaced this version.' if not publication.current else ''
            # SW3-B-08: the rota is named (a person can be on several).
            from apps.api.services.common import neutral_rota_name
            workspace = db.get(m.Workspace, publication.workspace_id)
            name = rota_label or (neutral_rota_name(workspace.name) if workspace else f"Version {publication.sequence}")
            return f'Your duties in {name} changed', notification_summary('', [('Was: ', was), ('Now: ', now)],
                suffix + ' Open Schedule for the full change.')
        workspace = db.get(m.Workspace, publication.workspace_id)
        from apps.api.services.common import neutral_rota_name
        name = rota_label or (neutral_rota_name(workspace.name) if workspace else f"Version {publication.sequence}")
        if not publication.current:
            return f"{name} was replaced", "A newer version of this rota is published. Open Schedule for the current duties."
        return f"{name} published", "The rota is final. Open Schedule or Home to see your duties." + wish_line(db, publication, identity, wishes)
    if event.kind == 'credential_impact':
        name = _name(db, event.payload.get('person_id'))
        zone = db.get(m.Organisation, db.get(m.Department, event.department_id).organisation_id).timezone
        duties = '; '.join(duty_text(d, zone) for d in event.payload.get('sessions', []))
        return 'Published duties need an eligibility review', notification_summary(
            f"{event.payload['count']} published duties affected for ", [('', name), ('', duties)],
            ' Open Schedule to arrange cover.')
    if event.kind == 'absence_approved':
        return ('Your absence was approved' if own else f"Absence approved for {_name(db, event.payload.get('person_id'))}"), spans_text(db, event) + 'The approved rota change is ready to publish. Published duties change when it is published.'
    if event.kind == "swap" and event.payload.get('notice'):
        if event.payload['notice'] == 'no_recipients':
            from apps.api.services.swaps import AUDIENCE_NOTICE_TITLE, UNKNOWN_AUDIENCE_REASON, stored_audience_reason
            return AUDIENCE_NOTICE_TITLE, (stored_audience_reason(event.payload.get('no_eligible_recipients_reason'))
                                           or UNKNOWN_AUDIENCE_REASON)
        if event.payload['notice'] == 'audience_failed':
            from apps.api.services.swaps import AUDIENCE_FAILED_MESSAGE, AUDIENCE_FAILED_TITLE
            return AUDIENCE_FAILED_TITLE, AUDIENCE_FAILED_MESSAGE
        if event.payload['notice'] == 'ended':
            from apps.api.services.swaps import ALREADY_DONE, can_offer, reason_for
            row = db.get(m.SwapRequest, event.payload['swap_id'])
            zone = db.get(m.Organisation, db.get(m.Department, event.department_id).organisation_id).timezone
            own = identity.person_id is not None and identity.person_id in event.payload['person_ids']
            done = event.payload['reason'] == ALREADY_DONE
            return (f"{'Your' if own else 'A'} {'give-away' if row.kind == 'give' else 'swap'} {'is already done' if done else 'ended'}",
                    notification_summary('', [('', duty_text(duty, zone)) for duty in event.payload['duties']],
                        ended_words(event, reason_for(event.payload['reason'], event.payload.get('detail'), identity.person_id, not own))
                        + (' The duty can be offered again.' if own and can_offer(db, row, identity.person_id) else '')))
        if event.payload['notice'] in {'approval_due', 'still_waits'}:
            row = db.get(m.SwapRequest, event.payload['swap_id'])
            zone = db.get(m.Organisation, db.get(m.Department, event.department_id).organisation_id).timezone
            if event.payload['notice'] == 'still_waits':
                return (f"This agreed {'give-away' if row.kind == 'give' else 'swap'} still waits for approval",
                        notification_summary('', [('', duty_text(duty, zone)) for duty in event.payload['duties']],
                            ' Both people agreed. It can be approved until the first duty begins. '
                            'Until then either person can withdraw it in Requests.'))
            step = db.info['swap_steps'][event.id]
            return (f"{'Give-away' if row.kind == 'give' else 'Swap'} still waits for {'approval' if step == 'approve' else 'a coordinator'}",
                    notification_summary('', [('', duty_text(duty, zone)) for duty in event.payload['duties']],
                        ' Both people agreed. If it is not published before the first duty begins, it ends and the published rota '
                        'counts. ' + SWAP_STEP_WORDS[step]))
        if event.payload['notice'] == 'ended_earlier':
            zone = db.get(m.Organisation, db.get(m.Department, event.department_id).organisation_id).timezone
            duties = [('', duty_text(duty, zone)) for duty in event.payload['duties'][:3]]
            more = len(event.payload['duties']) - len(duties)
            one = len(event.payload['duties']) == 1
            return ('A swap ended when the rota changed' if one else f"{len(event.payload['duties'])} swaps ended when the rota changed",
                    notification_summary('', duties, (f' And {more} more.' if more else '') + (
                        ' This swap ended when another change was published. If you still want it, offer it again.' if one else
                        ' These swaps ended when another change was published. If you still want one, offer it again.')))
        return 'Your swap offer needs a new duty', 'The offered duty changed in the published rota. Open Requests to choose a current duty.'
    if event.kind == "swap":
        from apps.api.services.notification_names import swap_step, swap_text
        row = _get(db, m.SwapRequest, event.payload.get("swap_id"))
        open_step = event.payload.get("open_offer_step")
        if open_step:
            label = "give-away" if row and row.kind == "give" else "swap"
            if open_step == "taken":
                return f"Open {label} offer taken", "A colleague responded first. Confirmation from the proposer is still needed."
            response = ("accept without offering a duty in return" if label == "give-away" else
                        "offer one of their own duties in return")
            return f"Open {label} offer", (f"An open {label} offer is available. Eligible colleagues can {response}; "
                                          "the proposer then confirms.")
        step = event.event_key.rsplit(":", 1)[-1]
        title, text = swap_step(row.kind if row else "exchange", step)
        a, b = (_name(db, row.proposer_person_id), _name(db, row.recipient_person_id)) if row else ("someone", "a colleague")
        # Speak to the reader: "You offered…" rather than their own name.
        if row and identity.person_id == row.proposer_person_id:
            a = "you"
        elif row and identity.person_id == row.recipient_person_id:
            b = "you"
        return title, swap_text(text, a, b)
    if event.kind == "announcement":
        from apps.api.services.announcements import notification_text
        content = _get(db, m.DepartmentContent, event.payload.get("content_id"))
        return notification_text(content)
    if event.kind == "self_approval":
        from apps.api.services.independence import LABELS, SELF_GRANT_ACTION, SELF_GRANT_LABEL
        actor = _get(db, m.Identity, event.payload.get("actor_id"))
        action = event.payload.get("action")
        label = SELF_GRANT_LABEL if action == SELF_GRANT_ACTION else LABELS.get(action, "A decision")
        allowed = "because no other admin is available" if action == SELF_GRANT_ACTION else "by a self-approval permission"
        return (f"{actor.display_name if actor else 'Someone'} decided their own work",
                f"{label} · allowed {allowed}. "
                "Open the Audit log for the reason and the record.")
    if event.kind == "returned":
        workspace = _get(db, m.Workspace, event.payload.get("workspace_id"))
        note = (workspace.return_note or {}) if workspace else {}
        return (f"{workspace.name if workspace else 'A rota'} returned to the coordinator",
                f"{note.get('by_name') or 'An approver'} sent it back to draft"
                + (f": “{note['reason'][:300]}”" if note.get('reason') else '') + ". Open Schedule to change it, check it and submit it again.")
    if event.kind == "review" and event.payload.get("action") == "changes_overtaken":
        return overtaken_changes(db, event)
    if event.kind == "review":
        workspace = _get(db, m.Workspace, event.payload.get("workspace_id"))
        if event.payload.get("action") == "submitted":
            return f"{workspace.name if workspace else 'A rota'}: ready for review", "Open Schedule to review the pending step."
        return f"{workspace.name if workspace else 'A rota'}: review step done", "Open Schedule to see the next step."
    request = db.get(m.RequestRecord, event.payload.get("request_id")) if event.payload.get("request_id") else None
    if request:
        from apps.api.services.availability import REQUEST_STAGE
        from apps.api.services.training import change_people
        own = identity.person_id is not None and identity.person_id in change_people(db, request)
        request_kind = event.payload.get("request_kind", request.kind)
        status = event.payload.get("request_status", "submitted" if event.event_key.startswith("request:") else "updated")
        kind = "availability for overtime" if request_kind == "overtime_availability" else request_kind.replace("_", " ")
        who = "Your" if own else f"{_name(db, request.person_id)}'s"
        if request_kind == 'absence_report':
            zone = db.get(m.Organisation, db.get(m.Department, event.department_id).organisation_id).timezone
            action = (request.details or {}).get('replace_action') or {}
            issued = _get(db, m.Publication, action.get('publication_id')) if action else None
            duty = swaps_summary(issued, action.get('assignment_id')) if issued else None
            label = duty_text(duty or {'start': request.start, 'end': request.end, 'type': 'Duty'}, zone)
            if status == 'submitted':
                return ('Your absence report was sent' if own else f"{_name(db, request.person_id)} can't make this duty"), f'{label}. Waiting for an approver; the coordinator can arrange cover with Replace in Schedule.'
            if status == 'approved':
                return ('Your absence report was approved' if own else f"Absence approved for {_name(db, request.person_id)}"), f'{label}. The absence is recorded. ' + ('Your coordinator arranges cover.' if own else 'Open Schedule and choose Replace for this duty.')
        if status == "submitted":
            decider = "A coordinator" if request_kind == "overtime_availability" else "An approver"
            return (f"Your {kind} request was sent" if own else f"New {kind} request from {_name(db, request.person_id)}"), f"{decider} decides it under Requests."
        status = REQUEST_STAGE_LABELS.get(REQUEST_STAGE.get(status), status).lower()
        return f"{who} {kind} request was {status}", ""
    if event.kind == "availability":
        if getattr(event, 'event_key', '').startswith('availability-retracted:'):
            return ("Your leave or absence was removed" if own else f"Leave or absence removed for {_name(db, event.payload.get('person_id'))}"), "It no longer marks the person unavailable. Published duties have not changed."
        return ("Your leave or absence was recorded" if own else f"Leave or absence recorded for {_name(db, event.payload.get('person_id'))}"), spans_text(db, event) + ("Your coordinator arranges cover if you are on a published rota then." if own else "Check coverage in Schedule; the published rota is not changed automatically.")
    status = event.payload.get("pattern_status", "proposed")
    if status in {"active", "declined"}:
        who = "Your" if own else f"{_name(db, event.payload.get('person_id'))}'s"
        return f"{who} weekly unavailability was {'approved' if status == 'active' else 'declined'}", ""
    if getattr(event, "event_key", "").endswith(":undone"):
        return "Weekly unavailability decision undone", "The pattern is waiting for a decision again under Requests."
    return f"Weekly unavailability to approve for {_name(db, event.payload.get('person_id'))}", "Open Requests to approve or decline it."


SWAP_STEP_WORDS = {
    'approve': 'Open Requests to decide.', 'prepare': 'Prepare its rota change in Requests.',
    'send': 'Its rota change is a draft. Send it for approval.', 'publish': 'It is approved. Publish it.',
    'nobody': 'Nobody can approve it: whoever may has worked on it or is one of the two. Ask for another approver or decline it.'}


def ended_words(event, said):
    """The end of a swap as it reads when it is sent: a worker that comes back late speaks of a duty that has begun."""
    moved, start = event.payload.get('moved'), event.payload.get('duty_start')
    if start is not None and aware(start) <= m.now() and not moved:
        return f' It ended before its first duty began. {said} Nothing was swapped, the published rota counted.'
    return f" {said} The published rota counts{'' if moved else ', nothing was swapped'}. Open Schedule for the current duties."


def notification_summary(prefix, parts, suffix):
    """Reserve labels and action within the existing inbox storage contract; full lists stay structured."""
    room = m.Notification.__table__.c.message.type.length - len(prefix + suffix) - sum(len(label) + 2 for label, _ in parts)
    words = []
    for index, (label, value) in enumerate(parts):
        limit = room // (len(parts) - index)
        clipped = value if len(value) <= limit else value[:max(0, limit - 1)] + '…'
        words.append(label + clipped + '. ')
        room -= len(clipped)
    return prefix + ''.join(words).rstrip() + suffix


def overtaken_changes(db, event):
    """The author of waiting changes: another change was published first. Duties only, never who was on them."""
    zone = db.get(m.Organisation, db.get(m.Department, event.department_id).organisation_id).timezone
    ended, again = event.payload['ended'], event.payload['send_again']
    if not ended:
        return ('Send your changes again', f"The published rota changed first, so {again} of your changes went back to the list. "
                'Open Schedule to check and send again.')
    title = 'A change you prepared ended' if len(ended) == 1 else f'{len(ended)} changes you prepared ended'
    parts = [('', f"{duty_text(row, zone)}: {row['message']}") for row in ended[:2]]
    more = f' {len(ended) - 2} more.' if len(ended) > 2 else ''
    return title, notification_summary('', parts, more + (f' {again} to send again.' if again else '')
                                       + ' Open Schedule to see what is there now.')


def duty_text(duty, zone):
    from zoneinfo import ZoneInfo
    start, end = aware(duty['start']).astimezone(ZoneInfo(zone)), aware(duty['end']).astimezone(ZoneInfo(zone))
    place = f" · {duty['location']}" if duty.get('location') else ''
    return f"{duty['type']}{place} · {start:%a %d %b %Y %H:%M}–{end:%H:%M}"


def spans_text(db, event, limit=3):
    """An amendment's absences for one person, each once with its year ("Tue 07 Sep 2027 08:00–12:00. "), or ''."""
    from zoneinfo import ZoneInfo
    spans = event.payload.get('spans') or []
    if not spans:
        return ''
    zone = ZoneInfo(db.get(m.Organisation, db.get(m.Department, event.department_id).organisation_id).timezone)
    def one(span):
        a, b = aware(span['start']).astimezone(zone), aware(span['end']).astimezone(zone)
        return f"{a:%a %d %b %Y %H:%M}–{b:%H:%M}" if a.date() == b.date() else f"{a:%a %d %b %Y %H:%M} – {b:%a %d %b %Y %H:%M}"
    words = '; '.join(one(x) for x in spans[:limit]) + (f" and {len(spans) - limit} more" if len(spans) > limit else '')
    return words + '. '


def swaps_summary(publication, assignment_id):
    from apps.api.services.swaps import summary
    return summary(publication, assignment_id)


def recipients_of(db, event, publication, roles, identities=None):
    """Who is told about an event. Planners hear about everything; staff only about what involves them."""
    if event.kind == duty_reminders.KIND:
        iid = event.payload['recipient_id']
        return {iid} if 'staff' in roles.get(iid, ()) and (identities is None or iid in identities) else set()
    if event.kind == published_cover_alerts.KIND:
        return {iid for iid, held in roles.items() if 'coordinator' in held and (identities is None or iid in identities)}
    if event.kind == "bulk_review":
        from apps.api.services.bulk_staged import reviewers
        row = _get(db, m.BulkStaged, event.payload.get("staged_id"))
        if (row is None or row.department_id != event.department_id or row.status != "waiting"
                or aware(row.expires_at) <= m.now()):
            return set()
        return reviewers(db, row)
    if event.kind == "generation_finished":
        from apps.api.services.workspace_access import access_record
        job = db.get(m.Job, event.payload['job_id'], options=[defer(m.Job.input_snapshot), defer(m.Job.result)])
        if (job is None or job.kind != 'generation' or job.department_id != event.department_id
                or job.workspace_id != event.payload['workspace_id'] or 'coordinator' not in roles.get(job.requested_by, ())):
            return set()
        identity = db.get(m.Identity, job.requested_by)
        workspace = db.get(m.Workspace, job.workspace_id)
        if identity is None or identity.disabled or workspace is None:
            return set()
        access = access_record(db, workspace)
        if (access['visibility'] == 'private' or access['purpose'] == 'sandbox') and workspace.created_by != identity.id:
            return set()
        return {identity.id}
    if event.kind == "feedback":
        identity_id = event.payload.get("reporter_identity_id")
        identity = db.get(m.Identity, identity_id) if identity_id in roles else None
        return {identity_id} if identity is not None and not identity.disabled else set()
    if event.kind == "review" and event.payload.get("action") == "changes_overtaken":
        # The author; the coordinators once the author no longer plans here.
        author = event.payload["recipient_id"]
        planners = {iid for iid, held in roles.items() if "coordinator" in held and (identities is None or iid in identities)}
        return {author} & planners or planners
    if event.kind == "announcement":
        from apps.api.services import audiences
        from apps.api.services.independence import today
        content, day = _get(db, m.DepartmentContent, event.payload.get("content_id")), today(db, event.department_id)
        # Only the version that asked to be sent, and only while it is switched on and current.
        if (content is None or not content.active or content.revision != event.payload.get("revision")
                or content.starts_on > day or (content.ends_on is not None and day >= content.ends_on)):
            return set()
        return audiences.recipients(db, event.department_id, content.audience, day)
    if publication:
        from apps.api.services.notification_audience import publication_audience
        person_changes = (set(event.payload['person_changes'])
                          if event.payload.get('supersedes_id') and 'person_changes' in event.payload else None)
        return publication_audience(db, publication, roles, identities, exclude_identity_id=publication.published_by,
                                    person_changes=person_changes, event=event).identities
    elif event.kind == "swap" and event.payload.get("notice") == "approval_due":
        # The one who has the next step now, by the rule of that step.
        # Asked for one sign-in only (a push), it is still worked out for all: "nobody can" is about everybody.
        from apps.api.services.swaps import whose_step
        step, able = whose_step(db, db.get(m.SwapRequest, event.payload["swap_id"]))
        db.info.setdefault('swap_steps', {})[event.id] = step
        return able if identities is None else able & identities.keys()
    elif event.kind == "swap" and event.payload.get("notice") == "ended_earlier":
        # Only this person: planners were not waiting for it.
        if identities is None:
            identities = {i.id: i for i in db.scalars(select(m.Identity).where(m.Identity.id.in_(list(roles) or [""]), m.Identity.disabled.is_(False)))}
        return {iid for iid, identity in identities.items() if "staff" in roles[iid] and identity.person_id in event.payload["person_ids"]}
    elif event.kind == "swap":
        people = set(event.payload.get("person_ids", []))
    else:
        people = {event.payload.get("person_id")}
        if event.kind == "request" and event.payload.get("request_id"):
            from apps.api.services.training import change_people
            request = db.get(m.RequestRecord, event.payload["request_id"])
            if request is not None and request.department_id == event.department_id:
                people |= change_people(db, request)
    people.discard(None)  # sign-ins without a staff profile are not "the person" of an event
    if identities is None:
        identities = {i.id: i for i in db.scalars(select(m.Identity).where(m.Identity.id.in_(list(roles) or [""]), m.Identity.disabled.is_(False)))}
    staff_cache = None
    if event.kind == "swap" and event.payload.get("open_offer_step"):
        from apps.api.auth import _local_today
        from apps.api.services.swaps import staff_identity
        department = db.get(m.Department, event.department_id)
        staff_cache = {m.Identity: identities, m.Department: {department.id: department}, "roles": roles,
                       "today": _local_today(db, department.id),
                       m.Person: {p.id: p for p in db.scalars(select(m.Person).where(m.Person.id.in_(people)))}}
    return {iid for iid, identity in identities.items() if roles[iid] & {"coordinator", "approver"}
            or ((event.kind == "review" or event.payload.get("review_route")) and "programme_lead" in roles[iid])
            or (event.kind == "self_approval" and "auditor" in roles[iid])
            or ("staff" in roles[iid] and identity.person_id in people and (staff_cache is None or
                staff_identity(db, iid, identity.person_id, event.department_id, staff_cache)))}


def publication_labels(db, publication):
    """(swappers, label naming them, neutral label) for a swap amendment's publication; None for any other rota."""
    from apps.api.services.common import SWAP_NAME_READERS, neutral_rota_name, rota_names
    swap = db.scalar(select(m.SwapRequest).where(m.SwapRequest.workspace_id == publication.workspace_id))
    workspace = db.get(m.Workspace, publication.workspace_id) if swap else None
    if workspace is None:
        return None
    named = rota_names(db, SWAP_NAME_READERS, None, {workspace.id: workspace.name})[workspace.id]
    return {swap.proposer_person_id, swap.recipient_person_id}, named, neutral_rota_name(workspace.name)


def deliver_notifications(db, event, *, roles=None, identities=None, cover_duty=None):
    from apps.api.services import notification_audience
    if event.kind == "event":
        from apps.api.services import event_delivery
        event_delivery.deliver(db, event)
        return
    content = _get(db, m.DepartmentContent, event.payload.get("content_id")) if event.kind == "announcement" else None
    if event.kind == "announcement" and (content is None or content.kind != "link"):
        from apps.api.services import announcements, audiences
        from apps.api.services.independence import today
        # retry_write opens a fresh Session for each batch; keep this recipient cache batch-scoped.
        contexts = db.info.setdefault("announcement_recipient_contexts", {})
        key = (event.department_id, today(db, event.department_id))
        if key not in contexts:
            contexts[key] = audiences.recipient_context(db, *key)
        announcements.deliver(db, event, recipient_context=contexts[key])
        return
    if roles is None:
        roles = department_roles(db, event.department_id)
    publication = _get(db, m.Publication, event.payload.get("publication_id")) if event.kind == "publication" else None
    targets = recipients_of(db, event, publication, roles, identities)
    if publication is None:
        targets = notification_audience.filter_recipients(db, event, targets, identities,
            live_publication_id=cover_duty.publication_id if cover_duty is not None else None)
    # Who publishes a change can be the author of another one that it ended.
    if event.kind != "feedback" and event.payload.get("action") != "changes_overtaken":
        targets.discard(event.payload.get("actor_id"))
    done = set(db.scalars(select(m.Notification.identity_id).where(m.Notification.outbox_id == event.id)))
    remaining = sorted(targets - done)
    wishes = publication_wishes(db, publication) if publication and publication.current and remaining else {}
    labels = publication_labels(db, publication) if publication and remaining else None
    for identity_id in remaining:
        identity = db.get(m.Identity, identity_id)
        label = None
        if labels:
            swap_people, named, neutral = labels
            label = named if may_name_swap(roles.get(identity_id, ()), identity.person_id if identity else None, swap_people) else neutral
        title, message = describe(db, event, publication, identity, wishes=wishes, rota_label=label, cover_duty=cover_duty)
        db.add(m.Notification(outbox_id=event.id, identity_id=identity_id, title=title, message=message,
            **({"source_kind": "department_content", "source_id": content.id} if content is not None else {})))
    db.flush()


_cover_checked = WeakKeyDictionary()  # engine -> the clock minute in which nothing was due
_cover_look_ended = WeakKeyDictionary()  # engine -> the organisation a look ran out of time at: the next one starts after it


def due_cover_checks(engine, now, limit):
    """Cover alerts that are due, by organisation, looked for once in each clock minute, because looking reads every
    department's rotas. Sessions start on whole minutes, so an alert is still found on the first pass of the minute it is
    due. While something is found every pass looks again: a large backlog, or a write that was put off, never waits.

    An organisation whose look fails waits a minute for its next look, but not for its other notices. A look that takes
    too long makes way for the notices, and the next pass goes on with the organisations it did not reach."""
    from . import cover_alerts
    minute = now.replace(second=0, microsecond=0)
    if _cover_checked.get(engine) == minute:
        return {}
    resting = organisation_faults.resting(engine, 'notices') + organisation_faults.resting(engine, 'cover alerts')
    with transaction(engine) as db:
        organisations = list(db.scalars(select(m.Organisation.id).where(
            m.Organisation.paused_at.is_(None), m.Organisation.id.not_in(resting)).order_by(m.Organisation.id)))
    ended = _cover_look_ended.pop(engine, '')
    organisations.sort(key=lambda organisation_id: organisation_id <= ended)
    found, left, started = {}, limit, time.monotonic()
    for organisation_id in organisations:
        if time.monotonic() - started >= DISPATCH_SECONDS:
            return found
        _touch_alive_file()
        _cover_look_ended[engine] = organisation_id
        try:
            with transaction(organisation_engine(engine, organisation_id)) as db:
                checks = cover_alerts.due_checks(db, organisation_id, now, left)
        except Exception as exc:
            if not organisation_faults.failed(engine, 'cover alerts', organisation_id, exc, 'cover_alert_look_failed'):
                continue
            if organisation_faults.database_fault(exc):
                raise
            return found
        if checks:
            found[organisation_id] = checks
            left -= len(checks)
            if left <= 0:
                break
    _cover_look_ended.pop(engine, None)
    organisation_faults.passed(engine, 'cover alerts')
    if not found:
        _cover_checked[engine] = minute
    return found


def organisations_to_notify(db):
    """The organisations with a notice to deliver or to recheck, the one that waited longest first."""
    from apps.api.services import announcements, events
    waiting = db.scalars(select(m.Department.organisation_id).join(m.Outbox, m.Outbox.department_id == m.Department.id).where(
        m.Outbox.state.in_(['queued', 'retry']), m.Outbox.kind.not_in(('email', 'push', 'push_test')),
        m.Outbox.payload['audience_pending'].as_boolean().is_not(True), not_paused(m.Outbox.department_id),
        m.Outbox.next_attempt_at <= m.now()).group_by(m.Department.organisation_id).order_by(func.min(m.Outbox.created_at)))
    return list(dict.fromkeys([*waiting, *announcements.unreconciled(db), *events.unreconciled(db)]))


_dropped_alerts_looked = WeakKeyDictionary()


def catch_up_dropped_alerts(engine):
    """Whether alerts an earlier version dropped now wait to be sent. Asked at the start of a worker and every 10 minutes,
    as an earlier version may still run during an update. No fault in here reaches the ordinary notifications."""
    from . import cover_alerts
    if time.monotonic() - _dropped_alerts_looked.get(engine, -3600.0) < 600:
        return False
    _dropped_alerts_looked[engine] = time.monotonic()
    try:
        with transaction(engine) as db:
            organisations = cover_alerts.organisations_with_dropped(db, m.now())
    except Exception as exc:
        organisations = []
        _catch_up_failed(engine, exc)
    waiting = False
    for organisation_id in organisations:
        try:
            # The duties are looked up, and each check marked for good, only under the organisation's own name.
            found, unreadable = retry_write(organisation_engine(engine, organisation_id),
                                            lambda db: cover_alerts.catch_up(db, organisation_id, m.now()))
        except Exception as exc:
            if _catch_up_failed(engine, exc):
                break
            continue
        waiting |= found
        for outbox_id in unreadable:  # marked by now, so each is named once and never read again
            log.warning('cover_alert_check_unreadable', extra={'outbox_id': outbox_id})
    return waiting


def _catch_up_failed(engine, exc):
    """Log it. Whether the database was busy or away: then nothing was marked, and a minute later it is asked again."""
    log.warning('cover_alert_catch_up_failed', extra={'error_code': type(exc).__name__})
    away = organisation_faults.everyones(exc)
    if away:
        _dropped_alerts_looked[engine] -= 540
    return away


def dispatch_pending(engine):
    departments = dispatch_due(engine)
    if catch_up_dropped_alerts(engine):
        departments |= dispatch_due(engine)
    return departments


# After this long a pass goes on to other work. The next one starts with the organisation that then waited longest.
DISPATCH_SECONDS = 30


def dispatch_due(engine):
    """Deliver the due notices, each organisation's in a transaction of its own that names it.

    A fault of one organisation's notices does not hold up the others: it waits a minute. A fault of the
    whole database ends the pass and nobody waits."""
    limit = (engine.get_execution_options().get("rota_write_settings") or Settings()).worker_batch_size
    now = m.now()
    checks, reminders = due_cover_checks(engine, now, limit), {}
    with transaction(engine) as db:
        # Off until reminder consent exists. Turning it on needs a look in each organisation, as for cover alerts: this
        # transaction names none.
        for reminder in duty_reminders.due_checks(db, now, limit):
            reminders.setdefault(db.get(m.Department, reminder['department_id']).organisation_id, []).append(reminder)
        organisations = organisations_to_notify(db)
    departments, started, resting = set(), time.monotonic(), organisation_faults.resting(engine, 'notices')
    for organisation_id in dict.fromkeys([*organisations, *checks, *reminders]):
        if organisation_id in resting:
            continue
        _touch_alive_file()
        bound = organisation_engine(engine, organisation_id)
        cover, remind = checks.get(organisation_id, ()), reminders.get(organisation_id, ())
        try:
            departments |= (retry_write(bound, lambda db: dispatch_batch(db, limit, cover_checks=cover, reminders=remind))
                            if cover or remind else retry_write(bound, dispatch_batch))
        except Exception as exc:
            if organisation_faults.failed(engine, 'notices', organisation_id, exc, 'notice_dispatch_failed'):
                if organisation_faults.database_fault(exc):
                    raise
                return departments
        if time.monotonic() - started >= DISPATCH_SECONDS:
            break
    organisation_faults.passed(engine, 'notices')
    return departments


def swap_notice_outdated(db, event):
    """A swap that can no longer be offered again or approved in time asks for nothing, and one that has moved on, or whose
    change is made anew first, for nothing yet. That a swap ended is said however late it is (ended_words)."""
    notice, start = event.payload.get('notice'), event.payload.get('duty_start')
    if notice not in {'ended_earlier', 'approval_due', 'still_waits'} or start is None:
        return False
    if aware(start) <= m.now():
        return True
    from apps.api.services.swaps import AGREED_STATES, cannot_be_approved, effective_status
    row = db.get(m.SwapRequest, event.payload['swap_id']) if notice != 'ended_earlier' else None
    return row is not None and (effective_status(db, row) not in AGREED_STATES or cannot_be_approved(db, row))


def dispatch_batch(db, limit=None, *, cover_checks=(), reminders=()):
    """One organisation's bounded transaction, retaining per-event savepoints and retry evidence.

    The transaction names the organisation. One that names none yet takes the organisation that waited longest."""
    if limit is None:
        limit = (db.get_bind().get_execution_options().get("rota_write_settings") or Settings()).worker_batch_size
    require_current_schema(db)
    from apps.api.services import announcements, events as event_service
    organisation_id = db.info.get("rota_organisation_id")
    if organisation_id is None:
        organisation_id = next(iter(organisations_to_notify(db)), None)
        if organisation_id is None:
            return set()
        bind_organisation(db, organisation_id)
    from . import cover_alerts
    if cover_checks:
        cover_alerts.enqueue(db, cover_checks)
    if reminders:
        cover_alerts.enqueue(db, reminders, kind=duty_reminders.KIND)
    reconciled = announcements.reconcile(db, organisation_id)
    event_departments = event_service.reconcile(db, organisation_id)
    reconciled |= event_departments
    events = list(db.scalars(select(m.Outbox).where(
        m.Outbox.department_id.in_(select(m.Department.id).where(m.Department.organisation_id == organisation_id)),
        m.Outbox.state.in_(["queued", "retry"]), m.Outbox.kind.not_in(('email', 'push', 'push_test')),
        m.Outbox.payload["audience_pending"].as_boolean().is_not(True), not_paused(m.Outbox.department_id),
        m.Outbox.next_attempt_at <= m.now()).order_by(m.Outbox.created_at).limit(limit).with_for_update(skip_locked=True)))
    cover_duties = cover_alerts.prepare(db, events)
    recipients, departments = {}, set(reconciled)
    for event in events:
        try:
            if event.kind == duty_reminders.KIND:
                # Fresh per event, just before its own Inbox insert: an earlier event in this batch cannot
                # carry a stale assignment, consent or lead, and a failed check retries only this event.
                with db.begin_nested():
                    cover_duties[event.id] = duty_reminders.resolve(
                        db, event.department_id, {event.id: event.payload}).get(event.id)
            cover_duty = cover_duties.get(event.id)
            if isinstance(cover_duty, Exception):
                raise cover_duty
            if ((event.kind == published_cover_alerts.KIND and (cover_duty is None or aware(cover_duty.shift.start) <= m.now()))
                    or (event.kind == duty_reminders.KIND and (cover_duty is None or aware(event.payload['duty_start']) <= m.now()))
                    or (event.kind == 'swap' and swap_notice_outdated(db, event))):
                event.state, event.last_error = 'superseded', None
                event.revision += 1
                continue
            with db.begin_nested():
                if event.kind in {"announcement", "event"}:
                    deliver_notifications(db, event)
                elif event.kind == duty_reminders.KIND:
                    # One recipient: read its roles now rather than the department's batch-wide bindings.
                    iid = event.payload['recipient_id']
                    deliver_notifications(db, event, roles=roles_of(db, event.department_id, [iid]),
                        identities={i.id: i for i in db.scalars(select(m.Identity).where(
                            m.Identity.id == iid, m.Identity.disabled.is_(False)))}, cover_duty=cover_duty)
                else:
                    if event.department_id not in recipients:
                        roles = department_roles(db, event.department_id)
                        identities = {i.id: i for i in db.scalars(select(m.Identity).where(
                            m.Identity.id.in_(list(roles) or [""]), m.Identity.disabled.is_(False)))}
                        recipients[event.department_id] = (roles, identities)
                    roles, identities = recipients[event.department_id]
                    deliver_notifications(db, event, roles=roles, identities=identities, cover_duty=cover_duty)
                from apps.api.services import pwa
                with db.begin_nested():
                    pwa.queue_for_event(db, event)
                from .email_delivery import queue
                queue(db, event)
            event.state, event.last_error = "available_in_app", None
            event.attempts += 1
        except Exception as exc:
            # No private payloads or raw exception messages enter operator-visible logs.
            event.attempts += 1
            event.state = "failed" if event.attempts >= 5 else "retry"
            event.last_error = type(exc).__name__
            event.next_attempt_at = m.now() + timedelta(seconds=min(3600, 2 ** event.attempts))
            log.warning("outbox_dispatch_failed", extra={"outbox_id": event.id, "kind": event.kind, "attempts": event.attempts,
                                                         "state": event.state, "error_code": event.last_error})
        event.revision += 1
        departments.add(event.department_id)
        live.signal(db, event.department_id, scope="inbox", id=event.id)
    for department in departments:
        if department in reconciled:
            live.signal(db, department, scope="inbox", id=department)
        if department in event_departments:
            live.signal(db, department, scope="catalogue", id="events")
            live.signal(db, department, scope="availability")
    return departments


def planner_actor_for(db, claim):
    department = db.get(m.Department, claim['department_id'])
    identity = db.get(m.Identity, claim['requested_by'])
    return Actor(identity.id, department.id, department.organisation_id, identity.display_name,
                 current_roles(db, identity.id, department.id), identity.person_id, 'worker')


def queue_generation_outcome(db, job):
    if job.kind != 'generation' or job.status not in {'succeeded', 'failed'} or job.error_code == 'ACCESS_REVOKED':
        return
    from apps.api.serialization import job_outcome
    outcome = job_outcome(job.status, job.result)
    if outcome != 'cancelled':
        # The lease sequence survives damage to both requeue markers. A refusal before
        # the next lease can share the previous success's attempt number, but not its status.
        event_key = f'generation-finished:{job.id}'
        if job.attempts > 1 or job.status == 'failed':
            event_key += f':{job.status}:{job.attempts}'
        # The code its page and the API take the advice from (job_recovery): a fault its result names goes first.
        stop = s.job_stop_code(job.error_code if job.status == 'failed' else None,
                               job.result.get('status') if isinstance(job.result, Mapping) else None)
        db.add(m.Outbox(department_id=job.department_id, kind='generation_finished', event_key=event_key,
                        payload={'job_id': job.id, 'workspace_id': job.workspace_id, 'outcome': outcome,
                                 **({'stop_code': stop} if stop else {})}))


def resume_days(db, claim=None):
    if claim and 'resume_days' in claim:
        return claim['resume_days']
    settings = db.get_bind().get_execution_options().get('rota_write_settings') or Settings.from_env()
    return settings.generation_resume_days


def stale_generation_compiler(snapshot, *, check_policies=False):
    """Whether this build may not continue, recover or finish the run: compiler or frozen toolchain changed."""
    from apps.api.services.jobs import frozen_toolchain_stale
    from packages.domain.solver_rules import COMPILER_VERSION
    from packages.domain.generation import requires_strict_proof

    if frozen_toolchain_stale(snapshot) or damaged_generation_context(snapshot, check_policies=check_policies):
        return True
    if snapshot.get('generation_engine', 'legacy') == 'legacy' and not snapshot.get('_deferred_generation'):
        return requires_strict_proof(snapshot)
    version = snapshot.get('compiler_version')
    return (snapshot.get('generation_engine') == 'cp_sat' and version != COMPILER_VERSION
            and not (version is None and snapshot.get('_deferred_generation')))


def generation_refusal(db, job, *, snapshot=..., check_policies=False):
    identity = db.get(m.Identity, job.requested_by)
    if identity is None or identity.disabled or not may_run(db, identity, job):
        return 'ACCESS_REVOKED'
    snapshot = job.input_snapshot if snapshot is ... else snapshot
    if damaged_search_control(job, snapshot=snapshot) or stale_generation_compiler(
            snapshot, check_policies=check_policies):
        return 'STALE_SCHEDULER'
    return None


def discard_generation_candidate(job):
    """Reproject even unchanged damaged input without rewriting it or retaining a prior candidate's proof."""
    job.result = job.result_summary = None
    retained = dict(job.read_metadata) if isinstance(job.read_metadata, Mapping) else {}
    for key in ('_candidate_preparation_key', JOB_GENERATION_CURRENCY, JOB_RESULT_VISIBILITY):
        retained.pop(key, None)
    projected = job_read_metadata(job.input_snapshot, None)
    projected.setdefault('input_fingerprint', None)
    job.read_metadata = {**retained, **projected}


def search_spent(job, values):
    value = values.get('search_elapsed_seconds') if isinstance(values, Mapping) else None
    if job.kind == 'generation' and value is not None and not damaged_search_control(job):
        control = dict(job.search_control or {})
        control['spent_seconds'] = max(search_seconds(control.get('spent_seconds')), search_seconds(value))
        job.search_control = control


def needs_more_time(job):
    return {"status": "needs_more_time", "input_fingerprint": job.input_snapshot['fingerprint'],
            "algorithm_version": job.input_snapshot.get('compiler_version'),
            "additions": [], "removals": [], "optimality_proven": False,
            "solver_status": "UNKNOWN", "weighted_status": "UNKNOWN", "score_completed": False,
            "phase_timings": (progress_mapping(job.progress) or {}).get('phase_timings', {}),
            "search_elapsed_seconds": (job.search_control or {}).get('spent_seconds', 0)}


def matching_proposal(result, fingerprint):
    return bool(isinstance(result, dict) and result.get('status') in ('candidate_feasible', 'candidate_with_gaps')
                and result.get('input_fingerprint') == fingerprint
                and not (result.get('diagnostic_proposal') and result.get('status') == 'candidate_feasible'))


def validated_proposal(result, fingerprint):
    return matching_proposal(result, fingerprint) and not unvalidated_checkpoint(result)


def coerce_diagnostic_candidate(snapshot, result):
    diagnostic = bool((snapshot or {}).get('diagnostic_proposal') or (result or {}).get('diagnostic_proposal'))
    if diagnostic and result and result.get('status') == 'candidate_feasible':
        return {**result, 'status': 'candidate_with_gaps', 'optimality_proven': False,
                'message': DIAGNOSTIC_PROPOSAL_MESSAGE}
    return result


def review_allocation_quality(snapshot, result):
    from packages.domain.quotas import allocation_quality_limits, allocation_quality_receipt

    if (not result or result.get('status') not in {'candidate_feasible', 'candidate_with_gaps', 'unknown_time_limit'}
            or 'allocation_quality' in result):
        return result
    limits = allocation_quality_limits(snapshot)
    validation = result.get('validation') or {}
    quality = allocation_quality_receipt(limits, validation.get('quota_report'), rounds=validation.get('allocation_rounds', ()))
    return {**result, 'allocation_quality': quality} if quality else result


def recover_checkpoint_candidate(snapshot, result):
    """Rebuild visible validation for a checkpoint before exposing it for review."""
    if not result:
        return result
    if not result.get('checkpointed'):
        return review_allocation_quality(snapshot, coerce_diagnostic_candidate(snapshot, result))
    diagnostic = bool((snapshot or {}).get('diagnostic_proposal') or result.get('diagnostic_proposal'))
    from packages.domain.proposal_reconciliation import overlay

    additions = list(range(len(result.get('additions') or [])))
    removals = list(range(len(result.get('removals') or [])))
    candidate = overlay(snapshot, result, additions, removals)
    validation = evaluate(candidate, allocation_round_source=snapshot)
    status = 'candidate_with_gaps'
    if not diagnostic and validation.get('valid') and not validation.get('error_count'):
        status = 'candidate_feasible'
    return review_allocation_quality(snapshot, {**result, 'status': status, 'validation': validation,
        'optimality_proven': False,
        'message': (DIAGNOSTIC_PROPOSAL_MESSAGE
                    if diagnostic else 'Best schedule found before the run stopped. Review it before applying.')})


def _encoded_json_literal(dialect, payload):
    value = literal(payload, Text)
    return cast(value, m.Job.result.type) if dialect.name == 'postgresql' else value


def encoded_job_json(dialect, value):
    # Bind encoded JSON as text so the writer never walks the payload to bind a statement.
    return _encoded_json_literal(dialect, json.dumps(value))


def _completed_generation_evidence(snapshot, metadata, completed_at):
    """Keep both projections of a settled launch in step with the authoritative completion time."""
    manifest = snapshot.get('generation_manifest')
    if not isinstance(manifest, dict) or not isinstance(manifest.get('job'), dict):
        return snapshot, metadata
    completed = {**manifest, 'job': {**manifest['job'], 'completed_at': completed_at}}
    metadata = dict(metadata)
    for key in ('input_snapshot', 'result'):
        part = metadata.get(key)
        if isinstance(part, dict) and isinstance(part.get('generation_manifest'), dict):
            metadata[key] = {**part, 'generation_manifest': completed}
    return {**snapshot, 'generation_manifest': completed}, metadata


def prepare_candidate_write(dialect, result, *, retained_evidence=None):
    from apps.api.serialization import job_result_metadata, job_result_projection

    return (encoded_job_json(dialect, result),
            (job_result_metadata(result, include_error_detail=True),
             encoded_job_json(dialect, job_result_projection('generation', result, retained_evidence=retained_evidence)),
             not unvalidated_checkpoint(result)))


def generation_preparation_key(snapshot):
    from packages.domain.solver_resume import resume_key

    options = s.GenerationOptions.model_validate(snapshot.get('generation_options') or {})
    return resume_key(snapshot, options, False, bool(snapshot.get('diagnostic_proposal')))


def store_generation_candidate(job, result, preparation_key, *, projections=None):
    job.result = result
    if projections is not None:
        job.prepare_read_projections(result_projections=projections)
        inspect(job).info['read_projections_prepared'] = True
    if preparation_key is not None:
        metadata = job.read_metadata
        if not isinstance(metadata, Mapping):
            metadata = job_read_metadata(job.input_snapshot, result)
        # Retain the preparation binding after its disposable model expires.
        job.read_metadata = {**metadata, '_candidate_preparation_key': preparation_key}


def validated_saved_proposal(job, *, preparation_key=None):
    if not validated_proposal(job.result, job.input_fingerprint):
        return False
    if preparation_key is None:
        snapshot = job.input_snapshot
        if stale_generation_compiler(snapshot):
            return False
        if snapshot.get('generation_engine') != 'cp_sat':
            return True
        preparation_key = generation_preparation_key(snapshot)
    return (preparation_key is not None and isinstance(job.read_metadata, Mapping)
            and job.read_metadata.get('_candidate_preparation_key') == preparation_key)


def recover_saved_checkpoint(job, terminal, *, cache_expired=False):
    from packages.domain.cp_sat import (checkpoint_assignments, checkpoint_candidate, checkpoint_has_unexpected_errors,
                                       set_diagnostic_mode, valid_decision_prefix)
    from packages.domain.generation import assignment_fixed
    from packages.domain.generation_scope import population_allows, protects_existing, scope_receipt, selected_session_ids
    from packages.domain.proposal_reconciliation import participant
    from packages.domain.solver_resume import decompress_state, restore

    if not terminal or damaged_generation_result(terminal):
        return None
    status = terminal.get('status')
    translation_failed = status == 'translation_error'
    if not (translation_failed or status in RESUMABLE_GENERATION_RESULTS
            and (cache_expired or terminal.get('stop_reason') == 'operator_stop')):
        return None
    if damaged_generation_resume(job):
        return None
    snapshot = job.input_snapshot
    checkpoint = job.resume_checkpoint or {}
    key = checkpoint.get('key')
    if (damaged_search_control(job) or stale_generation_compiler(snapshot) or snapshot.get('strict_weekly_rounds')
            or snapshot.get('fingerprint') != job.input_fingerprint or not key
            or key != (job.resume_state or {}).get('key') or key != generation_preparation_key(snapshot)):
        return None
    # Restore the immutable model once. The attendance list alone cannot bind named pairs or effective edits.
    try:
        prepared = restore(decompress_state(job.resume_state), key)
        if prepared is not None and checkpoint.get('diagnostic_proposal'):
            set_diagnostic_mode(prepared, True)
    except (KeyError, TypeError, ValueError, OSError, EOFError, zlib.error):
        return None
    # A checkpoint contains attendance and pairs, but no proof that every
    # strict weekly or ranked turn stage finished. Resume the search before offering edits.
    if prepared is None or any(name.startswith(('weekly_round:', 'ranked_')) for name in prepared['objective_order']):
        return None
    selected = set(selected_session_ids(snapshot))
    shifts = {shift['id']: shift for shift in snapshot['shifts'] if shift['id'] in selected
              and not (shift['locked'] or shift.get('cancelled'))}
    for witness in (checkpoint.get('confirmed'), checkpoint):
        if not isinstance(witness, dict) or witness.get('has_solution') is not True:
            continue
        if not translation_failed and witness.get('provisional') is not False:
            continue
        result = witness.get('result') or {}
        hint = witness.get('hint')
        if (not result.get('checkpointed') or not matching_proposal(result, job.input_fingerprint)
                or result.get('algorithm_version') != snapshot.get('compiler_version')
                or scope_receipt(result) != scope_receipt(snapshot)
                or not valid_decision_prefix(prepared['model'], hint, prepared['score_variable_start'])):
            continue
        try:
            assignments = checkpoint_assignments(prepared, hint)
            expected = checkpoint_candidate(snapshot, prepared, hint, assignments)
            additions, removals = result['additions'], result['removals']
            if (assignments != witness.get('checkpoint_assignments') or
                    any(result.get(field) != expected[field] for field in ('checkpoint_assignments', 'additions', 'removals'))):
                continue
            if translation_failed and not (additions or removals):
                continue
            existing = {shift_id: {p['id']: p for p in shifts[shift_id]['participants']}
                        for shift_id in {row['shift_id'] for row in (*additions, *removals)}}
            removed = set()
            for row in removals:
                shift_id, assignment_id = row['shift_id'], row['assignment_id']
                original = existing[shift_id][assignment_id]
                if (original['person_id'] != row['person_id'] or assignment_id in removed
                        or assignment_fixed(shifts[shift_id], original) or protects_existing(snapshot, shifts[shift_id], original)
                        or not population_allows(snapshot, shifts[shift_id], original['person_id'], original)):
                    raise ValueError('Invalid checkpoint removal')
                removed.add(assignment_id)
            retained = {(sid, p['person_id']): p for sid, rows in existing.items() for p in rows.values()}
            added = set()
            for row in additions:
                sid, proposed = row['shift_id'], row['participant']
                pair = (sid, proposed['person_id'])
                original = retained.get(pair)
                if (pair in added or not population_allows(snapshot, shifts[sid], pair[1], proposed)
                        or original is not None and (original['id'] not in removed or participant(original) == participant(proposed))):
                    raise ValueError('Invalid checkpoint addition')
                added.add(pair)
            if checkpoint.get('diagnostic_proposal'):
                result = coerce_diagnostic_candidate(snapshot, {**result, 'diagnostic_proposal': True})
            recovered = recover_checkpoint_candidate(snapshot, result)
        except (KeyError, IndexError, TypeError, ValueError):
            continue
        validation = recovered['validation']
        if not validation.get('valid') or validation.get('error_count'):
            if translation_failed or checkpoint_has_unexpected_errors(
                    snapshot, validation, prepared, bool(recovered.get('diagnostic_proposal'))):
                continue
        recovered = {key: value for key, value in recovered.items()
                     if key not in {'checkpoint_assignments', 'solver_status', 'weighted_status', 'generation_outcome'}}
        if translation_failed and (message := terminal.get('message')):
            warnings = recovered.get('warnings') or []
            if message not in warnings:
                recovered['warnings'] = [*warnings, message]
        return {**recovered, 'optimality_proven': False, 'score_completed': False, 'score': None,
                GENERATION_RECOVERY_MARKER: status,
                **{key: terminal[key] for key in ('solver_status', 'weighted_status', 'stop_reason', 'search_stop',
                                                  'continuation', 'search_elapsed_seconds') if key in terminal}}
    return None


def with_generation_continuation(snapshot, result, spent_seconds=0):
    if result is None:
        return result
    current, continuation = generation_search_receipt(snapshot, result, spent_seconds)
    if continuation is not None:
        result = {**result, 'continuation': continuation}
    if isinstance(result.get('search_stop'), dict):
        result = {**result, 'search_stop': {**result['search_stop'], 'search_seconds': current}}
    if current or 'search_elapsed_seconds' in result or continuation is not None:
        result = {**result, 'search_elapsed_seconds': current}
    return result


def generation_result_current(db, job, *, snapshot=None):
    if not resume_current(db, job):
        return False
    if snapshot is None:
        snapshot = job.input_snapshot
    if snapshot.get('generation_scope') is not None:
        build_identity = proof_identity.identity()
        if not build_identity or build_identity['source_digest'] != snapshot.get('generation_scope_source'):
            return False
    if 'generation_role_bindings' in snapshot:
        from apps.api.snapshots import generation_role_bindings

        return generation_role_bindings(db, db.get(m.Workspace, job.workspace_id)) == snapshot['generation_role_bindings']
    return True


def generation_candidate_current(db, job, claim):
    # The writer has matched the lease and fingerprint. The input fingerprint alone does not bind scoped roles.
    prepared = claim.get(JOB_GENERATION_CURRENCY)
    metadata = job.read_metadata if isinstance(job.read_metadata, Mapping) else {}
    if prepared is not None and JOB_GENERATION_CURRENCY in metadata:
        inputs, stamp = prepared
        if stamp != metadata[JOB_GENERATION_CURRENCY]:
            return False
    else:
        # Older rows and direct callers still check the authoritative frozen input.
        inputs = generation_currency_inputs(job.input_snapshot)
        claimed = prepared[0] if prepared is not None else generation_currency_inputs(claim['input'])
        if inputs != claimed:
            return False
    return not inputs or generation_result_current(db, job, snapshot=inputs)


def staged_generation_result(result):
    return (result.get('status') in GENERATION_RUN_ERROR_RESULTS
            or result.get('status') in RESUMABLE_GENERATION_RESULTS and result.get('stop_reason') == 'operator_stop')


def failed_generation_receipt(terminal):
    if terminal.get('status') in GENERATION_RUN_ERROR_RESULTS and not unvalidated_checkpoint(terminal):
        return terminal
    statuses = {key: terminal[key] for key in ('solver_status', 'weighted_status') if key in terminal}
    if statuses:
        return {'status': 'failed', 'score_completed': False, **statuses}
    return None


def bind_department_organisation(db, department_id):
    """Name the organisation this unit of work belongs to; the baseline manifest is unreadable without it."""
    bind_organisation(db, db.scalar(select(m.Department.organisation_id).where(m.Department.id == department_id)))


def retain_generation_completion(db, job, result):
    from apps.api.workspace_baselines import bind_generation_baseline_reference, verify_generation_snapshot
    from .generation_evidence import prepare_completed_candidate_evidence, persist_completed_candidate_evidence

    workspace = db.get(m.Workspace, job.workspace_id)
    bound_snapshot, baseline = bind_generation_baseline_reference(db, workspace, job.input_snapshot)
    if baseline is None:
        baseline = verify_generation_snapshot(db, workspace, job.input_snapshot)
    elif bound_snapshot is not job.input_snapshot:
        job.input_snapshot = bound_snapshot
    result = review_allocation_quality(job.input_snapshot, clear_generation_recovery_marker(result))
    result, manifest, evidence = prepare_completed_candidate_evidence(db, job, baseline, result)
    persist_completed_candidate_evidence(db, job, evidence)
    job.input_snapshot = {**job.input_snapshot, 'generation_manifest': manifest}
    return result


def retain_checkpoint_strict_conflict(job, result):
    checkpoint = job.resume_checkpoint or {}
    if not checkpoint.get('strict_conflict'):
        return result
    from packages.domain.solver_resume import checkpoint_strict_conflict, resume_key

    snapshot = job.input_snapshot
    options = s.GenerationOptions.model_validate(snapshot.get('generation_options') or {})
    key = resume_key(snapshot, options, False, False)
    if (job.resume_state or {}).get('key') != key:
        return result
    conflict = checkpoint_strict_conflict(checkpoint, key, job.input_fingerprint)
    if conflict is None:
        return result
    if result is None:
        result = {**needs_more_time(job), 'status': 'failed'}
    result = {**result, 'conflict': conflict}
    diagnostics = result.get('diagnostics') or []
    if conflict not in diagnostics:
        result['diagnostics'] = [*diagnostics, conflict]
    if checkpoint.get('diagnostic_proposal'):
        result['diagnostic_proposal'] = True
    result['generation_outcome'] = generation_outcome(result)
    return result


def persist_generation_candidate(engine, claim, result, *, deadline=None):
    """Durably retain a valid solver candidate before display-only summarisation begins."""
    if damaged_generation_result(result) or not validated_proposal(result, claim.get('input_fingerprint')):
        return False
    prepared, projections = prepare_candidate_write(engine.dialect, result, retained_evidence=claim.get('evidence_counts'))
    key = claim.get('generation_preparation_key')
    if key is None:
        if stale_generation_compiler(claim['input']):
            return False
        if claim['input'].get('generation_engine') == 'cp_sat':
            key = generation_preparation_key(claim['input'])

    def persist(db):
        job = db.get(m.Job, claim['id'], with_for_update=True,
                     options=[load_only(m.Job.status, m.Job.attempts, m.Job.worker_id, m.Job.input_fingerprint, m.Job.result,
                                        m.Job.revision, m.Job.department_id, m.Job.requested_by, m.Job.kind, m.Job.workspace_id,
                                        m.Job.search_control, m.Job.read_metadata, m.Job.supersedes, m.Job.resume_checkpoint)])
        if not owns_running_attempt(job, claim) or job.input_fingerprint != claim.get('input_fingerprint'):
            return False
        if generation_refusal(db, job, snapshot=claim['input']):
            return False
        if (damaged_generation_result(job.result) or staged_generation_result(job.result or {})
                or not generation_candidate_current(db, job, claim)):
            return False
        if result.get('score_completed') is False and not checkpoint_belongs(job.resume_checkpoint, result):
            clear_generation_resume(db, job_id=job.id)  # Continue must never go on from another schedule.
        store_generation_candidate(job, prepared, key, projections=projections)
        job.revision += 1
        live.signal(db, live.job_topic(job.department_id, job.id), scope='jobs', id=job.id)
        return True

    return retry_write(engine, persist, deadline=deadline, serialize=False,
                       context={'job_id': claim['id'], 'kind': claim['kind'], 'job_phase': 'stage_candidate'})


def persist_evidence_portion(engine, claim, batch, evidence, *, start, deadline):
    """One portion of a finished result's candidate rows: whether it had to be written, or None if the run is lost."""
    from .generation_evidence import store_evidence_portion

    def persist(db):
        job = db.execute(select(m.Job.status, m.Job.attempts, m.Job.worker_id).where(m.Job.id == claim['id'])
                         .with_for_update(read=True, key_share=True)).first()
        if not owns_running_attempt(job, claim):
            return None
        return store_evidence_portion(db, claim['id'], batch, evidence, start=start)

    return retry_write(engine, persist, deadline=deadline, serialize=False,
                       context={'job_id': claim['id'], 'kind': claim['kind'], 'job_phase': 'stage_evidence'})


def persist_generation_terminal(engine, claim, result, *, deadline):
    """Resolve recoverable edits before the terminal receipt can outlive the worker."""
    if result is None or damaged_generation_result(result):
        return
    while time.monotonic() < deadline:
        with transaction(generation_finish_reader(engine)) as db:
            if engine.dialect.name == 'sqlite':
                db.execute(text('BEGIN'))
            job, version = generation_finish_row(db, claim)
            if not owns_running_attempt(job, claim) or job.input_fingerprint != claim['input_fingerprint']:
                return
            refusal, current, _ = generation_finish_context(db, job, claim)
            if refusal or not current or damaged_generation_resume(job):
                return
            saved = job.result or {}
            if staged_generation_result(saved) or (result.get('status') in RESUMABLE_GENERATION_RESULTS
                                                    and validated_saved_proposal(job)):
                return
            recovered = recover_saved_checkpoint(job, result)
            terminal = retain_checkpoint_strict_conflict(job, with_generation_continuation(
                job.input_snapshot, recovered or result, (job.search_control or {}).get('spent_seconds')))
            key = (job.resume_checkpoint or {}).get('key') if recovered else None
            snapshot = job.input_snapshot
            # Reuse only the projection from the exact row version rechecked by the writer.
            retained_metadata = job.read_metadata
            metadata = retained_metadata if isinstance(retained_metadata, Mapping) else {}
            prior = metadata.get('input_snapshot')
            if not isinstance(prior, Mapping) or 'run_context' not in prior:
                metadata = {**metadata, **job_read_metadata(snapshot, None)}
            prepared, projections = prepare_candidate_write(engine.dialect, terminal)

        def persist(db):
            job, current_version = generation_finish_row(db, claim, expected_version=version)
            if not owns_running_attempt(job, claim):
                return
            if current_version != version:
                raise GenerationFinishChanged()
            set_committed_value(job, 'read_metadata', retained_metadata)
            refusal, current, _ = generation_finish_context(db, job, claim, snapshot=snapshot)
            if refusal or not current:
                return
            job.read_metadata = metadata
            store_generation_candidate(job, prepared, key, projections=projections)
            job.revision += 1
            live.signal(db, live.job_topic(job.department_id, job.id), scope='jobs', id=job.id)

        try:
            return retry_write(engine, persist, deadline=deadline,
                               context={'job_id': claim['id'], 'kind': claim['kind'], 'job_phase': 'stage_terminal'})
        except GenerationFinishChanged:
            continue
    raise DatabaseWriteTimeout()


# Job id -> whether its rota is a score check benchmark, which never changes. Holds only the jobs waiting now.
_BENCHMARK_JOBS: dict[str, bool] = {}


def benchmark_job(db, job_id):
    """Whether the job works on a score check benchmark. Reads the rota, so the transaction names its organisation."""
    return db.scalar(select(m.Workspace.id).join(m.Job, m.Job.workspace_id == m.Workspace.id).where(
        m.Job.id == job_id, m.Workspace.origin == 'auto')) is not None


def switched_off_jobs(engine, *, recovering_worker=None):
    """Waiting benchmark jobs of departments that switched score checks off: they wait until it is on again.

    The queue belongs to every organisation, but a rota is read only in a transaction that names its own."""
    global _BENCHMARK_JOBS
    with transaction(engine) as db:
        waiting = db.execute(select(m.Job.id, m.Department.organisation_id).join(
            m.Department, m.Department.id == m.Job.department_id).where(
            m.Department.score_check_enabled.is_(False), m.Job.workspace_id.is_not(None), not_paused(m.Job.department_id),
            or_(m.Job.status == 'queued', lost_job(recovering_worker)))).all()
    known, unread = dict(_BENCHMARK_JOBS), {}
    for job_id, organisation_id in waiting:
        if job_id not in known:
            unread.setdefault(organisation_id, []).append(job_id)
    for organisation_id, job_ids in unread.items():
        with transaction(organisation_engine(engine, organisation_id)) as db:
            found = set(db.scalars(select(m.Job.id).join(m.Workspace, m.Workspace.id == m.Job.workspace_id).where(
                m.Job.id.in_(job_ids), m.Workspace.origin == 'auto')))
        known.update((job_id, job_id in found) for job_id in job_ids)
    _BENCHMARK_JOBS = current = {job_id: known[job_id] for job_id, _ in waiting}
    return [job_id for job_id, benchmark in current.items() if benchmark]


def enabled_jobs(switched_off):
    return and_(not_paused(m.Job.department_id), m.Job.id.not_in(switched_off))


def oldest_queued_job(engine):
    switched_off = switched_off_jobs(engine)
    with transaction(engine) as db:
        job = db.execute(select(m.Job.id, m.Job.created_at).where(enabled_jobs(switched_off), generation_sequence.ready_to_lease(), m.Job.status == 'queued')
                         .order_by(m.Job.created_at, m.Job.id).limit(1)).first()
        return ({'job_id': job.id, 'queued_seconds': max(0, (m.now() - aware(job.created_at)).total_seconds())}
                if job else {'job_id': None, 'queued_seconds': 0})


RECOVERY_PAUSES = 60, 300, 900  # seconds after each failed try to recover a lost job; the last one for all further tries
# Job id -> its failed tries and the time.monotonic() of the next one. Only this process knows it: after a restart, and in
# another worker, the job is tried at once and has its own pauses.
_RECOVERY_RETRIES: dict[str, tuple[int, float]] = {}
# Job id and attempt -> the time.monotonic() at which the lease is over by itself (end_lease).
_LEASES_TO_END: dict[tuple[str, int], float] = {}
# A try that fails can take a whole write budget. After this much time lost to failed ones a pass goes on to new work.
RECOVERY_FAILED_SECONDS = 150


def wanted_jobs(kinds, switched_off):
    enabled = enabled_jobs(switched_off)
    return enabled if kinds is None else enabled & m.Job.kind.in_(kinds)


def lost_job(recovering_worker=None):
    """A running job whose lease ran out, or any that this worker held before it restarted."""
    lost = expired_lease(m.now(), seconds=JOB_LEASE_SECONDS)
    if recovering_worker is not None:
        lost = or_(lost, m.Job.worker_id == recovering_worker)
    return and_(m.Job.status == 'running', lost)


def lost_jobs(db, *, recovering_worker=None, kinds=None, switched_off=()):
    """The lost jobs to recover in this pass, each with its organisation and attempt.

    Those that failed least come first, then the oldest. One on its pause is left out. So jobs that cannot be
    recovered never use up the places of the others."""
    settings = db.get_bind().get_execution_options().get("rota_write_settings") or Settings()
    retries = dict(_RECOVERY_RETRIES)
    paused = [job_id for job_id, (_, due) in retries.items() if due > time.monotonic()]
    failures = {job_id: failed for job_id, (failed, _) in retries.items()}
    order = [case(failures, value=m.Job.id, else_=0)] if failures else []
    return db.execute(select(m.Job.id, m.Department.organisation_id, m.Job.attempts)
                      .join(m.Department, m.Department.id == m.Job.department_id)
                      .where(wanted_jobs(kinds, switched_off), lost_job(recovering_worker), m.Job.id.not_in(paused))
                      .order_by(*order, m.Job.created_at, m.Job.id).limit(settings.worker_batch_size)).all()


def queued_job_available(db, *, kinds=None, switched_off=()):
    """Read-only poll: whether claim_job would admit a queued job."""
    settings = db.get_bind().get_execution_options().get("rota_write_settings") or Settings()
    return db.scalar(select(m.Job.id).where(
        wanted_jobs(kinds, switched_off), queued_job_admission(m.now(), settings), generation_sequence.ready_to_lease()).limit(1)) is not None


def check_admitted(engine):
    """A queued check, such as a saved edit's validation, that the claim would admit now."""
    switched_off = switched_off_jobs(engine)
    with transaction(engine) as db:
        return (bool(lost_jobs(db, kinds=CHECK_KINDS, switched_off=switched_off))
                or queued_job_available(db, kinds=CHECK_KINDS, switched_off=switched_off))


def claim_pending(engine, *, recovering_worker=None, kinds=None):
    """Recover the lost jobs of this pass, then claim one queued job. Takes the writer only for one it can recover or start."""
    for (job_id, attempt), over in list(_LEASES_TO_END.items()):
        if time.monotonic() >= over:
            _LEASES_TO_END.pop((job_id, attempt), None)
            continue
        _touch_alive_file()
        end_lease(engine, job_id, attempt)
    switched_off = switched_off_jobs(engine, recovering_worker=recovering_worker)
    with transaction(engine) as db:
        lost = lost_jobs(db, recovering_worker=recovering_worker, kinds=kinds, switched_off=switched_off)
        available = lost or queued_job_available(db, kinds=kinds, switched_off=switched_off)
    recovered = ()
    if lost:  # never waits on full slots; whether a job can start is only known after it
        recovered = recover_lost_jobs(engine, lost, recovering_worker=recovering_worker)
        with transaction(engine) as db:
            available = queued_job_available(db, kinds=kinds, switched_off=switched_off)
    if not available:
        return None
    first = recovered if recovering_worker is not None else ()
    return retry_write(engine, lambda db: claim_job(db, kinds=kinds, first=first, switched_off=switched_off))


def recover_lost_jobs(engine, lost, *, recovering_worker=None):
    """Recover each of these lost jobs in a transaction of its own; returns the ids of those recovered.

    A transaction belongs to one organisation, named before anything of the job is read. The list is fixed, so this ends.
    A job that cannot be recovered keeps what it has saved and costs only its own try: it is logged and left alone for a
    while, and holds up neither the other lost jobs nor the queue nor the start of a worker. A fault that is no job's own
    ends the pass and pauses none: a busy writer, a database that is away, or another schema than this build's."""
    recovered, failed_seconds = [], 0
    for job_id, organisation_id, attempt in lost:
        if failed_seconds > RECOVERY_FAILED_SECONDS:
            break  # the others are tried in the next pass, before those that failed
        reached, started = False, time.monotonic()

        def recover(db):
            nonlocal reached
            require_current_schema(db)
            reached = True  # from here on it can be this job's own fault
            bind_organisation(db, organisation_id)
            job = db.scalar(select(m.Job).where(m.Job.id == job_id, lost_job(recovering_worker))
                            .with_for_update(skip_locked=True).execution_options(populate_existing=True))
            if job is None:
                return False  # another worker recovered it, or somebody has just cancelled it
            recover_job(db, job)
            return True

        _touch_alive_file()
        try:
            if retry_write(engine, recover):
                recovered.append(job_id)
            _RECOVERY_RETRIES.pop(job_id, None)
        except Exception as exc:
            if not reached:
                raise
            with transaction(engine) as db:
                db.scalar(select(1))  # refused if the database went away meanwhile; else the fault is this job's own
            pause_recovery(engine, job_id, attempt, exc, recovering_worker=recovering_worker)
            failed_seconds += time.monotonic() - started
    return recovered


def pause_recovery(engine, job_id, attempt, exc, *, recovering_worker=None):
    now = time.monotonic()
    for other, (_, due) in list(_RECOVERY_RETRIES.items()):
        if due < now - RECOVERY_PAUSES[-1]:  # recovered by another worker or cancelled since
            _RECOVERY_RETRIES.pop(other, None)
    failures = _RECOVERY_RETRIES.get(job_id, (0, 0))[0] + 1
    pause = RECOVERY_PAUSES[min(failures, len(RECOVERY_PAUSES)) - 1]
    _RECOVERY_RETRIES[job_id] = failures, now + pause
    log.warning('job_recovery_failed', extra={'job_id': job_id, 'failures': failures, 'retry_seconds': pause,
                                              'error_code': failure_code(exc), **job_exception_fields(exc)})
    if recovering_worker is not None:
        end_lease(engine, job_id, attempt)
    note_recovery_wait(engine, job_id, attempt, pause, exc)


def note_recovery_wait(engine, job_id, attempt, pause, exc):
    """Tell the page of the run and Operations. If this fails, only their words are missing: the recovery goes on.

    Every writer replaces the whole metadata, so it is read under the lock of the row it is written to. Whoever holds that
    lock, a person who cancels or another worker, goes first: then there is nothing to wait for and nothing to say."""
    code = failure_code(exc)
    cause = ('no_answer' if code in {'DATABASE_UNAVAILABLE', DatabaseWriteTimeout().code}
             else 'refused' if isinstance(exc, SQLAlchemyError) else 'fault')

    def note(db):
        row = db.execute(select(m.Job.read_metadata, m.Job.department_id).where(
            m.Job.id == job_id, m.Job.status == 'running', m.Job.attempts == attempt).with_for_update(skip_locked=True)).first()
        if row is None or not isinstance(row.read_metadata, Mapping):
            return  # locked, cancelled or taken meanwhile; or damaged, and then what is left of it is not touched
        now = m.now()
        earlier = recovery_wait(row.read_metadata.get(RECOVERY_WAIT), status='running', attempts=attempt)
        entry = RecoveryWait(attempt=attempt, tries=earlier.tries + 1 if earlier else 1, cause=cause, code=code[:120],
                             since=earlier.since if earlier else now, next_try_at=now + timedelta(seconds=pause))
        db.execute(update(m.Job).where(m.Job.id == job_id).values(
            read_metadata={**row.read_metadata, RECOVERY_WAIT: entry.model_dump(mode='json')}, revision=m.Job.revision + 1)
            .execution_options(synchronize_session=False))
        live.signal(db, live.job_topic(row.department_id, job_id), scope='jobs', id=job_id)

    try:
        retry_write(engine, note, serialize=False, deadline=time.monotonic() + 2)
    except Exception as failed:
        log.warning('job_recovery_note_failed', extra={'job_id': job_id, 'error_code': failure_code(failed)})


def end_lease(engine, job_id, attempt):
    """Free the place of a job this worker held before it restarted, and could not recover.

    Its last renewal can be recent: without this it would keep its place, and wait for its next try, until the lease ran
    out. If the write fails, each later pass tries it again until then. The attempt tells it from the same job taken again
    since."""
    def end(db):
        db.execute(update(m.Job).where(m.Job.id == job_id, m.Job.status == 'running', m.Job.worker_id == WORKER_ID,
                                       m.Job.attempts == attempt, expired_lease(m.now(), seconds=JOB_LEASE_SECONDS).is_not(True))
                   .values(heartbeat_at=m.now() - timedelta(seconds=JOB_LEASE_SECONDS + 1))
                   .execution_options(synchronize_session=False))

    try:  # the row's own lock is enough, as for a sign of life
        retry_write(engine, end, serialize=False, deadline=time.monotonic() + 10)
        _LEASES_TO_END.pop((job_id, attempt), None)
    except Exception as exc:
        _LEASES_TO_END.setdefault((job_id, attempt), time.monotonic() + JOB_LEASE_SECONDS)  # renewed before now at the latest
        log.warning('job_lease_end_failed', extra={'job_id': job_id, 'error_code': failure_code(exc)})


def hand_over_job(engine, job_id, attempt, *, organisation_id, deadline):
    """Give up a job of this worker, which is being stopped, so that the next worker recovers it at once.

    One short write, tried until `deadline`. The job keeps its attempt number and loses its owner, so whatever this worker
    still writes is refused from here on, also before another one has taken the job. Its lease has ended, which every
    version of the worker understands. All the rest is done by the next worker (recover_job). If the write fails, the job
    waits for the end of its lease, as after a crash."""
    def write(db):
        job = lease_job(db, job_id)
        if not owns_running_attempt(job, {'attempt': attempt}):
            return False  # it has ended, was cancelled or belongs to another worker already
        now = m.now()
        if isinstance(job.read_metadata, Mapping):
            job.read_metadata = with_hand_over(job, tries_base(job), worker_id=WORKER_ID, release=build()['release'], at=now)
        job.worker_id, job.heartbeat_at = None, now - timedelta(seconds=JOB_LEASE_SECONDS + 1)
        job.revision += 1
        live.signal(db, live.job_topic(job.department_id, job.id), scope=live.WORKER_JOB_WAKE_SCOPE, id=job.id)
        return True

    engine = organisation_engine(engine.execution_options(rota_defer_busy_writer=False), organisation_id)
    while True:
        try:  # the row's own lock is enough, as for a sign of life
            if retry_write(engine, write, serialize=False, deadline=deadline):
                log.info('job_handed_over', extra={'job_id': job_id, 'attempt': attempt})
            return
        except Exception as exc:
            if isinstance(exc, DatabaseCommitUnconfirmed) or time.monotonic() + .5 >= deadline:
                log.warning('job_hand_over_failed', extra={'job_id': job_id, 'error_code': failure_code(exc)})
                return
            time.sleep(.5)  # the database may be back in a moment


def tries_base(job):
    """The attempt after which the tries of this job are counted."""
    if job.kind == generation_sequence.KIND:
        return job.result['attempt_base']
    return (job.search_control or {}).get('attempts_before_requeue', 0) if job.kind == 'generation' else 0


MAX_ATTEMPT_HISTORY = 10


def _record_attempt(job, *, worker_id=None, release=..., started_at=..., completed_at=..., status=None, error_code=...):
    resolved_worker = job.worker_id if worker_id is None else worker_id
    resolved_release = build()["release"] if release is ... else release
    resolved_started = job.started_at if started_at is ... else started_at
    resolved_completed = job.completed_at if completed_at is ... else completed_at
    resolved_status = job.status if status is None else status
    resolved_error = job.error_code if error_code is ... else error_code
    entry = {
        "attempt": int(job.attempts or 0),
        "worker_id": resolved_worker,
        "release": resolved_release,
        "started_at": json_value(resolved_started),
        "completed_at": json_value(resolved_completed),
        "status": resolved_status,
        "error_code": resolved_error,
    }
    metadata = job.read_metadata
    if not isinstance(metadata, Mapping):
        metadata = job_read_metadata(job.input_snapshot, job.result)
    existing = metadata.get("attempt_history")
    history = [item for item in existing if isinstance(item, dict)] if isinstance(existing, list) else []
    updated = {**metadata, "attempt_history": [*history, entry][-MAX_ATTEMPT_HISTORY:]}
    if isinstance(resolved_release, str) and resolved_release.strip():
        updated["worker_release"] = resolved_release
    job.read_metadata = updated


def refuse_generation_attempt(db, job, reason, *, release=...):
    from apps.api.workspace_baselines import retain_terminal_generation_manifest

    job.status, job.error_code, job.completed_at = 'failed', reason, m.now()
    discard_generation_candidate(job)
    job.progress = job_progress_record(job.progress)
    _record_attempt(job, release=release)
    clear_generation_resume(db, job_id=job.id)
    retain_terminal_generation_manifest(job)
    clear_candidate_evidence(db, job)
    job.revision += 1
    queue_generation_outcome(db, job)


_CLAIM_FAIRNESS_LOCK = threading.Lock()
_CLAIM_FAIRNESS: WeakKeyDictionary[object, dict[tuple[str, ...], dict[str, object]]] = WeakKeyDictionary()


def _claim_fairness_key(db, kinds):
    bind = db.get_bind()
    engine = getattr(bind, 'engine', bind)
    lane = tuple(sorted(kinds)) if kinds is not None else ()
    return engine, lane


def _read_claim_fairness(db, kinds):
    """Return (prefer_edit_over_aged, last_edit_org) for this lane, validated against committed DB rows."""
    engine, lane = _claim_fairness_key(db, kinds)
    with _CLAIM_FAIRNESS_LOCK:
        state = dict(_CLAIM_FAIRNESS.get(engine, {}).get(lane) or {})
    if not state:
        return False, None
    ids = {jid for jid in (state.get('last_id'), state.get('last_edit_id')) if jid}
    # Ignore rolled-back claims or rows removed between test runs; recovered leases reset to queued too.
    present = set(db.scalars(select(m.Job.id).where(m.Job.id.in_(ids), m.Job.status != 'queued'))) if ids else set()
    prefer_edit = bool(state.get('prefer_edit')) if state.get('last_id') in present else False
    last_edit_org = state.get('last_edit_org') if state.get('last_edit_id') in present else None
    return prefer_edit, last_edit_org


def _record_claim_fairness(db, kinds, *, job_id, was_aged, was_edit, edit_org=None):
    engine, lane = _claim_fairness_key(db, kinds)
    with _CLAIM_FAIRNESS_LOCK:
        lanes = _CLAIM_FAIRNESS.setdefault(engine, {})
        prev = lanes.get(lane) or {}
        lanes[lane] = {
            'last_id': job_id,
            'prefer_edit': bool(was_aged and not was_edit),
            'last_edit_id': job_id if was_edit else prev.get('last_edit_id'),
            'last_edit_org': edit_org if was_edit else prev.get('last_edit_org'),
        }


def recover_job(db, old):
    """Requeue or end one lost job, so that no running job outlives its worker for ever."""
    from apps.api.workspace_baselines import bind_generation_baseline_reference, retain_terminal_generation_manifest

    now = m.now()
    noted = handed_over_entry(old)
    handed = noted if noted and noted.attempt == old.attempts and old.worker_id is None else None
    last_worker = handed.worker_id if handed else old.worker_id
    expired_release = handed.release if handed else db.scalar(
        select(m.WorkerHeartbeat.release).where(m.WorkerHeartbeat.worker_id == old.worker_id))
    log.log(logging.INFO if handed else logging.WARNING, 'job_taken_over' if handed else 'job_worker_lost', extra={
        'job_id': old.id, 'kind': old.kind, 'stage': progress_stage(old.progress), 'attempt': old.attempts, 'worker_id': last_worker})
    if old.kind == generation_sequence.KIND:
        base = tries_base(old)
        if old.attempts - base - handed_over_since(noted, base) < 3:
            old.status = 'queued'
            _record_attempt(old, worker_id=last_worker, release=expired_release, completed_at=now,
                            status='handed_over' if handed else 'lease_expired',
                            error_code=None if handed else 'WORKER_LEASE_EXPIRED')
            generation_sequence.signal(db, old)
        else:
            generation_sequence.stop(db, old, 'failed', 'WORKER_LEASE_EXPIRED',
                                     'The worker lost its lease before applying the step')
            _record_attempt(old, release=expired_release, completed_at=old.completed_at or now,
                            status='failed', error_code='WORKER_LEASE_EXPIRED')
        return
    if old.kind == 'planner_preview':
        from apps.api.services import planner_tools
        identity = db.get(m.Identity, old.requested_by)
        workspace = db.get(m.Workspace, old.workspace_id)
        actor = planner_actor_for(db, {'department_id': old.department_id, 'requested_by': old.requested_by}) \
            if identity and workspace else None
        current = (planner_tools.source_fingerprint(
            db, actor, workspace, s.Command.model_validate(old.input_snapshot.get('planner_command') or {}))
                   if actor and workspace and not workspace.archived_at else None)
        if current != old.input_snapshot.get('planner_source_fingerprint'):
            old.status, old.error_code, old.completed_at = 'failed', 'STALE_INPUTS', m.now()
            old.progress = job_progress_record(old.progress)
            _record_attempt(old, worker_id=last_worker, release=expired_release)
            old.revision += 1
            return
    # A frozen input of another shape cannot name its engine; it fails closed like a stale one.
    native_cp_sat = old.kind == "generation" and (not isinstance(old.input_snapshot, Mapping)
                                                  or old.input_snapshot.get('generation_engine') == 'cp_sat')
    check_policies = not isinstance(old.result, Mapping) or old.result.get('status') != 'unsupported_rules'
    if native_cp_sat or old.kind == 'generation' and (
            damaged_search_control(old) or damaged_generation_context(old.input_snapshot, check_policies=check_policies)
            or damaged_generation_result(old.result)):
        refusal = generation_refusal(db, old, check_policies=check_policies)
        if not refusal and damaged_generation_resume(old):
            refusal = 'STALE_SCHEDULER'
        # A corrupt projection cannot authenticate a saved candidate. Never
        # reconstruct its preparation binding from the candidate itself.
        if not refusal and old.read_metadata is not None and not isinstance(old.read_metadata, Mapping) \
                and validated_proposal(old.result, old.input_fingerprint):
            refusal = 'STALE_SCHEDULER'
        if refusal:
            refuse_generation_attempt(db, old, refusal, release=expired_release)
            return
    old.status = "queued" if attempts_left(old) else "failed"
    given_up = old.kind == 'generation' and old.status == 'failed'
    old.error_code = None if handed else 'WORKER_ATTEMPTS_USED' if given_up else 'WORKER_LEASE_EXPIRED'
    expired_cache = native_cp_sat and resume_expired(old, resume_days(db))
    if native_cp_sat:
        saved = old.result or {}
        current = generation_result_current(db, old)
        scoped_input = any(key in old.input_snapshot for key in ('generation_scope', 'generation_role_bindings'))
        has_proposal = validated_saved_proposal(old)
        if not current and (scoped_input or not has_proposal):
            old.status, old.error_code, old.result = 'failed', 'STALE_INPUTS', None
        elif has_proposal or staged_generation_result(saved):
            old.status, old.error_code, old.completed_at = 'succeeded', None, m.now()
            result = retain_checkpoint_strict_conflict(old, saved) if current else saved
            result = with_generation_continuation(old.input_snapshot, result,
                                                  (old.search_control or {}).get('spent_seconds'))
            try:
                old.result = retain_generation_completion(db, old, result)
            except DatabaseWriteTimeout:
                raise  # it says nothing about the saved schedule
            except Problem as rejected:
                old.status, old.error_code, old.result = 'failed', rejected.code, None
            live.signal(db, live.job_topic(old.department_id, old.id), scope='jobs', id=old.id)
        else:
            # A private search checkpoint does not settle the previous attempt.
            if unvalidated_checkpoint(saved):
                checkpoint = old.resume_checkpoint or {}
                if (checkpoint.get('has_solution') is True
                        and saved.get('checkpoint_assignments') == checkpoint.get('checkpoint_assignments')
                        and 'result' not in checkpoint):
                    old.resume_checkpoint = {**checkpoint, 'result': saved}
            old.result = None
            controls = old.search_control or {}
            checkpoint = old.resume_checkpoint or {}
            has_hint = checkpoint.get('checkpoint_assignments') or checkpoint.get('has_solution', bool(checkpoint.get('hint')))
            if old.status == 'queued' and not handed and not has_hint and controls.get('minutes') is not None and (
                    search_seconds(controls.get('spent_seconds')) >= controls['minutes'] * 60):
                old.status, old.error_code = 'failed', 'WORKER_LEASE_EXPIRED'
            if old.status == 'failed':
                old.result = retain_checkpoint_strict_conflict(old, None)
    if old.kind == 'generation' and old.status == 'queued' and old.input_snapshot.get('baseline'):
        try:
            bound_snapshot, _ = bind_generation_baseline_reference(
                db, db.get(m.Workspace, old.workspace_id), old.input_snapshot)
            if bound_snapshot is not old.input_snapshot:
                old.input_snapshot = bound_snapshot
        except DatabaseWriteTimeout:
            raise  # it says nothing about the baseline
        except Problem as rejected:
            old.status, old.error_code, old.result = 'failed', rejected.code, None
    if old.status == "failed":
        old.completed_at = m.now()
        if old.kind == "swap_audience":
            from apps.api.services.swaps import store_audience
            store_audience(db, old.input_snapshot, None, old.error_code)
            live.signal(db, old.department_id, scope="swaps")
            live.signal(db, old.department_id, scope="requests")
            live.signal(db, live.job_topic(old.department_id, old.id), scope="jobs", id=old.id)
    if old.status in {'failed', 'succeeded'}:
        old.progress = job_progress_record(old.progress)
    if native_cp_sat:
        resume_available = generation_resume_available(db, old, days=resume_days(db), error=old.error_code,
                                                       expired=expired_cache)
        if not resume_available:
            # The new attempt cannot inherit an expired private checkpoint.
            clear_generation_resume(db, job_id=old.id)
            if isinstance(old.result, dict):
                old.result = {key: value for key, value in old.result.items() if key != 'resume_available'}
        elif old.result and has_generation_checkpoint(old):
            old.result = {**(old.result or {}), 'resume_available': True}
    if old.kind == 'generation' and old.status == 'failed':
        retain_terminal_generation_manifest(old)
        clear_candidate_evidence(db, old)
    _record_attempt(
        old,
        worker_id=last_worker,
        release=expired_release,
        completed_at=old.completed_at or now,
        status=old.status if old.status != 'queued' else 'handed_over' if handed else 'lease_expired',
    )
    old.revision += 1
    queue_generation_outcome(db, old)


def claim_job(db, *, kinds=None, first=(), switched_off=()):
    """Claim under the writer lock, so concurrent claimers (lanes or workers) never take the same job.

    The queue belongs to every organisation; once a job is chosen the transaction names its organisation, before anything
    of its rota is read. `first` names jobs to prefer: the ones a restarted worker has just recovered. `switched_off`
    names those to leave out (switched_off_jobs)."""
    from apps.api.workspace_baselines import retain_terminal_generation_manifest

    require_current_schema(db)
    settings = db.get_bind().get_execution_options().get("rota_write_settings") or Settings()
    now = m.now()
    # Recheck deployment-wide capacity under the writer lock.
    # Count paused features and other departments until their leases expire.
    queued = select(m.Job).where(wanted_jobs(kinds, switched_off), queued_job_admission(now, settings), generation_sequence.ready_to_lease())
    if first:
        queued = queued.order_by(m.Job.id.in_(first).desc())
    # Deferred edit checks are the interactive user's confirmation. Give them the first turn while
    # they are fresh, while keeping all other kinds level with background checks and guaranteeing
    # every queued job of any kind cannot be starved past thirty seconds. When aged jobs (>= 30 s)
    # are waiting, alternate between the oldest aged job and the oldest edit check so fresh edit
    # checks never stall behind an aged backlog; within edit checks, avoid claiming the same
    # organisation twice in a row while another organisation is waiting. The mark lives in the
    # small progress column, so claiming never parses a potentially multi-megabyte input snapshot.
    prefer_edit, last_edit_org = _read_claim_fairness(db, kinds)
    aged = m.Job.created_at <= now - timedelta(seconds=30)
    priority_mark = func.coalesce(m.Job.progress[VALIDATION_PRIORITY_KEY].as_string(), '')
    validation_edit = and_(
        m.Job.kind == 'validation',
        priority_mark == 'edit',
    )
    if last_edit_org is not None:
        job_org = func.coalesce(
            select(m.Department.organisation_id).where(
                m.Department.id == m.Job.department_id
            ).correlate(m.Job).scalar_subquery(),
            '',
        )
        other_org_edit = and_(validation_edit, job_org != last_edit_org)
        same_org_edit = and_(validation_edit, job_org == last_edit_org)
        aged_fair = and_(aged, ~same_org_edit)
        if prefer_edit:
            priority = case(
                (other_org_edit, 0),
                (validation_edit, 1),
                (aged, 2),
                else_=3,
            )
        else:
            priority = case(
                (aged_fair, 0),
                (other_org_edit, 1),
                (aged, 2),
                (validation_edit, 3),
                else_=4,
            )
    elif prefer_edit:
        priority = case(
            (validation_edit, 0),
            (aged, 1),
            else_=2,
        )
    else:
        priority = case(
            (aged, 0),
            (validation_edit, 1),
            else_=2,
        )
    job = db.scalar(queued.order_by(priority, m.Job.created_at, m.Job.id).limit(1)
                    .with_for_update(skip_locked=True).execution_options(populate_existing=True))
    if job is None:
        return None
    department = db.get(m.Department, job.department_id)
    organisation_id = department.organisation_id
    bind_organisation(db, organisation_id)
    if not department.score_check_enabled and benchmark_job(db, job.id):
        return None  # queued or switched off since switched_off_jobs looked; the next pass leaves it out
    if job.kind == 'generation' and (damaged_search_control(job, snapshot=job.input_snapshot)
            or damaged_generation_context(job.input_snapshot) or damaged_generation_resume(job)):
        # No lease starts for malformed context. Use the same access precedence as terminal recovery.
        refusal = generation_refusal(db, job) or 'STALE_SCHEDULER'
        job.worker_id = WORKER_ID
        refuse_generation_attempt(db, job, refusal)
        return None
    if job.kind == 'generation' and not resume_current(db, job):
        job.status, job.error_code, job.result, job.completed_at = 'failed', 'STALE_INPUTS', None, m.now()
        job.worker_id = WORKER_ID
        _record_attempt(job)
        job.progress = job_progress_record(job.progress)
        if not generation_resume_available(db, job, days=resume_days(db), error=job.error_code):
            clear_generation_resume(db, job_id=job.id)
        retain_terminal_generation_manifest(job)
        clear_candidate_evidence(db, job)
        job.revision += 1
        queue_generation_outcome(db, job)
        return None
    if requester_refused(db, db.get(m.Identity, job.requested_by), job):
        job.worker_id = WORKER_ID
        if job.kind == 'generation':
            refuse_generation_attempt(db, job, 'ACCESS_REVOKED')
            return None
        if job.kind == generation_sequence.KIND:
            generation_sequence.stop(db, job, 'failed', 'ACCESS_REVOKED', 'The requester no longer has access')
            _record_attempt(job, status='failed', error_code='ACCESS_REVOKED', completed_at=job.completed_at or m.now())
            return None
        job.status, job.error_code = "failed", "ACCESS_REVOKED"
        job.progress = job_progress_record(job.progress)
        job.completed_at = m.now()
        _record_attempt(job)
        job.revision += 1
        if not generation_resume_available(db, job, days=resume_days(db), error=job.error_code):
            clear_generation_resume(db, job_id=job.id)
        if job.kind == "swap_audience":
            from apps.api.services.swaps import store_audience
            store_audience(db, job.input_snapshot, None, job.error_code)
            live.signal(db, job.department_id, scope="swaps")
            live.signal(db, job.department_id, scope="requests")
            live.signal(db, live.job_topic(job.department_id, job.id), scope="jobs", id=job.id)
        return None
    lease_started = time.monotonic()
    started_at = m.now()
    if job.kind == 'validation' and expire_validation(db, m.Job.id == job.id, started_at):
        live.signal(db, live.job_topic(job.department_id, job.id), scope='jobs', id=job.id)
        return None
    attempt = db.scalar(update(m.Job).where(
        m.Job.id == job.id, m.Job.status == 'queued', m.Job.attempts == job.attempts,
        m.Job.worker_id.is_not_distinct_from(job.worker_id),
        m.Job.started_at.is_not_distinct_from(job.started_at),
        m.Job.heartbeat_at.is_not_distinct_from(job.heartbeat_at),
    ).values(status='running', started_at=started_at, heartbeat_at=started_at, worker_id=WORKER_ID,
             attempts=m.Job.attempts + 1).returning(m.Job.attempts).execution_options(synchronize_session='fetch'))
    if attempt is None:
        log.warning("job_claim_guard_mismatch", extra={"job_id": job.id, "job_kind": job.kind, "attempts": job.attempts})
        return None
    # Deferred generation first freezes its rota on the worker.  Expose that
    # phase immediately so the client does not label a long snapshot as a
    # stalled solver.
    initial_stage = ('preparing' if job.kind == 'generation'
                     and job.input_snapshot.get('_deferred_generation') else 'checking')
    previous = progress_mapping(job.progress) or {}
    was_edit = job.kind == 'validation' and previous.get(VALIDATION_PRIORITY_KEY) == 'edit'
    was_aged = aware(job.created_at) <= aware(now) - timedelta(seconds=30)
    edit_org = organisation_id if was_edit else None
    _record_claim_fairness(db, kinds, job_id=job.id, was_aged=was_aged, was_edit=was_edit, edit_org=edit_org)
    job.progress = {"stage": initial_stage, "elapsed_seconds": 0,
                    **({key: previous.get(key, default) for key, default in
                        [('events', []), ('solution', None), ('improvements_found', 0), ('precheck_issues', []),
                         ('best_score', None)]}
                       if job.kind == 'generation' else {})}
    job.revision += 1
    if job.kind == 'generation' and not generation_resume_available(db, job, days=resume_days(db), error=None):
        clear_generation_resume(db, job_id=job.id)
    if job.kind == 'generation':
        # Let connected planners see the leased stage before snapshot
        # preparation begins; the persisted row remains the source of truth.
        live.signal(db, live.job_topic(job.department_id, job.id), scope="jobs", id=job.id)
    return {"id": job.id, "kind": job.kind, "input": job.input_snapshot, "input_fingerprint": job.input_fingerprint,
            "attempt": attempt,
            "department_id": job.department_id, "requested_by": job.requested_by, "lease_started": lease_started,
            "organisation_id": organisation_id,
            "queued_at": job.created_at,
            "resume_state": job.resume_state, 'resume_checkpoint': job.resume_checkpoint,
            "search_control": job.search_control, "progress": job.progress}


def check_inputs_unchanged(db, workspace, stamp):
    """True when the inputs a check read are provably the writer's, so its manifest needs no rebuild.

    Mirrors the API writer (commands.py): the preparation stamp (input revisions, every department's
    counters in the organisation, compact currency) is equal under the writer, and the recurring
    projections over the window the check's token covers are the same at the check's start and now.
    Anything else takes the full rebuild.
    """
    if stamp is None or stamp[2] is None:
        return False
    from apps.api.snapshots import currency_match, occurrences_unchanged_since, preparation_stamp
    since, recorded, window = stamp
    if not currency_match(preparation_stamp(db, workspace), recorded):
        return False
    # The snapshot widens its window to block-quota periods; its manifest recorded the window it read.
    # Always compare: the hint drops the local date after the window ends, yet an overnight occurrence still counts.
    return occurrences_unchanged_since(db, workspace, since, window)


def validation_source_changed(engine, claim):
    """Read the small live revision used to stop a check after a newer edit is committed."""
    source = (claim.get('input') or {}).get('workspace') or {}
    expected = source.get('content_revision') if isinstance(source, Mapping) else None
    workspace_id = source.get('id') if isinstance(source, Mapping) else None
    if not workspace_id or not isinstance(expected, int):
        return False
    try:
        with transaction(engine) as db:
            current = db.scalar(select(m.Workspace.content_revision).where(m.Workspace.id == workspace_id))
        return current is not None and current != expected
    except SQLAlchemyError:
        # A transient probe failure cannot prove staleness. The finish writer still has its
        # authoritative input guard and will refuse an outdated result.
        return False


def stage_feasibility_result(db, claim, result):
    """Write the proof on its own row so cancellation can still change the job."""
    require_current_schema(db)
    table = m.JobFeasibilityResult.__table__
    insert = postgres_insert if db.bind.dialect.name == 'postgresql' else sqlite_insert
    lease = select(m.Job.id, m.Job.attempts, literal(result, table.c.payload.type)).where(
        m.Job.id == claim['id'], m.Job.kind == 'feasibility', m.Job.status == 'running',
        m.Job.attempts == claim['attempt'], m.Job.worker_id == WORKER_ID,
        m.Job.input_fingerprint == claim['input_fingerprint'],
    )
    db.execute(insert(table).from_select(['job_id', 'attempt', 'payload'], lease).on_conflict_do_nothing())


class GenerationFinishChanged(Exception):
    """Reacquire completion inputs outside the writer."""


class GenerationSearchCloseTimedOut(Exception):
    """Leave the attempt for lease recovery when Add time cannot be reconciled."""


def generation_finish_row(db, claim, *, expected_version=None):
    final = expected_version is not None
    postgres = db.get_bind().dialect.name == 'postgresql'
    if postgres:
        columns = literal_column('jobs.xmin::text'), literal_column('jobs.ctid::text')
    else:
        # Storage damage or a rebuild can replace payloads under the same key and revision.
        fields = (m.Job.resume_state, m.Job.resume_checkpoint, m.Job.input_snapshot, m.Job.read_metadata,
                  m.Job.search_control, m.Job.result)
        payloads = tuple(cast(column, Text) for column in fields)
        if final:
            payloads = tuple(column.is_not_distinct_from(value)
                             for column, value in zip(payloads, expected_version[2:]))
        columns = (m.Job.revision, m.Job.input_fingerprint, *payloads)
    query = select(m.Job, *columns).where(m.Job.id == claim['id'])
    if final:
        query = query.options(defer(m.Job.input_snapshot), defer(m.Job.read_metadata), defer(m.Job.result),
                              defer(m.Job.resume_state), defer(m.Job.resume_checkpoint)).with_for_update()
        query = query.execution_options(populate_existing=True)
    elif not postgres:
        query = query.options(*(defer(field) for field in fields))
    row = db.execute(query).one_or_none()
    if row is None:
        return None, None
    if final and not postgres:
        matches = tuple(row[1:3]) == expected_version[:2] and all(row[3:])
        return row[0], expected_version if matches else None
    if not postgres:
        # Decode the exact text used for the equality guard once. Selecting the ORM payloads
        # as well would transfer the frozen input twice and reload checkpoints on demand.
        for field, raw in zip(fields, row[3:], strict=True):
            set_committed_value(row[0], field.key, json.loads(raw) if raw is not None else None)
    return row[0], tuple(row[1:])


def owns_running_attempt(job, claim):
    return bool(job and job.status == 'running' and job.attempts == claim['attempt'] and job.worker_id == WORKER_ID)


def generation_finish_context(db, job, claim, *, snapshot=..., check_policies=False):
    refusal = generation_refusal(db, job, snapshot=snapshot, check_policies=check_policies)
    current = not refusal and generation_result_current(db, job, snapshot=None if snapshot is ... else snapshot)
    return refusal, current, bool(refusal) or resume_expired(job, resume_days(db, claim))


def prepare_generation_result(db, job, claim, result, error, context, *, progress, error_detail, recover_checkpoint):
    from apps.api.workspace_baselines import (bind_generation_baseline_reference,
                                              retain_terminal_generation_manifest, verify_generation_snapshot)
    from .generation_evidence import prepare_completed_candidate_evidence

    refusal, current, cache_expired = context
    stale_fingerprint = (not refusal and not error
                         and claim.get('input_fingerprint', job.input_fingerprint) != job.input_fingerprint)
    if not refusal and not stale_fingerprint and (damaged_generation_resume(job) or damaged_generation_result(result)):
        refusal = 'STALE_SCHEDULER'
    if refusal and error != 'ACCESS_REVOKED':
        result, error = None, refusal
    elif stale_fingerprint:
        result, error = None, 'STALE_INPUTS'
    can_recover = (current and claim.get('input_fingerprint', job.input_fingerprint) == job.input_fingerprint
                   and error not in {'ACCESS_REVOKED', 'STALE_INPUTS', 'STALE_SCHEDULER'})
    discard = error in {'ACCESS_REVOKED', 'STALE_SCHEDULER'}
    has_saved_proposal = not discard and validated_saved_proposal(job)
    if can_recover and (result or {}).get('status') != 'cancelled':
        saved = job.result or {}
        incoming = (result or {}).get('status')
        if (staged_generation_result(saved) and (not error or incoming == saved.get('status'))
                or saved.get(GENERATION_RECOVERY_MARKER) is not None and saved[GENERATION_RECOVERY_MARKER] == incoming
                and has_saved_proposal):
            result = saved
    if not error and not can_recover:
        if (not any(key in job.input_snapshot for key in ('generation_scope', 'generation_role_bindings'))
                and has_saved_proposal):
            result = job.result
        else:
            result, error = None, 'STALE_INPUTS'
    elif not error and cache_expired and result is None:
        result = needs_more_time(job)

    if not discard:
        result = coerce_diagnostic_candidate(job.input_snapshot, result)
        terminal = result or {}
        recover_current = can_recover and terminal.get('status') != 'cancelled'
        if recover_current and not error and not validated_proposal(result, job.input_fingerprint):
            saved = job.result or {}
            if has_saved_proposal and terminal.get('status') in RESUMABLE_GENERATION_RESULTS | {None}:
                result = saved
            elif recover_checkpoint:
                # Finish the current attempt with its confirmed checkpoint before clearing expired preparation.
                result = recover_saved_checkpoint(job, terminal, cache_expired=cache_expired) or result
        if error:
            saved = job.result
            if not recover_current:
                result = None
            elif (result is saved and not unvalidated_checkpoint(saved)
                  or has_saved_proposal and terminal.get('status') not in GENERATION_RUN_ERROR_RESULTS):
                result = saved
            else:
                result = failed_generation_receipt(terminal)
        if recover_current:
            result = retain_checkpoint_strict_conflict(job, result)
        search_spent(job, progress)
        result = with_generation_continuation(job.input_snapshot, result, (job.search_control or {}).get('spent_seconds'))
    else:
        result = None

    evidence, baseline, finish_exception = [], None, None
    job.status = 'failed' if error else 'succeeded'
    if not error:
        try:
            workspace = db.get(m.Workspace, job.workspace_id)
            bound_snapshot, baseline = bind_generation_baseline_reference(db, workspace, job.input_snapshot)
            if baseline is None:
                baseline = verify_generation_snapshot(db, workspace, job.input_snapshot)
            elif bound_snapshot is not job.input_snapshot:
                job.input_snapshot = bound_snapshot
        except Problem as rejected:
            error, result, job.status = rejected.code, None, 'failed'
            finish_exception = {'error_code': error, **job_exception_fields(rejected)}
    if discard:
        discard_generation_candidate(job)
    # The capped public problem can survive candidate disposal, but a later refusal supersedes it.
    if error and isinstance(error_detail, dict) and error_detail.get('code') == error:
        result = {'status': 'refused', 'error': error_detail}
    job.result, job.error_code = result, error
    counts, reference = claim.get('evidence_counts'), (result or {}).get(CANDIDATE_EVIDENCE_REF)
    if counts and counts[CANDIDATE_EVIDENCE_REF] == reference:
        job.result_summary = {'evidence': counts}  # the rows are stored; the projection below keeps their counts
    search_spent(job, result)
    search_spent(job, progress)
    retain_resume = not discard and generation_resume_available(db, job, days=resume_days(db, claim),
                                                                error=error, expired=cache_expired)
    if not retain_resume and isinstance(job.result, dict):
        job.result = {key: value for key, value in job.result.items() if key != 'resume_available'}
    elif retain_resume and job.result and has_generation_checkpoint(job):
        job.result = {**job.result, 'resume_available': True}
    if baseline is not None:
        result = review_allocation_quality(job.input_snapshot, clear_generation_recovery_marker(job.result))
        job.result, manifest, evidence = prepare_completed_candidate_evidence(db, job, baseline, result)
        job.input_snapshot = {**job.input_snapshot, 'generation_manifest': manifest}
    if error:
        retain_terminal_generation_manifest(job)
    if progress is not None:
        progress = _preserve_generation_stage(job.progress, progress)
    job.progress = job_progress_record(progress if progress is not None else job.progress)
    job.prepare_read_projections()
    values = {key: getattr(job, key) for key in ('status', 'result', 'error_code',
              'search_control', 'progress', 'read_metadata', 'result_summary')}
    if inspect(job).attrs.input_snapshot.history.has_changes():
        values['input_snapshot'] = job.input_snapshot
    return values, retain_resume, evidence, finish_exception


def generation_finish_reader(engine):
    return (engine.execution_options(isolation_level='REPEATABLE READ', postgresql_readonly=True)
            if engine.dialect.name == 'postgresql' else engine)


def prepare_generation_finish(engine, claim, result, error, *, progress, error_detail):
    with transaction(generation_finish_reader(engine)) as db, db.no_autoflush:
        if engine.dialect.name == 'sqlite':
            db.execute(text('BEGIN'))
        require_current_schema(db)
        job, version = generation_finish_row(db, claim)
        if not owns_running_attempt(job, claim):
            return None
        bind_department_organisation(db, job.department_id)
        snapshot, retained_metadata = job.input_snapshot, job.read_metadata
        check_policies = not isinstance(result, Mapping) or result.get('status') != 'unsupported_rules'
        context = generation_finish_context(db, job, claim, check_policies=check_policies)
        prepared = prepare_generation_result(db, job, claim, result, error, context,
                                             progress=progress, error_detail=error_detail, recover_checkpoint=True)
        values = prepared[0]
        # Encode the attempt outside the writer even when there is no manifest.
        completed_at_token = f'__pending_completed_at_{m.uid()}__'
        _record_attempt(job, completed_at=completed_at_token)
        values['read_metadata'] = job.read_metadata
        encoded_values = dict(values)
        if 'input_snapshot' in encoded_values:
            encoded_values['input_snapshot'], encoded_values['read_metadata'] = _completed_generation_evidence(
                encoded_values['input_snapshot'], job.read_metadata, completed_at_token)
        encoded = {
            key: (json.dumps(value) if key in {'input_snapshot', 'read_metadata'}
                  else encoded_job_json(engine.dialect, value))
            for key, value in encoded_values.items()
            if key in {'result', 'search_control', 'progress', 'read_metadata', 'result_summary', 'input_snapshot'}
        }
        # The trial changes above only assemble payloads. This reader cannot flush them.
        db.expunge(job)
        return version, context, prepared, encoded, snapshot, completed_at_token, retained_metadata


def finish_job(db, claim, result, error, *, progress=None, error_detail=None, feasibility_projection=None,
               record_merge_refusal=False):
    require_current_schema(db)
    if not error and claim.get('kind') in {'validation', 'merge_apply'}:
        workspace_id = db.scalar(select(m.Job.workspace_id).where(m.Job.id == claim['id']))
        workspace_ids = [workspace_id]
        if claim['kind'] == 'merge_apply':
            workspace_ids.append(claim['input']['source_id'])
        # These paths update workspace rows, so lock them before the job.
        db.execute(select(m.Workspace.id).where(m.Workspace.id.in_(workspace_ids))
                   .order_by(m.Workspace.id).with_for_update(key_share=True))
    # Feasibility completion needs current authority and lease state, not the frozen department graph.
    # Other kinds load their retained evidence lazily when their stale/proposal guards require it.
    prepared = claim.get('_generation_finish')
    if prepared is not None:
        job, version = generation_finish_row(db, claim, expected_version=prepared[0])
    else:
        job = db.get(m.Job, claim["id"], with_for_update=True, populate_existing=True,
                     options=[defer(m.Job.input_snapshot), defer(m.Job.result)])
    if not owns_running_attempt(job, claim):
        return False
    if job.kind == generation_sequence.KIND:
        outcome = result or generation_sequence.StepOutcome(
            'stale' if error and error.startswith('STALE_') else 'failed',
            error or 'ACCESS_REVOKED', 'The active scheduling step did not finish')
        generation_sequence.finish(db, job, outcome)
        return True
    if job.kind == 'generation':
        from .generation_evidence import persist_completed_candidate_evidence

        with db.no_autoflush:
            if prepared is not None:
                expected_version, expected_context, completion, encoded, snapshot, completed_at_token, metadata = prepared
                if version != expected_version:
                    raise GenerationFinishChanged()
                # The row version binds both the frozen inputs and the prior phase's attempt history.
                set_committed_value(job, 'read_metadata', metadata)
                check_policies = not isinstance(result, Mapping) or result.get('status') != 'unsupported_rules'
                if generation_finish_context(db, job, claim, snapshot=snapshot, check_policies=check_policies) != expected_context:
                    raise GenerationFinishChanged()
            else:
                # Only this path reads the baseline manifest here; a prepared finish read it before the writer.
                bind_department_organisation(db, job.department_id)
                check_policies = not isinstance(result, Mapping) or result.get('status') != 'unsupported_rules'
                context = generation_finish_context(db, job, claim, check_policies=check_policies)
                completion = prepare_generation_result(db, job, claim, result, error, context,
                                                       progress=progress, error_detail=error_detail, recover_checkpoint=False)
            values, retain_resume, evidence, finish_exception = completion
            if finish_exception is not None:
                db.info['_job_finish_exception'] = finish_exception
            if not retain_resume:
                clear_generation_resume(db, job_id=job.id)
            for key, value in values.items():
                setattr(job, key, value)
            inspect(job).info['read_projections_prepared'] = True
            job.revision += 1
            if values['error_code'] is None:
                persist_completed_candidate_evidence(db, job, evidence)
            else:
                clear_candidate_evidence(db, job)
            completed_at = m.now()
            completed_at_iso = aware(completed_at).isoformat()
            job.completed_at = completed_at
            if prepared is None:
                _record_attempt(job)
                if 'input_snapshot' in values:
                    job.input_snapshot, job.read_metadata = _completed_generation_evidence(
                        job.input_snapshot, job.read_metadata, completed_at_iso)
            queue_generation_outcome(db, job)
            if prepared is not None:
                dialect = db.get_bind().dialect
                for key, value in encoded.items():
                    if isinstance(value, str):
                        value = _encoded_json_literal(dialect, value.replace(completed_at_token, completed_at_iso))
                    setattr(job, key, value)
            live.signal(db, live.job_topic(job.department_id, job.id), scope="jobs", id=job.id)
        return True
    if job.kind == 'feasibility' and result is not None and not error:
        raise ValueError('Feasibility proof must be staged before completion')
    if feasibility_projection is not None:
        payload = m.JobFeasibilityResult
        if job.input_fingerprint != claim['input_fingerprint'] or not db.scalar(select(
                select(payload.job_id).where(payload.job_id == job.id, payload.attempt == job.attempts).exists())):
            return False
    if requester_refused(db, db.get(m.Identity, job.requested_by), job):
        result, error = None, "ACCESS_REVOKED"
    if job.kind == 'catalogue_proof' and not error:
        from apps.api.services.jobs import catalogue_proof_stale
        from .catalogue_proof import actor_for
        if catalogue_proof_stale(db, actor_for(db, claim), job.input_snapshot):
            result, error = None, 'STALE_INPUTS'
    if job.kind == 'planner_preview' and not error:
        from apps.api.services import planner_tools
        workspace = db.get(m.Workspace, job.workspace_id)
        actor = planner_actor_for(db, claim)
        command = s.Command.model_validate(job.input_snapshot.get('planner_command') or {})
        if (workspace is None or workspace.status != 'draft' or workspace.archived_at is not None
                or planner_tools.source_fingerprint(db, actor, workspace, command)
                != job.input_snapshot.get('planner_source_fingerprint')):
            result, error = None, 'STALE_PREVIEW'
    if job.kind == 'fill_options' and not error:
        from apps.api.services import staffing
        from apps.api.errors import Problem
        try:
            actor = planner_actor_for(db, claim)
            value = s.FillOptionsInput.model_validate(job.input_snapshot.get('fill_options') or {})
            workspace = staffing.fill_options_workspace(db, actor, value, queued=True)
            current = (claim['input_fingerprint'] if check_inputs_unchanged(db, workspace, claim.get('check_stamp'))
                       else staffing.fill_options_job_scope(db, actor, value)[1])
            if current != job.input_fingerprint or (result or {}).get('source_fingerprint') != job.input_fingerprint:
                result, error = None, 'STALE_INPUTS'
        except Problem as rejected:
            result, error = None, rejected.code
            db.info['_job_finish_exception'] = {'error_code': error, **job_exception_fields(rejected)}
    if job.kind == 'validation' and not error:
        from apps.api.snapshots import domain_snapshot
        workspace = db.get(m.Workspace, job.workspace_id)
        if (workspace.status != 'draft' or workspace.archived_at is not None
                or ('previous_check' in claim
                    and (workspace.validation, workspace.accepted_issues) != claim['previous_check'])
                or (current_manifest := result['input_manifest']
                    if 'input_manifest' in result and check_inputs_unchanged(db, workspace, claim.get('check_stamp'))
                    else domain_snapshot(db, workspace)['input_manifest'])['token'] != result['fingerprint']):
            error = 'STALE_INPUTS'
        else:
            # The same inputs can have newer counters after an access change.
            if manifest := result.get('input_manifest'):
                result = {**result, 'input_manifest': {**manifest, 'dirty_hint': current_manifest['dirty_hint']}}
            workspace.validation = result
            result = {**result, 'checked_revision': workspace.revision}
            # A current-rota check queued only an intent token; record the inputs it checked, so readers comparing a
            # job with the rota's fingerprint (panel, history, Home) see a fresh check as current.
            if job.input_snapshot.get('validation_basis') == 'current':
                job.input_fingerprint = result['fingerprint']
    if job.kind in {'merge_preview', 'merge_apply'} and not error:
        from apps.api.errors import Problem
        from .workspace_merge import execute
        from apps.api.services.workspace_access import audit_envelope
        from apps.api.services.audit_log import event_action, subject_detail
        from packages.contracts.schemas import Command
        try:
            with db.begin_nested():
                command = Command.model_validate(claim['input']['command'])
                result = execute(db, claim, result, replay=True)
                db.flush()
                db.add(audit_envelope(db, command, result, m.AuditEvent(
                    department_id=job.department_id, actor_id=job.requested_by,
                    action=event_action(command.kind, result), target_id=job.workspace_id,
                    reason=command.payload['reason'], detail={**subject_detail(db, command.kind, result), 'job_id': job.id,
                        'input_changes': list(db.info.get('_input_changes', {}).values())}, correlation_id=job.id)))
        except Problem as rejected:
            if not record_merge_refusal:
                raise
            # Roll back the merge and retain the job lock for the failed receipt.
            result, error = None, rejected.code
            db.info['_job_finish_exception'] = {'error_code': error, **job_exception_fields(rejected)}
    if job.kind == "swap_audience":
        from apps.api.services.swaps import store_audience
        result = store_audience(db, job.input_snapshot, result, error)
    job.status = "failed" if error else "succeeded"
    job.completed_at = m.now()
    if error_detail is not None and error:
        result = {'status': 'refused', 'error': error_detail}
    if feasibility_projection is not None and not error:
        metadata, job.result_summary = feasibility_projection
        retained = job.read_metadata if isinstance(job.read_metadata, Mapping) and job.read_metadata else metadata
        job.read_metadata = {**retained, 'result': metadata['result']}
    else:
        job.result = result
    job.error_code = error
    _record_attempt(job)
    job.progress = job_progress_record(progress if progress is not None else job.progress)
    job.revision += 1
    live.signal(db, live.job_topic(job.department_id, job.id), scope="jobs", id=job.id)
    if job.kind == 'swap_audience':
        live.signal(db, job.department_id, scope="swaps")
        live.signal(db, job.department_id, scope="requests")
    if job.kind in {'validation', 'merge_apply'} and not error:
        live.signal(db, job.department_id, scope="workspace", id=job.workspace_id,
                    job_id=job.id if job.kind == 'validation' else None)
    return True


def lease_job(db, job_id):
    # Include metadata for before_update; only legacy rows without it need a one-time raw backfill.
    return db.get(m.Job, job_id, with_for_update=True, populate_existing=True, options=[load_only(
        m.Job.kind, m.Job.status, m.Job.attempts, m.Job.requested_by, m.Job.department_id,
        m.Job.workspace_id, m.Job.input_fingerprint, m.Job.progress, m.Job.heartbeat_at,
        m.Job.revision, m.Job.search_control, m.Job.read_metadata, m.Job.worker_id)])


def elapsed_progress(progress, since_report):
    """Advance the clock between solver callbacks without claiming unobserved progress."""
    return {**progress, 'elapsed_seconds': progress.get('elapsed_seconds', 0) + max(0, since_report)}


def heartbeat_job(db, claim, progress):
    return _renew_locked_job(db, claim, lease_job(db, claim["id"]), progress)


def close_generation_search(db, claim, progress, extension_after):
    """Close search under the Add time lock, or hand its accepted extension to the solver."""
    job = lease_job(db, claim['id'])
    if job is None or damaged_search_control(job):
        return None
    controls = dict(job.search_control or {})
    if controls.get('stop') or controls.get('minutes', 0) * 60 <= extension_after:
        progress = {**progress, 'stage': 'validating'}
    return dict(job.search_control or {}) if _renew_locked_job(db, claim, job, progress) else None


def _renew_locked_job(db, claim, job, progress):
    if not job or job.status != "running" or job.attempts != claim["attempt"] or job.worker_id != WORKER_ID:
        return False
    if requester_refused(db, db.get(m.Identity, job.requested_by), job):
        clear_generation_resume(db, job_id=job.id)
        return False
    if job.kind == 'generation' and (damaged_search_control(job) or not resume_current(db, job)):
        clear_generation_resume(db, job_id=job.id)
        return False
    job.heartbeat_at = m.now()
    previous = progress_mapping(job.progress) or {}
    if job.kind == 'generation':
        progress = _preserve_generation_stage(job.progress, progress) or {}
        if previous.get('best_score') is not None and 'best_score' not in progress:
            progress = {**progress, 'best_score': previous['best_score']}
    else:
        progress = progress_mapping(progress) or {}
    elapsed_tick = (job.kind == 'generation'
                    and int(max(0, progress.get('elapsed_seconds', 0)))
                    > int(max(0, previous.get('elapsed_seconds', 0))))
    updated = (job.kind == 'fill_options' and previous != progress) or (job.kind == 'generation' and (
        progress_stage(job.progress) != progress_stage(progress) or
        previous.get('precheck_issues') != progress.get('precheck_issues') or
        previous.get('best_score') != progress.get('best_score') or
        (progress.get('events') or [{}])[-1].get('seq', 0) > (previous.get('events') or [{}])[-1].get('seq', 0)
        or elapsed_tick))
    job.progress = progress
    search_spent(job, progress)
    if updated:
        job.revision += 1
        live.signal(db, live.job_topic(job.department_id, job.id), scope="jobs", id=job.id)
    return True


RESUME_CHECKPOINT_FIELDS = frozenset({'hint', 'has_solution', 'result', 'checkpoint_assignments', 'provisional',
                                      'search_elapsed_seconds', 'diagnostic_proposal', 'strict_conflict', 'confirmed',
                                      'proposal'})


def checkpoint_fields(state, fingerprint):
    checkpoint = {key: value for key, value in state.items()
                  if key not in {'result', 'proposal'} and (key in RESUME_CHECKPOINT_FIELDS or key == 'key')}
    candidate = state.get('result')
    if validated_proposal(candidate, fingerprint):
        checkpoint['proposal'] = proposal_digest(candidate)
    if unvalidated_checkpoint(candidate) and matching_proposal(candidate, fingerprint):
        checkpoint['result'] = candidate
    return checkpoint


def checkpoint_job(db, claim, state, *, prepared=None, encoded_checkpoint=None, candidate_write=None):
    """Commit the current authorised attempt's preparation and evidence until it finishes."""
    job = db.get(m.Job, claim['id'], with_for_update=True, populate_existing=True, options=[load_only(
        m.Job.status, m.Job.attempts, m.Job.requested_by, m.Job.department_id, m.Job.kind, m.Job.resume_checkpoint,
        m.Job.workspace_id, m.Job.input_fingerprint, m.Job.search_control, m.Job.worker_id, m.Job.result,
        m.Job.read_metadata, m.Job.supersedes)])
    if not owns_running_attempt(job, claim) or job.input_fingerprint != claim['input_fingerprint']:
        return False
    if generation_refusal(db, job, snapshot=claim['input']):
        clear_generation_resume(db, job_id=job.id)
        return False
    if (damaged_checkpoint(job.resume_checkpoint) or damaged_generation_result(job.result)
            or encoded_checkpoint is None and damaged_checkpoint(state)):
        return False
    candidate = state.get('result')
    validated = validated_proposal(candidate, job.input_fingerprint)
    durable_result = staged_generation_result(job.result or {}) or validated_saved_proposal(
        job, preparation_key=claim.get('generation_preparation_key'))
    if validated and not generation_candidate_current(db, job, claim):
        return False
    search_spent(job, state)
    if validated and not durable_result:
        # Canonical proposals survive cache expiry and input invalidation before the terminal write.
        if candidate_write is None:
            result = with_generation_continuation(claim['input'], candidate, (job.search_control or {}).get('spent_seconds'))
            store_generation_candidate(job, result, state.get('key'))
        else:
            result, projections = candidate_write
            store_generation_candidate(job, result, state.get('key'), projections=projections)
    if not resume_current(db, job):
        clear_generation_resume(db, job_id=job.id)
        return False
    if durable_result:
        return True
    previous = job.resume_checkpoint
    # A rebuilt immutable model replaces any old payload, even if its overlay already used the new key.
    if prepared is not None or not previous or previous.get('key') != state.get('key'):
        clear_generation_resume(db, workspace_id=job.workspace_id, keep_job_id=job.id)
        from packages.domain.solver_resume import compress_state
        job.resume_state = prepared if prepared is not None else compress_state(
            {key: value for key, value in state.items() if key not in RESUME_CHECKPOINT_FIELDS})
    if candidate_write is None and (unvalidated_checkpoint(job.result)
                                    or not validated and validated_proposal(job.result, job.input_fingerprint)):
        job.result = None
    job.resume_checkpoint = (checkpoint_fields(state, job.input_fingerprint)
                             if encoded_checkpoint is None else encoded_checkpoint)
    return True


WORKER_ID = os.getenv('ROTA_WORKER_ID') or f"{socket.gethostname()}:{os.getpid()}"
JOB_HEARTBEAT_SECONDS = 3
GENERATION_HEARTBEAT_SECONDS = 1
# Storing the evidence rows ahead of their result: the most time for one portion of them, and since the lease was last
# renewed. Both together stay below the silence after which the page says that the scheduler may have stopped (run_watch.ts).
EVIDENCE_PORTION_SECONDS, EVIDENCE_SECONDS = 10, 60
ALIVE_FILE = os.getenv("ROTA_WORKER_ALIVE_FILE", "")
_beat = WeakKeyDictionary()  # per database engine
_app_beat = WeakKeyDictionary()


def _touch_alive_file():
    """Tell the container's health check that the worker is well. It is not while the database refuses its work for long."""
    if ALIVE_FILE and not organisation_faults.lasting():
        with open(ALIVE_FILE, 'w') as handle:
            handle.write(m.now().isoformat())


def ping_app_heartbeat(engine):
    """Report a healthy worker pass to the configured monitor, at most once a minute."""
    url = env_alias("HEARTBEAT_APP_URL", "")
    if not url or time.monotonic() - _app_beat.get(engine, -60.0) < 60:
        return
    _app_beat[engine] = time.monotonic()
    try:
        with httpx.Client(timeout=3, follow_redirects=False, trust_env=False) as client:
            with client.stream("GET", url) as response:
                response.raise_for_status()
    except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        log.warning("app_heartbeat_failed", extra={"error_code": type(exc).__name__})


def heartbeat(engine, *, deadline=None, record_worker=True, ping=True):
    """Refresh the container keep-alive, and optionally record a job-worker heartbeat and tell the configured monitor."""
    if not record_worker:
        _touch_alive_file()
        return
    if time.monotonic() - _beat.get(engine, -60.0) < 10:
        return
    def write(db):
        H = m.WorkerHeartbeat
        insert = postgres_insert if engine.dialect.name == 'postgresql' else sqlite_insert
        now = m.now()
        stmt = insert(H).values(worker_id=WORKER_ID, started_at=now, last_seen_at=now, passes=1,
                                release=build()["release"])
        db.execute(stmt.on_conflict_do_update(index_elements=[H.worker_id], set_={
            "last_seen_at": stmt.excluded.last_seen_at, "passes": func.coalesce(H.passes, 0) + 1,
            "release": stmt.excluded.release,
        }))
    try:
        retry_write(engine, write, deadline=deadline, serialize=False)
        _beat[engine] = time.monotonic()
        _touch_alive_file()
        if ping and not organisation_faults.lasting():
            ping_app_heartbeat(engine)
    except Exception as exc:  # a missing heartbeat must never stop the work itself
        log.warning("worker_heartbeat_failed", extra={"error_code": type(exc).__name__})


EXPIRED_SESSION_DAYS = 7  # kept past expiry only as long as someone might ask why a sign-in ended
# Weak keys prevent reclaimed engine IDs from throttling another database.
_pruned = WeakKeyDictionary()
FEEDBACK_SCREENSHOT_DAYS = FEEDBACK_LIMITS["screenshot_days"]
_feedback_pruned = WeakKeyDictionary()
_bulk_staged_pruned = WeakKeyDictionary()
_refused_offers_resumed = WeakKeyDictionary()
_refused_offers_waiting = WeakKeyDictionary()  # the organisations a round has still to ask


def prune_security_state(engine, batch=500, *, settings=None):
    """Remove bounded batches of expired sessions, counters and stream leases, and old login attempts, at most
    every 10 minutes. Login attempts are kept for the sign-in rate-limit window plus one day.
    Authentication events have separate reviewed retention; agent call metadata has a separate retention period.
    Expired mailbox consent flows are pruned before their sessions. Expired agent consent requests are pruned in
    the same bounded pass."""
    settings = settings or engine.get_execution_options().get("rota_write_settings") or Settings.from_env()
    retention_days = settings.password_login_audit_retention_days
    agent_days = settings.agent_call_retention_days
    if not (30 <= retention_days <= 3650 and 30 <= agent_days <= 3650 and 1 <= batch <= 500):
        raise ValueError("Invalid authentication-event retention bounds")
    if time.monotonic() - _pruned.get(engine, -3600.0) < 600:
        return 0
    moment = m.now()
    with transaction(engine, write=True) as conn:
        from apps.api import stream_leases
        from apps.api.auth import pending_activity_clause
        from apps.api.services import agent_oauth, mailboxes
        mailboxes.prune(conn, settings)
        cutoff = moment - timedelta(days=EXPIRED_SESSION_DAYS)
        consent = select(m.MailboxOAuthFlow.id).where(m.MailboxOAuthFlow.session_id == m.Session.id).exists()
        sessions = select(m.Session.id).where(or_(m.Session.expiry_unlimited.is_(False), m.Session.revoked.is_(True)),
            m.Session.expires_at < cutoff, ~consent,
            or_(m.Session.revoked.is_(True), ~pending_activity_clause(conn, cutoff))).limit(batch)
        attempts = select(m.LoginAttempt.id).where(m.LoginAttempt.created_at < moment - timedelta(
            seconds=settings.password_login_window_seconds) - timedelta(days=1)).limit(batch)
        expired_limits = select(m.RateLimit.key_hash).where(m.RateLimit.expires_at < moment).limit(batch)
        removed = (conn.execute(delete(m.Session).where(m.Session.id.in_(sessions.scalar_subquery()))).rowcount
                   + conn.execute(delete(m.LoginAttempt).where(m.LoginAttempt.id.in_(attempts.scalar_subquery()))).rowcount
                   + conn.execute(delete(m.RateLimit).where(m.RateLimit.key_hash.in_(expired_limits.scalar_subquery()))).rowcount
                   + agent_oauth.prune_expired_consents(conn, moment, batch)
                   + stream_leases.prune_expired(conn, batch))
    # Commit disposable state even if separately privileged audit retention is unavailable.
    from apps.api.session_activity import prune_orphans
    with transaction(engine) as conn:
        removed += prune_orphans(conn, batch)
    with transaction(engine, write=True) as conn:
        if engine.dialect.name == "postgresql":
            removed += conn.scalar(text("SELECT prune_auth_login_events(:days, :batch)"),
                                   {"days": retention_days, "batch": batch})
        else:
            expired_events = select(m.AuthLoginEvent.id).where(
                m.AuthLoginEvent.created_at < moment - timedelta(days=retention_days)).order_by(
                m.AuthLoginEvent.created_at, m.AuthLoginEvent.id).limit(batch)
            removed += conn.execute(delete(m.AuthLoginEvent).where(
                m.AuthLoginEvent.id.in_(expired_events.scalar_subquery()))).rowcount
        expired_calls = select(m.AgentCall.id).where(
            m.AgentCall.created_at < moment - timedelta(days=agent_days)).order_by(
            m.AgentCall.created_at, m.AgentCall.id).limit(batch)
        removed += conn.execute(delete(m.AgentCall).where(m.AgentCall.id.in_(expired_calls.scalar_subquery()))).rowcount
    _pruned[engine] = time.monotonic()
    return removed


def prune_feedback_screenshots(engine, batch=500):
    """Clear a bounded batch of expired private image bytes every 10 minutes; reports and audit evidence remain."""
    if time.monotonic() - _feedback_pruned.get(engine, -3600.0) < 600:
        return 0
    _feedback_pruned[engine] = time.monotonic()
    moment = m.now()
    expired = select(m.FeedbackReport.id).where(
        m.FeedbackReport.screenshot.is_not(None),
        m.FeedbackReport.created_at <= moment - timedelta(days=FEEDBACK_SCREENSHOT_DAYS),
    ).order_by(m.FeedbackReport.created_at).limit(batch)
    with engine.begin() as conn:
        return conn.execute(update(m.FeedbackReport).where(m.FeedbackReport.id.in_(expired.scalar_subquery())).values(
            screenshot=None, screenshot_media_type=None)).rowcount


def prune_bulk_staged(engine):
    """Purge expired personal change payloads globally; retain their lifecycle history."""
    if time.monotonic() - _bulk_staged_pruned.get(engine, -3600.0) < 600:
        return 0
    from apps.api.services.bulk_staged import EXPIRE_BATCH_SIZE, expire
    count = retry_write(engine, expire)
    # Drain a full batch on the next pass instead of leaving a retention backlog for ten minutes.
    if count < EXPIRE_BATCH_SIZE:
        _bulk_staged_pruned[engine] = time.monotonic()
    return count


REFUSED_OFFER_SECONDS = 600  # between two rounds over the organisations, and before a failed offer is tried again
REFUSED_OFFER_PASS_SECONDS = 2  # a pass stops asking after this much time; the next one goes on with the rest
# Swap id -> the time.monotonic() from which an offer that could not be taken up is tried again.
_REFUSED_OFFER_RETRIES: dict[str, float] = {}


def resume_refused_offers(engine, limit=25):
    """Open offers an earlier worker ended because it refused the department's swap automation look for colleagues again.

    A round starts with the worker and then every 10 minutes, as a worker of the earlier release can run beside this one
    during an update. This release never refuses them, so an offer is taken up again once. A round reads which
    organisations have any, then asks one after the other, each in a transaction that names it, for at most `limit`
    offers. One with more waits behind the others, so no organisation holds up another."""
    from apps.api.services import swaps

    started = time.monotonic()
    waiting = _refused_offers_waiting.get(engine)
    if waiting is None:
        if started - _refused_offers_resumed.get(engine, -3600.0) < REFUSED_OFFER_SECONDS:
            return 0
        for swap_id, due in list(_REFUSED_OFFER_RETRIES.items()):
            if due <= started:
                _REFUSED_OFFER_RETRIES.pop(swap_id, None)
        with transaction(engine) as db:  # names no organisation: it reads offers, jobs and notices, never a rota
            waiting = _refused_offers_waiting[engine] = deque(
                swaps.organisations_with_refused_automation(db, paused=list(_REFUSED_OFFER_RETRIES)))
    resumed = 0
    while waiting:
        organisation_id = waiting[0]
        bound = organisation_engine(engine, organisation_id)
        with transaction(bound) as db:
            refused = swaps.refused_automation(db, organisation_id, limit, paused=list(_REFUSED_OFFER_RETRIES))
        for swap_id, job_id in refused:
            def resume(db):
                require_current_schema(db)
                return swaps.resume_audience(db, swap_id, job_id)
            try:
                resumed += retry_write(bound, resume)
            except (DatabaseWriteDeferred, DatabaseWriteTimeout):
                raise  # a busy writer is no fault of the offer: the next pass goes on here
            except Exception as exc:
                if is_transient_database_error(exc):
                    raise
                _REFUSED_OFFER_RETRIES[swap_id] = time.monotonic() + REFUSED_OFFER_SECONDS
                log.warning("refused_offer_resume_failed", extra={"job_id": job_id, "error_code": failure_code(exc)})
        waiting.popleft()
        if len(refused) == limit:
            waiting.append(organisation_id)
        if time.monotonic() - started >= REFUSED_OFFER_PASS_SECONDS:
            break
    if not waiting:
        del _refused_offers_waiting[engine]
        _refused_offers_resumed[engine] = time.monotonic()
    return resumed


AGREED_SWAP_SECONDS = 60
_agreed_swaps_watched = WeakKeyDictionary()


def watch_agreed_swaps(engine):
    """Once a minute: an agreed swap that nobody has decided gets one reminder, and ends when its first duty begins. The
    first rounds after the update also look at the swaps agreed before it (swaps.renewable).

    Which organisations have any is one read. Each is then asked in a transaction that names it, and each swap is written
    in its own, so one that fails holds up no other."""
    from apps.api.services import swaps

    started = time.monotonic()
    if started - _agreed_swaps_watched.get(engine, -3600.0) < AGREED_SWAP_SECONDS:
        return 0
    with transaction(engine) as db:
        organisations = swaps.organisations_with_agreed(db)
    changed = 0
    for organisation_id in organisations:
        with transaction(engine) as db:
            bind_organisation(db, organisation_id)
            waiting = swaps.agreed_to_watch(db, organisation_id)
        for swap_id in waiting:
            def watch(db):
                require_current_schema(db)
                bind_organisation(db, organisation_id)
                step = swaps.watch_agreed(db, swap_id)
                if step in {"end", "unavailable", "renew", "prepare_again"}:
                    department_id = db.get(m.SwapRequest, swap_id).department_id
                    live.signal(db, department_id, scope="swaps")
                    live.signal(db, department_id, scope="requests")
                return step is not None
            try:
                changed += retry_write(engine, watch)
            except (DatabaseWriteDeferred, DatabaseWriteTimeout):
                raise  # a busy writer is no fault of the swap: the next pass looks again
            except Exception as exc:
                if is_transient_database_error(exc):
                    raise
                log.warning("agreed_swap_watch_failed", extra={"error_code": failure_code(exc)})
    _agreed_swaps_watched[engine] = started
    return changed


ENDED_EARLIER_SECONDS = 600  # after a worker starts: by then no process of the earlier release publishes beside it
_ended_earlier_due = WeakKeyDictionary()  # when to look, or None once done


def tell_swaps_ended_earlier(engine):
    """Once per worker start: one notice for each person whose swaps an earlier release ended without a word. The outbox
    keeps one for each person for good, so neither a second worker nor a restart sends another."""
    from apps.api.services import published_changes

    due = _ended_earlier_due.setdefault(engine, time.monotonic() + ENDED_EARLIER_SECONDS)
    if due is None or time.monotonic() < due:
        return 0
    _ended_earlier_due[engine] = time.monotonic() + ENDED_EARLIER_SECONDS  # a look that fails is repeated
    with transaction(engine) as db:
        organisations = published_changes.organisations_with_ended_earlier(db)
    told = 0
    for organisation_id in organisations:
        with transaction(engine) as db:
            bind_organisation(db, organisation_id)
            found = published_changes.ended_earlier(db, organisation_id)
        for (department_id, person_id), entries in sorted(found.items()):
            def tell(db):
                require_current_schema(db)
                bind_organisation(db, organisation_id)
                return published_changes.tell_ended_earlier(db, department_id, person_id, entries)
            told += retry_write(engine, tell)
    _ended_earlier_due[engine] = None
    return told


_generation_pruned = WeakKeyDictionary()


_supersessions_filled = WeakKeyDictionary()
_supersessions_retry_after = WeakKeyDictionary()
_supersessions_failures = WeakKeyDictionary()
# Reuses read_projection_warm_cursors as a done-marker; it is derived worker progress in an existing table, so no migration is needed.
_SUPERSESSION_CURSOR_KEY = m.SUPERSESSION_CURSOR_KEY
_SUPERSESSION_DONE = m.SUPERSESSION_DONE


def _supersessions_done(engine):
    with transaction(engine) as db:
        cursor = db.get(m.ReadProjectionWarmCursor, _SUPERSESSION_CURSOR_KEY)
        return cursor is not None and cursor.after_id == _SUPERSESSION_DONE


def _mark_supersessions_done(engine):
    def mark(db):
        cursor = db.get(m.ReadProjectionWarmCursor, _SUPERSESSION_CURSOR_KEY, with_for_update=True)
        pending = db.scalar(select(m.Job.id).where(m.Job.kind == 'generation', m.Job.supersedes.is_(None)).limit(1))
        if pending is not None:
            return False
        if cursor is None:
            db.add(m.ReadProjectionWarmCursor(key=_SUPERSESSION_CURSOR_KEY, after_id=_SUPERSESSION_DONE))
        else:
            cursor.after_id = _SUPERSESSION_DONE
        return True
    return retry_write(engine, mark, serialize=False)


def fill_supersessions(engine, *, settings=None):
    """Fill older generation-run supersession records in bounded housekeeping passes."""
    marker = _supersessions_filled.get(engine, -3600.0)
    now = time.monotonic()
    settings = settings or engine.get_execution_options().get('rota_write_settings') or Settings.from_env()
    if now - marker < settings.worker_supersession_interval_seconds:
        return 0
    if now < _supersessions_retry_after.get(engine, -3600.0):
        return 0
    if _supersessions_done(engine):
        return 0
    _supersessions_filled[engine] = now
    try:
        from apps.api.services.jobs import (apply_supersession_backfill, prepare_supersession_backfill)
        # The potentially expensive JSON scan and supersession computation are read-only.
        with transaction(engine) as db:
            if engine.dialect.name == 'postgresql':
                timeout_ms = min(settings.command_statement_timeout_ms,
                                 max(1, settings.command_write_budget_ms - 1000))
                db.execute(text(f"SET LOCAL statement_timeout = '{timeout_ms}ms'"))
            records, has_pending = prepare_supersession_backfill(
                db, workspaces=settings.worker_supersession_workspaces,
                rows=settings.worker_supersession_batch_size)
        if not has_pending:
            _mark_supersessions_done(engine)
            _supersessions_failures.pop(engine, None)
            _supersessions_retry_after.pop(engine, None)
            return 0
        if not records:
            raise RuntimeError('supersession backfill found pending rows without readable facts')
        count = retry_write(engine, lambda db: apply_supersession_backfill(db, records), serialize=False)
    except Exception:
        failures = _supersessions_failures.get(engine, 0) + 1
        _supersessions_failures[engine] = failures
        _supersessions_retry_after[engine] = now + min(
            settings.worker_supersession_interval_seconds * (2 ** failures),
            settings.worker_supersession_retry_max_seconds)
        raise
    _supersessions_failures.pop(engine, None)
    _supersessions_retry_after.pop(engine, None)
    return count


def prune_abandoned_feasibility_results(db, limit):
    # An expired attempt or a terminal refusal can never publish its staged payload.
    payload = m.JobFeasibilityResult.__table__
    key = (payload.c.job_id, payload.c.attempt)
    jobs = m.Job.__table__
    abandoned = select(*key).join(jobs, jobs.c.id == payload.c.job_id).where(
        or_(payload.c.attempt < jobs.c.attempts, jobs.c.status.in_(('cancelled', 'failed')))
    ).order_by(*key).limit(limit)
    db.execute(delete(payload).where(tuple_(*key).in_(abandoned)))


def prune_generation_state(engine, *, settings=None):
    """Release only disposable preparation/hints; job inputs, proposals and audit remain."""
    if time.monotonic() - _generation_pruned.get(engine, -3600.0) < 600:
        return 0
    settings = settings or engine.get_execution_options().get('rota_write_settings') or Settings.from_env()
    retry_write(engine, lambda db: prune_abandoned_feasibility_results(db, settings.worker_batch_size), serialize=False)
    with transaction(engine) as db:
        organisations = list(db.scalars(select(m.Department.organisation_id).join(
            m.Job, m.Job.department_id == m.Department.id).where(m.Job.kind == 'generation',
            or_(m.Job.resume_state.is_not(None), m.Job.resume_checkpoint.is_not(None))).distinct()))
    count = 0
    for organisation_id in organisations:  # whether a rota is still a draft is read under its own organisation
        count += retry_write(organisation_engine(engine, organisation_id), lambda db: prune_generation_resume(
            db, days=settings.generation_resume_days, limit=settings.worker_batch_size,
            organisation_id=organisation_id), serialize=False)
    _generation_pruned[engine] = time.monotonic()
    return count


def overtime_limits_unchanged(prior, current):
    """Recheck observed duties, current offers and their source and grouped limits before reuse."""
    from packages.domain.generation import overtime_authority_pins

    if (prior.get('_overtime_observations', []) != current.get('_overtime_observations', [])
            or prior.get('_overtime_current_offers') != current.get('_overtime_current_offers')):
        return False
    if prior.get('_overtime_authority') == current.get('_overtime_authority'):
        return True
    pins = overtime_authority_pins(prior)

    def required(snapshot):
        if '_overtime_authority' not in snapshot:
            return None
        return [row for row in snapshot['_overtime_authority'] if pins.intersection(row['pins'])]

    return not pins or required(prior) == required(current)


def prepare_deferred_generation(engine, claim, settings, *, cancelled=lambda: False):
    """Recheck generation authority on lease, then freeze or refresh the solver inputs.

    It holds the job's row throughout, so `cancelled` is asked before every statement."""
    if claim['kind'] != 'generation':
        return
    prior = claim['input']
    deferred = prior.get('_deferred_generation')
    from apps.api.errors import require
    from apps.api.services.jobs import (catalogue_proof_identity, generation_request_from_snapshot,
                                        record_supersessions, require_solver_compatible)
    from apps.api.services.workspace_inputs import draft_department_settings, effective_inputs
    from apps.api.workspace_baselines import (baseline_reference, bind_generation_baseline_reference,
                                              generation_manifest, verify, verify_generation_snapshot)
    from apps.api.services.planning_groups import guard_generation
    from apps.api.snapshots import domain_snapshot, draft_policy_hint, has_overtime_offers
    from packages.contracts import schemas as s
    from packages.domain.generation_scope import has_population
    from packages.domain.solver_control import Cancelled
    from packages.domain.solver_rules import COMPILER_VERSION, compatibility_issues
    def go_on(_statement):
        if cancelled():
            raise Cancelled()

    with transaction(engine) as db:
        event.listen(db, 'do_orm_execute', go_on)
        job = db.get(m.Job, claim['id'], with_for_update=True)
        require(owns_running_attempt(job, claim),
                'STALE_INPUTS', 'The auto-schedule request is no longer current', 409)
        workspace = db.get(m.Workspace, job.workspace_id)
        expected_revision = prior.get('workspace', {}).get('revision')
        require(workspace is not None and (not deferred or workspace.revision == expected_revision) and workspace.status == 'draft'
                and workspace.archived_at is None, 'STALE_INPUTS',
                'The rota changed before auto-scheduling started', 409)
        department = db.get(m.Department, workspace.department_id)
        bind_organisation(db, department.organisation_id)
        identity = db.get(m.Identity, job.requested_by)
        require(identity is not None and not identity.disabled, 'ACCESS_REVOKED', 'The requester no longer has access', 403)
        actor = Actor(identity.id, workspace.department_id, department.organisation_id,
                      identity.display_name, current_roles(db, identity.id, workspace.department_id),
                      identity.person_id, 'worker')
        require(actor.permits('coordinator'), 'FORBIDDEN', 'The requester no longer has coordinator access', 403)
        sequence_binding = prior.get(generation_sequence.BINDING)
        if sequence_binding is not None:
            from apps.api.services.planning import draft
            draft(db, actor, workspace.id, expected_revision)
            generation_sequence.check_previous(db, workspace, sequence_binding)
        requested = generation_request_from_snapshot(workspace, prior)
        value = s.JobInput.model_validate({**requested, 'diagnostic_proposal': prior.get('diagnostic_proposal', False)})
        retained_population = prior.get('planning_population')

        def accept_frozen_scope(scope, current=prior):
            require(scope.get('generation_role_bindings') == current.get('generation_role_bindings'),
                    'STALE_INPUTS', 'Scheduling population roles changed; start a fresh run', 409)
            if current.get('_generation_authority_pending'):
                job.input_snapshot = claim['input'] = {k: v for k, v in current.items()
                                                       if k != '_generation_authority_pending'}
                clear_generation_resume(db, workspace_id=workspace.id, keep_job_id=job.id)
                record_supersessions(db, job)
            elif current is not prior:
                job.input_snapshot = claim['input'] = current

        require(not stale_generation_compiler(prior), 'STALE_SCHEDULER',
                'The scheduler changed; start a fresh auto-schedule run', 409)
        if not deferred:
            from apps.api.errors import require_compatible_supervision
            require_compatible_supervision(prior)
            organisation = db.get(m.Organisation, department.organisation_id)
            hint = (prior.get('input_manifest') or {}).get('dirty_hint') or {}
            hints_match = hint.get('input_revision') == organisation.input_revision and all(
                hint.get(key) == value for key, value in draft_policy_hint(workspace).items())
            # A prior-version job can have current revision hints but no live cap evidence.
            if ('_overtime_observations' not in prior and not has_overtime_offers(prior)
                    and (not prior.get('baseline') or 'policies' not in prior or hints_match)):
                current, _ = bind_generation_baseline_reference(db, workspace, prior)
                accept_frozen_scope(guard_generation(db, actor, workspace, None, value,
                                                     retained_population=retained_population), current)
                return
            if prior.get('generation_engine') == 'cp_sat' and compatibility_issues(prior):
                # Refresh must never replace an unreadable frozen rule. Leave the
                # original job to CP-SAT's cancellation and structured refusal path.
                current, _ = bind_generation_baseline_reference(db, workspace, prior)
                if current is not prior:
                    job.input_snapshot = claim['input'] = current
                guard_generation(db, actor, workspace, None, value, retained_population=retained_population)
                return
        current, baseline = bind_generation_baseline_reference(db, workspace, claim['input'])
        if baseline is None:
            baseline = verify_generation_snapshot(db, workspace, claim['input'])
        defaults = s.GenerationOptions.model_validate(claim['input'].get('generation_defaults') or {})
        options = s.GenerationOptions.model_validate(claim['input'].get('generation_options') or {})
        from packages.domain.generation import effective_engine, requires_weekly_solver
        expected_engine = settings.generation_engine if deferred else effective_engine(prior, settings.generation_engine)
        require(claim['input'].get('generation_engine', 'legacy') == expected_engine,
                'STALE_SCHEDULER', 'The scheduler changed; start a fresh auto-schedule run', 409)
        snapshot = domain_snapshot(db, workspace,
                                   wish_debt_cap=options.scoring.wish_debt_cap)
        if claim['input'].get('generation_scope_source'):
            snapshot['generation_scope_source'] = claim['input']['generation_scope_source']
        scope = guard_generation(db, actor, workspace, snapshot, value, require_population=not deferred,
                                 retained_population=retained_population)
        if not deferred:
            if snapshot['policies'] == prior['policies'] and overtime_limits_unchanged(prior, snapshot):
                accept_frozen_scope(scope, current)
                return
            require(snapshot['baseline']['id'] == baseline.id, 'STALE_INPUTS',
                    'The draft baseline changed; start a fresh run', 409)
        focus = set(snapshot.get('focus_ids', []))
        require_generation_sessions_in_scope(value.session_ids, sessions=(
            (row['id'], row['cancelled']) for row in snapshot.get('shifts', []) if row['id'] in focus))
        if value.session_ids:
            snapshot['generation_session_ids'] = value.session_ids
        department_settings = draft_department_settings(verify(baseline), workspace, baseline.included_sources)
        snapshot['autoschedule_animation'] = s.AutoscheduleAnimationSettings.model_validate(
            (department_settings.get('display_settings') or {}).get('autoschedule_animation') or {}).model_dump(mode='json')
        snapshot['generation_options'] = options.model_dump(mode='json')
        snapshot['generation_defaults'] = defaults.model_dump(mode='json')
        snapshot['baseline'] = baseline_reference(baseline, include_manifest=True)
        snapshot['effective_inputs'] = effective_inputs(workspace, baseline)
        snapshot['generation_options_overridden'] = prior.get('generation_options_overridden', False)
        if requires_weekly_solver(snapshot):
            from apps.api.errors import require_supervision_writer
            require_supervision_writer()
            snapshot['strict_weekly_rounds'] = True
            snapshot['generation_engine'] = 'cp_sat'
        else:
            snapshot['generation_engine'] = settings.generation_engine
        from packages.domain.ranked_turns import requires_ranked_solver
        if requires_ranked_solver(snapshot):
            # Its result carries the ranked report, so it needs the writer switch and the proving scheduler.
            from apps.api.errors import require_ranked_turn_writer
            require_ranked_turn_writer()
            snapshot['generation_engine'] = 'cp_sat'
        require(not value.diagnostic_proposal or snapshot['generation_engine'] == 'cp_sat',
                'DIAGNOSTIC_ENGINE_REQUIRED', 'Diagnostic proposals require the CP-SAT scheduler')
        snapshot['diagnostic_proposal'] = value.diagnostic_proposal
        if snapshot['generation_engine'] == 'cp_sat':
            require_solver_compatible(snapshot)
            snapshot['compiler_version'] = COMPILER_VERSION
        if value.generation_scope is not None:
            proof = catalogue_proof_identity()
            require(proof is not None, 'BUILD_IDENTITY_REQUIRED',
                    'Restart on a stable build before scheduling a selected population', 409)
            requested_source = claim['input'].get('generation_scope_source')
            require(requested_source is None or requested_source == proof['source_digest'],
                    'STALE_INPUTS', 'The selected population was prepared by another build; request a fresh run', 409)
            snapshot['generation_scope_source'] = proof['source_digest']
            snapshot['generation_scope'] = value.generation_scope.model_dump(mode='json')
            require(has_population(snapshot), 'INVALID_SCOPE',
                    'No people match this group during the selected duties; change the population or duty selection', 422)
        if snapshot.get('generation_scope') is None and 'planning_population' not in snapshot:
            snapshot.pop('applied_planning_population', None)
        from apps.api.input_changes import watermark
        from apps.api.services.rota_summary import reusable_check
        from packages.domain.rota_summary import rota_summary
        snapshot['audit_watermark'] = watermark(db, workspace.department_id)
        snapshot['currency_hint'] = currency_hint(db, workspace)
        snapshot['repair_unavailable'] = True
        snapshot['repair_conflicts'] = True
        if reusable_check(workspace.validation, snapshot['fingerprint'], defaults.model_dump(mode='json')):
            snapshot['fix_list_before'] = rota_summary(workspace.validation,
                accepted_issues=workspace.accepted_issues or [])['fix_list']
        snapshot['_generation_request'] = requested
        if sequence_binding is not None:
            snapshot[generation_sequence.BINDING] = sequence_binding
        if 'continuation' in prior:
            snapshot['continuation'] = prior['continuation']
        if not deferred:
            job.resume_state = job.resume_checkpoint = job.result = None
            claim['resume_state'] = claim['resume_checkpoint'] = None
            job.progress = claim['progress'] = {'stage': 'checking', 'elapsed_seconds': 0}
        snapshot['generation_manifest'] = generation_manifest(
            baseline, snapshot, job=job, requester_id=job.requested_by)
        job.input_snapshot = snapshot
        job.input_fingerprint = snapshot['fingerprint']
        if prior.get('_generation_authority_pending'):
            clear_generation_resume(db, workspace_id=workspace.id, keep_job_id=job.id)
        record_supersessions(db, job)
        claim['input'] = snapshot
        claim['input_fingerprint'] = snapshot['fingerprint']
        job.revision += 1
        return True


def housekeeping(engine, settings):
    try:
        prune_security_state(engine, settings=settings)
    except DatabaseWriteDeferred:
        raise
    except Exception as exc:  # housekeeping must never stop the work itself
        log.warning("security_state_prune_failed", extra={"error_code": type(exc).__name__})
    try:
        prune_feedback_screenshots(engine)
    except DatabaseWriteDeferred:
        raise
    except Exception as exc:  # housekeeping must never stop the work itself
        log.warning("feedback_screenshot_prune_failed", extra={"error_code": type(exc).__name__})
    try:
        prune_bulk_staged(engine)
    except DatabaseWriteDeferred:
        raise
    except Exception as exc:  # housekeeping must never stop the work itself
        log.warning("bulk_staged_prune_failed", extra={"error_code": type(exc).__name__})
    try:
        resume_refused_offers(engine)
    except DatabaseWriteDeferred:
        raise
    except Exception as exc:  # housekeeping must never stop the work itself
        log.warning("refused_offer_resume_failed", extra={"error_code": type(exc).__name__})
    try:
        watch_agreed_swaps(engine)
    except DatabaseWriteDeferred:
        raise
    except Exception as exc:  # housekeeping must never stop the work itself
        log.warning("agreed_swap_watch_failed", extra={"error_code": type(exc).__name__})
    try:
        tell_swaps_ended_earlier(engine)
    except DatabaseWriteDeferred:
        raise
    except Exception as exc:  # housekeeping must never stop the work itself
        log.warning("ended_swap_notice_failed", extra={"error_code": type(exc).__name__})
    try:
        fill_supersessions(engine, settings=settings)
    except Exception as exc:  # housekeeping must never stop the work itself
        log.warning("supersession_fill_failed", extra={"error_code": type(exc).__name__})
    # Clear the notification backlog in one pass (bounded), rather than one event every two seconds.
    departments = dispatch_pending(engine)
    try:
        from . import push_delivery
        departments |= push_delivery.dispatch_pending(engine, settings)
    except Exception as exc:
        log.warning("push_dispatch_failed", extra={"error_code": type(exc).__name__})
    return departments


def process_one(engine, *, scheduler=None, solver_workers=1, settings=None, recover_owned=False, kinds=None,
                recovered=None, stop=None):
    """One pass of the main loop, or with `kinds` one claim without maintenance.

    `recovered` is called once this pass's claim has committed, before the claimed job runs. Once `stop` is asked, no job is
    claimed and the claimed one is handed over (OrderlyStop)."""
    stop = stop or OrderlyStop()
    if stop.asked.is_set():
        return False
    settings = settings or engine.get_execution_options().get("rota_write_settings") or Settings.from_env()
    pass_engine = engine
    interactive = kinds is not None
    # Only the check lane uses the normal lease-fenced validation, proof and audience writers.
    read_only_lane = interactive and kinds != CHECK_KINDS
    lane = 'interactive' if read_only_lane else 'checks' if interactive else 'main'
    queued = {'job_id': None} if interactive else oldest_queued_job(engine)
    claim_first = interactive or (queued['job_id'] is not None
                                  and queued['queued_seconds'] >= settings.worker_claim_max_defer_seconds)
    # A check the claim admits now, such as a saved edit's validation, goes before maintenance, which then runs after
    # it in this same pass. Only a check goes early: other queued work keeps its turn after maintenance, a busy writer
    # still defers the pass, and start-up recovery keeps its full claim. A check lane may take the check first.
    early = not (claim_first or recover_owned) and check_admitted(engine)
    claim = claim_pending(engine, kinds=CHECK_KINDS) if early else None
    check_first = claim is not None
    departments = set()
    if not check_first:
        departments = set() if claim_first else housekeeping(engine, settings)
        claim_engine = engine.execution_options(rota_defer_busy_writer=False) if claim_first else engine
        claim = claim_pending(claim_engine, recovering_worker=WORKER_ID if recover_owned else None, kinds=kinds)
    held = (stop.hold(claim['id'], claim['attempt'], organisation_id=claim['organisation_id'], brief=claim['kind'] != 'generation')
            if claim else None)
    if recovered is not None:
        recovered()
    # Recover a crash after final validation before TTL pruning can release its private checkpoint.
    try:
        if not interactive:
            prune_generation_state(engine, settings=settings)
    except DatabaseWriteDeferred:
        if not claim:
            raise
    except Exception as exc:
        log.warning('generation_resume_prune_failed', extra={'error_code': type(exc).__name__})
    if claim:
        # Once claimed, checkpoints and results retain their lease-bound retry budget, and every transaction is bound
        # to the job's organisation.
        pass_writer = engine.execution_options(rota_defer_busy_writer=False)
        engine = organisation_engine(pass_writer, claim['organisation_id'])
        claim['resume_days'] = settings.generation_resume_days
        result, error, error_detail = None, None, None
        started = time.monotonic()
        _memory_probe('before_job', claim)
        log.info("job_started", extra={"job_id": claim["id"], "kind": claim["kind"], "attempt": claim["attempt"],
                                       "lane": lane})
        stopped, finished = held.stopped, threading.Event()
        progress_wake = (threading.Event()
                         if claim['kind'] == 'fill_options' and engine.dialect.name != 'postgresql' else None)
        progress = dict(progress_mapping(claim.get('progress')) or {
            "stage": progress_stage(claim.get('progress')) or "checking", "elapsed_seconds": 0})
        deferred_generation = claim['kind'] == 'generation' and claim['input'].get('_deferred_generation')
        try:
            if prepare_deferred_generation(engine, claim, settings, cancelled=stopped.is_set) and not deferred_generation:
                deferred_generation = True
                progress = dict(claim['progress'])
            if claim['kind'] == 'generation':
                currency = copy.deepcopy(generation_currency_inputs(claim['input']))
                claim[JOB_GENERATION_CURRENCY] = currency, digest(currency)
        except Exception as exc:
            error = failure_code(exc)
            if deferred_generation:
                from apps.api.errors import PROBLEM_DETAIL_LIMIT, problem_payload
                if isinstance(exc, Problem) and exc.details is not None:
                    error_detail = problem_payload(exc, cap=PROBLEM_DETAIL_LIMIT)
            log.warning("generation_preparation_failed", extra={"job_id": claim["id"],
                "error_code": error, **job_exception_fields(exc)})
        preparation_elapsed = max(0, time.monotonic() - started)
        if deferred_generation and error:
            progress = {**progress, 'elapsed_seconds': preparation_elapsed,
                        'phase_timings': {**(progress.get('phase_timings') or {}),
                                          'request_preparation_seconds': preparation_elapsed}}
        elif deferred_generation:
            # SolverControl starts its own clock after this worker-side
            # preparation.  Retain the request time in the public progress
            # clock and phase evidence before the first solver callback.
            progress = _preserve_generation_stage(progress, {**progress, 'stage': 'checking',
                        'elapsed_seconds': max(progress.get('elapsed_seconds', 0), preparation_elapsed),
                        'phase_timings': {**(progress.get('phase_timings') or {}),
                                          'request_preparation_seconds': preparation_elapsed}})
        progress_reported_at = time.monotonic()
        progress_lock = threading.Lock()
        sequence_offset = max((event.get('seq', 0) for event in progress.get('events', [])), default=0)
        improvement_offset = progress.get('improvements_found', 0)
        needs_resync = bool(sequence_offset)
        control_lock = threading.Lock()
        search_controls = dict(claim.get('search_control') or {})
        checkpoint_lock = threading.Lock()
        checkpoint_write_lock = threading.Lock()
        # Set once any of this attempt's job writes is unconfirmed (DatabaseCommitUnconfirmed): it may be saved.
        unconfirmed = threading.Event()
        pending_checkpoint = None
        encoded_preparation = None
        evidence_reached = 0  # how many portions of the evidence rows the finish has found or stored
        sign_again_at = 0  # after a sign of life that could not be written (show_alive)

        def attempt_write(write, *args, **kwargs):
            """Run one of this attempt's job writes, never once the job is being handed over."""
            if held.leaving.is_set():
                raise HandedOver()
            return last_write(write, *args, **kwargs)

        def last_write(write, *args, **kwargs):
            """Run one of this attempt's job writes, never after an unconfirmed one.

            A checkpoint, search close, staged candidate or receipt whose COMMIT reply was lost may be saved, so it is
            never written again, and nothing written after it can replace it: the attempt stops and what is stored
            decides, read by lease recovery (recover_job), as after a write timeout that outlasts the lease. While the
            lease monitor runs, callers hold checkpoint_write_lock, so no write starts after an unconfirmed one.

            A write may hold the lock every save needs, so no garbage collection may start and stop it halfway."""
            if unconfirmed.is_set():
                raise DatabaseCommitUnconfirmed()
            try:
                with paused_cycle_collection():
                    return write(*args, **kwargs)
            except DatabaseCommitUnconfirmed:
                unconfirmed.set()
                stopped.set()
                raise

        def release_search_memory():
            # It stops every thread, so it waits until a renewal of the lease has ended: that write has its own limit
            # (command_write_budget_ms), far below the lease. One that is stuck beyond the lease cannot report its loss.
            if not checkpoint_write_lock.acquire(timeout=max(0, lease_deadline - time.monotonic())):
                stopped.set()
                return
            try:
                release_memory()
            except Exception as exc:  # a help only: the schedule found so far must not be lost for it
                log.warning('memory_release_failed', extra={'job_id': claim['id'], 'error_code': type(exc).__name__})
            finally:
                checkpoint_write_lock.release()

        # Start before the successful write: its database timestamp can precede commit.
        lease_settings = engine.get_execution_options().get("rota_write_settings") or settings
        heartbeat_seconds = GENERATION_HEARTBEAT_SECONDS if claim['kind'] == 'generation' else JOB_HEARTBEAT_SECONDS
        lease_margin = heartbeat_seconds + lease_settings.db_pool_timeout_seconds
        lease_deadline = claim["lease_started"] + JOB_LEASE_SECONDS - lease_margin
        def report(update):
            nonlocal progress, needs_resync, progress_reported_at
            with progress_lock:
                progress_reported_at = time.monotonic()
                if claim['kind'] == 'generation':
                    update = _preserve_generation_stage(progress, update, live=True)
                    if update is None:
                        return
                    if deferred_generation:
                        update = {**update, 'phase_timings': {**(update.get('phase_timings') or {}),
                                  'request_preparation_seconds': preparation_elapsed}}
                    events = [{**event, 'seq': sequence_offset + event['seq']} for event in update.get('events', [])]
                    if events and needs_resync:
                        events[0] = {**events[0], 'adds': [], 'removes': [], 'truncated': True}
                        needs_resync = False
                    solution = update.get('solution')
                    solution = ({**solution, 'seq': sequence_offset + solution['seq']} if solution is not None
                                else progress.get('solution'))
                    best_score = update.get('best_score', progress.get('best_score'))
                    if best_score is not None:
                        best_score = AutoscheduleBestScore.model_validate(best_score).model_dump(mode='json')
                    elapsed = max(time.monotonic() - started,
                                  preparation_elapsed + update.get('elapsed_seconds', 0))
                    progress = {**update, 'elapsed_seconds': elapsed,
                                'events': (progress.get('events', []) + events)[-50:],
                                'solution': solution,
                                'best_score': best_score,
                                'precheck_issues': update.get('precheck_issues', progress.get('precheck_issues', [])),
                                'improvements_found': max(progress.get('improvements_found', 0),
                                    improvement_offset + update.get('improvements_found', 0))}
                else:
                    progress = dict(update)
        def persist_checkpoint(wait=True, *, last_until=None):
            """`last_until`: the last one before the job is handed over, and how long it may take."""
            nonlocal search_controls
            locked = (checkpoint_write_lock.acquire(blocking=wait) if last_until is None
                      else checkpoint_write_lock.acquire(timeout=max(0, last_until - time.monotonic())))
            if not locked:
                return  # the heartbeat is writing one at this moment; see hand_over_places
            try:
                snapshot = checkpoint_snapshot()
                if snapshot is None:
                    return
                state, write_options = snapshot
                alive = (attempt_write if last_until is None else last_write)(retry_write, engine, lambda db: checkpoint_job(
                    db, claim, state, **write_options), deadline=lease_deadline if last_until is None else last_until,
                    context={'job_id': claim['id'], 'kind': claim['kind'], 'job_phase': 'checkpoint'})
                if alive:
                    clear_checkpoint(*snapshot)
                    if state.get('search_elapsed_seconds') is not None:
                        with control_lock:
                            search_controls = {**search_controls, 'spent_seconds': max(
                                search_seconds(search_controls.get('spent_seconds')),
                                search_seconds(state['search_elapsed_seconds']))}
                else:
                    stopped.set()
            finally:
                checkpoint_write_lock.release()
        def save_last(until):
            """The best schedule since the last heartbeat, before an orderly stop hands the job over."""
            try:
                persist_checkpoint(last_until=until)
            except Exception as exc:
                log.warning('job_last_save_failed', extra={'job_id': claim['id'], 'error_code': failure_code(exc)})
        def hand_over_places():
            """Store the places of a finished run, small and quick: a worker killed from here on resumes from them.

            It never waits for a heartbeat that is writing at this moment. That one writes these places or, if it began
            before the final check, older ones; then the next call or heartbeat stores these. A failure here never ends
            the run, as in the heartbeat: the finished result is still to be saved."""
            try:
                persist_checkpoint(wait=False)
            except DatabaseCommitUnconfirmed:
                pass  # attempt_write stopped this attempt: its next write raises this again, and the stored one decides
            except DatabaseWriteTimeout:
                log.warning('job_checkpoint_write_timeout', extra={'job_id': claim['id'], 'kind': claim['kind']})
            except Exception as exc:
                log.warning('generation_checkpoint_refused', extra={'job_id': claim['id'], 'error_code': type(exc).__name__})
        def checkpoint(state):
            nonlocal pending_checkpoint, encoded_preparation
            if ((state.get('result') or {}).get('score_completed')
                    and validated_proposal(state['result'], claim.get('input_fingerprint'))):
                # The run is over and stores this result itself (store_candidate). A copy kept here would be encoded and
                # written by the heartbeat at the same moment: twice the memory, and both wait for one row.
                hand_over_places()
                return
            # Serialise callbacks and heartbeat retries so an older snapshot cannot overwrite the newest hint.
            with checkpoint_lock:
                # A rebuild emits the full model even if only the mutable checkpoint's key was stale.
                if 'model' in state:
                    from packages.domain.solver_resume import compress_state
                    encoded_preparation = encoded_job_json(engine.dialect, compress_state(
                        {key: value for key, value in state.items() if key not in RESUME_CHECKPOINT_FIELDS}))
                # The pending state shares the separately encoded immutable preparation.
                pending_checkpoint = {key: copy.deepcopy(value) for key, value in state.items()
                                      if key in RESUME_CHECKPOINT_FIELDS or key == 'key'}
                # Incumbents are coalesced into the existing lease heartbeat; preparation and diagnostic resets
                # still persist immediately so a worker can resume before its first solution.
            if not state.get('result'):
                try:
                    persist_checkpoint()
                except DatabaseCommitUnconfirmed:
                    pass  # attempt_write stopped the solve; the stored checkpoint decides.
                except DatabaseWriteTimeout:
                    log.warning('job_checkpoint_write_timeout', extra={'job_id': claim['id'], 'kind': claim['kind']})
        def store_candidate(result):
            """Store a finished result before its presentation is worked out, trying again within the lease as the finish does."""
            until, delay = lease_deadline, .1  # as it stands now: the heartbeat's renewals never prolong the tries
            hand_over_places()  # again, for the case that the first time met a heartbeat or a busy row
            while True:
                try:
                    return attempt_write(persist_generation_candidate, engine, claim, result, deadline=until)
                except DatabaseCommitUnconfirmed:
                    raise  # it may be saved, so it is never written again
                except DatabaseWriteTimeout:
                    remaining = until - time.monotonic()
                    if remaining <= 0:
                        # The finish stores the same result while the lease lasts; after that the job is taken up again.
                        log.warning('generation_candidate_write_timeout', extra={'job_id': claim['id'],
                                                                                 'error_code': 'DatabaseWriteTimeout'})
                        return False
                    time.sleep(min(delay, remaining))
                    delay = min(delay * 2, JOB_HEARTBEAT_SECONDS)
        def show_alive(*, within=10, ping=True):
            """Write the worker's own sign once the monitor has ended and a large result still takes time to store.

            It needs no lock saves may hold and never prolongs the lease. The first 10 s need none (heartbeat has the same
            interval), so a short finish does nothing here. A sign that cannot be written takes `within` seconds at most, and
            the next attempt waits 30 s from its end: so time bounds what it takes from the finish, not the number of
            portions."""
            nonlocal sign_again_at
            now = time.monotonic()
            if claim['kind'] == 'generation' and now - computed >= 10 and now >= sign_again_at:
                heartbeat(pass_writer, deadline=min(lease_deadline, now + within), ping=False)
                if _beat.get(pass_writer, -60.0) < now - 10:  # it keeps the time of the last one written
                    sign_again_at = time.monotonic() + 30
                elif ping:  # also if the wait for the lock wrote the last sign and told nobody; at most once a minute
                    ping_app_heartbeat(pass_writer)
        def wait_for_saves():
            """While a finish try waits for the lock every save needs: nobody asks for that lock during this call.

            So the sign must be quick, and nothing outside is told. It has a connection of its own, and a try that waits
            holds nothing yet that the sign could need."""
            _touch_alive_file()
            show_alive(within=2, ping=False)
        def store_evidence(result, *, finishing=False):
            """Store a finished result's candidate rows, most of its size, once and in short writes; return it with their
            reference instead. Nobody reads the rows before that reference is stored in the job's row.

            First this is only an advance: a portion that meets a busy row or an error is not tried again, so the time to
            store the result stays its own, and it ends once the lease was not renewed for EVIDENCE_SECONDS. The result
            then keeps its rows, and the finish calls this again (`finishing`) before it takes the lock every save needs:
            portions already stored stay. The monitor has ended by then, so each portion this finish had not come to before
            renews the lease here, read back or written. Going through the same ones again does not, and so a finish that
            makes no progress gives up when the lease ends."""
            nonlocal evidence_reached
            from . import generation_evidence
            evidence = (result or {}).get('candidate_evidence')
            if not (evidence and validated_proposal(result, claim.get('input_fingerprint'))):
                return result
            stored = 0
            try:
                for batch in generation_evidence.evidence_batches(engine.dialect, claim['id'], evidence):
                    renewed_at = lease_deadline - (JOB_LEASE_SECONDS - lease_margin)
                    until = min(lease_deadline, time.monotonic() + EVIDENCE_PORTION_SECONDS)
                    if not finishing:
                        until = min(until, renewed_at + EVIDENCE_SECONDS)
                    # A renewal waits here for the portion's end: in the database it would wait for the job's row, and
                    # by then it holds the lock every save needs.
                    if not checkpoint_write_lock.acquire(timeout=max(0, until - time.monotonic())):
                        raise DatabaseWriteTimeout()
                    try:
                        written = attempt_write(persist_evidence_portion, engine, claim, batch, evidence,
                                                start=stored * generation_evidence.PORTION, deadline=until)
                    finally:
                        checkpoint_write_lock.release()
                    if written is None:
                        return result
                    stored += 1
                    if not finishing:
                        continue
                    show_alive()
                    if stored <= evidence_reached:
                        continue
                    evidence_reached = stored
                    if time.monotonic() - renewed_at >= JOB_HEARTBEAT_SECONDS:
                        try:
                            if not renew_lease():
                                return result
                        except (DatabaseWriteDeferred, DatabaseWriteTimeout, OperationalError):
                            pass  # as in the monitor: the next portion tries again
            except DatabaseCommitUnconfirmed:
                raise  # it may be saved, so nothing is written after it
            except Exception as exc:
                log.warning('generation_evidence_not_stored_ahead', extra={
                    'job_id': claim['id'], 'portions_written': stored, 'error_code': type(exc).__name__})
                if not finishing:
                    return result
                if isinstance(exc, OperationalError):
                    raise DatabaseWriteTimeout() from exc  # tried again while the lease lasts, never a failed run
                raise
            result, claim['evidence_counts'] = generation_evidence.reference_evidence(result)
            return result
        def checkpoint_snapshot(current_progress=None):
            with checkpoint_lock:
                state, prepared = pending_checkpoint, encoded_preparation
            if state is None or damaged_checkpoint(state):
                return None
            candidate = state.get('result')
            candidate_write = None
            if validated_proposal(candidate, claim['input_fingerprint']):
                spent = max(search_seconds(search_control().get('spent_seconds')),
                            search_seconds((current_progress or {}).get('search_elapsed_seconds')),
                            search_seconds(state.get('search_elapsed_seconds')))
                candidate_write = prepare_candidate_write(
                    engine.dialect, with_generation_continuation(claim['input'], candidate, spent),
                    retained_evidence=claim.get('evidence_counts'))
            return state, {'prepared': prepared, 'candidate_write': candidate_write,
                           'encoded_checkpoint': encoded_job_json(engine.dialect, checkpoint_fields(
                               state, claim['input_fingerprint']))}
        def clear_checkpoint(state, write_options):
            nonlocal pending_checkpoint, encoded_preparation
            with checkpoint_lock:
                if encoded_preparation is write_options['prepared']:
                    encoded_preparation = None
                if pending_checkpoint is state:
                    pending_checkpoint = None
        def search_control():
            with control_lock:
                return dict(search_controls)
        def close_search(extension_after, search_seconds):
            nonlocal lease_deadline, progress, search_controls
            # Use the lease at entry so heartbeat renewals cannot prolong closing retries indefinitely.
            deadline = lease_deadline
            delay = .1
            with progress_lock:
                progress = {**progress, 'search_elapsed_seconds': search_seconds}
            while not stopped.is_set() and time.monotonic() < deadline:
                try:
                    # Keep an older heartbeat from replacing controls returned by the closing write.
                    with checkpoint_write_lock:
                        with progress_lock:
                            current_progress = elapsed_progress(progress, time.monotonic() - progress_reported_at)
                        renewed_at = time.monotonic()
                        controls = attempt_write(retry_write, engine, lambda db: close_generation_search(
                            db, claim, current_progress, extension_after), deadline=deadline, serialize=False,
                            context={'job_id': claim['id'], 'kind': claim['kind'], 'job_phase': 'search_close'})
                        if controls is None:
                            stopped.set()
                        else:
                            lease_deadline = renewed_at + JOB_LEASE_SECONDS - lease_margin
                            with control_lock:
                                search_controls = controls
                        return
                except DatabaseCommitUnconfirmed:
                    raise  # never closed again; the attempt defers to the stored controls (attempt_write)
                except (DatabaseWriteTimeout, OperationalError) as exc:
                    log.warning('job_search_close_deferred', extra={'job_id': claim['id'],
                                'error_code': type(exc).__name__})
                    remaining = deadline - time.monotonic()
                    if remaining > 0:
                        stopped.wait(min(delay, remaining))
                        delay = min(delay * 2, heartbeat_seconds)
            raise GenerationSearchCloseTimedOut()
        def renew(db, snapshot, current_progress):
            if unconfirmed.is_set():
                raise DatabaseCommitUnconfirmed()
            if held.leaving.is_set():
                raise HandedOver()
            alive = heartbeat_job(db, claim, current_progress)
            if alive and snapshot is not None:
                state, write_options = snapshot
                alive = checkpoint_job(db, claim, state, **write_options)
            controls = db.scalar(select(m.Job.search_control).where(m.Job.id == claim['id'])) if alive else None
            return time.monotonic(), alive, dict(controls or {})
        def renew_lease():
            nonlocal lease_deadline, search_controls
            with checkpoint_write_lock:
                with progress_lock:
                    current_progress = elapsed_progress(progress, time.monotonic() - progress_reported_at)
                snapshot = checkpoint_snapshot(current_progress)
                renewed_at, alive, controls = attempt_write(
                    retry_write, engine.execution_options(rota_defer_busy_writer=True),
                    lambda db: renew(db, snapshot, current_progress), deadline=lease_deadline,
                    context={'job_id': claim['id'], 'kind': claim['kind'], 'job_phase': 'heartbeat'})
                if alive and snapshot is not None:
                    clear_checkpoint(*snapshot)
                if alive:
                    lease_deadline = renewed_at + JOB_LEASE_SECONDS - lease_margin
                    with control_lock:
                        search_controls = controls
                else:
                    stopped.set()
                return alive
        def maintain_lease():
            while True:
                interval = min(heartbeat_seconds, max(0, lease_deadline - time.monotonic()))
                page_ready = False
                if progress_wake is None:
                    if finished.wait(interval):
                        return
                else:
                    page_ready = progress_wake.wait(interval)
                    progress_wake.clear()
                if finished.is_set():
                    return
                if time.monotonic() >= lease_deadline:
                    stopped.set()
                    return
                try:
                    if not page_ready:
                        heartbeat(pass_writer, deadline=lease_deadline)
                    if not renew_lease():
                        return
                except DatabaseWriteDeferred:
                    continue  # Keep liveness independent of the writer without extending an unrenewed lease.
                except DatabaseCommitUnconfirmed:
                    return  # The lease is left to expire; recovery reads the stored renewal and checkpoint.
                except DatabaseWriteTimeout:
                    log.warning("job_heartbeat_write_timeout", extra={"job_id": claim["id"], "kind": claim["kind"]})
                except Exception as exc:
                    log.warning("job_heartbeat_failed", extra={"job_id": claim["id"], "kind": claim["kind"],
                                                               "error_code": type(exc).__name__})
        monitor = threading.Thread(target=maintain_lease, daemon=True)
        monitor.start()
        if claim['kind'] == 'generation':
            held.save = save_last
        solver_started = solver_finished = None
        defer_finish = False
        try:
            if error is not None:
                pass  # A preparation refusal must reach the job receipt without running the solver.
            elif claim["kind"] == "generation":
                if claim['input'].get('generation_scope') is not None:
                    identity = proof_identity.identity()
                    if identity is None or identity['source_digest'] != claim['input'].get('generation_scope_source'):
                        raise Problem(409, 'STALE_SCHEDULER',
                                      'Scheduler source changed; restart matching API and worker and request a fresh job')
                if claim['input'].get('generation_engine', 'legacy') not in {'legacy', 'cp_sat'}:
                    raise ValueError('Unsupported scheduling engine')
                if claim['input'].get('generation_engine') == 'cp_sat':
                    from packages.domain.solver_rules import COMPILER_VERSION
                    if claim['input'].get('compiler_version') != COMPILER_VERSION:
                        raise Problem(409, 'STALE_SCHEDULER', 'Scheduler version changed; request a fresh job')
                    # Heartbeats can verify the saved candidate's binding without hashing the frozen inputs under the writer.
                    claim['generation_preparation_key'] = generation_preparation_key(claim['input'])
                native_cp_sat = scheduler is None and claim['input'].get('generation_engine') == 'cp_sat'
                candidate_evidence = None
                if native_cp_sat:
                    from packages.domain.cp_sat import generate as scheduler
                    from .generation_preparation import candidate_evidence_for_followup
                    candidate_evidence = candidate_evidence_for_followup(engine, claim)
                    prior_attempts = (claim.get('search_control') or {}).get('attempts_before_requeue', 0)
                    recovering_checkpoint = claim['attempt'] - prior_attempts > 1
                    if claim.get('resume_state') is not None:
                        claim['resume_state'] = {**claim['resume_state'], 'checkpoint': claim.get('resume_checkpoint') or {}}
                run_options = claim["input"].get('generation_options') or {}
                diagnostic = {"diagnostic_proposal": True} if claim["input"].get("diagnostic_proposal") else {}
                diagnostic_continuation = (run_options.get('on_conflict', 'report') == 'continue_flagged'
                                           or bool(claim["input"].get("diagnostic_proposal")))
                solver_started = time.monotonic()
                result = (scheduler(claim["input"], progress=report, cancelled=stopped.is_set,
                                    **({'workers': min(solver_workers, settings.worker_cpus_per_long_solve),
                                        'resume_state': claim.get('resume_state'),
                                        'checkpoint': checkpoint, 'search_control': search_control,
                                        'close_search': close_search,
                                        'release_memory': release_search_memory,
                                        '_diagnostic_continuation': diagnostic_continuation,
                                        '_candidate_evidence': candidate_evidence,
                                        '_recovering_checkpoint': recovering_checkpoint} if native_cp_sat else {}), **diagnostic)
                          if scheduler else generate(claim["input"], cancelled=stopped.is_set))
                solver_finished = time.monotonic()
                held.computed()  # from here on a stop lets the result be stored
                if native_cp_sat:
                    # Storing the result reads the frozen rota again, so the finished model must be gone by then.
                    claim['resume_state'] = claim['resume_checkpoint'] = candidate_evidence = None
                    release_search_memory()
                    _memory_probe('after_solver', claim)
                result = review_allocation_quality(claim['input'], result)
                if deferred_generation:
                    result['phase_timings'] = {**(result.get('phase_timings') or {}),
                                               'request_preparation_seconds': preparation_elapsed}
                result = with_generation_continuation(claim['input'], result)
                if native_cp_sat:
                    result = store_evidence(result)
                # A schedule delivered without a score can be continued. A stored proposal accepts no checkpoint, so its last
                # one is stored in one write with this proposal: an interruption leaves both or neither. When that write
                # fails, the proposal is stored alone below, any other checkpoint goes and Continue is not offered.
                unscored = (result.get('status') in {'candidate_feasible', 'candidate_with_gaps'}
                            and result.get('score_completed') is False)
                if native_cp_sat and (unscored or result.get('status') in GENERATION_RUN_ERROR_RESULTS or (
                        result.get('status') in RESUMABLE_GENERATION_RESULTS
                        and result.get('stop_reason') == 'operator_stop')):
                    try:
                        if unscored:
                            with checkpoint_lock:
                                if pending_checkpoint is not None:
                                    pending_checkpoint = {**pending_checkpoint, 'result': result}
                        persist_checkpoint()
                        if not unscored:
                            with checkpoint_write_lock:
                                attempt_write(persist_generation_terminal, engine, claim, result, deadline=lease_deadline)
                    except DatabaseCommitUnconfirmed:
                        raise  # The attempt defers below; the stored checkpoint or receipt decides.
                    except DatabaseWriteTimeout:
                        log.warning('generation_terminal_receipt_write_timeout',
                                    extra={'error_code': 'DatabaseWriteTimeout'})
                    except Exception as exc:
                        if not unscored:
                            raise
                        with checkpoint_lock:
                            pending_checkpoint = encoded_preparation = None  # refused as it is: never tried again
                        log.warning('generation_checkpoint_refused', extra={
                            'job_id': claim['id'], 'error_code': type(exc).__name__})
                if isinstance(result.get('validation'), dict) and {'findings', 'coverage'} <= result['validation'].keys():
                    presentation_error = result.pop('_fix_list_presentation_error', None)
                    if validated_proposal(result, claim.get('input_fingerprint')):
                        # Do not block behind an in-flight heartbeat's checkpoint_write_lock; DB writer locking and
                        # monotonic checkpoint_job guards protect the canonical candidate while attempt_write +
                        # renew's unconfirmed check stop any write after an unconfirmed commit.
                        if store_candidate(result) and unscored:
                            with checkpoint_lock:
                                pending_checkpoint = encoded_preparation = None  # none is accepted any more
                    from packages.domain.rota_summary import generation_fix_lists, generation_fix_lists_fallback
                    try:
                        projection = generation_fix_lists(claim['input'], result,
                            stopped=lambda: bool((search_control() or {}).get('stop')))
                        presentation_error = (projection.pop('_fix_list_presentation_error', None)
                                              or presentation_error)
                        if presentation_error:
                            log.warning('generation_fix_list_presentation_failed', extra={
                                'job_id': claim['id'], **presentation_error})
                        result.update(projection)
                    except Exception as exc:
                        origin = exc.__traceback__
                        while origin is not None and origin.tb_next is not None:
                            origin = origin.tb_next
                        log.warning('generation_fix_list_presentation_failed', extra={
                            'job_id': claim['id'], 'error_code': type(exc).__name__,
                            'error_location': {'module': origin.tb_frame.f_globals.get('__name__'),
                                               'function': origin.tb_frame.f_code.co_name,
                                               'line': origin.tb_lineno} if origin is not None else None})
                        result.update(generation_fix_lists_fallback(claim['input'], result))
            elif claim['kind'] == generation_sequence.KIND:
                if interactive:
                    raise InteractiveWriteRefused()
                try:
                    result = generation_sequence.run_step(engine, claim, settings, WORKER_ID, stopped.is_set)
                except Problem as refused:
                    result = generation_sequence.StepOutcome.refused(refused)
            elif claim['kind'] == 'feasibility':
                if read_only_lane:
                    # The proof row is written outside the guarded finish transaction.
                    raise InteractiveWriteRefused()
                from packages.domain.feasibility import check
                result = check(claim['input'], progress=report, cancelled=stopped.is_set)
            elif claim['kind'] == 'planner_preview':
                from apps.api.services import planner_tools
                from apps.api.errors import require
                from packages.domain.solver_control import Cancelled
                def check_cancelled():
                    if stopped.is_set():
                        raise Cancelled()
                check_cancelled()
                with transaction(engine) as db:
                    actor = planner_actor_for(db, claim)
                    workspace = db.get(m.Workspace, claim['input']['workspace']['id'])
                    command = s.Command.model_validate(claim['input']['planner_command'])
                    if read_only_lane:
                        _refuse_rota_writes(db, preview_savepoint=True)
                    require(workspace is not None and workspace.status == 'draft' and workspace.archived_at is None,
                            'STALE_INPUTS', 'The rota changed before its impact preview started', 409)
                    require(planner_tools.source_fingerprint(db, actor, workspace, command)
                            == claim['input']['planner_source_fingerprint'],
                            'STALE_PREVIEW', 'The rota or scheduling inputs changed; preview again', 409)
                    command = command.model_copy(update={'expected_fingerprint': None, 'preview_job_id': None})
                    result = planner_tools.preview(db, actor, command)
                    result = {**result, 'preview_job_id': claim['id'],
                              'source_fingerprint': claim['input']['planner_source_fingerprint'],
                              'source_revision': claim['input']['planner_expected_revision']}
                    check_cancelled()
            elif claim['kind'] == 'fill_options':
                from apps.api.services import staffing
                from apps.api.errors import require
                from apps.api.snapshots import preparation_stamp
                from packages.domain.solver_control import Cancelled
                value = s.FillOptionsInput.model_validate(claim['input']['fill_options'])

                def check_cancelled():
                    if stopped.is_set():
                        raise Cancelled()

                postgres = engine.dialect.name == 'postgresql'
                reader = (engine.execution_options(isolation_level='REPEATABLE READ', postgresql_readonly=True)
                          if postgres else engine)
                with transaction(reader) as db:
                    allow_long_idle(db, 30)
                    if read_only_lane:
                        _refuse_rota_writes(db)
                    actor = planner_actor_for(db, claim)
                    options = (defer(m.Workspace.validation),) if value.finding_key is None else ()
                    workspace = db.get(m.Workspace, value.workspace_id, options=options)
                    require(workspace is not None and workspace.status == 'draft' and workspace.archived_at is None,
                            'STALE_INPUTS', 'The rota changed before staffing options were checked', 409)
                    require(workspace.revision == value.expected_revision,
                            'STALE_INPUTS', 'The rota changed before staffing options were checked', 409)
                    since = m.now()
                    selections = []

                    from apps.api.services.leave_disclosure import disclose_leave
                    first_choice_sent = False

                    def report_page(page):
                        nonlocal lease_deadline, first_choice_sent
                        checked, total = page.pop('evaluated_count'), page.pop('total')
                        report({'stage': 'checking_candidates', 'checked': checked,
                                'total': total, 'result': disclose_leave(db, actor, page)})
                        if progress_wake is not None:
                            # Keep computing if the SQLite reader delays its concurrent writer.
                            progress_wake.set()
                            return
                        if not first_choice_sent and any(row['status'] != 'blocked' for row in page['candidates']):
                            # Make the first choice durable before CPU work on the rest of the list.
                            try:
                                with checkpoint_write_lock:
                                    with progress_lock:
                                        current_progress = elapsed_progress(progress, time.monotonic() - progress_reported_at)
                                    renewed_at, alive, _ = attempt_write(
                                        retry_write, engine.execution_options(rota_defer_busy_writer=True),
                                        lambda writer: renew(writer, None, current_progress), deadline=lease_deadline,
                                        context={'job_id': claim['id'], 'kind': claim['kind'], 'job_phase': 'heartbeat'})
                                    if not alive:
                                        stopped.set()
                                        check_cancelled()
                                    lease_deadline = renewed_at + JOB_LEASE_SECONDS - lease_margin
                            except DatabaseCommitUnconfirmed:
                                raise  # The attempt stops and defers to the stored renewal (attempt_write).
                            except (DatabaseWriteDeferred, DatabaseWriteTimeout):
                                return  # The lease writer can publish the buffered page after the lock clears.
                            first_choice_sent = True
                    result = disclose_leave(db, actor, staffing.fill_options(
                        db, actor, value, progress=report_page, cancelled=stopped.is_set,
                        expected_source=claim['input_fingerprint'], snapshot_read=selections.append if postgres else None))
                    if selections:
                        selection, = selections
                        # Capture current inputs within the same repeatable read after the first page is out.
                        claim['check_stamp'] = (since, preparation_stamp(db, workspace),
                                                (selection['start'], selection['end']))
                check_cancelled()
                result = {**result, 'provisional_page': False}
            elif claim['kind'] == 'catalogue_proof':
                from .catalogue_proof import run
                with transaction(engine) as db:
                    allow_long_idle(db, 30)
                    result = run(db, claim, progress=report, cancelled=stopped.is_set)
            elif claim["kind"] == "swap_audience":
                from apps.api.services.swaps import compute_audience
                with transaction(engine) as db:
                    result = compute_audience(db, claim["input"])
            elif claim['kind'] in {'merge_preview', 'merge_apply'}:
                from .workspace_merge import run
                result = run(engine, claim, progress=report, cancelled=stopped.is_set)
            else:
                from apps.api.services.planning import revalidate
                from packages.domain.solver_control import Cancelled
                from apps.api.errors import require
                last_revision_probe = [0.0]
                source_changed = [False]
                def check_cancelled():
                    if stopped.is_set():
                        raise Cancelled()
                    # A newer save supersedes this same-rota check. Probe outside the
                    # repeatable-read snapshot at a bounded rate so large validations stop
                    # during their next domain checkpoint instead of running to completion.
                    now = time.monotonic()
                    if now - last_revision_probe[0] >= 0.25:
                        last_revision_probe[0] = now
                        source_changed[0] = validation_source_changed(engine, claim)
                    if source_changed[0]:
                        raise Cancelled()
                reader = (engine.execution_options(isolation_level='REPEATABLE READ', postgresql_readonly=True)
                          if engine.dialect.name == 'postgresql' else engine)
                with transaction(reader) as db:
                    allow_long_idle(db, 30)
                    if engine.dialect.name == 'sqlite':
                        db.execute(text('BEGIN'))
                    workspace = db.get(m.Workspace, claim['input']['workspace']['id'])
                    if claim['input'].get('validation_basis') == 'current':
                        require(workspace.content_revision == claim['input']['workspace']['content_revision']
                                and workspace.status == 'draft' and workspace.archived_at is None,
                                'STALE_INPUTS', 'The rota changed before its check', 409)
                    else:
                        require(fingerprint(db, workspace) == claim['input']['fingerprint'],
                                'STALE_INPUTS', 'The check inputs changed', 409)
                    db.info['_check_budget'] = check_cancelled
                    # Fix-list receipts depend on the evidence and acknowledgements seen by this check.
                    claim['previous_check'] = (workspace.validation, workspace.accepted_issues)
                    since = m.now()
                    read = []
                    result = revalidate(db, workspace, store=False, include_internal=True, data_out=read)
                    check_cancelled()
                    # Read in this same snapshot, so the finish writer can skip rebuilding unchanged inputs.
                    from apps.api.snapshots import preparation_stamp
                    selection = (read[0].get('input_manifest') or {}).get('selection') if read else None
                    read.clear()  # Keep only the window, not the whole snapshot, through the finish.
                    claim['check_stamp'] = (since, preparation_stamp(db, workspace),
                                            selection and (selection['start'], selection['end']))
        except GenerationSearchCloseTimedOut:
            # The next owner will read the durable allowance before attempting search again.
            defer_finish = True
        except DatabaseCommitUnconfirmed:
            # A write may be saved (a staged candidate among them): never reported as failed or written again here.
            unconfirmed.set()
        except Exception as exc:
            superseded_validation = (claim['kind'] == 'validation' and 'source_changed' in locals()
                                     and source_changed[0])
            error = error or ('STALE_INPUTS' if superseded_validation else failure_code(exc))
            if not held.leaving.is_set():  # else only the end of the search
                log.warning("job_failed", extra={"job_id": claim["id"], "kind": claim["kind"], "error_code": error, "lane": lane,
                    **job_exception_fields(exc)})
        finally:
            held.computed()
            finished.set()
            if progress_wake is not None:
                progress_wake.set()
            monitor.join()
        computed = time.monotonic()
        generation_timings = {}
        if claim['kind'] == 'generation':
            solve_start = solver_started if solver_started is not None else computed
            solve_end = solver_finished if solver_finished is not None else computed
            generation_timings = {
                'request_preparation_seconds': preparation_elapsed,
                'worker_setup_seconds': max(0, solve_start - started - preparation_elapsed),
                'solver_wall_seconds': solve_end - solve_start,
                'result_preparation_seconds': computed - solve_end,
            }
        log.info("job_computation_finished", extra={"job_id": claim["id"], "kind": claim["kind"], "lane": lane,
            "attempt": claim["attempt"], "duration_ms": round((computed - started) * 1000, 2),
            **generation_timings})
        feasibility_projection = None
        staged_result = False
        finish_exception = None

        def store_result(db):
            if read_only_lane:
                # A kind that would store rota or check data is refused; only its failed receipt is written.
                _refuse_rota_writes(db)
                try:
                    with db.begin_nested():
                        return finish_job(db, claim, result, error, progress=progress, error_detail=error_detail)
                except InteractiveWriteRefused as refused:
                    log.warning('interactive_write_refused', extra={'job_id': claim['id'], 'kind': claim['kind'],
                                                                    'lane': lane})
                    db.info['_job_finish_exception'] = {'error_code': refused.code, **job_exception_fields(refused)}
                    return finish_job(db, claim, None, refused.code, progress=progress)
            if feasibility_projection is not None:
                return finish_job(db, claim, None, error, progress=progress,
                                  feasibility_projection=feasibility_projection)
            if claim['kind'] in {'merge_preview', 'merge_apply'} and not error:
                return finish_job(db, claim, result, None, progress=progress, record_merge_refusal=True)
            return finish_job(db, claim, result, error, progress=progress, error_detail=error_detail)

        def finish(db):
            nonlocal finish_exception
            stored = store_result(db)
            # A write retry may repeat the refusal. Log it only after the final transaction commits.
            finish_exception = db.info.get('_job_finish_exception')
            return stored

        try:
            if defer_finish or unconfirmed.is_set() or not held.computed():
                # An unconfirmed write was logged with its phase (write_commit_unconfirmed); lease recovery reads
                # whatever it saved.
                return True
            if claim['kind'] == 'feasibility' and result is not None and not error:
                from apps.api.serialization import job_read_metadata, job_result_projection
                feasibility_projection = (job_read_metadata(claim['input'], result),
                                          job_result_projection('feasibility', result))
            delay = .1
            while time.monotonic() < lease_deadline:
                show_alive()
                try:
                    if feasibility_projection is not None and not staged_result:
                        attempt_write(retry_write, engine, lambda db: stage_feasibility_result(db, claim, result),
                                      deadline=lease_deadline, serialize=False,
                                      context={"job_id": claim["id"], "kind": claim["kind"],
                                               "job_phase": "stage_result"})
                        staged_result = True
                    if claim['kind'] == 'generation' and not interactive and '_generation_finish' not in claim:
                        if error is None:
                            result = store_evidence(result, finishing=True)
                        persist_checkpoint()
                        prepared = prepare_generation_finish(engine, claim, result, error, progress=progress,
                                                             error_detail=error_detail)
                        if prepared is None:
                            return True  # The lease was lost before preparation.
                        claim['_generation_finish'] = prepared
                        prepared = None
                        show_alive()  # preparing a large result takes a while
                    waiting = (engine.execution_options(rota_write_wait_callback=wait_for_saves)
                               if claim['kind'] == 'generation' else engine)
                    if not attempt_write(retry_write, waiting, finish, deadline=lease_deadline,
                                         context={"job_id": claim["id"], "kind": claim["kind"], "job_phase": "finish",
                                                  "lane": lane}):
                        return True  # Cancellation or a newer attempt owns the job now.
                    break
                except GenerationFinishChanged:
                    claim.pop('_generation_finish')
                except HandedOver:
                    return True
                except DatabaseCommitUnconfirmed:
                    # The staged or final result may be saved, so it is never written again here and never reported
                    # as finished. What is stored decides: a saved finish ended the lease; otherwise lease recovery
                    # (recover_job) takes the job up again, as after a write timeout that outlasts the lease.
                    log.warning("job_result_commit_unconfirmed", extra={"job_id": claim["id"], "kind": claim["kind"],
                                                                        "lane": lane, "staged": staged_result})
                    return True
                except DatabaseWriteTimeout:
                    remaining = lease_deadline - time.monotonic()
                    if remaining > 0:
                        time.sleep(min(delay, remaining))
                        delay = min(delay * 2, JOB_HEARTBEAT_SECONDS)
                except Exception as exc:
                    if claim['kind'] != 'generation' or result is None or error is not None:
                        raise
                    # Settle a failed completion with the solver receipt from this attempt.
                    claim.pop('_generation_finish', None)
                    error = failure_code(exc)
                    log.warning('generation_finish_failed', extra={'job_id': claim['id'], 'error_code': error,
                                                                  **job_exception_fields(exc)})
            else:
                log.warning("job_result_write_timeout", extra={"job_id": claim["id"], "kind": claim["kind"], "lane": lane})
                return True  # Leave lease recovery to recover_job; do not overwrite another attempt.
            completed = time.monotonic()
            settle_timing = ({'settle_ms': round(max(0, (m.now() - aware(claim['queued_at'])).total_seconds()) * 1000)}
                             if claim['kind'] == 'validation' and claim.get('queued_at') else {})
            final_error = finish_exception['error_code'] if finish_exception else error
            if '_generation_finish' in claim:
                final_error = claim['_generation_finish'][2][0]['error_code']
            log.log(logging.WARNING if final_error else logging.INFO, "job_finished",
                    extra={"job_id": claim["id"], "kind": claim["kind"], "status": "failed" if final_error else "succeeded",
                           "error_code": final_error, "lane": lane, "duration_ms": round((completed - started) * 1000, 2),
                           **(finish_exception if finish_exception and error is None else {}),
                           **settle_timing,
                           **({'result_persistence_seconds': completed - computed} if generation_timings else {})})
        finally:
            # Release both Python graphs and native CP-SAT arenas on success, failure, cancellation, or write timeout.
            stop.drop(held)
            probe_claim = {'id': claim.get('id')}
            result = None
            progress = {}
            pending_checkpoint = None
            encoded_preparation = None
            candidate_evidence = None
            feasibility_projection = None
            # Resume preparation can retain the same solver graph as the input.
            # All closures now see only the probe identity after durable finish.
            claim = probe_claim
            _release_job_memory(probe_claim)
    if interactive or stop.asked.is_set():
        return bool(claim)
    if claim:
        engine = pass_writer  # what follows serves every organisation again
    if claim_first or check_first:
        # Maintenance cannot consume the newly claimed job's lease before its heartbeat starts.
        departments |= housekeeping(pass_engine, settings)
    if not claim:
        from apps.api.services.read_projection_warming import warm_one
        warm_one(engine, settings=settings)
    heartbeat(engine)
    from . import email_delivery
    from packages.contracts.schemas import EmailSettings
    started, dispatched, email_departments = time.monotonic(), 0, set()
    with transaction(engine) as db:
        pending = list(db.execute(select(m.Department.id, m.Department.email_settings).where(not_paused(m.Department.id),
            select(m.Outbox.id).where(m.Outbox.department_id == m.Department.id, m.Outbox.kind == 'email',
                m.Outbox.state.in_(['queued', 'retry']), m.Outbox.next_attempt_at <= m.now()).exists())))
    for department_id, values in pending:
        if stop.asked.is_set() or dispatched >= settings.worker_email_max_per_pass or time.monotonic() - started >= settings.worker_email_budget_seconds:
            break
        for _ in range(min(EmailSettings.model_validate(values).batch_size, settings.worker_email_max_per_pass - dispatched)):
            if stop.asked.is_set() or time.monotonic() - started >= settings.worker_email_budget_seconds:
                break
            # External I/O locks only this recipient/sender; another job is considered before the next bounded pass.
            changed = email_delivery.dispatch_one(engine, settings, department_id)
            dispatched += 1
            email_departments |= changed
            heartbeat(engine)
            if not changed:
                break
    departments |= email_departments
    # Projection warming is maintenance, not a claimed job. Callers use this
    # result to assert that cancellation left no runnable work.
    return bool(departments or claim)


def interactive_loop(engine, settings, stopped, wake, kinds=INTERACTIVE_KINDS, stop=None):
    """Run short jobs beside the main loop. Admission bounds both short lanes together."""
    lane = 'checks' if kinds == CHECK_KINDS else 'interactive'
    while not stopped.is_set() and not (stop and stop.asked.is_set()):
        try:
            worked = process_one(engine, settings=settings, kinds=kinds, stop=stop)
        except (DatabaseWriteDeferred, DatabaseWriteTimeout, SQLAlchemyError) as exc:
            log.warning('interactive_pass_deferred', extra={'lane': lane, 'error_code': type(exc).__name__})
            worked = False
        except Exception as exc:  # the main loop still claims these kinds; this lane only adds capacity
            log.warning('interactive_pass_failed', extra={'lane': lane, 'error_code': type(exc).__name__,
                                                          **job_exception_fields(exc)})
            worked = False
        if not worked:
            wake.wait(settings.worker_poll_seconds)
            wake.clear()


def process_push_one(engine, settings, *, record_worker_heartbeat=True):
    from .push_delivery import dispatch_pending as push_pending
    departments = dispatch_pending(engine)
    departments |= push_pending(engine, settings)
    heartbeat(engine, record_worker=record_worker_heartbeat)
    return bool(departments)


def _wake_job_waiter(notification, wake, *, wake_scope=live.WORKER_JOB_WAKE_SCOPE):
    """Wake the owning loop for one committed scope; polling remains the fallback."""
    if wake is None:
        return
    if wake_scope is None:
        wake.set()
        return
    try:
        payload = json.loads(notification.payload)
    except (AttributeError, TypeError, ValueError):
        return
    if payload.get('scope') == wake_scope:
        wake.set()


def notification_loop(engine, settings, stopped, wake=None, *, dispatch=True):
    """Dispatch inbox and push outboxes independently of the long-job loop.

    Commands already publish the transaction-bound ``rota_changes`` notification.  Listening to that channel
    removes idle polling latency; the bounded timeout still recovers direct/out-of-band inserts and a missed wake-up.
    Claims remain in the existing SKIP LOCKED/lease paths, so multiple workers are safe.
    ``dispatch=False`` makes this a listener-only wake bridge for push-only workers; every committed notification
    wakes their main loop, which owns dispatch, keep-alive refreshes and the bounded polling fallback.
    """
    listener = None
    if getattr(getattr(engine, 'dialect', None), 'name', None) == 'postgresql':
        try:
            import psycopg
            from sqlalchemy.engine import make_url
            conninfo = make_url(settings.database_url).set(drivername='postgresql').render_as_string(hide_password=False)
            listener = psycopg.connect(conninfo, autocommit=True)
            listener.execute(f"LISTEN {live.CHANNEL}")
        except Exception as exc:
            log.warning('notification_listener_unavailable', extra={'error_code': type(exc).__name__})
            if listener is not None:
                listener.close()
                listener = None
    try:
        while not stopped.is_set():
            if dispatch:
                try:
                    worked = process_push_one(engine, settings, record_worker_heartbeat=True)
                except (DatabaseWriteDeferred, DatabaseWriteTimeout, SQLAlchemyError) as exc:
                    log.warning('notification_dispatch_deferred', extra={'error_code': type(exc).__name__})
                    worked = False
                except Exception as exc:
                    log.warning('notification_dispatch_failed', extra={'error_code': type(exc).__name__})
                    worked = False
                if worked:
                    continue
            timeout = settings.worker_notification_poll_seconds
            if listener is None:
                stopped.wait(timeout)
                continue
            try:
                notification = next(listener.notifies(timeout=timeout), None)
                if notification is not None:
                    _wake_job_waiter(notification, wake,
                                     wake_scope=live.WORKER_JOB_WAKE_SCOPE if dispatch else None)
            except Exception as exc:
                log.warning('notification_listener_reconnect', extra={'error_code': type(exc).__name__})
                listener.close()
                listener = None
    finally:
        if listener is not None:
            listener.close()


_CGROUP_ROOT = Path('/sys/fs/cgroup')
_PROC_SELF_CGROUP = Path('/proc/self/cgroup')


def _cpu_max_whole_cpus(path):
    """Whole CPUs allowed by one cgroup v2 cpu.max file, at least 1; None for max, missing or malformed."""
    try:
        quota, period = (int(value) for value in path.read_text(encoding='ascii').split())
    except (OSError, ValueError):
        return None
    if quota <= 0 or period <= 0:
        return None
    return max(1, quota // period)


def _cgroup_cpu_limit(cgroup_root=None, proc_cgroup=None):
    """Strictest finite cpu.max on the cgroup v2 path from this process's leaf up to the cgroup root."""
    root = Path(cgroup_root or _CGROUP_ROOT)
    relative = ''
    try:
        lines = Path(proc_cgroup or _PROC_SELF_CGROUP).read_text(encoding='utf-8').splitlines()
    except (OSError, ValueError):
        lines = []
    for line in lines:
        hierarchy, _, rest = line.partition(':')
        controllers, unified, path = rest.partition(':')
        if hierarchy == '0' and unified and not controllers:
            relative = path
            break
    parts = [part for part in relative.split('/') if part not in ('', '.')]
    if '..' in parts:
        # The leaf sits outside this cgroup mount (for example another cgroup namespace); only the root is ours.
        parts = []
    limits = [_cpu_max_whole_cpus(root.joinpath(*parts[:depth], 'cpu.max')) for depth in range(len(parts), -1, -1)]
    limits = [limit for limit in limits if limit is not None]
    return min(limits) if limits else None


def _solver_worker_count():
    configured = os.getenv('ROTA_SOLVER_WORKERS')
    if configured is not None:
        try:
            workers = int(configured)
        except ValueError:
            raise RuntimeError('ROTA_SOLVER_WORKERS must be between 1 and 8') from None
        if not 1 <= workers <= 8:
            raise RuntimeError('ROTA_SOLVER_WORKERS must be between 1 and 8')
        return workers

    process_cpu_count = getattr(os, 'process_cpu_count', None)
    available = process_cpu_count() if process_cpu_count else None
    if available is None:
        try:
            available = len(os.sched_getaffinity(0))
        except (AttributeError, OSError):
            available = 1
    quota = _cgroup_cpu_limit()
    if quota is not None:
        # No readable finite quota leaves the process CPU count as the limit.
        available = min(available, quota)
    return max(1, min(8, available))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--push-only", action="store_true", help="Run inbox fan-out and leased push delivery without solver work")
    args = parser.parse_args()
    configure_logging()
    from apps.api.services.score_check_isolation import protect_parent
    protect_parent()
    settings = Settings.from_env()
    settings.check(require_authentication=False)
    if JOB_LEASE_SECONDS - JOB_HEARTBEAT_SECONDS - settings.db_pool_timeout_seconds <= 0:
        raise RuntimeError(
            "ROTA_DB_POOL_TIMEOUT_SECONDS must be less than JOB_LEASE_SECONDS - JOB_HEARTBEAT_SECONDS "
            f"({JOB_LEASE_SECONDS - JOB_HEARTBEAT_SECONDS} seconds) to leave positive worker lease time")
    solver_workers = _solver_worker_count()
    if not WORKER_ID.strip() or len(WORKER_ID) > 120:
        raise RuntimeError('ROTA_WORKER_ID must be a nonempty instance identifier of at most 120 characters')
    engine = make_engine(settings.database_url, settings=settings)
    if engine is not None and hasattr(engine, 'execution_options'):
        engine = engine.execution_options(rota_defer_busy_writer=True, rota_write_wait_callback=_touch_alive_file)
    from .score_check import run_loop
    stopped = threading.Event()
    extraction = threading.Thread(target=run_loop, args=(engine, settings, stopped),
                                  name='score-check-worker', daemon=True)
    notification_stopped = threading.Event()
    job_wake = wakes = threading.Event()
    stop = OrderlyStop(lambda job_id, attempt, **given: hand_over_job(engine, job_id, attempt, **given))
    short_lanes = []
    if not args.once and not args.push_only:
        # One check lane per check slot, so with three or more interactive slots checks such as two drafts' proofs
        # run side by side while a long solve holds the main loop. The claim's admission still bounds all short lanes.
        lane_wake = threading.Event()
        check_wakes = [threading.Event() for _ in range(check_slot_limit(settings))]
        lane_wakes = (job_wake, lane_wake, *check_wakes)
        wakes = SimpleNamespace(set=lambda: [wake.set() for wake in lane_wakes])
        short_lanes = [
            threading.Thread(target=interactive_loop, args=(engine, settings, stopped, lane_wake, INTERACTIVE_KINDS, stop),
                             name='interactive-lane', daemon=True),
            *(threading.Thread(target=interactive_loop, args=(engine, settings, stopped, check_wake, CHECK_KINDS, stop),
                               name=f'check-lane-{index}', daemon=True)
              for index, check_wake in enumerate(check_wakes, 1)),
        ]
    notification_thread = None
    if (not args.once and getattr(getattr(engine, 'dialect', None), 'name', None) == 'postgresql'):
        notification_thread = threading.Thread(target=notification_loop,
                                                args=(engine, settings, notification_stopped, wakes),
                                                kwargs={'dispatch': not args.push_only},
                                                name='notification-dispatcher', daemon=True)
        notification_thread.start()
    if not args.once and not args.push_only:
        extraction.start()
    recover_owned = True

    def recovered():
        # Start-up recovery treats every running job of this WORKER_ID as lost, so it must have committed before
        # the lane claims anything, and must not run again (a later deferred pass) once the lane may be running.
        nonlocal recover_owned
        recover_owned = False
        for lane_thread in short_lanes:
            if lane_thread.ident is None:
                lane_thread.start()

    # A worker without jobs of its own (--push-only) and a single pass have nothing to hand over: the signal ends them.
    unlisten = stop.listen(wakes.set) if short_lanes else lambda: None
    try:
        delay = settings.worker_poll_seconds
        while not stop.asked.is_set():
            _touch_alive_file()
            worked = False
            try:
                if args.push_only:
                    worked = process_push_one(engine, settings, record_worker_heartbeat=False)
                else:
                    worked = process_one(engine, solver_workers=solver_workers, settings=settings, recover_owned=recover_owned,
                                         recovered=recovered, stop=stop)
                recover_owned = False
            except DatabaseWriteDeferred:
                queued = {'job_id': None, 'queued_seconds': 0}
                if not args.push_only:
                    try:
                        queued = oldest_queued_job(engine)
                    except SQLAlchemyError as exc:
                        if not is_transient_database_error(exc):
                            raise
                        queued['queued_seconds'] = None
                log.info('worker_pass_deferred', extra=queued)
            except DatabaseWriteTimeout:
                log.warning('worker_pass_write_timeout', extra={'error_code': 'DatabaseWriteTimeout'})
                if args.once:
                    raise
            except SQLAlchemyError as exc:
                # PostgreSQL can briefly reject every connection while it recovers. Keep the worker alive so
                # the lease/recovery path can resume jobs instead of creating a restart storm. A read cancelled
                # by the read statement timeout (57014) is retried on the next pass like a write timeout.
                if not (is_transient_database_error(exc) or getattr(getattr(exc, 'orig', None), 'sqlstate', None) == '57014'):
                    raise
                log.warning('worker_pass_database_error', extra={
                    'error_code': getattr(getattr(exc, 'orig', None), 'sqlstate', None) or type(exc).__name__})
                if args.once:
                    raise
            if args.once or stop.asked.is_set():
                break
            # PostgreSQL NOTIFY wakes this event in the notification thread;
            # the fixed poll is only the missed-notification fallback.
            if notification_thread is not None and not args.push_only:
                if not worked:
                    job_wake.wait(settings.worker_poll_seconds)
                    job_wake.clear()
            else:
                if worked:
                    delay = settings.worker_poll_seconds
                if notification_thread is not None:
                    job_wake.wait(delay)
                    job_wake.clear()
                else:
                    stop.sleeping = True
                    try:
                        if not stop.asked.is_set():
                            time.sleep(delay)
                    finally:
                        stop.sleeping = False
                delay = settings.worker_poll_seconds if worked else min(delay * 2, settings.worker_idle_max_seconds)
    finally:
        if short_lanes:
            stop.ask()  # also when an error ends this loop: the lanes hand over the jobs they are still working on
        notification_stopped.set()
        if notification_thread is not None:
            notification_thread.join(timeout=2)
        stopped.set()
        wakes.set()  # idle lanes leave their poll wait now rather than one poll later
        stop.wait()
        if extraction.ident is not None:
            extraction.join(timeout=1)
        for lane_thread in short_lanes:
            if lane_thread.ident is not None:
                lane_thread.join(timeout=1)
        stop.wait()  # for a job that a lane had just claimed
        unlisten()


if __name__ == "__main__":
    main()
