import copy
from contextlib import nullcontext
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo
from pydantic import ValidationError
from sqlalchemy import and_, case, delete, exists, func, insert, inspect, or_, select, tuple_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import defer
from packages.contracts import schemas as s
from packages.domain.recurrence import (SeriesResourceUnknown, expand_dated, fixed_series_participants, inactive,
                                        occurrence_participants, stored_series_definition, template_bookings,
                                        usable_occurrences, with_series_state)
from packages.domain.generation import MANIFEST as GENERATION_LIMITS, assignment_fixed
from packages.domain.time import (LocalTimeChoiceMismatch, aware, configured_duration_matches, local_midnight,
                                  local_stamp, within_duty_duration_limit)
from packages.domain.participation import shifted_segments
from packages.domain.validation import (INTERNAL_CHECK_KEYS, evaluate, attached_to, qualified_supervisor, trainee_intervals,
                                        rule_coverage_people, supervision_commitments, policy_applies)
from packages.domain.date_sets import DateSetRangeError
from packages.domain.rule_map import (ADJUSTABLE, adjustable, adjusted_rule, adjusted_rules,
                                      scoped_adjusted_rule, weakens_safety)
from packages.domain.validation_scope import ASSIGNMENT_FIELDS
from packages.domain.assignment_override import assignment_reason_allowed, ZERO_LIMIT_FINDING_CODES

from apps.api import input_changes, models as m, snapshots
from apps.api.db import require_compatible_formats
from apps.api.auth import department_person, require_role, person_access, current_roles, require_catalogue_read
from apps.api.errors import Problem, require, safe_message, unique_violation, validation_issues
from apps.api.serialization import json_value, record, job_progress_record
from apps.api.serialization import job_reconciliation_columns, job_result_with_reconciliation, retain_job_reconciliation
from apps.api.snapshots import (domain_snapshot, fingerprint, publication_snapshot,
                                shift_record, workspace_content, workspace_shifts)
from .common import scoped, expected, bump_inputs, outbox
from . import reviews, swaps, schedule
from .planning_preparation import command_compute, command_evaluate, command_id, command_time
from .planning_groups import may_edit, require_change_authority
from .rule_masks import rule_masks
from .wishes import SETTLED, require_no_override_overlap

MANUAL_PLACEMENT_BLOCKERS = frozenset({'PERSON_INACTIVE', 'UNAVAILABLE', 'EXTERNAL_ROTATION', 'RESTRICTION'})
BULK_PLACEMENT_BLOCKERS = frozenset({'PERSON_INACTIVE'})
BULK_OVERRIDE_REFUSAL = 'Save the session without this person, then use the planner fill panel to assign them with a reason; the conflict still blocks submission'
MAX_SHIFTS = GENERATION_LIMITS['max_sessions']
ROTA_EDIT_VALIDATION_CONFLICT_MESSAGE = 'The rota changed while saving this edit; try the edit again'
_VALIDATION_CONFLICT_MESSAGES = {
    'workspace.create': 'The rota changed while creating this draft; try creating it again',
    'workspace.undo': 'The rota changed while undoing this edit; try undoing again',
    'workspace.redo': 'The rota changed while redoing this edit; try redoing again',
}


def _queue_edit_validation(db, actor, workspace, data=None, *, action=None):
    """Queue a deferred check for a rota edit, mapping a bounded double race to the edit's own refusal."""
    from .jobs import queue_validation, queue_current_validation
    try:
        # This is the person's save confirmation.  Keep it in the same bounded check lane,
        # but let the worker claim it before an older background check.
        if data is None:
            return queue_current_validation(db, actor, workspace, priority='edit')
        return queue_validation(db, actor, workspace, data, priority='edit')
    except IntegrityError as error:
        if unique_violation(error) == 'uq_jobs_live_validation':
            message = _VALIDATION_CONFLICT_MESSAGES.get(
                action or db.info.get('_draft_edit_action'), ROTA_EDIT_VALIDATION_CONFLICT_MESSAGE)
            raise Problem(409, 'STALE_INPUTS', message) from None
        raise


def draft(db, actor, workspace_id, revision):
    require_role(actor, "coordinator")
    workspace = scoped(db, m.Workspace, workspace_id, actor)
    from .workspace_access import require_edit
    require_edit(db, actor, workspace)
    expected(workspace, revision)
    require_open_draft(workspace)
    return workspace


def require_open_draft(workspace):
    require(workspace.status == "draft", "WORKFLOW_STATE", "Only a draft can be edited; reopen review or create an amendment", 409)
    require(workspace.archived_at is None, "WORKFLOW_STATE", "This draft was discarded; restore it before editing", 409)


def _archive_state(workspace, access):
    return {
        'status': workspace.status,
        'content_revision': workspace.content_revision,
        'submitted_fingerprint': workspace.submitted_fingerprint,
        'submitted_at': workspace.submitted_at.isoformat() if workspace.submitted_at else None,
        'review_snapshot': workspace.review_snapshot,
        'validation': workspace.validation,
        'return_note': workspace.return_note,
        'visibility': access['visibility'],
        'purpose': access['purpose'],
    }


def _running_workspace_job(db, workspace_id):
    from .job_slots import reported_job_status
    return db.scalar(select(m.Job.id).where(m.Job.workspace_id == workspace_id,
        reported_job_status(db).in_({'queued', 'running'})).limit(1))


def _context_dependents(workspace_id, department_id=None):
    # Dependents can include private targets. Return only whether deletion is possible.
    dependent = m.Workspace.__table__.alias()
    clauses = [dependent.c.context_draft_id == workspace_id]
    if department_id is not None:
        clauses.append(dependent.c.department_id == department_id)
    return exists(select(1).where(*clauses))


def has_baseline_clause(workspace_id, department_id=None):
    clauses = [m.WorkspaceBaseline.workspace_id == workspace_id]
    if department_id is not None:
        clauses.append(m.WorkspaceBaseline.department_id == department_id)
    return exists(select(1).where(*clauses))


def _has_baseline(db, workspace):
    return bool(db.scalar(select(has_baseline_clause(workspace.id, workspace.department_id))))


def delete_draft_refused_clause(workspace_id, *, archived, department_id=None):
    change_list_clauses = [m.PublicationChangeList.workspace_id == workspace_id]
    if department_id is not None:
        change_list_clauses.append(m.PublicationChangeList.department_id == department_id)
    return case(
        (has_baseline_clause(workspace_id, department_id), archived),
        else_=or_(
            exists(select(1).where(*change_list_clauses)),
            _context_dependents(workspace_id, department_id),
        ),
    )


def _delete_draft_refused(db, workspace):
    return bool(db.scalar(select(delete_draft_refused_clause(
        workspace.id,
        archived=workspace.archived_at is not None,
        department_id=workspace.department_id,
    ))))


def allowed_actions(db, actor, workspace, *, historical=False, published=False, delete_refused=None):
    """Server-owned lifecycle affordances for a rota row/detail."""
    if not actor.permits('coordinator', 'admin'):
        return []
    from .workspace_access import access_record
    access = access_record(db, workspace)
    if access['visibility'] == 'private' and workspace.created_by != actor.identity_id:
        return []
    if access['purpose'] == 'sandbox' and workspace.created_by != actor.identity_id:
        return []
    if access['purpose'] == 'integrated' and not actor.permits('admin'):
        from .planning_groups import coordinator
        if not coordinator(db, actor):
            return []
    if workspace.archived_at is not None:
        state = workspace.archive_state or {}
        if state.get('taken') and state.get('status') == 'superseded':
            return []  # A newer rota has all of its days (schedule.free_archived_days).
        actions = ['workspace.restore']
        if actor.permits('coordinator') and workspace.status == 'draft' and not published and workspace.context_draft_id:
            actions.append('workspace.context')
        if workspace.status == 'draft' and not historical and not published and (workspace.archive_state or {}).get('status') == 'draft':
            refused = _delete_draft_refused(db, workspace) if delete_refused is None else delete_refused
            if not refused:
                actions.append('workspace.delete_draft')
        return actions
    actions = ['workspace.archive']
    if workspace.status == 'draft' and not historical and not published:
        refused = _delete_draft_refused(db, workspace) if delete_refused is None else delete_refused
        if not refused:
            actions.append('workspace.delete_draft')
    return actions


def _restore_conflict(db, workspace, state):
    if state.get('purpose') != 'integrated':
        return
    from .planning_groups import default_rota_id
    default = default_rota_id(db, workspace)
    require(default in (None, workspace.id), 'ROTA_RESTORE_CONFLICT',
            'Another active integrated rota occupies this period or scope; resolve it before restoring', 409)
    access = m.WorkspaceAccessVersion
    # Days a newer rota took are no longer this one's.
    ends_on = db.scalar(select(m.Publication.effective_until).where(m.Publication.workspace_id == workspace.id,
                                                                    m.Publication.current.is_(True))) or workspace.ends_on
    conflict = db.scalar(select(m.Workspace.id).join(access, access.id == m.Workspace.access_version_id).where(
        m.Workspace.department_id == workspace.department_id, m.Workspace.id != workspace.id,
        m.Workspace.archived_at.is_(None), access.purpose == 'integrated',
        m.Workspace.starts_on < ends_on, m.Workspace.ends_on > workspace.starts_on).limit(1))
    require(conflict is None, 'ROTA_RESTORE_CONFLICT',
            'Another active integrated rota occupies this period or scope; resolve it before restoring', 409)


def _delete_draft_data(db, workspace):
    """Remove only the never-submitted draft graph; immutable audit/evidence stays."""
    workspace.access_version_id = None
    workspace.access_version = None
    db.flush()
    shift_ids = select(m.Shift.id).where(m.Shift.workspace_id == workspace.id)
    db.execute(delete(m.ShiftService).where(m.ShiftService.shift_id.in_(shift_ids)))
    input_changes.bulk_delete(db, m.Assignment, m.Assignment.shift_id.in_(shift_ids))
    input_changes.bulk_delete(db, m.Shift, m.Shift.workspace_id == workspace.id)
    for cls in (m.Job, m.ChangeSet, m.WorkspaceReadProjection,
                m.WorkspaceAccessVersion, m.WorkspaceMergeProposal, m.WorkspaceForkBase):
        if cls is m.WorkspaceMergeProposal:
            db.execute(delete(cls).where((cls.source_workspace_id == workspace.id) | (cls.target_workspace_id == workspace.id)))
        elif cls is m.WorkspaceForkBase:
            db.execute(delete(cls).where((cls.workspace_id == workspace.id) | (cls.source_workspace_id == workspace.id)))
        else:
            db.execute(delete(cls).where(cls.workspace_id == workspace.id))
    # These rows are staff or swap records that merely point at a draft; keep
    # them and remove only the optional workspace link.
    db.execute(update(m.RequestRecord).where(m.RequestRecord.workspace_id == workspace.id).values(workspace_id=None))
    db.execute(update(m.WishOverride).where(m.WishOverride.workspace_id == workspace.id).values(workspace_id=None))
    db.execute(update(m.SwapRequest).where(m.SwapRequest.workspace_id == workspace.id).values(workspace_id=None))
    db.execute(delete(m.PublicationChangeList).where(m.PublicationChangeList.workspace_id == workspace.id))
    db.execute(m.Workspace.__table__.delete().where(m.Workspace.id == workspace.id))


def archive(db, actor, command):
    """Archive/restore every rota state, or permanently delete an untouched draft."""
    value = {'workspace.restore': s.WorkspaceSubmitInput, 'workspace.archive': s.WorkspaceArchiveInput,
             'workspace.worked': s.WorkspaceWorkedInput}.get(command.kind, s.Decision).model_validate(command.payload)
    workspace = scoped(db, m.Workspace, command.target_id, actor)
    from .workspace_access import require_edit
    from .planning_groups import admit_private
    access = require_edit(db, actor, workspace)
    if not actor.permits('admin'):
        from .planning_groups import unrestricted
        require(unrestricted(db, actor, access), 'GROUP_EDIT_AUTHORITY',
                'Only the Rota Coordinator can change the integrated rota lifecycle', 403)
    expected(workspace, command.expected_revision)

    if command.kind == 'workspace.worked':
        return say_worked(db, actor, workspace, value.worked)
    if command.kind == 'workspace.delete_draft':
        require_role(actor, 'coordinator', 'admin')
        require(workspace.status == 'draft', 'WORKFLOW_STATE', 'Only a draft can be permanently deleted', 409)
        require(_running_workspace_job(db, workspace.id) is None, 'ROTA_JOB_RUNNING',
                'A check or auto-schedule is running on this rota. Try again when it finishes.', 409)
        historical = db.scalar(select(m.AuditEvent.id).where(m.AuditEvent.department_id == actor.department_id,
            m.AuditEvent.target_id == workspace.id,
            m.AuditEvent.action.in_({'workspace.submit', 'workspace.publish'})).limit(1))
        published = db.scalar(select(m.Publication.id).where(m.Publication.workspace_id == workspace.id).limit(1))
        archived_state = (workspace.archive_state or {}).get('status')
        review_evidence = db.scalar(select(m.ReviewDecision.id).where(m.ReviewDecision.workspace_id == workspace.id).limit(1))
        review_evidence = review_evidence or db.scalar(select(m.Approval.id).where(m.Approval.workspace_id == workspace.id).limit(1))
        require(not historical and published is None and not review_evidence
                and archived_state not in {'submitted', 'approved', 'published', 'superseded'},
                'DRAFT_DELETE_FORBIDDEN', 'This rota was submitted or published before; archive it instead', 409)
        # Draft baselines are immutable evidence. Keep a baseline-backed draft recoverable
        # instead of attempting the destructive path, which the baseline FK/guard rejects.
        if _has_baseline(db, workspace):
            require(workspace.archived_at is None, 'WORKFLOW_STATE',
                    'This draft is already archived; restore it before editing', 409)
            command = command.model_copy(update={'kind': 'workspace.archive'})
        else:
            require(not db.scalar(select(_context_dependents(workspace.id, workspace.department_id))),
                    'WORKSPACE_REFERENCED',
                    'Another draft uses this rota for checks; archive it instead', 409)
            require(not _delete_draft_refused(db, workspace), 'DRAFT_DELETE_FORBIDDEN',
                    'This draft holds published changes; archive it instead.', 409)
            referenced = db.scalar(select(m.WorkspaceForkBase.id).where(
                m.WorkspaceForkBase.department_id == workspace.department_id,
                m.WorkspaceForkBase.source_workspace_id == workspace.id,
                m.WorkspaceForkBase.workspace_id != workspace.id).limit(1))
            require(referenced is None, 'WORKSPACE_REFERENCED',
                    'Another draft is based on this rota; archive it instead', 409)
            workspace_id = workspace.id
            _delete_draft_data(db, workspace)
            return {'workspace': {'id': workspace_id, 'deleted': True, 'allowed_actions': []}, 'deleted': True}

    restoring = command.kind == 'workspace.restore'
    if restoring:
        require(workspace.archived_at is not None, 'WORKFLOW_STATE', 'This rota is already active', 409)
        state = workspace.archive_state or {'status': 'draft', 'content_revision': workspace.content_revision,
                                            'purpose': access['purpose']}
        _days_not_taken(workspace)
        _restore_conflict(db, workspace, state)
        if state.get('visibility') == 'private':
            admit_private(db, actor, restoring=workspace.id)
        require_no_override_overlap(db, workspace, workspace.starts_on, workspace.ends_on)
        restored = db.scalar(select(m.Publication).where(m.Publication.department_id == workspace.department_id,
                                                         m.Publication.workspace_id == workspace.id, m.Publication.current.is_(True)))
        if restored is not None:
            # Back in force at once: the rule of Publish, for what changed while no check counted its duties.
            from . import restore_check
            restore_check.require_solved(db, actor, workspace, restored, {a.cause_id: a.reason for a in value.acknowledgements})
        workspace.status = state.get('status', 'draft')
        workspace.content_revision = state.get('content_revision', workspace.content_revision)
        workspace.submitted_fingerprint = state.get('submitted_fingerprint')
        workspace.submitted_at = datetime.fromisoformat(state['submitted_at']) if state.get('submitted_at') else None
        workspace.review_snapshot = state.get('review_snapshot')
        workspace.validation = state.get('validation')
        workspace.return_note = state.get('return_note')
        if workspace.base_publication_id and workspace.status in {'submitted', 'approved'}:
            from .published_changes import on_reviewed
            on_reviewed(db, actor, workspace, command.payload['reason'])
        workspace.archived_at = workspace.archived_by = workspace.archive_reason = workspace.archive_state = None
        workspace.revision += 1
        db.info.pop('_worked_publications', None)
        db.flush()
        if restored is not None:
            # Later publications rebuilt while this rota was archived left it out of their goal receipts.
            from .fairness import restore_later_goals
            restore_later_goals(db, restored)
            restore_check.tell(db, actor, workspace, restored)
        if workspace.status == 'draft':
            from apps.api.workspace_baselines import capture_draft_baseline, latest as latest_baseline
            if latest_baseline(db, workspace.id) is None:
                capture_draft_baseline(db, workspace, actor.identity_id,
                                       reason="Captured draft baseline when restoring draft")
        return {'workspace': {**record(workspace, exclude=('validation',)),
                              'has_baseline': _has_baseline(db, workspace),
                              'allowed_actions': allowed_actions(db, actor, workspace)}}

    archive_workspace(db, actor, workspace, access, command.payload['reason'], worked=getattr(value, 'worked', True))
    from .archive_effect import extent
    # Counted again now for the history: the dialog may have been open for a while.
    return {**({'worked': value.worked, 'on_duty': extent(db, workspace)['on_duty']} if workspace.status == 'published' else {}),
            'workspace': {**record(workspace, exclude=('validation',)),
                          'has_baseline': _has_baseline(db, workspace),
                          'allowed_actions': allowed_actions(db, actor, workspace)}}


def _days_not_taken(workspace):
    """An archived rota whose days all belong to a newer one is an earlier version: nothing is left to bring back."""
    state = workspace.archive_state or {}
    if state.get('taken') and state.get('status') == 'superseded':
        require(False, 'ARCHIVED_DAYS_TAKEN', f"“{state['taken']['name']}” was published for all of its days, so it cannot come back. "
                'It stays readable in Published versions', 409, {'taken': state['taken']})


def say_worked(db, actor, workspace, worked):
    """A coordinator says whether an archived published rota was worked: if not, none of its duties counts for anybody and
    its days are free. Taken back while no newer rota has a day that would be its own again."""
    _days_not_taken(workspace)
    taken = (workspace.archive_state or {}).get('taken')
    if worked and taken and workspace.archived_at is not None:
        last = aware(workspace.archived_at).astimezone(ZoneInfo(schedule.zone_of(db, workspace.department_id))).date()
        require(date.fromisoformat(taken['from']) > last, 'ARCHIVED_DAYS_TAKEN',
                f"“{taken['name']}” was published for days that would be worked again, from {date.fromisoformat(taken['from']):%-d %b %Y}", 409,
                {'taken': taken})
    publication = db.scalar(select(m.Publication.id).where(m.Publication.workspace_id == workspace.id, m.Publication.current.is_(True)))
    require(workspace.archived_at is not None and publication is not None, 'WORKFLOW_STATE',
            'Only an archived published rota can be marked as worked or not worked', 409)
    workspace.archive_state = {**(workspace.archive_state or {}), 'worked': worked}
    workspace.revision += 1
    db.info.pop('_worked_publications', None)
    # The archive state is no check input of its own; what counts for people is.
    from apps.api.db import bump_snapshot_input_revisions
    bump_snapshot_input_revisions(db, {actor.organisation_id})
    db.flush()
    return {'worked': worked, 'workspace': {**record(workspace, exclude=('validation',)),
                                            'allowed_actions': allowed_actions(db, actor, workspace)}}


def archive_workspace(db, actor, workspace, access, reason, *, worked=True):
    """Archive a live rota (also a closed swap's amendment, services/swaps.py); Restore brings back its captured state."""
    require(workspace.archived_at is None, 'WORKFLOW_STATE', 'This rota is already archived', 409)
    require(_running_workspace_job(db, workspace.id) is None, 'ROTA_JOB_RUNNING',
            'A check or auto-schedule is running on this rota. Try again when it finishes.', 409)
    state = _archive_state(workspace, access)
    if workspace.status in {'submitted', 'approved'}:
        # Review withdrawal and archive are one transaction; review evidence is retained.
        from . import reviews
        reviews.withdraw(db, actor, workspace, reason)
    workspace.archive_state = state
    workspace.archived_at, workspace.archived_by = m.now(), actor.identity_id
    workspace.archive_reason = reason
    db.info.pop('_worked_publications', None)
    from .generation_resume import clear_generation_resume
    clear_generation_resume(db, workspace_id=workspace.id)
    workspace.revision += 1
    db.flush()
    if workspace.status == 'published':
        # Restore asks nothing while these still stand (restore_check.unchanged): read after this archive's own move.
        from .restore_check import input_revisions
        workspace.archive_state = {**state, 'worked': worked, 'inputs': input_revisions(db, workspace.department_id)}
        db.flush()
        from .archive_effect import tell_withdrawn
        tell_withdrawn(db, actor, workspace)


def _check_manifest(manifest):
    return {key: manifest[key] for key in ('format', 'token', 'components', 'dirty_hint', 'review_token') if key in manifest}


def _fix_list_context_stamp(data):
    org = data['organisation']
    departments = data.get('departments') or {}
    dept = data.get('department') or {}
    return (
        org.get('revision'), org.get('input_revision'), org.get('availability_revision'),
        tuple(sorted((ident, row.get('revision'), row.get('catalogue_revision')) for ident, row in departments.items()))
        if departments else (dept.get('revision'), dept.get('catalogue_revision')),
    )


def evaluate_complete(data, **options):
    """A check of the whole rota that is to be stored: with the parts later edits reuse, and its weekly rounds proven.

    A stored check without them never counts as current (rota_summary.reusable_check), so Submit would wait for
    another one."""
    return evaluate(data, **{'session_parts': True, '_skip_rounds': False, **options})


def revalidate(db, workspace, own=None, *, data_out=None, external_snapshot=None, shared_inputs=None, store=True, include_internal=False,
               _overlap_witness=None, _incremental=None, reuse=False, acquired_data=None, _overlap_before=None,
               _overlap_output=None, final_compute=False, creation_before=None, mandatory_rules=True,
               current_mandatory=False, current_openings=False, edit_sources=None, _skip_rounds=False, trial=None):
    """Check the rota, or its published changes (read-only when store=False). `own` receives all owned sessions.

    With a preview ``trial``, a draft's check is left to compute after the trial has rolled back: this returns None."""
    db.flush()
    data = acquired_data if acquired_data is not None else domain_snapshot(
        db, workspace, external_snapshot=external_snapshot, shared_inputs=shared_inputs, mandatory_rules=mandatory_rules,
        current_mandatory=current_mandatory, current_openings=current_openings, edit_sources=edit_sources)
    defaults = data['department'].get('generation_defaults')
    from .rota_summary import current_check
    if reuse and not current_openings and (current_check(db, workspace, data['fingerprint']) if workspace.base_publication_id else
                  complete_check(workspace.validation, data, defaults)):
        result = copy.deepcopy(workspace.validation)
        if own is not None:
            focus = set(data['focus_ids'])
            own.extend(row for row in data['shifts'] if row['id'] in focus)
        if data_out is not None:
            data_out.append(data)
        if store:
            workspace.validation = result
        return result if include_internal else {k: v for k, v in result.items() if k not in INTERNAL_CHECK_KEYS}
    reviewed_candidate = workspace.status in ('submitted', 'approved') and reviews.inputs_match(workspace, data)
    receipt = (workspace.validation or {}).get('wish_receipt') if reviewed_candidate else None
    full_data = data
    data = dict(data)
    original_focus = set(data["focus_ids"])
    from .published_changes import validation_scope as published_scope
    amendment_scope = published_scope(db, workspace, data)
    checked = {**data, '_distribution_cache': {}, '_workload_normalization_cache': {},
               '_workload_matches_cache': {}, '_scope_interval_cache': {}, '_policy_applies_cache': {},
               '_allocation_match_cache': {},
               '_policy_applies_people': True}
    if _overlap_witness is not None:
        checked['_overlap_witness'] = _overlap_witness
    if check := db.info.get('_check_budget'):
        checked['_check_budget'] = check
    preparation = db.info.get('_planning_preparation')
    # Retained issued evidence is not a current whole-rota check, so amendments cannot issue a schedule score.
    from packages.domain.score import schedule_score
    preparing = preparation is not None and not preparation['replay']
    # These inputs are read-only in the detached calculation; the writer recomputes
    # the Fix list receipt from its own current validation and accepted issues.
    previous_check = (preparation['validation_baselines'].get(workspace.id, workspace.validation)
                      if preparing else None)
    accepted_issues = (workspace.accepted_issues or []) if preparing else []
    evaluated_at = command_time(db).isoformat()
    fix_context = None
    if amendment_scope:
        trial = None  # carrying forward issued checks reads the changed rota itself
    summary_cache = (db.info.get('_planning_preparation') or db.info.get('_generation_plan') or {}).get('summary_cache')

    def complete(result, previous, accepted, context=None):
        """The evidence every whole-rota check is stored and shown with."""
        from packages.domain.finding_causes import DIAGNOSTIC_VERSION
        from packages.domain.rota_summary import fix_list_context, remember_fix_list
        from packages.domain.score import score_dependencies
        if not amendment_scope:
            result['diagnostic_version'] = DIAGNOSTIC_VERSION
            result['score_dependencies'] = score_dependencies(defaults)
        result['input_manifest'] = _check_manifest(data['input_manifest'])
        result["evaluated_at"] = m.now().isoformat()
        result['fix_list_context'] = context or fix_context or fix_list_context(full_data if amendment_scope else data)
        remember_fix_list(previous, result, accepted_issues=accepted, summary_cache=summary_cache)
        return result

    def public(result):
        return result if include_internal else {key: value for key, value in result.items() if key not in INTERNAL_CHECK_KEYS}

    def hand_over():
        if own is not None:
            own.extend(s for s in data["shifts"] if s["id"] in original_focus)
        if data_out is not None:
            data_out.append({**(full_data if amendment_scope else data),
                             **({'_overlap_witness': _overlap_witness} if _overlap_witness is not None else {}),
                             **({'_changed_overlap_focus': checked['_partial']['shifts']} if '_partial' in checked else {})})

    def compute():
        nonlocal fix_context
        from packages.domain.rota_summary import fix_list_context
        from packages.domain.validation import incremental_edit_scope
        if not amendment_scope and (preparation is not None or _incremental is not None):
            fix_context = fix_list_context(data)
        partial = (incremental_edit_scope(data, *_incremental, fix_context['sources'])
                   if _incremental is not None and not amendment_scope else None)
        checked['_supervision_commitments'] = supervision_commitments(data)
        validation_data = {**checked, '_partial': partial} if partial is not None else checked
        result = evaluate_complete(validation_data, _skip_rounds=_skip_rounds)
        if not amendment_scope:
            result['score'] = schedule_score(checked, result, defaults)
            if trial is not None:
                return complete(result, previous_check, accepted_issues)
            if preparation is not None:
                from packages.domain.finding_causes import DIAGNOSTIC_VERSION
                from packages.domain.score import score_dependencies
                from packages.domain.rota_summary import remember_fix_list
                result.update(diagnostic_version=DIAGNOSTIC_VERSION, score_dependencies=score_dependencies(defaults),
                    input_manifest=_check_manifest(data['input_manifest']),
                    evaluated_at=evaluated_at, fix_list_context=fix_context)
                preparation['inputs']['fix_list_context_stamp'] = _fix_list_context_stamp(data)
                remember_fix_list(previous_check, result, accepted_issues=accepted_issues,
                                  summary_cache=preparation['summary_cache'])
        if _overlap_before is None:
            return result
        from packages.domain.overlap import per_session_overlaps
        overlap_focus = checked.get('_partial', {}).get('shifts')
        overlap_data = {**data, 'focus_ids': overlap_focus} if overlap_focus is not None else data
        focus_ids = set(data['focus_ids'])
        previous_ids = {row['id'] for row in _overlap_before['shifts']}
        old_data = with_series_state({**data,
            'shifts': _overlap_before['shifts'] + [row for row in data['shifts'] if row['id'] not in focus_ids],
            'focus_ids': previous_ids})
        old_overlap_data = {**old_data, 'focus_ids': overlap_focus} if overlap_focus is not None else old_data
        return result, (per_session_overlaps(overlap_data, conflicts=_overlap_witness.get('conflicts') if _overlap_witness else None,
                                              focus_ids=focus_ids),
                        per_session_overlaps(old_overlap_data, focus_ids=previous_ids) if previous_ids else {})
    # One pure calculation after rollback; replay still verifies its complete canonical manifest under the writer.
    from packages.domain.input_manifest import shift_input
    # Rollback recreates metadata timestamps; only canonical scheduling fields bind the overlap baseline.
    overlap_before = ([shift_input(row) for row in _overlap_before['shifts']]
                      if _overlap_before is not None else None)
    if trial is not None:
        previous_check = workspace.validation

        def conclude(db, workspace, result):
            if creation_before is not None:
                admit_assignment_change(db, None, workspace, creation_before, 'CREATE_INVALID', staffing_gaps_only=True,
                                        evaluated=(result, full_data))
            return public(result)
        trial.conclusions.append(conclude)
    computed = command_compute(db, 'rota_check', checked, compute,
                               options={'defaults': defaults, 'overlap_before': overlap_before, 'skip_rounds': _skip_rounds}, final=final_compute,
                               input_token=data['fingerprint'] if preparation else None, defer=trial is not None)
    if trial is not None:
        hand_over()
        return None
    if _overlap_before is not None:
        result, overlap_flags = computed
        if _overlap_output is not None:
            _overlap_output['flags'] = overlap_flags
    else:
        result = computed
    if creation_before is not None:
        # Admission shares the saved staffing check and runs after the workspace write in preparation.
        admit_assignment_change(db, None, workspace, creation_before, 'CREATE_INVALID', staffing_gaps_only=True,
                                evaluated=(None if amendment_scope else result, full_data))
    if amendment_scope:
        from .published_changes import retain_issued_checks
        result = retain_issued_checks(db, workspace, data, result)
        result["scope"] = "published_changes"
        result["base_publication_id"] = workspace.base_publication_id
        base_until = db.get(m.Publication, workspace.base_publication_id).effective_until
        result['base_effective_until'] = base_until.isoformat() if base_until else None
        if report := result.get("quota_report"):
            report.update(scope="published_changes", context_complete=report["complete"], complete=False,
                          basis="This amendment check covers changed duties, duties where assigned people can no longer count toward cover, and affected people. It carries forward issued checks elsewhere. " + report["basis"])
    if workspace.status in SETTLED:
        result["wishes"] = data["wishes"]
    if receipt is not None:
        result['wish_receipt'] = receipt
    reuse_fix_context = (not amendment_scope and preparation is not None and preparation['replay']
                         and 'fix_list_context' in result
                         and (preparation.get('kind') == 'shift.update'
                              or (preparation.get('kind') in ('workspace.create', 'series.expand')
                                  and preparation['inputs'].get('fix_list_context_stamp') == _fix_list_context_stamp(data))))
    complete(result, workspace.validation, workspace.accepted_issues or [],
             result['fix_list_context'] if reuse_fix_context else None)
    if reviewed_candidate and (workspace.validation or {}).get('review_item_decisions'):
        result['review_item_decisions'] = workspace.validation['review_item_decisions']
    if store:
        workspace.validation = result
    hand_over()
    return public(result)


def complete_check(check, data, options):
    from .rota_summary import reusable_check
    from packages.domain.weekly_rounds import verified_rounds
    return (reusable_check(check, data['fingerprint'], options)
            and verified_rounds(data, check)
            and {row['shift_id'] for row in check['coverage']} == set(data['focus_ids']))


def background_checks_available(db):
    tx = db.get_transaction()
    cached = db.info.get('_background_checks_available')
    if cached is not None and cached[0] is tx:
        return cached[1]
    from .operations import worker_state
    available = worker_state(db, command_time(db))['worker_liveness'] == 'running'
    db.info['_background_checks_available'] = (tx, available)
    return available


def _rule_mask_token_basis(data):
    """Compact manifest-and-demand basis for rule_map.mask_token without serializing full snapshots."""
    manifest_info = data.get('input_manifest')
    components = manifest_info.get('components') if isinstance(manifest_info, dict) else None
    if not isinstance(components, dict):
        return None
    from packages.domain.recurrence import usual_assignee_ids
    focus = set(data.get('focus_ids') or ())
    workspace = {key: value for key, value in data['workspace'].items()
                 if key not in ('revision', 'content_revision', 'last_edited_by', 'submitted_fingerprint')}
    own_demand = [
        (row['id'], row['start'], row['end'], row['location_id'], row['assignment_type_id'],
         row.get('type_revision'), bool(row.get('cancelled')), bool(row.get('closed')),
         row.get('service_ids'), row.get('attributes'), row.get('series_id'),
         row.get('series_revision'), row.get('occurrence_on'), bool(row.get('template_skipped')),
         sorted(usual_assignee_ids(row)))
        for row in data['shifts'] if row['id'] in focus
    ]
    org = data.get('organisation') or {}
    return {
        'v': 1,
        'mandatory': components.get('mandatory_inputs'),
        'objective': components.get('objective_inputs'),
        'toolchain': components.get('toolchain'),
        'input_revision': org.get('input_revision'),
        'availability_revision': org.get('availability_revision'),
        'people': sorted(data.get('people') or ()),
        'workspace': workspace,
        'operational': bool(data.get('operational')),
        'draft_policy_basis': data.get('_draft_policy_basis'),
        'baseline': (data.get('baseline') or {}).get('hash'),
        'source_bindings': data.get('source_bindings'),
        'policy_seed_lines': data.get('policy_seed_lines'),
        'own': own_demand,
    }


def _with_mask_token_basis(data):
    basis = _rule_mask_token_basis(data)
    return {**data, '_mask_token_basis': basis} if basis is not None else data


def assignment_reply_available(db, command, *, workspace=None, row=None, service_ids=None):
    """Choose execution strategy only; the writer repeats every admission and authority check.

    A session edit keeps this path with its preview's stamp or fingerprint: the writer checks either before saving."""
    if command.preview_job_id or command.expected_fingerprint and command.kind != 'shift.update':
        return False
    if command.kind in {'workspace.undo', 'workspace.redo'}:
        workspace = workspace or db.scalar(
            select(m.Workspace)
            .options(defer(m.Workspace.validation), defer(m.Workspace.review_snapshot))
            .where(m.Workspace.id == command.target_id)
        )
        if (workspace is None or workspace.status != 'draft' or workspace.base_publication_id
                or not background_checks_available(db)):
            return False
        if command.kind == 'workspace.undo':
            target = undo_target(db, workspace)
            change = db.get(m.ChangeSet, target.id) if target else None
        else:
            change = db.scalar(latest_change(workspace, m.ChangeSet))
            if change is not None and not change.before_snapshot.get('_undo_of'):
                return False
        if change is None:
            return False
        current = workspace_content(db, workspace)
        target = change.before_snapshot
        return _participant_only_snapshot(target, current)
    if command.kind == 'draft.move':
        value = s.DraftMove.model_validate(command.payload)
        if workspace is None:
            ws_row = db.execute(select(m.Workspace.status, m.Workspace.base_publication_id)
                                .where(m.Workspace.id == value.workspace_id)).first()
            return bool(ws_row and ws_row.status == 'draft' and not ws_row.base_publication_id
                        and background_checks_available(db))
        return bool(workspace.status == 'draft' and not workspace.base_publication_id
                    and background_checks_available(db))
    if command.kind != 'shift.update':
        return False
    value = s.ShiftEdit.model_validate(command.payload)
    if row is None:
        row = db.execute(select(
            m.Shift.workspace_id, m.Shift.type_revision, m.Shift.assignment_type_id,
            m.Shift.location_id, m.Shift.start, m.Shift.end, m.Shift.attributes,
        ).where(m.Shift.id == value.shift_id)).first()
    if workspace is None:
        workspace = db.execute(select(m.Workspace.id, m.Workspace.base_publication_id)
                               .where(m.Workspace.id == value.workspace_id)).first()
    typ_revision = db.scalar(select(m.AssignmentType.revision).where(m.AssignmentType.id == value.assignment_type_id))
    if not (row and workspace and typ_revision is not None and row.workspace_id == workspace.id
            and not workspace.base_publication_id and typ_revision == row.type_revision
            and value.assignment_type_id == row.assignment_type_id
            and row.location_id == value.location_id and aware(row.start) == value.start and aware(row.end) == value.end
            and row.attributes == value.attributes):
        return False
    current_services = (set(service_ids) if service_ids is not None else
                        set(db.scalars(select(m.ShiftService.service_id).where(m.ShiftService.shift_id == value.shift_id))))
    return current_services == set(value.service_ids) and background_checks_available(db)


def _participant_only_snapshot(target, current):
    """Whether an Undo/Redo changes assignment rows only, with no session/rule drift."""
    before_workspace, after_workspace = target.get('workspace') or {}, current.get('workspace') or {}
    ignored_workspace = {'revision', 'content_revision', 'last_edited_by', 'submitted_fingerprint', 'validation'}
    if {key: value for key, value in before_workspace.items() if key not in ignored_workspace} != {
            key: value for key, value in after_workspace.items() if key not in ignored_workspace}:
        return False
    before_rows = {row['id']: row for row in target.get('shifts') or []}
    after_rows = {row['id']: row for row in current.get('shifts') or []}
    if set(before_rows) != set(after_rows):
        return False
    ignored_row = {'participants', 'revision', 'series_modified'}
    changed = False
    for shift_id, before in before_rows.items():
        after = after_rows[shift_id]
        if {key: value for key, value in before.items() if key not in ignored_row} != {
                key: value for key, value in after.items() if key not in ignored_row}:
            return False
        changed |= before.get('participants') != after.get('participants')
    return changed


def pending_assignment_check(db, workspace, before, *, admission=None):
    """Non-blocking findings belong to the worker; preserve current overlap flags in the edit reply."""
    from packages.domain.overlap import per_session_overlaps
    from packages.domain.validation_scope import assignment_scope, bounded_assignment_scope
    data = admission[1] if admission is not None else snapshots.overlap_projection_inputs(db, workspace, workspace_shifts(db, workspace.id))
    focus = set(data['focus_ids'])
    current = [row for row in data['shifts'] if row['id'] in focus]
    old = {row['id']: row for row in before['shifts']}
    changed = [row for row in current if row['participants'] != old[row['id']]['participants']]
    scope = admission[0].get('_assignment_settle_scope') if admission is not None else None
    if scope is None:
        before_rows = [old[row['id']] for row in changed]
        scope = data.pop('_pending_scope', None) or (
            bounded_assignment_scope(_with_mask_token_basis(data), before_rows, changed, masks=rule_masks(db, workspace))
            if admission is not None else assignment_scope(data, before_rows, changed))
    if scope is None:
        return None
    # Names decorate conflicts only; no rule, scoring or diagnostic graph is needed.
    if admission is None:
        data['people'] = {pid: {'id': pid, 'display_name': name} for pid, name in db.execute(
            select(m.Person.id, m.Person.display_name).where(m.Person.organisation_id ==
                db.get(m.Department, workspace.department_id).organisation_id))}
        data['services'] = {sid: {'id': sid, 'name': name} for sid, name in db.execute(
            select(m.Service.id, m.Service.name).where(m.Service.department_id == workspace.department_id))}
        from .read_projections import input_stamp
        data['fingerprint'] = input_stamp(db, workspace)
    data['workspace'] = record(workspace, exclude=('validation',))
    old_data = data.get('_admitted_baseline')
    if old_data is None:
        old_data = with_series_state({**data, 'shifts': before['shifts'] +
            [row for row in data['shifts'] if row['id'] not in focus]})
    flags = per_session_overlaps({**data, 'focus_ids': scope['shifts']}, focus_ids=focus)
    old_flags = per_session_overlaps({**old_data, 'focus_ids': scope['shifts']}, focus_ids=focus)
    data['_command_overlap_flags'] = flags, old_flags
    return (admission[0] if admission is not None else
            {'scope': 'command_changes', '_command_scope': scope, 'findings': [], 'coverage': []}), data


def assignment_check(db, workspace, before, *, shared_inputs=None):
    """Only assignment edits may defer the complete check; structural/configuration changes stay synchronous."""
    if (workspace.base_publication_id or db.info.get('bulk') is not None or db.info.get('_planner_preview')
            or not background_checks_available(db)):
        return None
    data = domain_snapshot(db, workspace, shared_inputs=shared_inputs)
    if assignment_check_scope(data, before) is None:
        return None
    from packages.domain.validation_scope import bounded_assignment_scope, evaluate_assignments
    focus = set(data['focus_ids'])
    current = [row for row in data['shifts'] if row['id'] in focus]
    old = {row['id']: row for row in before['shifts']}
    changed = [row for row in current if row['participants'] != old[row['id']]['participants']]
    scope = bounded_assignment_scope(_with_mask_token_basis(data), [old[row['id']] for row in changed], changed, masks=rule_masks(db, workspace))
    if scope is None:
        return None
    def compute():
        from packages.domain.overlap import per_session_overlaps
        old_data = with_series_state({**data, 'shifts': before['shifts'] +
            [row for row in data['shifts'] if row['id'] not in focus]})
        return (evaluate_assignments(data, scope),
                per_session_overlaps({**data, 'focus_ids': scope['shifts']}, focus_ids=focus),
                per_session_overlaps({**old_data, 'focus_ids': scope['shifts']}, focus_ids=focus))
    result, flags, old_flags = command_compute(db, 'assignment_validation', data, compute,
        options={k: sorted(v) if isinstance(v, set) else v for k, v in scope.items()})
    data = {**data, '_command_overlap_flags': (flags, old_flags)}
    return result, data


def count_findings(result):
    """Make a partial check's verdict and counts describe its own findings; its scope still marks it partial."""
    result['error_count'] = sum(f['severity'] == 'error' for f in result['findings'])
    result['warning_count'] = sum(f['severity'] == 'warning' for f in result['findings'])
    result['valid'] = not result['error_count']


def defer_complete_check(db, actor, workspace, previous, result, data, change):
    """Keep historical whole-rota evidence visibly stale until the ordinary worker replaces it."""
    from packages.domain.coverage import PENDING_ASSIGNMENT_COVERAGE
    from packages.domain.rota_summary import fix_list_context, remember_fix_list
    scope = result.pop('_command_scope')
    deferred_limits = result.pop('_assignment_settle_scope', None) is not None
    checked_scope = 'engine_version' in result
    preparation = db.info.get('_planning_preparation')
    from .issues import issue_key
    fresh_keys = {issue_key(f) for f in result['findings']}
    findings = [f for f in previous.get('findings', []) if not checked_scope or (
        f.get('shift_id') not in scope['shifts'] and f.get('person_id') not in scope['people'] and issue_key(f) not in fresh_keys)]
    pending_reply = db.info.get('_assignment_reply')
    admitted_coverage = result['coverage']
    refreshed = {row['shift_id'] for row in admitted_coverage}
    coverage = [row for row in previous.get('coverage', [])
                if row['shift_id'] not in (refreshed if pending_reply else scope['shifts'])]
    # The complete result belongs to its old fingerprint; never represent a partial check as fresh evidence.
    held = {key: value for key, value in previous.items()
            if key not in INTERNAL_CHECK_KEYS | {
                'score', 'checking', 'display_pending', 'stale_since', 'stale_shift_ids', PENDING_ASSIGNMENT_COVERAGE}}
    held.update(scope='command_changes', fingerprint=previous.get('fingerprint', ''),
                findings=previous.get('findings', []), coverage=previous.get('coverage', []))
    scoped_quota = result.get('quota_report')
    previous_quota = previous.get('quota_report')
    merged_quota = previous_quota
    if checked_scope and scoped_quota is not None:
        from packages.domain.quotas import counting_key
        if isinstance(previous_quota, dict):
            if pending_reply and deferred_limits:
                def _quota_row_key(row):
                    return (row.get('person_id'), row.get('policy_id'), row.get('starts_on'), row.get('ends_on'),
                            row.get('comparison'), row.get('line_id'), repr(row.get('count_bucket')))
                fresh_quota_keys = {_quota_row_key(row) for row in scoped_quota.get('rows', [])}
                kept_rows = [row for row in previous_quota.get('rows', []) if _quota_row_key(row) not in fresh_quota_keys]
            else:
                kept_rows = [row for row in previous_quota.get('rows', []) if row.get('person_id') not in scope['people']]
            merged_rows = kept_rows + list(scoped_quota.get('rows', []))
            merged_rows.sort(key=lambda row: (str(row.get('display_name', '')).casefold(),
                                              row.get('person_id', ''), row.get('policy_id', ''), counting_key(row)))
            merged_quota = {
                **previous_quota,
                **{key: scoped_quota[key] for key in ('metric_version', 'timezone', 'basis', 'source_state')
                   if key in scoped_quota},
                'fingerprint': scoped_quota.get('fingerprint', previous_quota.get('fingerprint')),
                'complete': bool(previous_quota.get('complete', True) and scoped_quota.get('complete', True)),
                'rows': merged_rows,
            }
        else:
            merged_quota = scoped_quota
    result = {**held, 'findings': findings + result['findings'], 'coverage': coverage + admitted_coverage,
              **({'quota_report': merged_quota} if merged_quota is not None else {})}
    if pending_reply:
        # Undo and Redo can invalidate pending rows without returning new admission coverage.
        invalidated = scope['shifts'] | refreshed
        pending_coverage = [row for row in previous.get(PENDING_ASSIGNMENT_COVERAGE, ())
                            if row['shift_id'] not in invalidated] + admitted_coverage
        stale_since = previous.get('stale_since') or command_time(db).isoformat()
        affected = (set(previous.get('stale_shift_ids') or ()) | scope['shifts']) & set(data['focus_ids'])
        pending = {'stale_since': stale_since, 'stale_shift_ids': sorted(affected)}
        stored = {**held, **pending, 'display_pending': True, PENDING_ASSIGNMENT_COVERAGE: pending_coverage,
                  **({'quota_report': merged_quota} if merged_quota is not None else {})}
        if deferred_limits:
            from packages.domain.draft_assignment_rules import retain_assignment_edit
            stored['fix_list_state'] = retain_assignment_edit(held.get('fix_list_state') or {}, scope['people'], change.id)
        result.update(pending)
        count_findings(result)
        summary = (previous.get('fix_list_delta') or {}).get('summary')
        result['fix_list_delta'] = {'cleared': [], 'new': [], 'changed': [], 'causes': [],
                                    'summary': {**summary, 'checking': True, 'stale': True} if summary else None}
    else:
        result['fix_list_context'] = fix_list_context(data)
        count_findings(result)
        result['evaluated_at'] = m.now().isoformat()
        remember_fix_list(previous, result, accepted_issues=workspace.accepted_issues or [],
                          summary_cache=(db.info.get('_planning_preparation') or db.info.get('_generation_plan') or {}).get('summary_cache'))
        stored = result
    workspace.validation = stored
    if preparation is None or preparation['replay']:
        if pending_reply:
            job = _queue_edit_validation(db, actor, workspace)
        else:
            job = _queue_edit_validation(db, actor, workspace,
                                         {k: v for k, v in data.items()
                                          if k not in ('_command_overlap_flags', '_admitted_baseline')})
        # The caller takes this at once, so a retried or replayed pass never sees an earlier attempt's job.
        db.info['_edit_validation_job_id'] = job.id
    return {k: v for k, v in result.items() if k not in INTERNAL_CHECK_KEYS}


def assignment_check_scope(data, before):
    """Assignment-only edits invalidate their sessions and simultaneous pooled-cover/supervision peers."""
    focus = set(data['focus_ids'])
    now = {row['id']: row for row in data['shifts'] if row['id'] in focus}
    old = with_series_state({**data, 'shifts': before['shifts'], 'focus_ids': list(now)})['shifts']
    if {row['id'] for row in old} != set(now):
        return None
    changed = []
    for row in old:
        current = now[row['id']]
        if ({key: value for key, value in row.items() if key not in ASSIGNMENT_FIELDS}
                != {key: value for key, value in current.items() if key not in ASSIGNMENT_FIELDS}):
            return None
        if row['participants'] != current['participants']:
            changed.append(current)
    spans = [(aware(row['start']), aware(row['end'])) for row in changed]
    return {sid for sid, row in now.items()
            if any(aware(row['start']) < b and a < aware(row['end']) for a, b in spans)}


def assignment_validation_scope(data, before, previous):
    """Share complete receipts only across participant edits with identical canonical inputs."""
    if '_session_parts' not in previous:
        return None
    before_workspace = before.get('workspace')
    if before_workspace is None:
        return None
    for key in ('starts_on', 'ends_on', 'rule_adjustments', 'target_overrides'):
        if before_workspace.get(key, []) != data['workspace'].get(key, []):
            return None
    prior_manifest = previous.get('input_manifest') or {}
    # Saved checks keep only aggregate hashes. Bind the full before sources to the saved token.
    before_manifest = before.get('input_manifest') or prior_manifest
    current_manifest = data['input_manifest']
    old_components = prior_manifest.get('components') or {}
    before_sources = before_manifest.get('sources')
    current_sources = current_manifest.get('sources')
    if (before_manifest.get('token') != prior_manifest.get('token')
            or (before_manifest.get('token') and not before_sources)
            or (current_manifest.get('token') and not current_sources)):
        return None
    capacity_source = 'place_capacity:own_duties'
    before_capacity = (before_sources or {}).get(capacity_source, {}).get('hash')
    current_capacity = (current_sources or {}).get(capacity_source, {}).get('hash')
    if (before_capacity != current_capacity
            or any(old_components.get(key) != current_manifest['components'][key]
                   for key in ('mandatory_inputs', 'objective_inputs', 'toolchain'))):
        return None
    if assignment_check_scope(data, before) is None:
        return None
    from packages.domain.validation_scope import bounded_assignment_scope
    old = {row['id']: row for row in before['shifts']}
    changed = [row for row in data['shifts'] if row['id'] in old
               and row['participants'] != old[row['id']]['participants']]
    scope = bounded_assignment_scope(data, [old[row['id']] for row in changed], changed)
    if scope is None:
        return None
    if '_person_parts' not in previous:
        scope['people'] = set(data['people'])
    return {**scope, 'complete': True, 'previous': previous}


def observation_neutral_edit(db, workspace, before):
    """Whether this draft edit cannot change what other drafts observe, so it need not move the organisation."""
    from apps.api.db import overtime_offer_organisations
    from .overtime_availability import draft_observations_unchanged
    if not overtime_offer_organisations(db, {workspace.department_id}):
        # Nothing observes this department's drafts, so the flush that saves this edit need not ask again.
        # Edits a batch holds back from the query prove nothing: that flush asks for itself.
        return db.autoflush
    return draft_observations_unchanged(db, workspace, before)


def changed(db, actor, workspace, before, reason, *, content_changed=True, undoable=True,
            external_snapshot=None, shared_inputs=None, prepared=None, defer_assignments=False, review_rejection=False,
            staffed_creation=False, generation_apply=False, allow_large_reply_delta=False, edit_action=None,
            edit_sources=None, session_count=None):
    """Every draft edit: one ChangeSet (one Undo) and an admission check. The reply says what changed, the same for a forward
    edit, an undo and a Resolve issues batch: the rota and its health summary, the sessions changed or removed, and the
    issues that came and went, so the open page patches it in place instead of reading the rota again."""
    from .planning_groups import guard_changes
    guard_changes(db, actor, workspace, before, review_rejection=review_rejection, generation_apply=generation_apply)
    from .issues import issue_key, issue_changes
    previous_validation = workspace.validation or {}
    previous = workspace.validation or {}
    if preparation := db.info.get('_planning_preparation'):
        # Check metadata is derived, not an edit. Keep the incremental baseline stable
        # across preparation and replay; canonical inputs and revision still gate the write.
        previous = preparation['validation_baselines'].setdefault(workspace.id, previous)
    incremental = (before, previous) if INTERNAL_CHECK_KEYS <= previous.keys() else None
    issues_before = {issue_key(f) for f in (workspace.validation or {}).get('findings', [])}
    if any(before['workspace'][key] != getattr(workspace, key).isoformat() for key in ('starts_on', 'ends_on')):
        from .workspace_access import access_record
        if access_record(db, workspace)['purpose'] != 'sandbox':
            require_no_override_overlap(db, workspace, workspace.starts_on, workspace.ends_on)
    neutral = content_changed and observation_neutral_edit(db, workspace, before)
    previous_revision = workspace.revision
    workspace.revision += 1
    if (hints := db.info.get('_baseline_hints')) is not None and (workspace.id, previous_revision) in hints:
        hints[(workspace.id, workspace.revision)] = hints[(workspace.id, previous_revision)]
    if content_changed:
        workspace.content_revision += 1
        workspace.submitted_fingerprint = None
        marks = db.info.setdefault('_observation_neutral_content', {})
        if neutral:
            marks[workspace.id] = workspace.content_revision
        else:
            marks.pop(workspace.id, None)
    if (parents := db.info.get('_request_parents')) is not None:
        # The command bus stamps the reply from this row's saved revision: keep it rather than read it again.
        parents[m.Workspace, workspace.id] = workspace
    if not review_rejection:
        workspace.last_edited_by = actor.identity_id
    else:
        before = {**before, '_review_action': 'return'}
    bulk = db.info.get("bulk")
    edit_action = edit_action or db.info.get('_draft_edit_action')
    changes = bulk.setdefault("workspace_changes", {}) if bulk is not None else {}
    change = changes.get(workspace.id) if undoable else None
    # A failed preview savepoint expunges a newly created change set; never reuse that entry.
    if change is not None and change in db and not change.undone:
        change.resulting_content_revision = workspace.content_revision
        edit_action = 'bulk.apply'
        if change.before_snapshot.get('_edit_action') != edit_action:
            change.before_snapshot = {**change.before_snapshot, '_edit_action': edit_action}
    else:
        change = m.ChangeSet(id=m.uid(), workspace_id=workspace.id,
                             before_snapshot={**before, '_edit_action': edit_action} if undoable and edit_action else before,
                             resulting_content_revision=workspace.content_revision,
                             actor_id=actor.identity_id, reason=reason, undone=not undoable)
        db.add(change)
        if bulk is not None and undoable:
            changes[workspace.id] = change
    # `session_count`: a caller that read every session in this transaction and knows exactly how many it added.
    count = session_count if session_count is not None else db.scalar(
        select(func.count()).select_from(m.Shift).where(m.Shift.workspace_id == workspace.id))
    require(count <= MAX_SHIFTS, "WORKSPACE_LIMIT", f"A workspace is bounded to {MAX_SHIFTS} sessions")
    now, captured = [], []  # reuse the check's batched inputs for flags and both changed peers
    trial = db.info.get('_preview_trial')
    overlap_witness = {}
    delta_scope = validation_job_id = None
    pending_reply = bool(db.info.get('_assignment_reply') and defer_assignments)
    assignment_prepared = defer_assignments and (prepared is None or pending_reply)
    if pending_reply:
        prepared = pending_assignment_check(db, workspace, before, admission=prepared)
        pending_reply = prepared is not None
    elif assignment_prepared:
        prepared = assignment_check(db, workspace, before, shared_inputs=shared_inputs)
    if prepared is None:
        overlap_result = {}
        result = revalidate(db, workspace, now, data_out=captured, external_snapshot=external_snapshot,
                            shared_inputs=shared_inputs, edit_sources=edit_sources,
                            _overlap_witness=overlap_witness, _incremental=incremental, _skip_rounds=True,
                            # Preview replies use content and findings, without per-session flags.
                            _overlap_before=None if db.info.get('_planner_preview') else before,
                            _overlap_output=overlap_result, trial=trial,
                            creation_before=before if staffed_creation else None,
                            final_compute=(db.info.get('_planning_preparation') or {}).get('kind')
                                in {'shift.action', 'shift.copy', 'series.expand', 'shift.update',
                                    'workspace.context', 'workspace.undo', 'workspace.redo'})
        if overlap_result:
            db.info['_command_overlap_flags'] = overlap_result['flags']
    else:
        result, data = prepared
        proposed = data
        if not assignment_prepared:
            # The caller has written its sessions and people. The rota row waits, to be saved once with its check below.
            with db.no_autoflush if generation_apply else nullcontext():
                saved = workspace_shifts(db, workspace.id)
            data = with_series_state({**data, 'shifts': saved +
                    [s for s in data['shifts'] if s['id'] not in set(data['focus_ids'])]})
        from packages.domain.input_manifest import FIELDS, manifest, project, shift_input
        if not pending_reply:
            if db.info.get('_generation_plan'):
                # Every other input is the stamped detached graph; compare the saved semantic content once.
                fields = (*FIELDS['workspace'], 'content_revision')
                matched = (project(record(workspace, exclude=('validation',)), fields) == project(proposed['workspace'], fields)
                    and {row['id']: shift_input(row) for row in data['shifts']} ==
                        {row['id']: shift_input(row) for row in proposed['shifts']})
                require(matched, 'RECONCILIATION_MISMATCH',
                        'The saved batch differs from the reviewed plan; the proposal is retained', 409)
                current_manifest = proposed['input_manifest']
            else:
                current_manifest = manifest(data)
            require(current_manifest['token'] == data['fingerprint'], 'RECONCILIATION_MISMATCH',
                    'The saved batch differs from the reviewed plan; the proposal is retained', 409)
            result = {**result, 'fingerprint': current_manifest['token'], 'evaluated_at': m.now().isoformat(), 'input_manifest': _check_manifest(current_manifest)}
            from packages.domain.rota_summary import fix_list_context, remember_fix_list
            result['fix_list_context'] = fix_list_context(data)
            remember_fix_list(previous, result, accepted_issues=workspace.accepted_issues or [],
                              summary_cache=(db.info.get('_planning_preparation') or db.info.get('_generation_plan') or {}).get('summary_cache'))
        focus_ids = set(data['focus_ids'])
        now.extend(s for s in data['shifts'] if s['id'] in focus_ids)
        captured.append(data)
        if result.get('scope') == 'command_changes':
            delta_scope = result.get('_command_scope') or {}
            overlap_focus = result['_command_scope']['shifts']
            result = defer_complete_check(db, actor, workspace, previous, result, data, change)
            validation_job_id = db.info.pop('_edit_validation_job_id', None)
            captured[-1] = {**data, '_changed_overlap_focus': overlap_focus}
        else:
            workspace.validation = result
            db.flush()  # The rota, its check and this change set together; later readers name the change by its id.
    data = captured[0]
    current_fingerprint = data.get('fingerprint') or ''
    current_organisation = data.get('organisation') or {}
    from .planning_groups import record_group_changes
    if pending_reply:
        from .workspace_access import access_record
        if access_record(db, workspace)['purpose'] == 'integrated':
            # Group provenance still uses the canonical dated Conditions inputs, without fairness or scoring.
            org = db.get(m.Organisation, db.get(m.Department, workspace.department_id).organisation_id)
            group_data = {**data, **snapshots.snapshot_inputs(db, org)}
            record_group_changes(db, workspace, change, before, group_data)
    else:
        record_group_changes(db, workspace, change, before, data)
    focus_ids = set(data['focus_ids'])
    previous_ids = {row['id'] for row in before['shifts']}
    # Compare both sides with the same derived recurrence state, without changing the stored Undo snapshot.
    admitted_baseline = data.pop('_admitted_baseline', None)
    if admitted_baseline is not None and len(admitted_baseline['shifts']) == len(before['shifts']) + (len(data['shifts']) - len(focus_ids)):
        old_data = {**admitted_baseline, 'focus_ids': previous_ids}
    else:
        old_data = with_series_state({**data,
            'shifts': before['shifts'] + [row for row in data['shifts'] if row['id'] not in focus_ids],
            'focus_ids': previous_ids})
    was = {row['id']: row for row in old_data['shifts'][:len(before['shifts'])]}
    if db.info.get('_planner_preview'):
        # Impact comparisons consume content only; the complete check still supplies actionable findings.
        from .series_conflicts import finding_actions
        if trial is not None:
            trial.before, trial.sessions = before, now
        return {'workspace': record(workspace, exclude=('validation',)),
                'validation': finding_actions(db, actor, result),
                'shifts': [row for row in now if was.get(row['id']) != row],
                'removed_shift_ids': sorted(set(was) - {row['id'] for row in now})}
    from packages.domain.overlap import per_session_overlaps
    from .series_conflicts import session_actions, finding_actions
    overlap_focus = data.get('_changed_overlap_focus')
    overlap_data = {**data, 'focus_ids': overlap_focus} if overlap_focus is not None else data
    old_overlap_data = {**old_data, 'focus_ids': overlap_focus} if overlap_focus is not None else old_data
    if '_command_overlap_flags' in db.info:
        flags, old_flags = db.info.pop('_command_overlap_flags')
    elif '_command_overlap_flags' in data:
        flags, old_flags = data['_command_overlap_flags']
    else:
        def compute_overlap_flags():
            current = per_session_overlaps(overlap_data, conflicts=overlap_witness.get('conflicts'), focus_ids=focus_ids)
            previous = per_session_overlaps(old_overlap_data, focus_ids=previous_ids) if previous_ids else {}
            return current, previous
        flags, old_flags = command_compute(db, 'overlap_flags', overlap_data, compute_overlap_flags,
            options={'focus_ids': sorted(focus_ids), 'previous_focus_ids': sorted(previous_ids)})
    before_rows = [{**row, 'double_booking_conflicts': old_flags[row['id']]} if old_flags.get(row['id']) else row
                   for row in was.values()]
    now = [{**row, 'double_booking_conflicts': flags.get(row['id'], [])}
           if flags.get(row['id']) or old_flags.get(row['id']) else row for row in now]
    was = {r['id']: r for r in before_rows}
    live_types = (edit_sources.get('shared_inputs') or {}).get('types') if isinstance(edit_sources, dict) else None
    changed_rows = snapshots.project_draft_type_labels(
        db, workspace, [row for row in now if was.get(row['id']) != row], live_types=live_types)
    changed_rows = session_actions(db, actor, changed_rows, disclose=False)
    result = finding_actions(db, actor, {**result, **({'checking': True} if pending_reply else {})})
    delta = edit_delta(before, workspace, changed_rows, sorted(set(was) - {r['id'] for r in now}),
                       previous_validation, result, scope=locals().get('delta_scope'),
                       current_fingerprint=current_fingerprint,
                       current_input_revision=current_organisation.get('input_revision'),
                       current_availability_revision=current_organisation.get('availability_revision'),
                       bounded=not (generation_apply or allow_large_reply_delta),
                       validation_job_id=validation_job_id if pending_reply else None)
    target = change if undoable else undo_target(db, workspace)
    # A command receipt must not retain a colleague's identity. The detail read projects it for the viewer.
    workspace_record = {**record(workspace, exclude=("validation",)), 'can_undo': target is not None,
                        'undo_edit': describe_undo_target(db, actor, workspace, target, action=edit_action)
                        if target is not None and target.actor_id == actor.identity_id else None}
    if undoable:
        workspace_record['undo_change_id'] = change.id
    from .people import with_adjustment_names
    workspace_record = with_adjustment_names(db, actor, workspace_record)
    can_redo = (workspace.status == 'draft' and workspace.archived_at is None
                and bool(change.before_snapshot.get('_undo_of')) and change.actor_id == actor.identity_id)
    reply = {"workspace": workspace_record, "validation": result,
             "shifts": changed_rows, "removed_shift_ids": sorted(set(was) - {r['id'] for r in now}),
             'fix_list_delta': result['fix_list_delta'],
             "issues": issue_changes(issues_before, {issue_key(f): f for f in result['findings']}),
             "can_redo": can_redo,
             "delta": delta}
    if pending_reply:
        prior_summary = result['fix_list_delta']['summary']
        return {**reply, 'health': {'checked': False, 'score': None,
                **({'summary': {'fix_list': {'summary': prior_summary}}} if prior_summary else {})}}
    from packages.domain.rota_summary import rota_summary
    summary = rota_summary(result, accepted_issues=workspace.accepted_issues or [], compact=True,
                           cache=(db.info.get('_planning_preparation') or db.info.get('_generation_plan') or {}).get('summary_cache'))
    return {**reply, 'health': health(workspace, validation=result, summary=summary),
            # An edit's Fix list is `fix_list_delta`: the whole list grows with the rota (4.4 MB on a department's), and
            # the receipt stores this reply. `/fix-list` reads the whole one; an applied auto-schedule still carries it.
            **({'fix_list': rota_fix_list(workspace, validation=result, summary=summary)} if generation_apply else {})}


def rota_fix_list(workspace, *, validation=None, summary=None):
    from .acknowledged_gaps import projection
    return projection(workspace, validation, summary=summary)


def health(workspace, *, validation=None, summary=None, summary_cache=None):
    """A short summary of the stored rota check, so lists can say what needs doing without loading the rota."""
    v = (workspace.validation if validation is None else validation) or None
    if not v:
        return {"checked": False}
    from packages.domain.rota_summary import rota_summary
    if summary is None:
        summary = rota_summary(v, accepted_issues=getattr(workspace, 'accepted_issues', None) or [], compact=True,
                               cache=summary_cache)
    return {"checked": True, "valid": summary['valid'], "errors": summary['issues']['blocking'],
            "warnings": summary['issues']['advisory'], "open_places": summary['places_open'],
            "staffed": len({r['shift_id'] for r in v.get('coverage', []) if r['status'] in ('covered', 'gap')}),
            "score": (summary['score'] or {}).get('score'),
            "summary": {**{k: v for k, v in summary.items() if k not in ('sessions', 'findings', 'score', 'fix_list', 'observations', 'repair_tasks', 'cause_groups')},
                        'fix_list': {'summary': {**summary['fix_list']['summary'],
                                                 'check_status': None, 'check_queued_at': None}}},
            "uncapped_score": (summary['score'] or {}).get('uncapped_score'),
            "capped": (summary['score'] or {}).get('capped', False)}


def seat_currency(db, actor, workspaces):
    """What a reply's reader-bound detail was saved at: each edited rota's revision and the scheduling and
    availability inputs. The command bus records it on a top-level reply and its receipt only (never on a nested reply,
    a job result or a response); the detail is projected later only while all of them are still current
    (`seat_projections`)."""
    organisation = db.get(m.Organisation, actor.organisation_id)
    return {'revisions': {workspace.id: workspace.revision for workspace in workspaces},
            'input_revision': organisation.input_revision, 'availability_revision': organisation.availability_revision}


REREAD = {'workspace_reread_required': True, 'delta': None, 'shifts': [], 'removed_shift_ids': []}
REREAD_DROPPED = ('seat_currency', 'fix_list_delta', 'fix_list', 'issues', 'validation', 'health', 'plan')
ACKNOWLEDGED = ('id', 'revision', 'content_revision', 'undo_change_id', 'can_undo')
# `undo_edit` names no one (`describe_undo_target` without `show_name`): its Undo's id, revision, label and time.
REREAD_WORKSPACE = (*ACKNOWLEDGED, 'undo_edit')
# A bulk reply (`bulk.apply`) carries each child command's reply under both `items[].results[]` and `rows[].results[]`.
BULK_ROWS = ('items', 'rows')
# What a stale bulk reply keeps: its counts and each row's outcome. Row records, before and after values, issues, the
# batch's commands and its Undo or Redo can name people or findings (an issue key carries its person's id). A row's
# target is kept only when proved (`proved_targets`): a person's id, or an issue row's, derived from its issue key, is not.
BULK_REREAD = ('batch_id', 'count', 'item_kinds', 'counts', 'staged_count', 'message')
BULK_ROW_REREAD = ('index', 'result', 'undoable', 'reversible_count', 'irreversible_count')


def bulk_rows(result):
    """A bulk reply's rows (`items`, `rows`) as {key: rows}, or {} when no row carries child replies (`results`)."""
    groups = {key: result[key] for key in BULK_ROWS if isinstance(result, dict) and isinstance(result.get(key), list)}
    if not any(isinstance(row, dict) and isinstance(row.get('results'), list) for rows in groups.values() for row in rows):
        return {}
    return groups


def nested_replies(result):
    """A bulk reply's child command replies, from `items[].results[]` and `rows[].results[]` alike."""
    return [reply for rows in bulk_rows(result).values() for row in rows if isinstance(row, dict)
            for reply in (row.get('results') if isinstance(row.get('results'), list) else ())
            if isinstance(reply, dict)]


def reply_workspaces(result):
    """The rotas a reply edited: its own `workspace` and each child edit's in a bulk reply (with or without a merged
    patch), so the command bus stamps and each read checks every one of them."""
    replies = [result, *nested_replies(result)] if isinstance(result, dict) else []
    return sorted({reply['workspace']['id'] for reply in replies
                   if isinstance(reply.get('workspace'), dict) and reply['workspace'].get('id')})


def own_detail(reply):
    """Whether a reply itself, not a child reply, carries reader-bound detail: seated session rows or an issue
    resolution's plan."""
    return seated(reply) or isinstance(reply, dict) and 'plan' in reply


def _stage_entries(result):
    """Kept stage and review rows carried on a reply (`staged`, `reviews[]`)."""
    if not isinstance(result, dict):
        return []
    entries = []
    if isinstance(result.get('staged'), dict):
        entries.append(result['staged'])
    if isinstance(result.get('reviews'), list):
        entries.extend(row for row in result['reviews'] if isinstance(row, dict))
    return entries


def _stage_binding_workspaces(payload):
    """Every rota id proved by `bulk.WORKSPACE_SOURCE` markers inside a staged payload, and whether every marker is
    structurally sound (`workspace_id` a non-empty string, `revision` present as an int or None, and for an issue row
    its `issue_key` deriving that row's `target_id`). Never mutates `payload`."""
    from uuid import NAMESPACE_URL, uuid5
    from .bulk import WORKSPACE_SOURCE
    ids, valid = set(), True

    def collect(part, parent_target=None):
        nonlocal valid
        if isinstance(part, dict):
            if WORKSPACE_SOURCE in part:
                marker = part[WORKSPACE_SOURCE]
                if not isinstance(marker, dict):
                    valid = False
                else:
                    wid = marker.get('workspace_id')
                    rev = marker.get('revision')
                    if (not isinstance(wid, str) or not wid or 'revision' not in marker
                            or (rev is not None and (not isinstance(rev, int) or isinstance(rev, bool)))):
                        valid = False
                    elif marker.get('collection') == 'issues':
                        ikey = marker.get('issue_key')
                        if (not isinstance(ikey, str) or not ikey or not isinstance(parent_target, str)
                                or parent_target != str(uuid5(NAMESPACE_URL, wid + ikey))):
                            valid = False
                        else:
                            ids.add(wid)
                    else:
                        ids.add(wid)
            row_target = part.get('target_id') if isinstance(part.get('target_id'), str) else None
            for key, value in part.items():
                if key == WORKSPACE_SOURCE:
                    continue
                collect(value, row_target if key == 'payload' and row_target is not None else None)
        elif isinstance(part, list):
            for value in part:
                collect(value, None)

    collect(payload)
    return ids, valid


def staged_workspaces(result):
    """The rotas proved by any non-empty kept stage or review payload on `result`, and whether all markers are valid."""
    ids = set()
    for entry in _stage_entries(result):
        payload = entry.get('payload')
        if not payload:
            continue
        found, valid = _stage_binding_workspaces(payload)
        if not valid:
            return set(), False
        ids.update(found)
    return ids, True


def seat_workspaces(result):
    """The rotas whose currency and authority prove a reply's reader-bound detail (`reply_workspaces` and any kept
    stage bindings), or None when a reply carrying detail itself (`own_detail`) names no rota or a stage carries an
    invalid binding, in whichever row and order. Nothing then proves that detail, however current a sibling's rota is:
    the command bus stamps nothing and every read fails closed."""
    replies = [result, *nested_replies(result)] if isinstance(result, dict) else []
    if any(own_detail(reply) and not (isinstance(reply.get('workspace'), dict)
                                      and isinstance(reply['workspace'].get('id'), str) and reply['workspace']['id'])
           for reply in replies):
        return None
    staged_ids, valid = staged_workspaces(result)
    if not valid:
        return None
    return sorted(set(reply_workspaces(result)) | staged_ids)


def proved_workspaces(db, actor, workspace_ids):
    """Every named rota as this reader may read it now, in one query rather than one read per row: in their department,
    not withdrawn and visible to them (`workspace_access.visible_ids`, the boundary `scoped` checks for one rota). None
    when none is named or any one is not."""
    from .workspace_access import visible_ids
    ids = set(workspace_ids or ())
    if not ids:
        return None
    rows = list(db.scalars(select(m.Workspace)
        .options(defer(m.Workspace.validation), defer(m.Workspace.review_snapshot))
        .where(
            m.Workspace.id.in_(sorted(ids)), m.Workspace.department_id == actor.department_id,
            m.Workspace.id.in_(visible_ids(actor.identity_id, actor.permits('coordinator'))))))
    if {row.id for row in rows} != ids or any(getattr(row, 'withdrawn', False) for row in rows):
        return None
    return rows


def proved_targets(db, result, workspaces):
    """The bulk row targets a stale reread may still name, in one query: a rota just proved for this reader or a
    session in one. Any other target (a person, an issue row, whose id derives from its issue key and so from its
    person, a record elsewhere or one now gone) is unproved and dropped."""
    rotas = sorted(row.id for row in workspaces)
    targets = {row['target_id'] for rows in bulk_rows(result).values() for row in rows
               if isinstance(row, dict) and isinstance(row.get('target_id'), str)} - set(rotas)
    sessions = set(db.scalars(select(m.Shift.id).where(m.Shift.id.in_(sorted(targets)),
                                                       m.Shift.workspace_id.in_(rotas)))) if targets else set()
    return frozenset(rotas) | sessions


def staged_drafts_current(db, actor, payload):
    """Provisional restoration check: whether every rota a staged bulk change's rows are bound to
    (`bulk.WORKSPACE_SOURCE`: valid rota id, revision key present, and for an issue row its key matching its target)
    is one this reader may read now, in one query. A stage bound to no rota is unaffected (0 queries); revision and
    input currency are checked before exposure by `seat_projections`. Any malformed binding fails closed."""
    ids, valid = _stage_binding_workspaces(payload)
    if not valid:
        return False
    if not ids:
        return True
    from apps.api.auth import require_permission
    try:
        require_permission(actor, 'planning.read')
    except Problem:
        return False
    return proved_workspaces(db, actor, ids) is not None


def reread_workspace(reply):
    workspace = reply.get('workspace')
    return {key: workspace[key] for key in REREAD_WORKSPACE if key in workspace} if isinstance(workspace, dict) else None


def reread_fallback(result, targets=frozenset()):
    """A committed edit whose seats or plan cannot be projected for this authorised reader now (its rows are no
    longer current): `workspace_reread_required` with no patch and no rows, and no check, health, fix-list, issue or
    replacement-plan detail to apply, so the planner reads the rota afresh. The committed workspace keeps only its
    id, revision, content revision and Undo identity (no check, adjustments, accepted issues or people); the stored
    receipt is unchanged. Rows without this marker keep their usual meaning. A bulk reply keeps only its counts and
    each row's outcome (`BULK_REREAD`); a proved row (`targets`, from `proved_targets`) keeps `BULK_ROW_REREAD`, its
    target and its reduced child Undo identities, while an unproved row keeps only `{index, result}`, in `items` and
    `rows` alike."""
    groups = bulk_rows(result)
    if groups:
        kept = {key: result[key] for key in BULK_REREAD if key in result}
        for key, rows in groups.items():
            kept[key] = [
                ({**{field: row[field] for field in BULK_ROW_REREAD if field in row},
                  'target_id': row['target_id'],
                  'results': [{**({'workspace': workspace} if (workspace := reread_workspace(reply)) is not None
                                  else {}), **REREAD}
                              for reply in (row.get('results') if isinstance(row.get('results'), list) else ())
                              if isinstance(reply, dict)]}
                 if isinstance(row.get('target_id'), str) and row['target_id'] in targets
                 else {field: row[field] for field in ('index', 'result') if field in row})
                for row in rows if isinstance(row, dict)]
    else:
        kept = {key: value for key, value in result.items() if key not in REREAD_DROPPED}
    if (workspace := reread_workspace(result)) is not None:
        kept['workspace'] = workspace
    return {**kept, **REREAD}


def committed_acknowledgement(result):
    """Only that the edit committed, for a reader who may not read the rota now or when projecting failed: the
    rota's id, revision and Undo identity and the saved session's id, with the reread marker. No plan or person
    facts."""
    workspace = result.get('workspace') if isinstance(result.get('workspace'), dict) else {}
    return {'workspace': {key: workspace[key] for key in ACKNOWLEDGED if key in workspace},
            **({'shift_id': result['shift_id']} if result.get('shift_id') else {}), **REREAD}


def seated(result):
    """Whether a reply carries session rows with seats (`shifts` or `delta.shifts`)."""
    if not isinstance(result, dict):
        return False
    delta = result.get('delta') if isinstance(result.get('delta'), dict) else {}
    return any(isinstance(row, dict) and row.get('participants')
               for value in (result.get('shifts'), delta.get('shifts')) if isinstance(value, list) for row in value)


def has_seats(result):
    """Whether a reply carries reader-bound detail the command bus stamps (`seat_currency`) and each reply, replay and
    receipt read projects (`seat_projections`): seated session rows, an issue resolution's reply (`plan`, with or
    without seats), a bulk reply's child reply (`nested_replies`), or a kept stage bound to a draft."""
    if seated(result):
        return True
    if not isinstance(result, dict):
        return False
    if 'plan' in result or any(has_seats(reply) for reply in nested_replies(result)):
        return True
    ids, valid = staged_workspaces(result)
    return bool(ids) or not valid


def _currency_matches(actual, stored, *, allow_extra_rotas=False):
    if (not isinstance(stored, dict) or set(stored) != {'revisions', 'input_revision', 'availability_revision'}
            or not isinstance(stored.get('revisions'), dict)):
        return False
    if (stored['input_revision'] != actual['input_revision']
            or stored['availability_revision'] != actual['availability_revision']):
        return False
    expected = actual['revisions']
    if not allow_extra_rotas:
        return stored['revisions'] == expected
    return all(stored['revisions'].get(wid) == rev for wid, rev in expected.items())


def _proved_catalogue_targets(db, actor, undo, targets):
    """Of `targets`, the department catalogue records this reader may list now: the selection list's own read
    (`bulk_selection._base_query`: the catalogue's read roles, announcements and events for their managers only, this
    department, live rows, a programme lead's own programmes) narrowed by the catalogue list's author visibility
    (`source_visibility`). The reply's own Undo names each catalogue row's catalogue; a row it does not name, or one
    whose read is refused, stays unproved (people are proved on their own). One query per catalogue named."""
    from .bulk_selection import _base_query
    from .common import CATALOGUES
    from .notification_audience import source_visibility
    by_catalogue = {}
    undo_payload = undo.get('payload') if isinstance(undo, dict) else None
    items = undo_payload.get('items') if isinstance(undo_payload, dict) else None
    for item in items if isinstance(items, list) else ():
        if not isinstance(item, dict):
            continue
        payload = item.get('payload')
        catalogue = payload.get('catalogue') if isinstance(payload, dict) else None
        if (str(item.get('item_kind') or '').startswith('catalogue.') and item.get('target_id') in targets
                and catalogue in CATALOGUES and catalogue != 'people'):
            by_catalogue.setdefault(catalogue, set()).add(item['target_id'])
    proved = set()
    for catalogue, ids in sorted(by_catalogue.items()):
        try:
            query = _base_query(db, actor, catalogue)
        except Problem:
            continue
        model = CATALOGUES[catalogue]
        if model in (m.DepartmentContent, m.Event):
            visible = source_visibility(db, actor, model)
            if visible is not True:
                query = query.where(visible)
        proved.update(db.scalars(query.with_only_columns(model.id).where(model.id.in_(sorted(ids)))))
    return proved


def _filter_current_bulk(db, actor, result, workspaces):
    """For a current bulk reply: keep every proved row as it is, and reduce any row whose target is neither a proved
    rota/session/department person/department catalogue record the reader may read, a row carrying a proved child,
    nor (for a staged row) present in a restored stage payload to `{index, result}`, removing dropped targets from
    `warnings` and withholding the whole `undo` once any row is reduced."""
    from apps.api.auth import department_person
    groups = bulk_rows(result)
    if not groups:
        return result
    proved_rotas = frozenset(row.id for row in workspaces)
    restored_stage_targets = {
        item['target_id']
        for entry in _stage_entries(result)
        if isinstance(entry.get('payload'), dict) and isinstance(entry['payload'].get('items'), list)
        for item in entry['payload']['items']
        if isinstance(item, dict) and isinstance(item.get('target_id'), str)
    }
    all_targets = {row['target_id'] for rows in groups.values() for row in rows
                   if isinstance(row, dict) and isinstance(row.get('target_id'), str)}
    non_rota = all_targets - proved_rotas
    proved_sessions = set(db.scalars(select(m.Shift.id).where(
        m.Shift.id.in_(sorted(non_rota)), m.Shift.workspace_id.in_(sorted(proved_rotas))))) if non_rota else set()
    remaining = non_rota - proved_sessions
    proved_people = set(db.scalars(select(m.Person.id).where(
        m.Person.id.in_(sorted(remaining)),
        department_person(actor.organisation_id, actor.department_id)))) if remaining else set()
    remaining -= proved_people
    proved_records = (proved_rotas | proved_sessions | proved_people
                      | _proved_catalogue_targets(db, actor, result.get('undo'), remaining))
    proved_resolved_issues = {
        (child['workspace']['id'], removed_key)
        for rows in groups.values() for row in rows if isinstance(row, dict)
        for child in (row.get('results') if isinstance(row.get('results'), list) else ())
        if isinstance(child, dict) and isinstance(child.get('workspace'), dict)
        and child['workspace'].get('id') in proved_rotas
        and isinstance(child.get('issues'), dict) and isinstance(child['issues'].get('removed'), list)
        for removed_key in child['issues']['removed'] if isinstance(removed_key, str)
    }

    def row_proved(row):
        target = row.get('target_id')
        if row.get('result') == 'staged':
            return target is None or target in restored_stage_targets
        if target is None or target in proved_records:
            return True
        record = row.get('record')
        if (isinstance(record, dict)
                and (record.get('workspace_id'), record.get('issue_key')) in proved_resolved_issues):
            return True
        return any(isinstance(child, dict) and isinstance(child.get('workspace'), dict)
                   and child['workspace'].get('id') in proved_rotas
                   for child in (row.get('results') if isinstance(row.get('results'), list) else ()))

    filtered = dict(result)
    kept_targets = set()
    for key, rows in groups.items():
        next_rows = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            if row_proved(row):
                next_rows.append(row)
                if isinstance(row.get('target_id'), str):
                    kept_targets.add(row['target_id'])
            else:
                next_rows.append({field: row[field] for field in ('index', 'result') if field in row})
        filtered[key] = next_rows
    dropped = all_targets - kept_targets
    if dropped:
        # A bulk Undo is one atomic inverse, accepted only whole (`bulk._authorize_undo`), and its items need not
        # share their rows' targets (a create's inverse names the record it made): beside any reduced row, none.
        if filtered.get('undo') is not None:
            filtered['undo'] = None
        warnings = filtered.get('warnings')
        if isinstance(warnings, list):
            filtered['warnings'] = [
                item for item in warnings
                if not (isinstance(item, dict) and any(
                    item.get(field) in dropped for field in ('person_id', 'target_id', 'workspace_id')))]
    return filtered


def _empty_stage_entries(result):
    out = {key: value for key, value in result.items() if key != 'seat_currency'}
    if isinstance(out.get('staged'), dict):
        out['staged'] = {**out['staged'], 'payload': {}}
    if isinstance(out.get('reviews'), list):
        out['reviews'] = [{**row, 'payload': {}} if isinstance(row, dict) else row for row in out['reviews']]
    return out


def seat_projections(db, actor, result):
    """A command reply's session rows (`shifts`, `delta.shifts`) as the detail read projects them for this reader:
    every seat's dated rank label (`people.duty_ranks`) and wish effects (`wishes.planner_effects`), so a row the
    planner takes as a whole replacement matches a reread, changed and unchanged seats alike.

    The caller reads in one consistent snapshot (`main.duty_reader`), so every read below sees the state the
    currency was compared in. Run after the command, never under the writer, and again for each replay or receipt read;
    the stored receipt never holds these labels. Only for a reader with the detail read's authority now (planning
    read, this rota visible in their department), and only while the rota revision and its inputs are those the
    rows were saved at (`seat_currency`): otherwise the reply drops its rows for a reread (`reread_fallback`) rather
    than attach today's facts to other rows, and a reader without that authority gets only the acknowledgement. Rows
    without seats need no projection, but an issue resolution's reply (`plan`) passes the same authority and currency
    checks with or without seats, and so does a bulk reply carrying either in a child reply or a kept stage bound to
    a draft, for every rota proved in one query (`seat_workspaces`, `proved_workspaces`); a reply with detail that
    names no rota gets only the acknowledgement. Child replies keep their rows unprojected, as before. The wish
    expansion is the full detail read's own (one per reply), so each seat's `wish_effects` is a list exactly as a
    reread gives it, empty included."""
    if not isinstance(result, dict):
        return result
    currency = result.get('seat_currency')
    delta = result.get('delta') if isinstance(result.get('delta'), dict) else None
    groups = {key: value for key, value in (('shifts', result.get('shifts')), ('delta', (delta or {}).get('shifts')))
              if isinstance(value, list) and value}
    if not has_seats(result):
        clean = {key: value for key, value in result.items() if key != 'seat_currency'}
        if 'seat_currency' in result and bulk_rows(clean):
            return _filter_current_bulk(db, actor, clean, [])
        return clean
    # None: a reply with detail names no rota, so nothing proves it, whatever its siblings' rotas or stamp say.
    workspace_ids = seat_workspaces(result)
    if not workspace_ids:
        return committed_acknowledgement(result)
    from apps.api.auth import require_permission
    try:
        require_permission(actor, 'planning.read')
    except Problem:
        return committed_acknowledgement(result)
    workspaces = proved_workspaces(db, actor, workspace_ids)
    if workspaces is None:
        return committed_acknowledgement(result)
    refused_stage = any(entry.get('payload') == {} for entry in _stage_entries(result))
    actual_currency = seat_currency(db, actor, workspaces)
    if not _currency_matches(actual_currency, currency, allow_extra_rotas=refused_stage):
        if not bulk_rows(result) and not own_detail(result) and _stage_entries(result):
            return _empty_stage_entries(result)
        return reread_fallback(result, proved_targets(db, result, workspaces))
    if not seated(result):  # a current plan, stage or bulk reply for this authorised reader: no seat labels to project
        clean = {key: value for key, value in result.items() if key != 'seat_currency'}
        return _filter_current_bulk(db, actor, clean, workspaces) if bulk_rows(clean) else clean
    # Top-level seated rows belong to the reply's own rota (a bulk reply merges a patch for one rota only).
    workspace = next((row for row in workspaces if row.id == (result.get('workspace') or {}).get('id')), None)
    if workspace is None:
        return reread_fallback(result, proved_targets(db, result, workspaces))
    from .people import duty_ranks
    from .wishes import planner_effects, snapshot_wishes
    zone = db.get(m.Organisation, actor.organisation_id).timezone
    # Top-level `shifts` and `delta.shifts` usually hold the exact same changed session rows; project once when identical.
    shared_identical = (len(groups) == 2 and groups['shifts'] == groups['delta'])
    source_rows = groups['shifts'] if shared_identical else [row for value in groups.values() for row in value]
    rows = [{**row, 'participants': [dict(p) for p in row.get('participants') or ()]} for row in source_rows]
    rows = duty_ranks(db, actor.department_id, rows, zone)
    # As the full detail read (`main.get_workspace`): every seat carries its list, empty when no funded wish applies
    # to it or the rota has none at all. A seat's effects come only from its own person's wishes, and every expanded
    # wish (live, standing or frozen in a publication) derives from a stored wish row of the rota's department, which is
    # never deleted: when no seated person has one there, the expansion could give no seat an effect, so it is skipped
    # and each list stays empty.
    seated_people = {p['person_id'] for row in rows for p in row['participants'] if p.get('person_id')}
    any_wish = bool(seated_people) and db.scalar(select(m.StaffWish.id).where(
        m.StaffWish.department_id == workspace.department_id,
        m.StaffWish.person_id.in_(sorted(seated_people))).limit(1)) is not None
    planner_effects({'workspace': {'starts_on': workspace.starts_on, 'ends_on': workspace.ends_on},
                     'wishes': snapshot_wishes(db, [workspace.department_id], workspace) if any_wish else [],
                     'shifts': rows}, zone, outcomes=False)
    result = {key: value for key, value in result.items() if key != 'seat_currency'}
    if shared_identical:
        result['shifts'] = rows
        result['delta'] = {**result['delta'], 'shifts': [{**row, 'participants': [dict(p) for p in row['participants']]}
                                                         for row in rows]}
    else:
        offset = 0
        for key, value in groups.items():
            projected, offset = rows[offset:offset + len(value)], offset + len(value)
            if key == 'shifts':
                result['shifts'] = projected
            else:
                result['delta'] = {**result['delta'], 'shifts': projected}
    return _filter_current_bulk(db, actor, result, workspaces) if bulk_rows(result) else result


def edit_delta(before, workspace, changed_rows, removed_shift_ids, previous_validation, validation, *, scope=None,
               current_fingerprint='', current_input_revision=None, current_availability_revision=None, bounded=True,
               validation_job_id=None):
    """Build the bounded patch consumed by the planner after a draft edit.

    Project changed sessions, affected findings and their coverage. A broad
    edit normally falls back to a full read. Applying a reviewed run includes
    the patch in the command reply so the grid can update from it.
    """
    from packages.domain.coverage import PENDING_ASSIGNMENT_COVERAGE, coverage_rows, replace_session_coverage
    from packages.domain.finding_identity import without_finding_keys
    from .issues import issue_key

    revision_from = int(before['workspace']['revision'])
    revision_to = int(workspace.revision)
    shifts = list(changed_rows or [])
    removed = sorted(set(removed_shift_ids or []))
    touched_shifts = {row.get('id') for row in shifts if row.get('id')} | set(removed)
    touched_shifts |= {value for value in (scope or {}).get('shifts', ()) if value}
    before_shifts = {row['id']: row for row in before.get('shifts', [])}
    touched_people = {p.get('person_id') for row in shifts for p in row.get('participants', []) if p.get('person_id')}
    touched_people |= {p.get('person_id') for sid in touched_shifts for p in before_shifts.get(sid, {}).get('participants', [])
                       if p.get('person_id')}
    touched_people |= {value for value in (scope or {}).get('people', ()) if value}

    # A delta without the current input token would make the held check look
    # fresh when it is not.  The caller must use the normal full read instead.
    if not current_fingerprint or not touched_shifts and not touched_people:
        return None

    old_findings = {issue_key(row): row for row in (previous_validation or {}).get('findings', [])}
    new_findings = {issue_key(row): row for row in (validation or {}).get('findings', [])}

    # A structural edit can change a rest/weekly/pooled finding on a neighbouring
    # session without changing that session row.  Include every finding whose
    # stable issue key or evidence changed, so the client replaces the complete
    # finding scope and can remove resolved rows as well as add new ones.
    for key in set(old_findings) | set(new_findings):
        old, new = old_findings.get(key), new_findings.get(key)
        if old == new or without_finding_keys(old) == without_finding_keys(new):
            continue
        for finding in (old, new):
            if not finding:
                continue
            if finding.get('shift_id'):
                touched_shifts.add(finding['shift_id'])
            if finding.get('person_id'):
                touched_people.add(finding['person_id'])
            touched_shifts.update((finding.get('detail') or {}).get('affected_shift_ids') or [])

    before_check = previous_validation or {}
    pending = (validation or {}).get('checking') and validation.get('scope') == 'command_changes'
    before_coverage = replace_session_coverage(coverage_rows(before_check),
                                               before_check.get(PENDING_ASSIGNMENT_COVERAGE, []))
    all_coverage = coverage_rows(validation or {})
    if pending:
        all_coverage = replace_session_coverage(all_coverage,
                                                (workspace.validation or {}).get(PENDING_ASSIGNMENT_COVERAGE, []))
    old_coverage = {repr((row.get('shift_id'), row.get('start'), row.get('end'))): row for row in before_coverage}
    new_coverage = {repr((row.get('shift_id'), row.get('start'), row.get('end'))): row for row in all_coverage}
    for key in set(old_coverage) | set(new_coverage):
        if old_coverage.get(key) == new_coverage.get(key):
            continue
        for row in (old_coverage.get(key), new_coverage.get(key)):
            if row and row.get('shift_id'):
                touched_shifts.add(row['shift_id'])

    def finding_touched(row):
        if row.get('shift_id') in touched_shifts or row.get('person_id') in touched_people:
            return True
        detail = row.get('detail') or {}
        return bool(touched_shifts.intersection(detail.get('affected_shift_ids') or []))

    findings = [row for key, row in new_findings.items()
                if finding_touched(row)]
    coverage = [row for row in all_coverage if row.get('shift_id') in touched_shifts]

    old_quota = before_check.get('quota_report')
    new_quota = (validation or {}).get('quota_report')
    quota_delta = None
    if old_quota is not None or new_quota is not None:
        def _quota_key(row):
            return repr((row.get('person_id'), row.get('policy_id'), row.get('starts_on'), row.get('ends_on'),
                         row.get('comparison'), row.get('line_id'), row.get('count_bucket')))
        old_q_rows = {_quota_key(row): row for row in (old_quota or {}).get('rows', [])}
        new_q_rows = {_quota_key(row): row for row in (new_quota or {}).get('rows', [])}
        quota_people = set(touched_people)
        for key in set(old_q_rows) | set(new_q_rows):
            if old_q_rows.get(key) == new_q_rows.get(key):
                continue
            for row in (old_q_rows.get(key), new_q_rows.get(key)):
                if row and row.get('person_id'):
                    quota_people.add(row['person_id'])
        if new_quota is None:
            quota_delta = {'person_ids': sorted(quota_people), 'rows': [], 'complete': True, 'absent': True}
        else:
            quota_rows = [row for row in new_quota.get('rows', []) if row.get('person_id') in quota_people]
            if bounded and (len(quota_people) > s.EDIT_DELTA_LIMITS['coverage']
                            or len(quota_rows) > s.EDIT_DELTA_LIMITS['findings']):
                return None
            quota_delta = {
                'person_ids': sorted(quota_people),
                'rows': quota_rows,
                'complete': bool(new_quota.get('complete', True)),
                **{key: new_quota[key] for key in (
                    'metric_version', 'timezone', 'basis', 'fingerprint', 'source_state', 'empty_policy_ids')
                   if key in new_quota},
            }

    limits = s.EDIT_DELTA_LIMITS
    # Apply and its Undo already return the changed sessions, so include their check data.
    # Live changes validate against DraftEditDelta and fall back to a read above those limits.
    if bounded and (len(shifts) > limits['shifts'] or len(removed) > limits['shifts']
            or len(touched_shifts) > limits['coverage'] or len(touched_people) > limits['coverage']
            or len(findings) > limits['findings'] or len(coverage) > limits['coverage']):
        return None

    delta = {'base_revision': revision_from, 'revision': revision_to, 'shifts': shifts,
             'removed_shift_ids': removed, 'assignments': [], 'removed_assignment_ids': [],
             'findings': {'shift_ids': sorted(touched_shifts), 'person_ids': sorted(touched_people), 'items': findings},
             'coverage': {'shift_ids': sorted(touched_shifts), 'person_ids': sorted(touched_people), 'items': coverage},
             **({'quota_report': quota_delta} if quota_delta is not None else {}),
             'current_fingerprint': current_fingerprint, 'current_input_revision': current_input_revision,
             'current_availability_revision': current_availability_revision, 'stale': False}
    if pending:
        # The author follows the check this edit queued; it proves nothing until that check succeeds.
        return {**delta, 'validation_job_id': validation_job_id} if validation_job_id else delta

    # Coverage rows are intervals.  Summary counts use the same strongest
    # bounds as coverage_places, taking each session's peak once rather than
    # summing overlapping intervals.
    by_shift = {}
    for row in all_coverage:
        if row.get('shift_id') not in by_shift:
            by_shift[row['shift_id']] = {'places_needed': 0, 'places_open': 0}
        peak = by_shift[row['shift_id']]
        peak['places_needed'] = max(peak['places_needed'], int(row.get('places_needed') or 0))
        peak['places_open'] = max(peak['places_open'], int(row.get('places_open') or 0))
    places_needed = sum(row['places_needed'] for row in by_shift.values())
    places_open = sum(row['places_open'] for row in by_shift.values())
    summary_counts = {
        'sessions': len(by_shift),
        'places_needed': places_needed,
        'places_filled': places_needed - places_open,
        'places_open': places_open,
        'open_sessions': sum(bool(row['places_open']) for row in by_shift.values()),
    }
    return {**delta, 'summary_counts': summary_counts}


def assignment_source(actor, source: s.AssignmentSourceKind, run_id=None):
    return dict(source=source, source_run_id=run_id, source_actor_id=actor.identity_id, source_at=m.now(),
                override_reason=None)


def assignment_override_people(db, workspace, value, previous, existing, typ, known, *,
                               blockers=MANUAL_PLACEMENT_BLOCKERS):
    """New placements use the same absence, restriction and zero-limit checks as scheduling."""
    context_changed = existing is not None and (
        existing.assignment_type_id != value.assignment_type_id or existing.location_id != value.location_id
        or (known['shift_services'].get(existing.id, set()) if 'shift_services' in known else
            set(db.scalars(select(m.ShiftService.service_id).where(m.ShiftService.shift_id == existing.id))))
        != set(value.service_ids))
    moved = {p.person_id for p in value.participants if context_changed or p.person_id not in previous
             or (aware(previous[p.person_id].start), aware(previous[p.person_id].end)) != (p.start, p.end)}
    participant_fields_changed = {p.person_id for p in value.participants if p.person_id in previous and any(
        getattr(previous[p.person_id], key) != p.model_dump(mode='json')[key]
        for key in ('participation', 'overtime', 'team_lead', 'supervisor_person_id', 'segments'))}
    counted = moved | participant_fields_changed
    if not counted:
        return set()
    if 'assignment_inputs' not in known:
        from packages.domain.conditions import active_rules
        # Use the same draft snapshot as every other write path so live safety
        # overlay inputs cannot be bypassed by the bounded placement check.
        # Placement evidence needs neither objectives nor a manifest. A zero-limit trial binds its own manifest.
        data = domain_snapshot(db, workspace, own_shifts=[], include_fairness=False,
                               include_objectives=False, include_manifest=False,
                               edit_sources=known.get('edit_sources'))
        known['assignment_inputs'] = {**data, 'policies': active_rules(data['policies'], context=data)}
    data = known['assignment_inputs']
    shift = {**(record(existing) if existing else {}),
             **value.model_dump(mode='json', exclude={'workspace_id', 'shift_id', 'override_reason'}),
             'id': existing.id if existing else command_id(db), 'cancelled': False, 'locked': False,
             'type_revision': typ.revision, 'type_snapshot': known['snapshot', typ.id]}
    known['override_shift'] = shift
    from packages.domain.candidate_evidence import candidate_evidence
    evidence = {pid: candidate_evidence(data, pid, shift)['exclusions'] for pid in moved}
    known['override_findings'] = [
        {'code': reason['code'], 'person_id': pid,
         'severity': 'error',
         'start': reason.get('start') or shift['start'], 'end': reason.get('end') or shift['end'],
         **({'record_id': reason['record_id']} if reason.get('record_id') else {}),
         **({'availability_id': reason['record_id']} if reason.get('record_id') and reason['code'] == 'UNAVAILABLE' else {}),
         **({'rotation_id': reason['record_id']} if reason.get('record_id') and reason['code'] == 'EXTERNAL_ROTATION' else {}),
         **({'rule_id': reason['rule_id']} if reason.get('rule_id') else {})}
        for pid, exclusions in evidence.items() for reason in exclusions
        # Interactive placements gate inactive, availability, away rotations and restrictions;
        # bulk writes still enforce non-overridable gates (inactive, restriction) while keeping
        # leave conflicts as visible submission-blocking findings.
        if reason['code'] in blockers]
    blocked = {finding['person_id'] for finding in known['override_findings']}
    known['override_allowed_people'] = {pid for pid in blocked if all(
        assignment_reason_allowed(data, finding)
        for finding in known['override_findings'] if finding['person_id'] == pid)}
    known['existing_allowed_people'] = {pid for pid in blocked
                                        if pid in previous
                                        and (aware(previous[pid].start), aware(previous[pid].end)) ==
                                        next((p.start, p.end) for p in value.participants if p.person_id == pid)
                                        and (not previous[pid].override_reason or pid not in participant_fields_changed)
                                        and pid in known['override_allowed_people']}
    from apps.api.workspace_baselines import _zero_limit_policy
    zero_policies = [(id(policy), zero) for policy in data['policies']
                     if (zero := _zero_limit_policy(policy)) is not None]
    zero_ids = {pid_key for pid_key, _ in zero_policies}
    zero_limits = [zero for _, zero in zero_policies]
    exception_policies = [policy for policy in data['policies']
                          if existing is not None and id(policy) not in zero_ids
                          and not s.safety_rule(policy['definition'])
                          and policy['definition'].get('exception_allowed')]
    if exception_policies and counted - blocked and blockers is MANUAL_PLACEMENT_BLOCKERS:
        from packages.domain.proposal_reconciliation import comparison as compare_checks
        trial_people = counted - blocked
        trial_shift = {**shift, 'participants': [
            {**p, 'id': command_id(db), 'shift_id': shift['id'],
             **({'override_reason': None} if p['person_id'] in trial_people else {})}
            for p in shift['participants']]}
        own_shifts = known.get('own_shifts')
        if own_shifts is None:
            own_shifts = workspace_shifts(db, workspace.id)
            known['own_shifts'] = own_shifts
        context_shifts = [row for row in data['shifts'] if row.get('workspace_id') != workspace.id]
        before_shifts = list(own_shifts) + context_shifts
        after_own = [trial_shift if row['id'] == shift['id'] else row for row in own_shifts]
        if existing is None or not any(row['id'] == shift['id'] for row in own_shifts):
            after_own.append(trial_shift)
        after_shifts = after_own + context_shifts
        focus_ids = sorted({row['id'] for row in after_own})
        base_trial = {**data, 'policies': exception_policies, '_active_policies': exception_policies,
                      'focus_ids': focus_ids, 'quota_subjects': trial_people,
                      '_partial': {'shifts': {shift['id']}, 'people': trial_people}}
        before_checked = evaluate({**base_trial, 'shifts': before_shifts}, explain_findings=False)
        after_checked = evaluate({**base_trial, 'shifts': after_shifts}, explain_findings=False)
        def _person_check(checked):
            findings = checked['person_findings']
            return {'valid': not any(f.get('severity') == 'error' for f in findings), 'findings': findings}
        diff = compare_checks(_person_check(before_checked), _person_check(after_checked))
        exc_findings = [
            {'code': f['code'], 'message': f['message'], 'person_id': f['person_id'],
             'start': f.get('start') or shift['start'], 'end': f.get('end') or shift['end'],
             'severity': f.get('severity'), 'rule_id': f.get('rule_id'), 'detail': f.get('detail')}
            for f in diff['new_or_worse_findings']
            if f.get('severity') == 'error' and f.get('person_id') in trial_people
            and assignment_reason_allowed(data, {**f, 'start': f.get('start') or shift['start'],
                                                 'end': f.get('end') or shift['end']})]
        if exc_findings:
            blocked |= {f['person_id'] for f in exc_findings}
            known['override_findings'].extend(exc_findings)
            known['override_allowed_people'] = {pid for pid in blocked if all(
                assignment_reason_allowed(data, finding)
                for finding in known['override_findings'] if finding['person_id'] == pid)}
            known['existing_allowed_people'] = {pid for pid in blocked
                                                if pid in previous
                                                and (aware(previous[pid].start), aware(previous[pid].end)) ==
                                                next((p.start, p.end) for p in value.participants if p.person_id == pid)
                                                and (not previous[pid].override_reason or pid not in participant_fields_changed)
                                                and pid in known['override_allowed_people']}
    if zero_limits and counted - blocked and blockers is MANUAL_PLACEMENT_BLOCKERS:
        shift['participants'] = [{**p, 'id': command_id(db), 'shift_id': shift['id']} for p in shift['participants']]
        trial = {**data, 'policies': zero_limits, 'shifts': [shift], 'focus_ids': [shift['id']],
                 'quota_subjects': counted, '_partial': {'shifts': {shift['id']}, 'people': counted}}
        if (trials := known.get('zero_limit_trials')) is not None:
            # A batch caller checks every trial in one prepared calculation (zero_limit_blocked).
            trials.append(trial)
            return blocked
        checked = command_evaluate(db, trial)
        blocked |= zero_limit_blocked(checked)
        known['override_findings'].extend(
            {'code': f['code'], 'message': f['message'], 'person_id': f['person_id'], 'start': f.get('start'), 'end': f.get('end'),
             'severity': f.get('severity'), 'rule_id': f.get('rule_id'), 'detail': f.get('detail')}
            for f in checked['person_findings']
            if f['severity'] == 'error' and f['code'] in ZERO_LIMIT_FINDING_CODES)
        known['override_allowed_people'] = {pid for pid in blocked if all(
            assignment_reason_allowed(data, finding)
            for finding in known['override_findings'] if finding['person_id'] == pid)}
    return blocked


def rules_broken_by_placement(db, workspace, person_id, known):
    """Every mandatory rule this person's place on the session breaks, for the record of a reasoned decision only.

    The admission above stops at the first kind of block it meets (leave hides a zero limit), and stays as it is:
    this runs once the decision is admitted and only names rules. Leave and rotations are named by the admission."""
    from packages.domain.proposal_reconciliation import comparison as compare_checks
    data, shift = known['assignment_inputs'], known['override_shift']
    seats = [{**p, 'id': p.get('id') or f'placement-{index}', 'shift_id': shift['id'],
              **({'override_reason': None} if p['person_id'] == person_id else {})}
             for index, p in enumerate(shift['participants'])]
    if known.get('own_shifts') is None:
        known['own_shifts'] = workspace_shifts(db, workspace.id)
    others = [row for row in [*known['own_shifts'], *(r for r in data['shifts'] if r.get('workspace_id') != workspace.id)]
              if row['id'] != shift['id']]
    own = {row['id'] for row in known['own_shifts']} | {shift['id']}

    def trial(participants):
        return {**data, '_active_policies': data['policies'], 'shifts': [*others, {**shift, 'participants': participants}],
                'focus_ids': sorted(own), 'quota_subjects': {person_id},
                '_partial': {'shifts': {shift['id']}, 'people': {person_id}},
                **({'_check_budget': check} if (check := db.info.get('_check_budget')) else {})}
    before, after = trial([p for p in seats if p['person_id'] != person_id]), trial(seats)

    def compute():
        checks = [{'valid': not any(f['severity'] == 'error' for f in rows), 'findings': rows}
                  for rows in (evaluate(t, explain_findings=False)['person_findings'] for t in (before, after))]
        found = [(f['code'], f.get('rule_id')) for f in compare_checks(*checks)['new_or_worse_findings']
                 if f.get('severity') == 'error' and f.get('person_id') == person_id
                 and f['code'] not in {'UNAVAILABLE', 'EXTERNAL_ROTATION'}]
        return [{'code': code, 'person_id': person_id, **({'rule_id': rule_id} if rule_id else {})}
                for code, rule_id in dict.fromkeys(found)]
    return command_compute(db, 'override_record', after, compute, options=['override_record', shift['id'], person_id])


def zero_limit_blocked(checked):
    return {f['person_id'] for f in checked['person_findings'] if f['severity'] == 'error'
            and f['code'] in ZERO_LIMIT_FINDING_CODES}


def zero_limit_trial_results(db, trials):
    """The same per-session zero-limit evaluations as assignment_override_people, as one prepared calculation:
    preparation runs once for the whole batch instead of once per session, and the writer verifies one manifest."""
    if not trials:
        return []
    if check := db.info.get('_check_budget'):
        trials = [{**trial, '_check_budget': check} for trial in trials]
    shifts = [trial['shifts'][0] for trial in trials]
    combined = {**trials[0], 'shifts': shifts, 'focus_ids': [shift['id'] for shift in shifts],
                'quota_subjects': set().union(*(trial['quota_subjects'] for trial in trials)),
                '_partial': {'shifts': {shift['id'] for shift in shifts},
                             'people': set().union(*(trial['_partial']['people'] for trial in trials))}}
    return command_compute(db, 'zero_limit_trials', combined, lambda: [evaluate(trial) for trial in trials],
                           options=[[trial['focus_ids'][0], sorted(trial['quota_subjects'])] for trial in trials])


def require_session_setup(typ, definition, start, end, zone, service_ids, attributes):
    """What a duty type asks of each of its sessions, whoever works it. `definition`: the type's, validated."""
    require(configured_duration_matches(typ.definition, start, end, zone),
            'CONFIGURED_DURATION_REQUIRED', 'Book the complete configured duration; configure a separate duty type for shorter duties')
    require(definition.session_unit_basis == 'fixed', 'FIXED_SESSION_UNITS_REQUIRED',
            'Update this duty type to count session units per complete assignment')
    s.validate_attributes(definition, attributes)
    require(within_duty_duration_limit(start, end, definition.maximum_duration_minutes),
            "DURATION_LIMIT", "Duration exceeds the assignment type's maximum")
    require(len(service_ids) <= 1 or definition.allow_shared_services, "UNSUPPORTED_SHARED_DUTY", "Type does not support a reviewed common duty")
    require(definition.purpose != "staffed" or bool(service_ids), "SERVICE_REQUIRED", "A staffed duty needs at least one service")


def write_shift(db, actor, workspace, value, existing=None, series_id=None, batch=None, *,
                source: s.AssignmentSourceKind = 'manual', preserve_source=False, inputs=None, override_refusal=None,
                override_blockers=MANUAL_PLACEMENT_BLOCKERS, source_people=(), existing_service_ids=None):
    if existing:
        require(existing.workspace_id == workspace.id, "NOT_FOUND", "Session not found", 404)
        require(not existing.locked, "ASSIGNMENT_LOCKED", "Explicitly unlock the session before editing", 409)
    previous = {p.person_id: p for p in db.scalars(select(m.Assignment).where(
        m.Assignment.shift_id == existing.id))} if existing else {}
    known = batch.setdefault('inputs', {}) if batch is not None else inputs if inputs is not None else {}
    def checked(cls, object_id):
        key = (cls, object_id)
        if key not in known:
            known[key] = person_access(db, actor, object_id) if cls is m.Person else scoped(db, cls, object_id, actor)
        return known[key]
    # Keep checked rows alive for this batch; reads must not flush one pending session at a time.
    with db.no_autoflush:
        typ = checked(m.AssignmentType, value.assignment_type_id)
        checked(m.Location, value.location_id)
        for service_id in value.service_ids:
            checked(m.Service, service_id)
        if 'organisation' not in known:
            known['organisation'] = db.get(m.Organisation, actor.organisation_id)
        if source != 'import' and value.participants:
            from .people import picker_person_access
            organisation = known['organisation']
            day = value.start.astimezone(ZoneInfo(organisation.timezone)).date()
            references = {p.person_id: p.person_id in previous for p in value.participants}
            for p in value.participants:
                if sid := p.supervisor_person_id:
                    prior = previous.get(p.person_id)
                    references[sid] = references.get(sid, True) and bool(prior and prior.supervisor_person_id == sid)
            # Only local authority is cached across sessions. A new shared reference is checked on its own day.
            local_people = known.setdefault('department_people', {})
            for person_id, saved in references.items():
                if (m.Person, person_id) not in known:
                    picker_person_access(db, actor, person_id, organisation, day,
                                         saved=saved or person_id in source_people, local_people=local_people)
        else:
            for participant in value.participants:
                checked(m.Person, participant.person_id)
                if participant.supervisor_person_id:
                    checked(m.Person, participant.supervisor_person_id)
    zone = known['organisation'].timezone
    require(local_midnight(workspace.starts_on, zone) <= value.start and value.end <= local_midnight(workspace.ends_on, zone),
            "OUTSIDE_WORKSPACE", "The full session, including its overnight end, must lie inside the workspace")
    if ('definition', typ.id) not in known:
        known['definition', typ.id] = s.TypeDefinition.model_validate(typ.definition)
        known['snapshot', typ.id] = record(typ)
    definition = known['definition', typ.id]
    require(all(p.start == value.start and p.end == value.end for p in value.participants),
            'FULL_ASSIGNMENT_REQUIRED', 'Every person must book the complete assignment; configure a separate shorter duty when needed')
    require_session_setup(typ, definition, value.start, value.end, zone, value.service_ids, value.attributes)
    reason = getattr(value, 'override_reason', None)
    reason = reason.strip() if reason is not None else None
    overridden = (assignment_override_people(db, workspace, value, previous, existing, typ, known,
                                             blockers=override_blockers)
                  if override_refusal else set())
    allowed = known.get('override_allowed_people', set())
    if overridden - allowed:
        from .staffing import exclusion_text
        # Name what blocks first (rank, membership, fixed usual assignees, a commitment...), then why no reason helps.
        first = next((f for f in known.get('override_findings', [])
                      if f['person_id'] in overridden - allowed and not assignment_reason_allowed(known['assignment_inputs'], f)),
                     None)
        require(False, 'EDIT_INVALID',
                (exclusion_text(first['code']) + ' ' if first else '')
                + 'This edit introduces a conflict that a manual reason cannot override', 422,
                {'findings': known.get('override_findings', [])})
    needs_reason = overridden - known.get('existing_allowed_people', set())
    if needs_reason:
        from .staffing import blocker_text
        # Always name who needs a reason (one or several); one reason never admits several people.
        details = {'people': sorted(needs_reason),
                   'findings': [f for f in known.get('override_findings', []) if f.get('person_id') in needs_reason]}
        zero_findings = [f for f in details['findings'] if f['code'] in ZERO_LIMIT_FINDING_CODES]
        current_rule = next((f['rule_id'] for f in zero_findings if (f.get('detail') or {}).get('live_zero')), None)
        if current_rule:
            override_refusal += f' (current department rule {current_rule})'
        reasoned = source == 'manual' and reason is not None and len(reason) >= 3
        if len(needs_reason) > 1 and reasoned:
            require(False, 'PERSON_UNAVAILABLE',
                    'Enter a reason for one person at a time; each admission covers one person and their findings'
                    + (f' (current department rule {current_rule})' if current_rule else ''), 422, details)
        first = details['findings'][0] if details['findings'] else None
        from packages.domain.assignment_override import _mandatory_zero_limit
        if first and first['code'] in ZERO_LIMIT_FINDING_CODES and not _mandatory_zero_limit(first):
            lead = ((first.get('message') or 'A mandatory rule limit applies').rstrip('.') + '. ')
        else:
            lead = blocker_text(first['code']) + ' ' if first else ''
        require(reasoned and len(needs_reason) == 1, 'PERSON_UNAVAILABLE',
                lead + override_refusal, 422, details)
        blockers = []
        for finding in known.get('override_findings', []):
            if finding.get('person_id') not in needs_reason:
                continue
            blocker = {'code': finding['code'], 'person_id': finding['person_id']}
            if finding.get('shift_id'):
                blocker['shift_id'] = finding['shift_id']
            if finding.get('availability_id'):
                blocker['availability_id'] = finding['availability_id']
            elif finding.get('rotation_id'):
                blocker['rotation_id'] = finding['rotation_id']
            elif finding.get('rule_id'):
                blocker['rule_id'] = finding['rule_id']
            blockers.append(blocker)
        for person_id in sorted(needs_reason):
            blockers += [rule for rule in rules_broken_by_placement(db, workspace, person_id, known) if rule not in blockers]
        db.info.setdefault('_assignment_override_blockers', []).extend(blockers)
    if existing:
        row = existing
        row.revision += 1
        if row.series_id:
            row.series_modified = True
    else:
        row = m.Shift(id=command_id(db), workspace_id=workspace.id, series_id=series_id)
        if batch is None:
            db.add(row)
        else:
            batch.setdefault('shifts', []).append(row)
    row.assignment_type_id, row.type_revision, row.type_snapshot = typ.id, typ.revision, known['snapshot', typ.id]
    row.location_id, row.start, row.end, row.attributes = value.location_id, value.start, value.end, value.attributes
    services_changed = (not existing or existing_service_ids is None
                        or set(value.service_ids) != set(existing_service_ids))
    if existing and services_changed:
        db.execute(delete(m.ShiftService).where(m.ShiftService.shift_id == row.id))
    elif batch is None:
        db.flush()
    links, retained_ids = [], set()
    if services_changed:
        for service_id in value.service_ids:
            links.append(m.ShiftService(shift_id=row.id, service_id=service_id))
    for participant in value.participants:
        fields = participant.model_dump(exclude={"segments"})
        prior = previous.get(participant.person_id)
        if 'fixed' not in participant.model_fields_set:
            fields['fixed'] = prior.fixed if prior else False
        fields['segments'] = [{"start": part.start.isoformat(), "end": part.end.isoformat()} for part in participant.segments]
        # Reconciliation explicitly retains people; ordinary manual assignment edits record a new decision.
        unchanged = prior and (preserve_source or all(
            field == (aware(getattr(prior, key)) if key in {'start', 'end'} else getattr(prior, key))
            for key, field in fields.items() if key != 'fixed'))
        provenance = ({key: getattr(prior, key) for key in s.AssignmentSource.model_fields} if unchanged
                      else assignment_source(actor, source))
        retained = prior and (preserve_source or (aware(prior.start), aware(prior.end)) == (participant.start, participant.end))
        provenance['override_reason'] = reason if participant.person_id in needs_reason else prior.override_reason if retained else None
        # Keep the actual row only when both normalized content and the resulting provenance are unchanged.
        if prior and all(
            (aware(field) if key in {'start', 'end', 'source_at'} and field is not None else field)
            == (aware(getattr(prior, key)) if key in {'start', 'end', 'source_at'} and getattr(prior, key) is not None
                else getattr(prior, key))
            for key, field in {**fields, **provenance}.items()):
            retained_ids.add(prior.id)
            continue
        links.append(m.Assignment(id=known.get('assignment_ids', {}).get(participant.person_id) or command_id(db),
                                  shift_id=row.id, **fields, **provenance))
    replaced_ids = [prior.id for prior in previous.values() if prior.id not in retained_ids]
    if replaced_ids:
        input_changes.bulk_delete(db, m.Assignment, m.Assignment.id.in_(replaced_ids))
    if batch is None:
        db.add_all(links)
        db.flush()
    else:
        batch.setdefault('links', []).extend(links)
    return row


def flush_shift_batch(db, batch):
    # IDs are already assigned: bulk inserts need neither ORM bookkeeping nor returned defaults per row.
    db.flush()
    shifts = batch.pop('shifts', [])
    if shifts:
        db.execute(insert(m.Shift), [{k: v for k, v in vars(row).items() if k != '_sa_instance_state'} for row in shifts])
    links = batch.pop('links', [])
    for cls in (m.ShiftService, m.Assignment):
        rows = [{k: v for k, v in vars(row).items() if k != '_sa_instance_state'} for row in links if isinstance(row, cls)]
        if rows:
            db.execute(insert(cls), rows)
    db.flush()


def chunks(ids, size=1000):
    """`ids` in lists of at most `size`, for IN (...) clauses."""
    return [ids[k:k + size] for k in range(0, len(ids), size)]


def selected_shifts(db, workspace, ids):
    ids = set(ids)
    rows = {row.id: row for chunk in chunks(sorted(ids)) for row in db.scalars(select(m.Shift).where(
        m.Shift.workspace_id == workspace.id, m.Shift.id.in_(chunk)))}
    require(len(rows) == len(ids), 'NOT_FOUND', 'Session not found', 404)
    return rows


def remove_participants(db, pairs):
    for chunk in chunks(sorted(set(pairs))):
        input_changes.bulk_delete(db, m.Assignment, tuple_(m.Assignment.shift_id, m.Assignment.person_id).in_(chunk))


def clear_shift_participants(db, ids):
    for chunk in chunks(sorted(set(ids))):
        input_changes.bulk_delete(db, m.Assignment, m.Assignment.shift_id.in_(chunk))


def remove_shifts(db, ids):
    clear_shift_participants(db, ids)
    for chunk in chunks(sorted(set(ids))):
        db.execute(delete(m.ShiftService).where(m.ShiftService.shift_id.in_(chunk)))
        input_changes.bulk_delete(db, m.Shift, m.Shift.id.in_(chunk))


def prime_shift_batch(db, actor, batch, references, *, saved_people=False):
    """Read each catalogue group once; saved IDs come from an authorised source record."""
    known = batch.setdefault('inputs', {})
    for cls, ids in references:
        for chunk in chunks(sorted(ids)):
            query = select(cls).where(cls.id.in_(chunk))
            if cls is m.Person:
                if saved_people:
                    from .people import organisation_people_by_id
                    people = organisation_people_by_id(db, actor, chunk)
                else:
                    people = {row.id: row for row in db.scalars(query.where(
                        department_person(actor.organisation_id, actor.department_id)))}
                require(people.keys() == set(chunk), "NOT_FOUND", "Person not found", 404)
                known.update({(cls, ident): row for ident, row in people.items()})
                continue
            for row in db.scalars(query):
                known[cls, row.id] = row
            for object_id in chunk:
                known[cls, object_id] = scoped(db, cls, object_id, actor)


def prime_series_batch(db, actor, batch, series_rows):
    definitions = [stored_series_definition(row.definition) for row in series_rows]
    prime_shift_batch(db, actor, batch, (
        (m.AssignmentType, {row.assignment_type_id for row in series_rows}),
        (m.Location, {row.location_id for row in series_rows}),
        (m.Service, {sid for definition in definitions for sid in definition.service_ids}),
        (m.Person, {pid for definition in definitions for pid in definition.default_person_ids})), saved_people=True)


def series_left_out(db, actor, series, definition, occurrences):
    """The recurring session by name with the reason its sessions cannot be written, or None. The fault is in its own
    set-up, so all its sessions are left out together and nothing chosen with it is held back."""
    typ = scoped(db, m.AssignmentType, series.assignment_type_id, actor)
    type_definition = s.TypeDefinition.model_validate(typ.definition)
    zone = db.get(m.Organisation, actor.organisation_id).timezone
    try:
        for occurrence in occurrences:
            s.ShiftInput(assignment_type_id=typ.id, location_id=series.location_id, service_ids=definition.service_ids,
                         start=occurrence['start'], end=occurrence['end'])
            require_session_setup(typ, type_definition, occurrence['start'], occurrence['end'], zone,
                                  definition.service_ids, definition.attributes)
    except Problem as refusal:
        code, message = refusal.code, refusal.message
    except ValidationError as refusal:
        code, message = 'SCHEMA_INVALID', validation_issues(refusal.errors())[0]['message'].removeprefix('Value error, ')
    except ValueError as refusal:
        code, message = 'VALUE_INVALID', safe_message(str(refusal))
    else:
        return None
    return {'series_id': series.id, 'name': series.name, 'code': code, 'message': s.FINDING_MESSAGES.get(code, message)}


def require_added(count, left_out):
    """With nothing added at all, what was left out is the refusal."""
    if left_out and not count:
        named = '. '.join(f"{row['name']}: {row['message']}" for row in left_out[:3])
        more = f'. And {len(left_out) - 3} more' if len(left_out) > 3 else ''
        raise Problem(422, left_out[0]['code'], f'No sessions were added. {named}{more}', {'left_out': left_out})


def selected_series(db, actor, ids):
    ids = list(dict.fromkeys(ids))
    if not ids:
        return []
    known = list(db.scalars(select(m.RecurringSeries).where(m.RecurringSeries.id.in_(ids))))
    return [scoped(db, m.RecurringSeries, sid, actor) for sid in ids]


def copy_snapshot_into(db, actor, workspace, source, preserve_ids=False, offset=timedelta(0), detach_series=False, session_map=None):
    assignment_map, batch = {}, {'shifts': [], 'links': []}
    zone = db.get(m.Organisation, actor.organisation_id).timezone
    lo, hi = local_midnight(workspace.starts_on, zone), local_midnight(workspace.ends_on, zone)
    prime_shift_batch(db, actor, batch, (
        (m.Person, {pid for old in source['shifts'] for p in old['participants']
                    for pid in (p['person_id'], p.get('supervisor_person_id')) if pid}),
        (m.Service, {sid for old in source['shifts'] for sid in old['service_ids']})), saved_people=True)
    for old in source["shifts"]:
        lineage = old.get('lineage_id')
        if not preserve_ids:
            lineage = (lineage or old['id']) if not detach_series and not offset else None
        row = m.Shift(id=old["id"] if preserve_ids else command_id(db), workspace_id=workspace.id,
                      lineage_id=lineage,
                      assignment_type_id=old["assignment_type_id"], type_revision=old["type_revision"],
                      type_snapshot=old["type_snapshot"], location_id=old["location_id"],
                      start=aware(old["start"]) + offset, end=aware(old["end"]) + offset,
                      cancelled=old["cancelled"], locked=old["locked"], attributes=old["attributes"],
                      cancellation_reason=old.get("cancellation_reason"),
                      closure_source_absences=old.get("closure_source_absences"),
                      closure_policy_id=old.get("closure_policy_id"),
                      auto_closed=bool(old.get("auto_closed", False)),
                      series_id=None if detach_series else old.get("series_id"),
                      series_revision=None if detach_series else old.get("series_revision"),
                      series_snapshot=None if detach_series else old.get('series_snapshot'),
                      occurrence_on=None if detach_series or not old.get("occurrence_on") else date.fromisoformat(old["occurrence_on"]),
                      series_modified=False if detach_series else old.get("series_modified", False),
                      template_skipped=old.get('template_skipped', []))
        if preserve_ids:
            row.created_at, row.revision = aware(old["created_at"]), old["revision"]
        require(lo <= row.start and row.end <= hi, "OUTSIDE_WORKSPACE", "Copied session falls outside the workspace")
        batch['shifts'].append(row)
        if session_map is not None:
            session_map[row.id] = old['id']
        for service_id in old["service_ids"]:
            batch['links'].append(m.ShiftService(shift_id=row.id, service_id=service_id))
        for p in old["participants"]:
            new_id = p["id"] if preserve_ids else command_id(db)
            assignment_map[p["id"]] = new_id
            restored = {"created_at": aware(p["created_at"]), "revision": p["revision"]} if preserve_ids else {}
            provenance = (s.AssignmentSource.model_validate({key: p[key] for key in s.AssignmentSource.model_fields if key in p}).model_dump()
                          if preserve_ids or not detach_series and not offset
                          else assignment_source(actor, 'manual'))
            batch['links'].append(m.Assignment(id=new_id, shift_id=row.id, **restored,
                                  **provenance,
                                  person_id=p["person_id"], start=aware(p["start"]) + offset,
                                  end=aware(p["end"]) + offset, participation=p["participation"], overtime=p["overtime"],
                                  fixed=p.get('fixed', bool(old.get('series_id'))),
                                  supervisor_person_id=p.get('supervisor_person_id'), team_lead=p.get('team_lead', False),
                                  segments=shifted_segments(p, offset)))
    flush_shift_batch(db, batch)
    return assignment_map


def create_workspace(db, actor, command, settings, *, trial=False):
    """A new draft. `trial`: one the caller rolls back (an import's coverage check), which may lie on days it could not keep."""
    require_role(actor, "coordinator")
    payload = dict(command.payload)
    baseline_scope = payload.pop("baseline", None)
    if baseline_scope is None:
        baseline_scope = payload.pop("snapshot_scope", None)
    if baseline_scope is None and ("baseline_mode" in payload or "baseline_sources" in payload):
        baseline_scope = {"mode": payload.pop("baseline_mode", "department"),
                          "sources": payload.pop("baseline_sources", [])}
    if baseline_scope is not None:
        baseline_scope = s.WorkspaceBaselineScope.model_validate(baseline_scope).model_dump(mode="json")
    value = s.WorkspaceInput.model_validate(payload)
    from .planning_groups import admit_private, designate
    from .workspace_access import append_access
    if value.visibility == 'private':
        admit_private(db, actor)
    if value.context_draft_id:
        require_context_draft(db, actor, value.context_draft_id, value.starts_on)
    organisation = db.get(m.Organisation, actor.organisation_id)
    fork_source, fork_base_content = None, None
    if value.source_workspace_id:
        fork_source = scoped(db, m.Workspace, value.source_workspace_id, actor)
        expected(fork_source, value.source_revision)
        fork_base_content = workspace_content(db, fork_source)
    base = None
    if value.base_publication_id:
        base = scoped(db, m.Publication, value.base_publication_id, actor)
        require(base.current, "SUPERSEDED_BASE", "Start an amendment from the current publication", 409)
        require(value.starts_on == base.starts_on and value.ends_on == base.ends_on,
                "AMENDMENT_SCOPE", "A change to a published rota keeps that rota's dates")
    if value.replaces_publication_id:
        scoped(db, m.Publication, value.replaces_publication_id, actor)
    if not trial:
        schedule.require_free_days(db, actor, schedule.candidate(
            actor.department_id, value.starts_on, value.ends_on, value.base_publication_id, value.replaces_publication_id))
    workspace = m.Workspace(created_at=command_time(db), department_id=actor.department_id, created_by=actor.identity_id,
                            last_edited_by=actor.identity_id, **value.model_dump(exclude={
                                'source_workspace_id', 'source_revision', 'copy_people', 'copy_alignment', 'series_ids', 'generate_assignments',
                                'fork_from', 'visibility', 'purpose', 'baseline'}))
    # The initial flush stamps observations before the access version can reference this row.
    inspect(workspace).info['initial_visibility'] = value.visibility
    db.add(workspace)
    db.flush()
    if value.purpose == 'integrated':
        designate(db, actor, workspace, 'Created the department rota')
    elif value.visibility != 'shared' or value.purpose != 'alternative' or 'purpose' in value.model_fields_set:
        append_access(db, actor, workspace, value.visibility, value.purpose, 'Created a planning draft')
    comes_back = None
    if workspace.replaces_publication_id:
        comes_back = schedule.takes_over(db, workspace, schedule.check_replacement(db, workspace))
    if comes_back:
        # Changed before it comes back: its sessions, people and adjustments, planned and reviewed like any draft.
        from .rota_adjustments import inherited_adjustments
        require(not (value.source_workspace_id or value.series_ids), 'REPLACEMENT_SCOPE',
                'This draft starts with the archived rota; add other sessions afterwards', 409)
        workspace.target_overrides = inherited_adjustments(comes_back, 'target_overrides')
        workspace.rule_adjustments = inherited_adjustments(comes_back, 'rule_adjustments')
        copy_snapshot_into(db, actor, workspace, schedule.in_force_snapshot(db, comes_back))
    if base:
        from .rota_adjustments import inherited_adjustments
        workspace.target_overrides = inherited_adjustments(base, 'target_overrides')
        workspace.rule_adjustments = inherited_adjustments(base, 'rule_adjustments')
        # Only the days it is still in force: a later rota may have replaced it from a date.
        copy_snapshot_into(db, actor, workspace, schedule.in_force_snapshot(db, base))
    setup, batch, fork_session_map = {'created': 0, 'skipped': 0}, {'inputs': {'organisation': organisation}}, {}
    if value.source_workspace_id:
        source = fork_source
        require(source.ends_on - source.starts_on == value.ends_on - value.starts_on,
                'PERIOD_LENGTH_MISMATCH', 'The source and new rota must cover the same number of days')
        same_period_fork = (value.purpose == 'sandbox' and source.starts_on == value.starts_on
                            and source.ends_on == value.ends_on)
        if same_period_fork:
            copied = copy.deepcopy(fork_base_content)
            if not value.copy_people:
                for row in copied['shifts']:
                    row['participants'] = []
            copy_snapshot_into(db, actor, workspace, copied, session_map=fork_session_map)
            workspace.rule_adjustments = copy.deepcopy(source.rule_adjustments or [])
            workspace.target_overrides = copy.deepcopy(source.target_overrides or [])
            workspace.input_entries = copy.deepcopy(source.input_entries) or None
            setup['created'] = len(copied['shifts'])
        zone = db.get(m.Organisation, actor.organisation_id).timezone
        local_zone = ZoneInfo(zone)
        source_shifts = [] if same_period_fork else fork_base_content['shifts']
        prime_shift_batch(db, actor, batch, (
            (m.AssignmentType, {r['assignment_type_id'] for r in source_shifts}),
            (m.Location, {r['location_id'] for r in source_shifts}),
            (m.Service, {sid for r in source_shifts for sid in r['service_ids']}),
            (m.Person, {pid for r in source_shifts for p in r['participants']
                        for pid in (p['person_id'], p.get('supervisor_person_id')) if pid} if value.copy_people else set())),
            saved_people=True)
        for old in source_shifts:
            if old['cancelled']:
                continue
            a, b = aware(old['start']).astimezone(local_zone), aware(old['end']).astimezone(local_zone)
            target = value.starts_on + (a.date() - source.starts_on)
            finish = target + (b.date()-a.date())
            start = local_stamp(target, a.time().isoformat(), zone)
            end = local_stamp(finish, b.time().isoformat(), zone)
            if target >= value.ends_on or end > local_midnight(value.ends_on, zone):
                setup['skipped'] += 1
                continue
            def aligned(stamp):
                local = aware(stamp).astimezone(local_zone)
                return local_stamp(target + (local.date() - a.date()), local.time().isoformat(), zone)
            participants = [s.ParticipantInput(person_id=p['person_id'], start=aligned(p['start']), end=aligned(p['end']),
                fixed=p.get('fixed', bool(old.get('series_id'))),
                participation=p['participation'], overtime=p['overtime'],
                supervisor_person_id=p.get('supervisor_person_id'), team_lead=p.get('team_lead', False),
                segments=[{key: aligned(part[key]).isoformat()
                    for key in ('start', 'end')} for part in p.get('segments', [])])
                for p in old['participants']] if value.copy_people else []
            write_shift(db, actor, workspace, s.ShiftInput(assignment_type_id=old['assignment_type_id'],
                location_id=old['location_id'], service_ids=old['service_ids'], attributes=old['attributes'],
                start=start, end=end, participants=participants), batch=batch)
            setup['created'] += 1
    flush_shift_batch(db, batch)
    copied_rows = None
    if value.source_workspace_id and value.copy_people:
        # Copied people bring their named supervisors onto the new rota's days: carried links need authority there.
        copied_rows = workspace_content(db, workspace)['shifts']
        require_pairing_authority(db, actor, workspace, copied_rows, lambda row: None)
    from apps.api.workspace_baselines import capture_draft_baseline
    baseline = capture_draft_baseline(db, workspace, actor.identity_id, baseline_scope,
                                      reason="Captured draft baseline on creation")
    if workspace.input_entries:
        # A fork keeps its source's entries only for the groups its own baseline captures.
        from .workspace_inputs import captured_entries
        workspace.input_entries = captured_entries(workspace.input_entries, baseline.included_sources) or None
    shared_inputs = None if baseline.omitted_sources else baseline.canonical_payload
    edit_sources = {'shared_inputs': shared_inputs} if shared_inputs is not None else {}
    if fork_source is not None and value.purpose == 'sandbox' and fork_session_map:
        db.add(m.WorkspaceForkBase(department_id=actor.department_id, workspace_id=workspace.id,
            source_workspace_id=fork_source.id, source_revision=fork_source.revision,
            source_content_revision=fork_source.content_revision, base_content=fork_base_content,
            fork_content=workspace_content(db, workspace), session_map=fork_session_map, actor_id=actor.identity_id,
            reason='Created private draft from current rota'))
        db.flush()
    template_data = None
    if value.series_ids:
        own_shifts = [] if not (base or comes_back or value.source_workspace_id) else None
        template_data = domain_snapshot(db, workspace, edit_sources=edit_sources, own_shifts=own_shifts,
                                        complete_own_shifts=own_shifts is not None,
                                        include_fairness=False, include_objectives=False, include_manifest=False)
    skipped_people, left_out = [], []
    series_rows = selected_series(db, actor, value.series_ids)
    prime_series_batch(db, actor, batch, series_rows)
    for series in series_rows:
        require(series.active, 'SERIES_INACTIVE', 'Choose active recurring templates')
        definition = stored_series_definition(series.definition)
        start, end = max(workspace.starts_on, series.starts_on), min(workspace.ends_on, series.ends_on or workspace.ends_on)
        occurrences = series_occurrences(template_data, series, definition, start, end)
        if fault := series_left_out(db, actor, series, definition, occurrences):
            left_out.append(fault)
            continue
        for occurrence in occurrences:
            row = materialise_occurrence(db, actor, workspace, series, definition, occurrence, template_data, batch=batch)
            row.series_revision = series.revision
            row.occurrence_on = occurrence['occurrence_on']
            skipped_people.extend({'shift_id': row.id, **r} for r in row.template_skipped)
            setup['created'] += 1
    require_added(setup['created'], left_out)
    flush_shift_batch(db, batch)
    require(setup['created'] <= MAX_SHIFTS, 'WORKSPACE_LIMIT', f'A rota supports at most {MAX_SHIFTS} sessions')
    if workspace.urgency == "urgent":
        reviews.resolve_route(db, workspace)
    # Only this draft's sessions changed; catalogues and external context remain under the same write lock.
    if value.visibility == 'private' and fork_base_content is not None:
        data = domain_snapshot(db, workspace, shared_inputs=shared_inputs)
        preparation = db.info.get('_planning_preparation')
        if preparation is None or preparation['replay']:
            _queue_edit_validation(db, actor, workspace, data, action='workspace.create')
        result = None
    else:
        # The saved sessions the supervisor check just read are the ones to check, unless templates added more since.
        own_shifts = None if value.series_ids else copied_rows
        result = revalidate(db, workspace, final_compute=not value.generate_assignments,
                            acquired_data=domain_snapshot(db, workspace, edit_sources=edit_sources, own_shifts=own_shifts,
                                                          complete_own_shifts=own_shifts is not None))
    if value.generate_assignments:
        from .jobs import create_job
        create_job(db, actor, s.Command(kind='job.create', expected_revision=workspace.revision,
            payload={'workspace_id': workspace.id, 'kind': 'generation',
                     'repair_unavailable': True, 'repair_conflicts': True}), settings)
    # Published rotas and other drafts on these days: the client warns and offers the ways out (schedule.overlaps).
    from apps.api.workspace_baselines import attach as attach_baseline, projection as baseline_projection
    workspace_value = attach_baseline(db, workspace, record(workspace, exclude=("validation",)), baseline=baseline)
    return {"workspace": workspace_value, "baseline": baseline_projection(baseline),
            "snapshot_hash": baseline.payload_hash, "validation": result, 'setup': setup, 'template_skipped': skipped_people,
            'left_out': left_out,
            'overlaps': schedule.overlaps(db, workspace.department_id, workspace)}


def require_context_draft(db, actor, context_id, starts_on):
    source = db.scalar(select(m.Workspace.id).where(
        m.Workspace.id == context_id, m.Workspace.department_id == actor.department_id,
        m.Workspace.ends_on <= starts_on, *snapshots.context_draft_clauses()))
    require(source is not None, 'INVALID_CONTEXT_DRAFT',
            'Choose a shared draft in this department that ends before this rota starts')


def set_context_draft(db, actor, command):
    value = s.WorkspaceContextInput.model_validate(command.payload)
    require_role(actor, 'coordinator')
    workspace = scoped(db, m.Workspace, command.target_id, actor)
    from .workspace_access import require_edit
    access = require_edit(db, actor, workspace)
    expected(workspace, command.expected_revision)
    if (workspace.archived_at is not None and workspace.status == 'draft'
            and workspace.context_draft_id and value.context_draft_id is None):
        from .planning_groups import unrestricted
        require(actor.permits('admin') or unrestricted(db, actor, access), 'GROUP_EDIT_AUTHORITY',
                'Only the Rota Coordinator can change the integrated rota context', 403)
        # Release the live reference while keeping the archived content and its review evidence.
        workspace.context_draft_id = None
        workspace.revision += 1
        db.flush()
        return {'workspace': {**record(workspace, exclude=('validation',)),
                              'has_baseline': _has_baseline(db, workspace),
                              'allowed_actions': allowed_actions(db, actor, workspace)}}
    require_open_draft(workspace)
    if value.context_draft_id:
        require_context_draft(db, actor, value.context_draft_id, workspace.starts_on)
    before = workspace_content(db, workspace)
    workspace.context_draft_id = value.context_draft_id
    return changed(db, actor, workspace, before, value.reason)


def resolve_overlap(db, actor, command):
    """Place a draft beside the published rota it overlaps: start after it, or replace it from a date."""
    value = s.OverlapChoice.model_validate(command.payload)
    workspace = draft(db, actor, command.target_id, command.expected_revision)
    require(not workspace.base_publication_id, "AMENDMENT_SCOPE", "A change to a published rota keeps that rota's dates", 409)
    option = next((o for o in schedule.overlaps(db, workspace.department_id, workspace)["options"] if o["choice"] == value.choice), None)
    require(option is not None, "NO_OVERLAP", "This rota does not overlap a published one", 409)
    require(option["available"], "OVERLAP_CHOICE_UNAVAILABLE", option["why"] or "That choice is not available for these dates", 409)
    start = date.fromisoformat(option["starts_on"])
    if value.choice == "replace_from" and value.starts_on:
        require(option["earliest"] <= value.starts_on.isoformat() <= option["latest"], "REPLACEMENT_SCOPE",
                f"Replace from a day between {option['earliest']} and {option['latest']}", 409)
        start = value.starts_on
    zone = db.get(m.Organisation, actor.organisation_id).timezone
    early = db.scalar(select(func.count()).select_from(m.Shift).where(m.Shift.workspace_id == workspace.id,
                      m.Shift.start < local_midnight(start, zone)))
    require(not early, "OUTSIDE_WORKSPACE", f"{early} session{'s are' if early != 1 else ' is'} before {start.isoformat()}; "
            "move or remove them first", 409)
    before = workspace_content(db, workspace)
    workspace.starts_on = start
    workspace.replaces_publication_id = option["publication_id"] if value.choice == "replace_from" else None
    if workspace.replaces_publication_id:
        schedule.check_replacement(db, workspace)
    return changed(db, actor, workspace, before, value.reason)


def rule_adjustment_rows(workspace, policy, value, identity_id, *, db=None):
    """One admission and scope replacement for the command and read-only candidate previews."""
    require(policy['status'] == "active", "RULE_NOT_ACTIVE", "Only active department rules can be adjusted for a rota", 409)
    if value.expected_policy_revision is not None:
        require(policy['revision'] == value.expected_policy_revision, 'STALE_FINDING',
                'The department rule changed since this finding was checked; refresh the rota before allowing it.', 409)
    if (value.finding_key or value.evidence_hash) and db is not None:
        from packages.domain.finding_identity import names_finding
        from packages.domain.rota_summary import rota_summary, with_fix_list_context
        snap = domain_snapshot(db, workspace)
        current_check = evaluate(snap, _skip_rounds=True)
        if value.finding_key:
            require(any(names_finding(value.finding_key, f) for f in current_check.get('findings', [])), 'STALE_FINDING',
                    'This violation is no longer active on the current draft; refresh the rota before allowing it.', 409)
        if value.evidence_hash:
            focus = set(snap.get('focus_ids') or ())
            summary = rota_summary(with_fix_list_context(current_check, snap),
                                   [row for row in snap['shifts'] if row['id'] in focus],
                                   workspace.accepted_issues or [])
            active_hashes = {cause.get('evidence_hash') for cause in summary['fix_list'].get('causes', [])}
            require(value.evidence_hash in active_hashes, 'STALE_FINDING',
                    'This violation changed or cleared on the current draft; refresh the rota before allowing it.', 409)
    rule_def = policy['definition']
    if value.mode != 'clear':
        require(s.QUOTA_PRORATION_WRITES or not s.has_quota_policy(rule_def['rule']),
                'QUOTA_READ_ONLY', s.QUOTA_PRORATION_READ_ONLY)
    if (rule_def['rule']['kind'] != 'catalogue' and value.mode == 'set'
            and (rule_def.get('listed_only')
                 or (rule_def.get('per_person')
                     and (rule_def['rule']['kind'] == 'block_quota' or value.person_id is not None)))):
        require(False, 'RULE_NOT_ADJUSTABLE',
                'Combined rules with per-person lines cannot be adjusted as a whole; propose a versioned rule change instead.', 409)
    scope = value.model_dump(mode='json', include={'line_id', 'number', 'person_id', 'starts_on', 'ends_on'})
    if value.line_id:
        rule = policy['definition']['rule']
        line = next((line for line in rule.get('lines', []) if line['id'] == value.line_id), None)
        require(line is not None and value.number in line['numbers'], 'NOT_ADJUSTABLE', 'Choose a number on an active catalogue line')
        from packages.domain.rule_lines import when
        a, b = when(rule, line)
        first = max([workspace.starts_on, policy['starts_on'] if isinstance(policy['starts_on'], date) else date.fromisoformat(policy['starts_on']),
                     *([date.fromisoformat(str(a))] if a else [])])
        last = min([workspace.ends_on, *([date.fromisoformat(str(b))] if b else []),
                    *([date.fromisoformat(str(policy['ends_on']))] if policy.get('ends_on') else [])])
        scope.update(starts_on=str(value.starts_on or first), ends_on=str(value.ends_on or last))
        require(first <= date.fromisoformat(scope['starts_on']) < date.fromisoformat(scope['ends_on']) <= last,
                'RELAX_PERIOD', 'Choose adjustment dates within the rota and binding line')
    def same(row):
        return row['policy_id'] == policy['id'] and all(row.get(key) == amount for key, amount in scope.items())
    prior = next((row for row in workspace.rule_adjustments if same(row)), None)
    others = [row for row in workspace.rule_adjustments if not same(row)]
    if value.mode == "clear":
        require(len(others) < len(workspace.rule_adjustments), "ADJUSTMENT_MISSING", "This rota has no adjustment for that rule")
    else:
        if value.line_id:
            require(not any(row['policy_id'] == policy['id'] and (
                not row.get('line_id') and row['mode'] == 'off' or
                row.get('line_id') == value.line_id and row.get('number') == value.number and
                (value.person_id is None or row.get('person_id') in (None, value.person_id)) and
                row['starts_on'] < scope['ends_on'] and scope['starts_on'] < row['ends_on']) for row in others),
                'ADJUSTMENT_OVERLAP', 'Edit the existing adjustment for this person and period', 409)
        elif value.mode == 'off':
            require(not any(row['policy_id'] == policy['id'] and row.get('line_id') for row in others),
                    'ADJUSTMENT_OVERLAP', 'Clear this rule’s scoped adjustments before pausing the whole rule', 409)
        entry = {'id': prior['id'] if prior and prior.get('id') else command_id(db),
                 "policy_id": policy['id'], 'policy_name': policy['name'], "policy_revision": policy['revision'], "mode": value.mode, "amount": value.amount,
                 **scope, 'reason': value.reason, "by": identity_id, "at": command_time(db).isoformat()}
        require(not weakens_safety(policy, entry), 'SAFETY_RULE',
                'A rota adjustment cannot switch off or weaken a safety rule', 409)
        if value.mode == "set" or value.line_id:
            rule = policy['definition']['rule']
            require(value.line_id is not None or rule['kind'] in ADJUSTABLE or rule['kind'] == 'catalogue' and adjustable(rule),
                    "NOT_ADJUSTABLE", "This rule has no single number to change; edit the department rule instead")
            try:
                adjusted_rules(policy, [*others, entry])
            except ValueError as error:  # pydantic's first message says what is wrong with the number
                detail = error.errors()[0]["msg"] if hasattr(error, "errors") else str(error)
                require(False, "INVALID_ADJUSTMENT", f"That number is not allowed for this rule: {detail}")
        others.append(entry)
    return others


def rule_adjust(db, actor, command):
    from .policies import effective_source
    value = s.RuleAdjustmentInput.model_validate(command.payload)
    workspace = draft(db, actor, command.target_id, command.expected_revision)
    if value.adjustment_id is not None:
        # The stored identity clears a stale adjustment (ADJUSTMENT_STALE lists them) without re-reading the rule or
        # line it named, which a later department version may have retired or removed. Clearing never weakens a rule.
        rows = [row for row in workspace.rule_adjustments
                if (row.get('id'), row['policy_id']) != (value.adjustment_id, value.policy_id)]
        require(len(rows) < len(workspace.rule_adjustments), "ADJUSTMENT_MISSING", "This rota has no adjustment for that rule")
        before = workspace_content(db, workspace)
        workspace.rule_adjustments = rows
        return changed(db, actor, workspace, before, value.reason)
    row = db.scalar(select(m.Policy).where(m.Policy.id == value.policy_id, m.Policy.department_id == actor.department_id))
    if row is None:
        from . import scheduling_facts
        fact = db.scalar(scheduling_facts.scoped_query(db, actor).where(m.SchedulingFact.id == value.policy_id))
        if fact is not None:
            require(False, 'RULE_NOT_ADJUSTABLE',
                    "Personal scheduling facts cannot be adjusted per rota; propose a versioned change on the person's record instead.", 409)
        row = scoped(db, m.Policy, value.policy_id, actor)
    policy = effective_source(db, actor, row)
    if value.person_id:
        person_access(db, actor, value.person_id)
    rows = rule_adjustment_rows(workspace, policy, value, actor.identity_id, db=db)
    before = workspace_content(db, workspace)
    workspace.rule_adjustments = rows
    return changed(db, actor, workspace, before, value.reason)


def target_override(db, actor, command):
    value = s.TargetOverrideInput.model_validate(command.payload)
    workspace = draft(db, actor, command.target_id, command.expected_revision)
    policy = scoped(db, m.Policy, value.policy_id, actor)
    require_catalogue_read(actor, 'policies')
    person_access(db, actor, value.person_id)
    existing = workspace.target_overrides
    remaining = [r for r in existing if (r['policy_id'], r['person_id']) != (policy.id, value.person_id)]
    if value.amount is None:
        require(len(remaining) < len(existing), 'TARGET_OVERRIDE_MISSING', 'There is no saved adjustment to remove')
        before = workspace_content(db, workspace)
        workspace.target_overrides = remaining
        return changed(db, actor, workspace, before, value.reason)
    report = command_evaluate(db, domain_snapshot(db, workspace), quota_only=True).get('quota_report') or {}
    source_rows = [row for row in report.get('rows', []) if row['policy_id'] == policy.id]
    source_targets = [row for row in source_rows if row['comparison'] == 'target']
    require(source_targets or not source_rows,
            'TARGET_ONLY', 'Only configurable rota targets may be adjusted; mandatory limits remain unchanged')
    targets = [row for row in source_targets if row['person_id'] == value.person_id and row.get('target_calculation') is not None]
    require(targets,
            'TARGET_NOT_APPLICABLE', 'This target does not apply to this employee and rota')
    for row in targets:
        value.amount = s.quota_target_amount(row['metric'], value.amount)
    before = workspace_content(db, workspace)
    previous = next((r for r in existing if (r['policy_id'], r['person_id']) == (policy.id, value.person_id)), {})
    remaining.append({**value.model_dump(mode='json'), 'id': previous.get('id') or command_id(db),
                      'policy_name': targets[0]['policy_name'], 'policy_revision': targets[0]['policy_revision'],
                      'rule_fingerprints': sorted({row['target_calculation']['rule_fingerprint'] for row in targets}),
                      'by': actor.identity_id, 'at': command_time(db).isoformat()})
    require(len(remaining) <= 2000, 'TARGET_LIMIT', 'A rota supports at most 2000 target adjustments')
    workspace.target_overrides = remaining
    return changed(db, actor, workspace, before, value.reason)


def name_attached_supervisors(db, workspace, row, *, shared_inputs=None, assignment_inputs=None,
                              explicit_clears=(), edit_sources=None, current_shift=None):
    """Fill missing manual pairings through the same qualification and rule checks as the rota; returns the pairs
    named, as (trainee, supervisor) person ids (empty when none)."""
    from packages.domain.conditions import active_rules
    from packages.domain.supervision_levelling import levelled_order, session_spread_policies
    from packages.domain.feasibility import compare_findings
    if not row.type_snapshot['definition'].get('supervision'):
        return
    if current_shift is not None and not any(
        person['person_id'] not in explicit_clears and not person.get('supervisor_person_id')
        for person in current_shift['participants']
    ):
        return
    check_inputs = shared_inputs if shared_inputs is not None else assignment_inputs
    if check_inputs is not None:
        # Dated trainee classification reads canonical memberships/categories, not other duties.
        # Only actual missing pairs need the full rota context and mandatory comparison below.
        current = current_shift if current_shift is not None else shift_record(db, row)
        if not any(person['person_id'] not in explicit_clears and not person.get('supervisor_person_id')
                   and trainee_intervals(check_inputs, current, person)
                   for person in current['participants']):
            return
    data = domain_snapshot(db, workspace, shared_inputs=shared_inputs, include_fairness=False,
                           include_objectives=False, edit_sources=edit_sources,
                           include_manifest=edit_sources is None)
    shift = next(s for s in data['shifts'] if s['id'] == row.id)
    missing = [(p, intervals) for p in shift['participants']
               if p['person_id'] not in explicit_clears and not p.get('supervisor_person_id')
               and (intervals := trainee_intervals(data, shift, p))]
    if not missing:
        return
    budget = {'_check_budget': check} if (check := db.info.get('_check_budget')) else {}
    context = {**data, **budget}
    context['policies'] = active_rules(data['policies'], context=context)
    # Naming a pair changes this session and the trainees' supervisor-grouped limits, never quota amounts.
    trial = {**data, **budget, '_partial': {'shifts': {row.id}, 'people': {p['person_id'] for p, _ in missing}},
             'quota_subjects': set()}
    def pairing_findings():
        result = command_evaluate(db, trial, explain_findings=False)
        return {'findings': [*result['session_findings'], *result['person_findings']]}

    baseline = None
    def pairing_check(participant, pid):
        nonlocal baseline
        if baseline is None:
            baseline = pairing_findings()
        participant['supervisor_person_id'] = pid
        proposed = pairing_findings()
        participant['supervisor_person_id'] = None
        if (not compare_findings(baseline, proposed, protect_intervals=True)['new_or_worse_findings'] and not any(
                f['code'] in {'SUPERVISION_PAIRING', 'ATTACHMENT_PAIRING'} and f.get('shift_id') == row.id
                and f.get('person_id') == participant['person_id'] for f in proposed['findings'])):
            return proposed

    pending = []
    for participant, intervals in missing:
        supervisors = set.intersection(*(
            {p['person_id'] for p in rule_coverage_people(context, shift, lo, hi)
             if qualified_supervisor(context, shift, p, lo, hi)} for lo, hi in intervals))
        attachments = [attached_to(data, participant['person_id'], shift, lo, hi) for lo, hi in intervals]
        attached = {pid: 'required' if any(links[pid] == 'required' for links in attachments) else 'preferred'
                    for pid in supervisors.intersection(*(links.keys() for links in attachments))}
        choices = sorted(attached, key=lambda pid: (attached[pid] != 'required', pid))
        if any(session_spread_policies(
                context['policies'],
                lambda policy, member, duty, lo, hi: policy_applies(context, policy, member, duty, lo, hi),
                participant['person_id'], shift, lo, hi)
               for lo, hi in intervals):
            choices = levelled_order(choices, [p.get('supervisor_person_id') for p in shift['participants']])
        choices = [pid for pid in choices if pairing_check(participant, pid) is not None]
        if choices:
            pending.append((participant, choices, any(attached[pid] == 'required' for pid in choices)))
    # Reserve required and constrained places, then relocate only tentative automatic pairs when needed.
    pending.sort(key=lambda item: (not item[2], len(item[1]), item[0]['person_id']))
    automatic = {p['person_id']: (p, choices) for p, choices, _ in pending}
    # Temporary displacement uses the original check; a complete path must preserve the last accepted check.
    accepted = baseline
    def place(participant, seen_people, seen_supervisors):
        seen_people.add(participant['person_id'])
        choices = [pid for pid in automatic[participant['person_id']][1] if pid not in seen_supervisors]
        for pid in choices:
            if ((proposed := pairing_check(participant, pid)) is not None
                    and not compare_findings(accepted, proposed, protect_intervals=True)['new_or_worse_findings']):
                participant['supervisor_person_id'] = pid
                return proposed
        for pid in choices:
            if pid in seen_supervisors:
                continue
            seen_supervisors.add(pid)
            for other, _ in automatic.values():
                if other['person_id'] in seen_people or other.get('supervisor_person_id') != pid:
                    continue
                other['supervisor_person_id'] = None
                if pairing_check(participant, pid) is not None:
                    participant['supervisor_person_id'] = pid
                    if (proposed := place(other, seen_people, seen_supervisors)) is not None:
                        return proposed
                    participant['supervisor_person_id'] = None
                other['supervisor_person_id'] = pid

    for participant, _, _ in pending:
        if (proposed := place(participant, set(), set())) is not None:
            accepted = proposed
    named = [p for p, _, _ in pending if p.get('supervisor_person_id')]
    for participant in named:
        db.get(m.Assignment, participant['id']).supervisor_person_id = participant['supervisor_person_id']
    if named and (preparation := db.info.get('_planning_preparation')):
        # A preparation snapshot taken to choose pairs predates the saved assignment fields.
        preparation['snapshots'].clear()
    # The pairs named here, by (trainee, supervisor): never retained by a final pairing check.
    return {(p['person_id'], p['supervisor_person_id']) for p in named}


def _same_admission_sessions(old, current, focus, saved_shift_id):
    # old holds every session of the draft before the edit; each focus session must be in it.
    if not focus or not focus <= old.keys() or {row['id'] for row in current} != focus:
        return False
    for row in current:
        prior = old[row['id']]
        if row is prior:
            continue
        # write_shift advances the saved row's revision even for a participant-only edit.
        if (row['id'] == saved_shift_id and isinstance(revision := prior.get('revision'), int)
                and row.get('revision') == revision + 1):
            prior = {**prior, 'revision': row['revision']}
        if ({key: value for key, value in prior.items() if key != 'participants'}
                != {key: value for key, value in row.items() if key != 'participants'}):
            return False
    return True


def _admission_check(db, workspace, before, data, checked=None, *, override_reason=None, staffing_gaps_only=False,
                     saved_shift_id=None, draft_assignment_save=False):
    """The comparison that admits an edit, read from its snapshot alone: a save and its preparation share it.

    None when a staffing-only check has nothing to compare."""
    from packages.domain.validation_scope import assignment_scope, bounded_assignment_scope, evaluate_assignments
    from packages.domain.proposal_reconciliation import comparison as compare_checks
    from packages.domain.input_manifest import shift_input
    from packages.domain.finding_causes import DRAFT_STAFFING_GAP_CODES, EDIT_NON_REFUSING_CODES
    focus = set(data['focus_ids'])
    old = {row['id']: row for row in before['shifts']}
    current = [row for row in data['shifts'] if row['id'] in focus]
    touched = [row for row in current if row['id'] not in old or
               (row != old[row['id']] and shift_input(row) != shift_input(old[row['id']]))]
    prior = [old[row['id']] for row in touched if row['id'] in old]
    open_places = []
    if staffing_gaps_only:
        if not prior and not any(row['participants'] for row in touched):
            return None
        # Compare staffing a new session with the same session left empty.
        open_places = [{**row, 'participants': []} for row in touched if row['id'] not in old]
    scope = assignment_scope(data, prior, touched)
    if staffing_gaps_only:
        if checked is not None:
            from packages.domain.validation import finding_observations
            gaps = [f for f in finding_observations(checked) if f['code'] in DRAFT_STAFFING_GAP_CODES
                    and f.get('shift_id') in scope['shifts'] and f['severity'] == 'error']
            if not gaps:
                return None
            checked = {**checked, 'findings': gaps}
        else:
            from packages.domain import leadership
            from packages.domain.validation import effective_type_definition
            candidates = [row for row in data['shifts'] if row['id'] in scope['shifts']] + prior
            lead_data = dict(data)
            leadership.prepare(lead_data)
            if not any(effective_type_definition(data, row).get('supervision')
                       or any(p['participation'] == 'trainee' for p in row['participants'])
                       or leadership.requirements(lead_data, row, row['start'], row['end']) for row in candidates):
                return None
    baseline = with_series_state({**data, 'shifts': before['shifts'] + open_places +
        [row for row in data['shifts'] if row['id'] not in focus]})

    def blocking_findings(findings):
        # Open places and quota minimum shortfalls stay as must-fix work in the Fix list.
        findings = [f for f in findings if f.get('code') not in EDIT_NON_REFUSING_CODES]
        if staffing_gaps_only:
            findings = [f for f in findings if f.get('code') in DRAFT_STAFFING_GAP_CODES]
        if override_reason is not None and len(override_reason.strip()) >= 3:
            findings = [f for f in findings if not assignment_reason_allowed(data, f)]
        return findings

    shared_trial_caches = None

    def compare(defer_limits=False):
        nonlocal shared_trial_caches
        before_data, after_data = baseline, data
        if checked is None and _same_admission_sessions(old, current, focus, saved_shift_id):
            if shared_trial_caches is None:
                if all(key in data for key in ('policies', 'memberships', 'eligibilities', 'grants')):
                    from packages.domain.validation import coverage_boundary_inputs, prepare_assignment_trials
                    prepared = prepare_assignment_trials(data)
                    boundary_inputs = coverage_boundary_inputs(prepared)
                    # Share only immutable policy, boundary, person-row, scope and date lookups inside this comparison.
                    shared_trial_caches = {
                        'policies': prepared['policies'],
                        '_active_policies': prepared['_active_policies'],
                        '_counted_policies': prepared['_counted_policies'],
                        '_policy_group_tiers': prepared['_policy_group_tiers'],
                        '_person_rows': prepared['_person_rows'],
                        '_overtime_originals': prepared['_overtime_originals'],
                        '_trial_boundary_inputs': boundary_inputs,
                        '_policy_applies_cache': prepared['_policy_applies_cache'],
                        '_policy_applies_people': True,
                        '_scope_interval_cache': prepared['_scope_interval_cache'],
                        '_allocation_match_cache': prepared['_allocation_match_cache'],
                        '_person_dates_cache': prepared['_person_dates_cache'],
                        '_workload_matches_cache': prepared['_workload_matches_cache'],
                        '_line_index_cache': prepared['_line_index_cache'],
                        '_bucket_keys_cache': prepared['_bucket_keys_cache'],
                        '_cover_trigger_cache': prepared['_cover_trigger_cache'],
                        '_restriction_index_cache': prepared['_restriction_index_cache'],
                        '_categories_cache': {},
                        '_capabilities_cache': {},
                    }
                else:
                    shared_trial_caches = {
                        '_policy_applies_cache': {}, '_policy_applies_people': True,
                        '_scope_interval_cache': {}, '_allocation_match_cache': {},
                        '_person_dates_cache': {}, '_workload_matches_cache': {},
                    }
            before_data, after_data = {**baseline, **shared_trial_caches}, {**data, **shared_trial_caches}
        before_check = evaluate_assignments(before_data, scope, explain_findings=False, draft_assignment_save=defer_limits)
        after_check = checked if checked is not None else evaluate_assignments(
            after_data, scope, explain_findings=False, draft_assignment_save=defer_limits)
        return compare_checks(before_check, after_check), after_check

    def check_admission():
        has_reason = override_reason is not None and len(override_reason.strip()) >= 3
        if draft_assignment_save and not has_reason and assignment_check_scope(data, before):
            changed_rows = [row for row in touched if row['participants'] != old[row['id']]['participants']]
            settle_scope = bounded_assignment_scope(
                _with_mask_token_basis(data), [old[row['id']] for row in changed_rows], changed_rows,
                masks=rule_masks(db, workspace) if db is not None else None)
            if settle_scope is not None:
                comparison, result = compare(defer_limits=True)
                if comparison['comparison_complete'] and not blocking_findings(comparison['new_or_worse_findings']):
                    return comparison, {**result, '_assignment_settle_scope': settle_scope}
                # A synchronous refusal keeps its complete evidence, even when the edit also breaches a deferred limit.
        return compare()

    return SimpleNamespace(touched=touched, prior=prior, open_places=open_places, scope=scope, baseline=baseline,
                           blocking_findings=blocking_findings, compare=compare, check=check_admission)


def admit_assignment_change(db, actor, workspace, before, code=None, *, shared_inputs=None,
                            override_reason=None, message=None, staffing_gaps_only=False, evaluated=None,
                            edit_sources=None, saved_shift_id=None, draft_assignment_save=False):
    if code is None and actor is None:
        # Keep the pure comparison helper's historical four-argument form for domain tests.
        db, actor, workspace, before, code = None, None, actor, workspace, before
    if actor is not None:
        # Dependency and authority checks must reject before this D65 comparison can expose findings.
        from .planning_groups import guard_changes, retain_assignment_authority
        authority = guard_changes(db, actor, workspace, before)
    # Keep all reservation/rule windows as context, but never load scoring or fairness evidence for admission.
    checked, data = evaluated if evaluated is not None else (None, domain_snapshot(
        db, workspace, shared_inputs=shared_inputs, include_fairness=False, include_objectives=False,
        edit_sources=edit_sources))
    admission = _admission_check(db, workspace, before, data, checked, override_reason=override_reason,
                                 staffing_gaps_only=staffing_gaps_only, saved_shift_id=saved_shift_id,
                                 draft_assignment_save=draft_assignment_save)
    if admission is None:
        return None
    from packages.domain.input_manifest import shift_input
    preparation = db.info.get('_planning_preparation') if db is not None else None
    verdict = edit_sources.pop('verdict', None) if edit_sources else None
    if verdict is not None and edit_sources['prepared'].holds:
        computed = verdict.computed  # evaluated before the writer lock, from this same snapshot
        data = {**data, '_pending_scope': verdict.pending}
    elif evaluated is not None:
        computed = admission.compare()
    else:
        computed = command_compute(db, 'edit_admission', data, admission.check,
            options={'before': [shift_input(row) for row in admission.prior],
                     'scope': {k: sorted(v) if isinstance(v, set) else v for k, v in admission.scope.items()},
                     'draft_assignment_save': draft_assignment_save},
            input_token=data['fingerprint'] if preparation else None,
            defer=bool(preparation and preparation['kind'] == 'shift.update'))

    def enforce(comparison, checked):
        findings = comparison['new_or_worse_findings']
        if code == 'SWAP_INVALID':
            touched_ids = {row['id'] for row in admission.touched}
            current_calendar = [f for f in checked['findings']
                                if f.get('code') == 'CALENDAR_CLOSED' and f.get('shift_id') in touched_ids]
            known_findings = {(f.get('code'), f.get('shift_id'), f.get('start'), f.get('end')) for f in findings}
            findings.extend(f for f in current_calendar
                            if (f.get('code'), f.get('shift_id'), f.get('start'), f.get('end')) not in known_findings)
        findings = admission.blocking_findings(findings)
        require(comparison['comparison_complete'], 'CHECK_INCOMPLETE', 'The edit could not be checked completely', 422)
        refusal_code = ('PERSON_UNAVAILABLE' if code == 'EDIT_INVALID' and findings
                        and all(assignment_reason_allowed(data, finding) for finding in findings) else code)
        # Move and swap have no reason field: keep their own message there.
        refusal_message = ('This edit introduces a conflict that a manual reason cannot override'
                           if refusal_code == 'EDIT_INVALID' else message)
        current_rule = next((f['rule_id'] for f in findings if (f.get('detail') or {}).get('live_zero')), None)
        if current_rule:
            refusal_message = (message or refusal_message) + f' (current department rule {current_rule})'
        require(not findings, refusal_code, refusal_message or (findings[0]['message'] if findings else 'The edit introduces a blocking issue'),
                422, refusal_details(findings))

    if computed is None:
        # Only rollback preparation speculates; the writer, or a preview once its trial still stands, enforces it.
        if trial := db.info.get('_preview_trial'):
            trial.conclusions.append(lambda _db, _workspace, verdict: enforce(*verdict))
        if actor is not None:
            retain_assignment_authority(db, workspace, before, actor, authority)
        return None
    enforce(*computed)
    checked = computed[1]
    if actor is not None:
        retain_assignment_authority(db, workspace, before, actor, authority)
    if not admission.open_places:
        data = {**data, '_admitted_baseline': admission.baseline}
    return checked, data


def _schedule_order(shift):
    return aware(shift['start']), shift['id']


def _retain_edited_shift(db, workspace, before, row):
    # Keep the unchanged own sessions; reload the edited one in canonical schedule order.
    own = [shift for shift in before['shifts'] if shift['id'] != row.id]
    captured = snapshots.shift_records(db, [row])
    require(len(captured) == 1 and captured[0].get('id') == row.id, 'STALE_INPUTS',
            'The saved session could not be captured; refresh before saving again', 409, {'recoverable': True})
    own.extend(captured)
    own.sort(key=_schedule_order)
    db.info['_prepared_shift_edit'] = workspace.id, own
    return captured[0]


def keep_saved_pairings(participants, previous):
    """An omitted pairing keeps the saved one; an explicit null clears it (session save and its supervisor options)."""
    for participant in participants:
        supervisor_id = previous.get(participant.person_id, {}).get('supervisor_person_id')
        if supervisor_id is not None and 'supervisor_person_id' not in participant.model_fields_set:
            participant.supervisor_person_id = supervisor_id


def _edited_session(actor, prior, value, ids):
    """The session as ``write_shift`` will save it with these people; a new booking takes its id from ``ids``."""
    previous = {p['person_id']: p for p in prior['participants']}
    people = []
    for participant in value.participants:
        old = previous.get(participant.person_id)
        fields = {**participant.model_dump(mode='json'), 'start': prior['start'], 'end': prior['end']}
        if 'fixed' not in participant.model_fields_set:
            fields['fixed'] = bool(old and old['fixed'])
        same = old is not None and all(old[key] == field for key, field in fields.items() if key != 'fixed')
        if same and old['fixed'] == fields['fixed']:
            people.append(old)
            continue
        source = ({key: old[key] for key in s.AssignmentSource.model_fields} if same else
                  json_value(assignment_source(actor, 'manual')))
        kept = old is not None and (old['start'], old['end']) == (prior['start'], prior['end'])
        people.append({'id': ids[participant.person_id], 'created_at': None, 'revision': 1, 'shift_id': prior['id'],
                       **fields, **source, 'override_reason': old['override_reason'] if kept else None})
    return {**prior, 'revision': prior['revision'] + 1, 'series_modified': prior['series_modified'] or bool(prior['series_id']),
            'participants': sorted(people, key=lambda p: p['person_id'])}


def prepare_assignment_edit(db, actor, command):
    """What the save of an assignment-only edit reads and evaluates, before it takes the writer lock.

    A plain read: nothing is written, and the save repeats every authority check and refusal. The save uses what depends
    on the rota alone while the rota's revision stands, the inputs while ``stamp`` holds too, and the verdict only if its
    own snapshot is the prepared one; otherwise it reads and evaluates as ever."""
    value = s.ShiftEdit.model_validate(command.payload)
    workspace = draft(db, actor, value.workspace_id, command.expected_revision)
    draft_inputs = snapshots._verified_baseline(db, workspace)
    if draft_inputs[0] is None:
        return None  # an older draft's first capture moves no revision
    stamp = snapshots.preparation_stamp(db, workspace)
    shifts = workspace_content(db, workspace)['shifts']
    prior = next((row for row in shifts if row['id'] == value.shift_id), None)
    if prior is None or prior['locked'] or not snapshots.currency_match(stamp, stamp):
        return None
    require_compatible_formats(shifts)  # the save keeps them for Undo
    previous = {p['person_id']: p for p in prior['participants']}
    cleared = {p.person_id for p in value.participants
               if 'supervisor_person_id' in p.model_fields_set and p.supervisor_person_id is None
               and previous.get(p.person_id, {}).get('supervisor_person_id')}
    keep_saved_pairings(value.participants, previous)
    ids = {p.person_id: m.uid() for p in value.participants}
    edited = _edited_session(actor, prior, value, ids)
    sources = {'draft_refs': snapshots._draft_catalogue_refs(db, workspace, own_shifts=shifts), 'draft_inputs': draft_inputs}
    own = sorted((edited if row is prior else row for row in shifts), key=_schedule_order)
    snapshot = snapshots.prepared_edit_snapshot(db, workspace, own, sources)
    data = snapshot.data
    # A pair the save still has to name, or a reason it has to weigh, decides the saved session: evaluate it there.
    if not (value.override_reason or '').strip() and not any(
            p['person_id'] not in cleared and not p['supervisor_person_id'] and trainee_intervals(data, edited, p)
            for p in edited['participants']):
        admission = _admission_check(db, workspace, {'shifts': shifts}, data, override_reason=value.override_reason,
                                     saved_shift_id=prior['id'], draft_assignment_save=True)
        computed = admission.check()
        pending = None
        if '_assignment_settle_scope' not in computed[1] and not admission.blocking_findings(
                computed[0]['new_or_worse_findings']):
            from packages.domain.validation_scope import bounded_assignment_scope
            before, after = ([prior], [edited]) if edited['participants'] != prior['participants'] else ([], [])
            pending = bounded_assignment_scope(_with_mask_token_basis(data), before, after, masks=rule_masks(db, workspace))
        sources['verdict'] = SimpleNamespace(computed=computed, pending=pending)
    rota_sources = {key: sources[key] for key in ('draft_refs', 'draft_inputs', 'verdict') if key in sources}
    return SimpleNamespace(rota=(workspace.id, workspace.revision), stamp=stamp, shifts=shifts, ids=ids, snapshot=snapshot,
                           sources=sources, rota_sources=rota_sources)


def save_shift(db, actor, command, update=False):
    value = (s.ShiftEdit if update else s.ShiftCreate).model_validate(command.payload)
    workspace = draft(db, actor, value.workspace_id, command.expected_revision)
    existing = db.get(m.Shift, value.shift_id) if update else None
    assignment_reply = db.info.get('_assignment_reply')
    if assignment_reply:
        require(assignment_reply_available(db, command, workspace=workspace, row=existing), 'STALE_INPUTS',
                'The session inputs or worker changed; refresh before saving again', 409, {'recoverable': True})
    if not update and 'session_creation' in db.info.get('bulk', {}):
        from .bulk import create_session
        return create_session(db, actor, workspace, value)
    before = snapshots.take_precondition(db, workspace).get('content') if update else None
    prepared = db.info.pop('_prepared_edit', None) if assignment_reply else None
    if prepared is not None and prepared.rota != (workspace.id, workspace.revision):
        prepared = None
    if prepared is not None:
        # Every write to a rota's sessions, and every new baseline (they are append-only), raises the rota's revision.
        snapshots.remember_verified_baseline(db, workspace, *prepared.sources['draft_inputs'])
        db.info['_inspected_sessions'] = prepared.shifts
        prepared.snapshot.unmoved = snapshots.currency_match(snapshots.preparation_stamp(db, workspace), prepared.stamp)
    if before is None or before['workspace']['revision'] != workspace.revision:
        before = (snapshots.workspace_content(db, workspace, shifts=prepared.shifts) if prepared
                  else workspace_content(db, workspace))
    if update:
        require(existing is not None and existing.workspace_id == workspace.id, "NOT_FOUND", "Session not found", 404)
    prior = next((row for row in before['shifts'] if existing and row['id'] == existing.id), {})
    if assignment_reply and (command.expected_fingerprint or '').startswith(s.ASSIGNMENT_STAMP_PREFIX):
        require(bool(prior), 'STALE_INPUTS', 'The session could not be captured; refresh before saving again',
                409, {'recoverable': True})
    previous = {p['person_id']: p for p in prior.get('participants', [])}
    keep_saved_pairings(value.participants, previous)
    proposed = {**prior, 'id': existing.id if existing else None,
                **value.model_dump(mode='json', include=set(s.ShiftInput.model_fields))}
    for participant, parsed in zip(proposed['participants'], value.participants):
        if 'fixed' not in parsed.model_fields_set:
            participant['fixed'] = previous.get(parsed.person_id, {}).get('fixed', False)
    require_change_authority(db, actor, workspace, before, after={**before, 'shifts': [
        row for row in before['shifts'] if row['id'] != proposed['id']] + [proposed]})
    if any(p.supervisor_person_id for p in value.participants):
        # The chosen and kept pairings need authority on this session's local day before anything is written or
        # named: a new or redirected choice is not found, a kept one that lapsed lists the visible current trainee
        # seats. The session save's own reference check below would otherwise tell an unknown supervisor from a
        # hidden one. Pairs named automatically are checked after naming (below), and only once this has passed.
        from .supervisor_options import require_final_pairings
        require_final_pairings(db, actor, workspace, [({**proposed, 'type_snapshot': None}, value.participants,
                                                       prior or None, ())])
    edit_sources = ({**(prepared.sources if prepared.snapshot.unmoved else prepared.rota_sources), 'prepared': prepared.snapshot}
                    if prepared else
                    {'draft_refs': snapshots._draft_catalogue_refs(db, workspace, own_shifts=before['shifts'])}
                    if assignment_reply else None)
    inputs = {'edit_sources': edit_sources} if assignment_reply else {}
    if prepared:
        inputs['assignment_ids'] = prepared.ids
    if existing and prior:
        inputs['shift_services'] = {existing.id: set(prior.get('service_ids') or ())}
    # The session editor (a new session, or its impact preview) has no reason field; the fill panel does.
    # Both send expected_fingerprint, so it cannot tell them apart.
    refusal = ('Save the session without this person, then use the planner fill panel to assign them with a reason; the conflict stays recorded as an audited warning'
               if not update or db.info.get('_planner_preview')
               else 'Enter a reason to assign them anyway; the conflict stays recorded as an audited warning')
    # Run the same synchronous gate for every interactive write; unchanged person/interval
    # assignments are exempted inside assignment_override_people, while changed flags or times
    # must pass the current reason decision before the scoped admission comparison runs.
    # Bulk writes still enforce non-overridable PERSON_INACTIVE blockers while keeping leave conflicts visible.
    override_check = refusal
    override_blockers = BULK_PLACEMENT_BLOCKERS if 'bulk' in db.info else MANUAL_PLACEMENT_BLOCKERS
    row = write_shift(db, actor, workspace, value, existing, inputs=inputs,
                      override_refusal=override_check, override_blockers=override_blockers,
                      existing_service_ids=prior.get('service_ids') if existing and prior else None)
    edited_shift = _retain_edited_shift(db, workspace, before, row) if assignment_reply else None
    named = False
    if value.participants:
        # Keep an explicit clear visible to admission even when an attachment could fill it again.
        explicit_clears = {p.person_id for p in value.participants
                           if 'supervisor_person_id' in p.model_fields_set and p.supervisor_person_id is None
                           and previous.get(p.person_id, {}).get('supervisor_person_id')}
        named = name_attached_supervisors(
            db, workspace, row,
            shared_inputs=inputs.get('shared_inputs'),
            assignment_inputs=inputs.get('assignment_inputs'),
            explicit_clears=explicit_clears, edit_sources=edit_sources, current_shift=edited_shift)
    if named or any(p.supervisor_person_id for p in value.participants):
        # Every final pairing, chosen, kept or named automatically, needs authority on the session's local start day
        # before admission can report on it (preview, save and bulk all pass here or in bulk.create_session).
        final_shift = edited_shift if edited_shift is not None and not named else shift_record(db, row)
        require_pairing_authority(db, actor, workspace, [final_shift], lambda _: prior or None,
                                  {row.id: named or ()})
    preparation = db.info.get('_planning_preparation') or {}
    preparing_update = update and preparation.get('kind') == 'shift.update' and not preparation['replay']
    if (assignment_reply and named) or preparing_update:
        _retain_edited_shift(db, workspace, before, row)
    admission = None
    if 'bulk' not in db.info and update:
        admission = admit_assignment_change(db, actor, workspace, before, 'EDIT_INVALID',
            shared_inputs=inputs.get('shared_inputs'), override_reason=value.override_reason, message=refusal,
            edit_sources=edit_sources, saved_shift_id=row.id,
            draft_assignment_save=bool(assignment_reply and not db.info.get('_planner_preview')))
    reason = value.override_reason.strip() if value.override_reason is not None else None
    result = changed(db, actor, workspace, before, reason or ("Edit session" if update else "Create session"),
                     shared_inputs=inputs.get('shared_inputs'), defer_assignments=update,
                     prepared=admission if assignment_reply else None,
                     edit_sources=edit_sources,
                     session_count=len(before['shifts']) + (0 if update else 1),
                     staffed_creation=not update and bool(value.participants) and 'bulk' not in db.info)
    result["shift_id"] = row.id
    return result


def shift_action(db, actor, command):
    value = s.ShiftAction.model_validate(command.payload)
    require(len(value.reason.strip()) >= 3, 'REASON_REQUIRED', 'Enter a meaningful change reason')
    revision = command.expected_revision
    if value.action == 'cancel' and revision is None:
        workspace = scoped(db, m.Workspace, value.workspace_id, actor)
        revision = workspace.revision
    workspace = draft(db, actor, value.workspace_id, revision)
    before = workspace_content(db, workspace)
    selected_ids = set(value.shift_ids)
    if value.action == 'unassign':
        projected = snapshots.project_series_shifts(db, workspace, before['shifts'])
        selected = [row for row in projected if row['id'] in selected_ids]
        require(not any(inactive(row) for row in selected),
                'SESSION_CLOSED', 'Reopen selected sessions before clearing their people', 409)
        require(not any(assignment_fixed(row, participant) for row in selected for participant in row['participants']),
                'ASSIGNMENT_FIXED', 'Unfix selected assignments before clearing their people', 409)
    unavailable = set()
    if value.action == "release_unavailable":
        # The exact absent-person delta is checked again by changed() after the current findings are known.
        require_change_authority(db, actor, workspace, before)
        unavailable = {(f['shift_id'], f['person_id']) for f in command_evaluate(db, domain_snapshot(db, workspace), _skip_rounds=True)['findings']
                       if f['code'] in {'UNAVAILABLE', 'EXTERNAL_ROTATION'}}
        require(any(sid in value.shift_ids for sid, _ in unavailable), 'NO_UNAVAILABLE_ASSIGNMENTS',
                'No recorded absence or external rotation affects the selected sessions', 409)
    rows = selected_shifts(db, workspace, value.shift_ids)
    require(value.action == 'unlock' or not any(row.locked for row in rows.values()),
            'ASSIGNMENT_LOCKED', 'Unlock before changing a locked session', 409)
    if value.action == 'remove':
        remove_shifts(db, rows)
        return changed(db, actor, workspace, before, value.reason)
    released = {sid for sid, _ in unavailable if sid in rows}
    if value.action == 'release_unavailable':
        require(not any(row.cancelled for row in rows.values()), 'SESSION_CLOSED', 'Reopen the session before finding cover', 409)
        # An explicit reviewed action releases absent people, never healthy fixed work.
        remove_participants(db, [(sid, pid) for sid, pid in unavailable if sid in rows])
    elif value.action == 'unassign':
        require(not any(row.cancelled for row in rows.values()), 'SESSION_CLOSED', 'Reopen the session before clearing its people', 409)
        clear_shift_participants(db, rows)
    types = {}
    if value.action == 'refresh_types':
        prime_shift_batch(db, actor, types, ((m.AssignmentType, {row.assignment_type_id for row in rows.values()}),))
    cancel_snapshot = None
    cancel_policies = ()
    before_by_id = {row['id']: row for row in before['shifts']}
    if value.action == 'cancel' and (
        any(row.series_id for row in rows.values())
        or _department_has_absence_closure_policy(db, actor.department_id)
    ):
        from packages.domain.recurrence import (
            absence_closure_policy_for, active_absence_closure_policies, source_absences_for_shift,
        )
        cancel_snapshot = domain_snapshot(
            db, workspace, own_shifts=before['shifts'],
            include_objectives=False, include_fairness=False, include_manifest=False,
        )
        cancel_policies = active_absence_closure_policies(cancel_snapshot)
        for sid in value.shift_ids:
            shift_dict = before_by_id.get(sid)
            if shift_dict is None:
                continue
            policy = absence_closure_policy_for(cancel_snapshot, shift_dict, policies=cancel_policies)
            if policy is not None and not policy['allow_closure']:
                require(False, 'CLOSURE_DISALLOWED_BY_POLICY',
                        f"Closing this session is disallowed by policy “{policy['policy_name']}”", 409,
                        {'shift_id': sid, 'policy_id': policy['policy_id']})
    closure_provenance = {}
    for sid, row in rows.items():
        if value.action == "cancel":
            row.cancelled = True
            row.cancellation_reason = value.reason
            row.auto_closed = False
            explicit_sources = (value.closure_source_absences or {}).get(sid)
            if explicit_sources is not None:
                sources = [item.model_dump(mode='json') for item in explicit_sources]
            elif cancel_snapshot is not None and sid in before_by_id:
                from packages.domain.recurrence import source_absences_for_shift
                sources = source_absences_for_shift(cancel_snapshot, before_by_id[sid]) or None
            else:
                sources = None
            policy = (absence_closure_policy_for(cancel_snapshot, before_by_id[sid], policies=cancel_policies)
                      if cancel_snapshot is not None and sid in before_by_id else None)
            row.closure_source_absences = sources
            row.closure_policy_id = value.closure_policy_id or (policy['policy_id'] if policy is not None else None)
            if row.closure_source_absences is not None or row.closure_policy_id is not None:
                closure_provenance[sid] = {
                    'closure_policy_id': row.closure_policy_id,
                    'closure_source_absences': row.closure_source_absences or [],
                }
        elif value.action == "reopen":
            row.cancelled = False
            row.cancellation_reason = None
            row.closure_source_absences = None
            row.closure_policy_id = None
            row.auto_closed = False
        elif value.action == "release_unavailable":
            if sid not in released:
                continue
        elif value.action in {"lock", "unlock"}:
            row.locked = value.action == "lock"
        elif value.action == "refresh_types":
            typ = types['inputs'][m.AssignmentType, row.assignment_type_id]
            s.validate_attributes(s.TypeDefinition.model_validate(typ.definition), row.attributes)
            row.type_revision, row.type_snapshot = typ.revision, record(typ)
        # Refreshing a duty-type snapshot is metadata reconciliation, not an
        # occurrence edit. Keep recurring sessions attached to their series.
        if row.series_id and value.action not in {"lock", "unlock", "refresh_types"}:
            row.series_modified = True
        row.revision += 1
    if value.action in {'unassign', 'release_unavailable'}:
        code = 'UNASSIGN_INVALID' if value.action == 'unassign' else 'RELEASE_UNAVAILABLE_INVALID'
        admit_assignment_change(db, actor, workspace, before, code, staffing_gaps_only=True)
    result = changed(db, actor, workspace, before, value.reason)
    if closure_provenance:
        result['closure_provenance'] = closure_provenance
    return result


def _department_has_absence_closure_policy(db, department_id) -> bool:
    """Fast check for whether any active policy could evaluate as an absence_closure rule."""
    rows = db.execute(
        select(m.Policy.kind, m.Policy.definition)
        .where(m.Policy.department_id == department_id, m.Policy.status == 'active', m.Policy.active.is_(True))
    ).all()
    for kind, definition in rows:
        if kind == 'absence_closure':
            return True
        if kind == 'catalogue':
            rule = (definition or {}).get('rule') or {}
            if rule.get('id') == 'absence_closure' and rule.get('on', True):
                return True
    return False


def _apply_automatic_closures_to_rows(db, workspace, *, start=None, end=None, shift_ids=None):
    """Apply eligible policy-gated automatic closures to unlocked draft Shift rows in place."""
    if workspace.status != 'draft' or workspace.archived_at is not None:
        return []
    from packages.domain.recurrence import automatic_closure_candidates

    own_shifts = workspace_content(db, workspace)['shifts']
    snap = domain_snapshot(
        db, workspace, own_shifts=own_shifts,
        include_objectives=False, include_fairness=False, include_manifest=False,
    )
    candidates = automatic_closure_candidates(snap, start, end)
    if shift_ids is not None:
        allowed = set(shift_ids)
        candidates = [c for c in candidates if c['shift_id'] in allowed]
    if not candidates:
        return []
    rows = {
        row.id: row
        for row in db.scalars(
            select(m.Shift).where(
                m.Shift.workspace_id == workspace.id,
                m.Shift.id.in_([c['shift_id'] for c in candidates]),
            )
        )
    }
    applied = []
    for candidate in candidates:
        row = rows.get(candidate['shift_id'])
        if row is None or row.cancelled or row.locked:
            continue
        row.cancelled = True
        row.cancellation_reason = candidate['reason']
        row.closure_source_absences = candidate['source_absences'] or None
        row.closure_policy_id = candidate.get('closure_policy_id')
        row.auto_closed = True
        if row.series_id:
            row.series_modified = True
        row.revision += 1
        applied.append(candidate)
    if applied:
        db.flush()
    return applied


def apply_automatic_closures(db, actor, workspace, *, starts_on=None, ends_on=None, reason=None, emit_audit=False):
    """Reconcile and persist policy-gated automatic closures on an open draft with ChangeSet + optional AuditEvent."""
    if workspace.status != 'draft' or workspace.archived_at is not None:
        return {'workspace': record(workspace, exclude=('validation',)), 'applied_count': 0,
                'closed_shift_ids': [], 'closure_policy_ids': [], 'closure_provenance': {}}
    from . import schedule
    first, last = schedule.window(db, workspace)
    start_day = max(starts_on or first, first)
    end_day = min(ends_on or last, last)
    require(start_day < end_day, 'INVALID_PERIOD', 'The period must end after it starts')
    zone = schedule.zone_of(db, workspace.department_id)
    start, end = local_midnight(start_day, zone), local_midnight(end_day, zone)
    before = workspace_content(db, workspace)
    closed_details = _apply_automatic_closures_to_rows(db, workspace, start=start, end=end)
    if not closed_details:
        return {'workspace': record(workspace, exclude=('validation',)), 'applied_count': 0,
                'closed_shift_ids': [], 'closure_policy_ids': [], 'closure_provenance': {}}
    policy_ids = sorted({d['closure_policy_id'] for d in closed_details if d.get('closure_policy_id')})
    closed_ids = [d['shift_id'] for d in closed_details]
    provenance = {
        d['shift_id']: {
            'closure_policy_id': d.get('closure_policy_id'),
            'closure_source_absences': d.get('source_absences') or [],
        }
        for d in closed_details
    }
    batch_reason = (reason.strip() if reason else None) or (
        closed_details[0]['reason'] if len(closed_details) == 1
        else f"Auto-closed {len(closed_details)} sessions by absence closure policy"
    )
    result = changed(db, actor, workspace, before, batch_reason)
    if emit_audit:
        db.add(m.AuditEvent(
            department_id=actor.department_id,
            actor_id=actor.identity_id,
            action='workspace.reconcile_closures',
            target_id=workspace.id,
            reason=batch_reason,
            correlation_id=db.info.get('correlation_id') or m.uid(),
            detail={
                'closed_shift_ids': closed_ids,
                'closure_policy_ids': policy_ids,
                'closure_provenance': provenance,
                'auto_closed': True,
                'trigger': 'pre_generation',
            },
        ))
        db.flush()
    result.update({
        'applied_count': len(closed_details),
        'closed_shift_ids': closed_ids,
        'closure_policy_ids': policy_ids,
        'closure_provenance': provenance,
    })
    return result


def reconcile_closures(db, actor, command):
    """Explicit draft reconciliation command applying opt-in automatic absence closures."""
    value = s.WorkspaceReconcileClosures.model_validate(command.payload)
    workspace = draft(db, actor, value.workspace_id, command.expected_revision)
    before = workspace_content(db, workspace)
    require_change_authority(db, actor, workspace, before, session_definitions=True)
    return apply_automatic_closures(
        db, actor, workspace,
        starts_on=value.starts_on, ends_on=value.ends_on, reason=value.reason,
        emit_audit=False,
    )


def copy_shifts(db, actor, command):
    value = s.ShiftCopy.model_validate(command.payload)
    workspace = draft(db, actor, value.workspace_id, command.expected_revision)
    before = workspace_content(db, workspace)
    require_change_authority(db, actor, workspace, before, session_definitions=True)
    source = {"shifts": [r for r in before["shifts"] if r["id"] in value.shift_ids]}
    require(len(source["shifts"]) == len(set(value.shift_ids)), "NOT_FOUND", "Some selected sessions were not found", 404)
    offset = timedelta(days=value.offset_days)
    from .supervisor_options import require_destination_people_by_day
    # Copied links are carried associations: each supervisor needs strict authority on the copy's own local day.
    require_destination_people_by_day(db, actor, [
        ({'start': aware(old['start']) + offset},
         {p['supervisor_person_id'] for p in old['participants'] if p.get('supervisor_person_id')})
        for old in source["shifts"]])
    # Deliberate elapsed-day copy; recurrence is the local-wall-time alternative.
    copy_snapshot_into(db, actor, workspace, source, offset=offset, detach_series=True)
    return changed(db, actor, workspace, before, value.reason)


def replace_participants(db, shift_ids, replacements):
    from packages.domain.participation import replaced_participants
    rows = list(db.scalars(select(m.Assignment).where(m.Assignment.shift_id.in_(shift_ids))))
    for shift_id in shift_ids:
        assignments = {row.id: row for row in rows if row.shift_id == shift_id}
        for value in replaced_participants([record(row) for row in assignments.values()], replacements):
            row = assignments[value['id']]
            if row.supervisor_person_id != value['supervisor_person_id']:
                row.supervisor_person_id = value['supervisor_person_id']
                row.revision += 1
            row.person_id = value['person_id']


def refusal_details(findings):
    """The planner needs the clash, never the whole score, coverage or diagnostic graph."""
    return {'findings': [{key: row[key] for key in (
        'code', 'message', 'severity', 'person_id', 'shift_id', 'start', 'end',
        'record_id', 'availability_id', 'rotation_id', 'rule_id') if key in row}
        for row in findings if row.get('severity') == 'error']}


def swap(db, actor, command):
    value = s.DraftSwap.model_validate(command.payload)
    workspace = draft(db, actor, value.workspace_id, command.expected_revision)
    before = workspace_content(db, workspace)
    one, two = db.get(m.Assignment, value.first_assignment_id), db.get(m.Assignment, value.second_assignment_id)
    require(one is not None and two is not None, "NOT_FOUND", "Assignments not found", 404)
    a, b = db.get(m.Shift, one.shift_id), db.get(m.Shift, two.shift_id)
    require(a.workspace_id == workspace.id and b.workspace_id == workspace.id, "NOT_FOUND", "Assignments not found", 404)
    require(a.id != b.id,
            "INVALID_SWAP", "Select two different sessions in the same draft")
    require(not a.locked and not b.locked, "ASSIGNMENT_LOCKED", "Both sessions must be unlocked", 409)
    require(one.person_id != two.person_id, "INVALID_SWAP", "Select two different people")
    other_a = set(db.scalars(select(m.Assignment.person_id).where(m.Assignment.shift_id == a.id)))
    other_b = set(db.scalars(select(m.Assignment.person_id).where(m.Assignment.shift_id == b.id)))
    require(two.person_id not in other_a and one.person_id not in other_b, "DUPLICATE_PARTICIPATION", "A swap cannot duplicate a participant")
    replace_participants(db, [a.id, b.id], {one.id: two.person_id, two.id: one.person_id})
    for participant in (one, two):
        for key, field in assignment_source(actor, 'swap').items():
            setattr(participant, key, field)
    one.revision += 1
    two.revision += 1
    for row in (a, b):
        if row.series_id:
            row.series_modified = True
    db.flush()
    # Both sessions' people changed; their revisions stay, so an open edit of either is not refused as stale.
    input_changes.record_bulk_changes(db, updated=((row, ('participants',), row.revision) for row in (a, b)))
    updated_pair = {row['id']: row for row in snapshots.shift_records(db, [a, b])}
    after = {**before, 'shifts': [updated_pair.get(row['id'], row) for row in before['shifts']]}
    # Planning group and definition authority over the exchange first, so a refused group never learns which pairing
    # would fail. Then each seat keeps its link while its person changes: both sides' final pairings need authority.
    require_change_authority(db, actor, workspace, before, after=after)
    require_pairing_authority(db, actor, workspace, [updated_pair[a.id], updated_pair[b.id]],
                              saved_sessions(before))
    admit_assignment_change(db, actor, workspace, before, 'SWAP_INVALID', message='The complete swap failed validation; neither side was saved')
    result = changed(db, actor, workspace, before, value.reason, session_count=len(before['shifts']))
    return result


def target_deficit(check, shift_id):
    """An open place on this session, including scoped/group cover observed by the shared validator."""
    from packages.domain.coverage import session_open_places
    return session_open_places(check, shift_id)


def propose_move(db, actor, workspace, *, assignment_id, target_shift_id, supervisor_person_id=None):
    """The draft's content before and after moving one placement to another session, without writing.

    Move and the supervisor options share it. The caller has checked the draft and its expected revision. This
    checks the placement, both sessions and their locks, the named supervisor's access at the proposed target,
    change authority over the after-state and access to the moved person, all before it looks at who is on the
    target. The moved seat keeps its id and takes the target's interval, no segments and exactly
    `supervisor_person_id` (None clears its link). Nothing is named automatically."""
    assignment = db.get(m.Assignment, assignment_id)
    require(assignment is not None, 'NOT_FOUND', 'Assignment not found', 404)
    source, target = db.get(m.Shift, assignment.shift_id), db.get(m.Shift, target_shift_id)
    require(source is not None and source.workspace_id == workspace.id, 'NOT_FOUND', 'Assignment not found', 404)
    require(target is not None
            and target.workspace_id == workspace.id and source.id != target.id,
            'INVALID_MOVE', 'Choose two different sessions in the same draft')
    require(not source.locked and not target.locked, 'ASSIGNMENT_LOCKED', 'Both sessions must be unlocked', 409)
    before = workspace_content(db, workspace)
    touched_ids = {source.id, target.id}
    proposed_shifts = [
        copy.deepcopy(row) if row['id'] in touched_ids else row
        for row in before['shifts']
    ]
    proposed = {**before, 'shifts': proposed_shifts}
    shifts = {row['id']: row for row in proposed_shifts if row['id'] in touched_ids}
    participant = next(p for p in shifts[source.id]['participants'] if p['id'] == assignment.id)
    shifts[source.id]['participants'].remove(participant)
    participant.update(start=shifts[target.id]['start'], end=shifts[target.id]['end'], segments=[],
                       supervisor_person_id=supervisor_person_id)
    shifts[target.id]['participants'].append(participant)
    if supervisor_person_id is not None:
        # Access at the proposed target, checked afresh even for the seat's former supervisor: an id the actor may
        # not use there is refused alike whether or not that person is on the target.
        from .supervisor_options import require_destination_access
        require_destination_access(db, actor, supervisor_person_id, shifts[target.id])
    require_change_authority(db, actor, workspace, before, after=proposed)
    person_access(db, actor, assignment.person_id)
    if supervisor_person_id is not None:
        require(supervisor_person_id != assignment.person_id and any(
            p['person_id'] == supervisor_person_id for p in shifts[target.id]['participants']),
            'MOVE_INVALID', 'Name a supervisor who is on the target session; no assignment was moved')
    return before, proposed


def named_choice_allowed(decision, named):
    """Whether the options decision for this exact proposal makes `named` an eligible supervisor of a trainee.

    Fails closed: an absent or partial decision, unknown trainee status or a list without exactly that id all
    refuse. Nothing is inferred from participation, role or ids."""
    if not isinstance(decision, dict) or decision.get('is_trainee') is not True:
        return False
    eligible = decision.get('eligible_ids')
    return isinstance(eligible, list) and named in eligible


def move(db, actor, command):
    """Move one unlocked draft placement, preserving existing problems and exposing its vacated place.

    A named supervisor is saved exactly, or the whole move is refused; no other supervisor is chosen instead."""
    from packages.domain.feasibility import compare_findings
    from packages.domain.finding_causes import COVERAGE_CODES, EDIT_NON_REFUSING_CODES
    from packages.domain.recurrence import series_candidate_allowed

    value = s.DraftMove.model_validate(command.payload)
    require(len(value.reason.strip()) >= 3, 'REASON_REQUIRED', 'Enter a meaningful change reason')
    workspace = draft(db, actor, value.workspace_id, command.expected_revision)
    named = value.supervisor_person_id
    before, proposed = propose_move(db, actor, workspace, assignment_id=value.assignment_id,
                                    target_shift_id=value.target_shift_id, supervisor_person_id=named)
    assignment = db.get(m.Assignment, value.assignment_id)
    source, target = db.get(m.Shift, assignment.shift_id), db.get(m.Shift, value.target_shift_id)
    moved = next(p for row in proposed['shifts'] if row['id'] == target.id for p in row['participants']
                 if p['id'] == assignment.id)
    pending = db.info.get('_assignment_reply') and assignment_reply_available(db, command, workspace=workspace)
    snapshot_options = {'include_fairness': False, 'include_objectives': False} if pending else {}
    data = domain_snapshot(db, workspace, own_shifts=before['shifts'], complete_own_shifts=True, **snapshot_options)
    shifts = {row['id']: row for row in data['shifts'] if row['id'] in data['focus_ids']}
    origin, destination = shifts[source.id], shifts[target.id]
    require(not inactive(origin) and not inactive(destination), 'SESSION_CLOSED',
            'Reopen both sessions before moving a person', 409)
    seat = next(row for row in origin['participants'] if row['id'] == assignment.id)
    require(not assignment_fixed(origin, seat), 'ASSIGNMENT_FIXED', 'Unfix this assignment before moving it', 409)
    require(not any(row['person_id'] == assignment.person_id for row in destination['participants']),
            'DUPLICATE_PARTICIPATION', 'This person is already on the target session')
    require(series_candidate_allowed(data, destination, assignment.person_id), 'USUAL_ASSIGNEES_FIXED',
            'This recurring session keeps its configured usual people', 409)
    baseline = command_evaluate(db, data, include_fairness_goals=not pending, _skip_rounds=True)
    open_places = target_deficit(baseline, target.id)
    require(open_places > 0, 'NO_OPEN_PLACE', 'The target session has no open place', 409)
    if named is not None:
        # The recorded options decision on this exact proposal, before any write; no other supervisor stands in.
        from .supervisor_options import supervisor_choices
        decision = supervisor_choices(db, actor, workspace, proposed, shift_id=target.id,
                                      trainee_person_id=assignment.person_id)
        require(named_choice_allowed(decision, named), 'MOVE_INVALID',
                'The named supervisor is not a current choice for this placement on the target session; '
                'no assignment was moved')
    # Persist the proposed seat itself. A fixed seat was refused above; the moved one is never fixed.
    participant = {key: moved[key] for key in s.ParticipantInput.model_fields if key in moved}
    participant['fixed'] = False
    parsed = s.ShiftInput.model_validate({**{key: destination[key] for key in (
        'assignment_type_id', 'location_id', 'service_ids', 'attributes', 'start', 'end')},
        'participants': [{key: row[key] for key in s.ParticipantInput.model_fields if key in row}
                         for row in destination['participants']] + [participant]}).participants[-1]
    assignment.shift_id = target.id
    for key, field in parsed.model_dump().items():
        setattr(assignment, key, field)
    for key, field in assignment_source(actor, 'manual').items():
        setattr(assignment, key, field)
    assignment.revision += 1
    for row in (source, target):
        row.revision += 1
        if row.series_id:
            row.series_modified = True
    automatic = set()
    if named is None:
        # Only an ordinary Move names missing pairs on the target; a named link stays exactly as chosen.
        automatic = name_attached_supervisors(db, workspace, target) or set()
    # Both ends' final pairings, including any just named automatically, need authority on their own local day,
    # checked together so the reply never depends on which end is read first.
    db.flush()
    require_pairing_authority(db, actor, workspace, snapshots.shift_records(db, [source, target]),
                              saved_sessions(before), {target.id: automatic})
    admission = admit_assignment_change(db, actor, workspace, before, 'MOVE_INVALID',
                                       message='The move introduces a mandatory problem; no assignment was moved')
    if pending:
        # Move still needs the whole decision check, including whether the destination gained cover.
        check = command_evaluate(db, admission[1], include_fairness_goals=False, _skip_rounds=True)
    else:
        result = changed(db, actor, workspace, before, value.reason, session_count=len(before['shifts']))
        check = workspace.validation
    if named is not None:
        # And on the whole after-state: exactly that supervisor, with no pairing problem for this placement.
        pairing = [row for row in check['findings'] if row['code'] in {'SUPERVISION_PAIRING', 'ATTACHMENT_PAIRING'}
                   and row.get('shift_id') == target.id and row.get('person_id') == assignment.person_id]
        require(assignment.supervisor_person_id == named and not pairing, 'MOVE_INVALID',
                'The named supervisor cannot take this placement on the target session; no assignment was moved',
                422, refusal_details(pairing))
    introduced = compare_findings(baseline, check, protect_intervals=True)['new_or_worse_findings']
    # Moving leaves its source open, while new skill, lead, supervision and other mandatory problems still block it.
    require(not any(row['code'] not in EDIT_NON_REFUSING_CODES
                    or row['code'] in COVERAGE_CODES and row.get('shift_id') != source.id
                    for row in introduced),
            'MOVE_INVALID', 'The move introduces a mandatory problem; no assignment was moved', 422, refusal_details(introduced))
    remaining = target_deficit(check, target.id)
    require(remaining < open_places, 'MOVE_DOES_NOT_FILL',
            'This person does not fill the target open place; no assignment was moved', 422, refusal_details(check['findings']))
    return changed(db, actor, workspace, before, value.reason, prepared=admission, defer_assignments=True,
                   session_count=len(before['shifts'])) if pending else result


def latest_change(workspace, *columns, skip_single_sort=False, before=None):
    """Newest history entry at the current content revision or an earlier Undo boundary."""
    revision = m.ChangeSet.before_snapshot['workspace']['revision'].as_integer()
    content_revision = workspace.content_revision if before is None else before.content_revision
    query = select(*columns).where(m.ChangeSet.workspace_id == workspace.id,
                                   m.ChangeSet.resulting_content_revision == content_revision)
    if before is not None:
        query = query.where(revision < before.revision)
    if skip_single_sort:
        # Extract the revision from the large snapshot only when it can affect the choice.
        revision = case((func.count().over() > 1, revision))
    return query.order_by(revision.desc()).limit(1)


def edit_history_head(db, workspace, before=None):
    C = m.ChangeSet
    return db.execute(latest_change(workspace, C.id, C.undone, C.actor_id, C.created_at,
        C.before_snapshot['_edit_action'].as_string().label('edit_action'),
        C.before_snapshot['_undo_of'].as_string().label('undo_of'),
        skip_single_sort=True, before=before)).first()


def undo_target(db, workspace, head=None):
    """An Undo step points to the original edit's pre-state, where Undo continues."""
    head = edit_history_head(db, workspace) if head is None else head
    C = m.ChangeSet
    revision = C.before_snapshot['workspace']['revision'].as_integer()
    while head is not None and head.undo_of is not None:
        # Read the head revision only when the linked edit exists.
        head_revision = select(revision).where(C.id == head.id).correlate(None).scalar_subquery()
        before = db.execute(select(revision.label('revision'),
            C.before_snapshot['workspace']['content_revision'].as_integer().label('content_revision'),
            C.before_snapshot['workspace']['status'].as_string().label('status'),
            head_revision.label('head_revision'))
            .where(C.id == head.undo_of, C.workspace_id == workspace.id)).first()
        # A reopened review can leave an acknowledgement-only Undo at the boundary.
        if (before is None or before.status not in (None, 'draft')
                or before.revision is None or before.content_revision is None
                or before.head_revision is None or before.revision >= before.head_revision):
            return None
        head = edit_history_head(db, workspace, before)
    return head if head is not None and not head.undone else None


def describe_undo_target(db, actor, workspace, target, *, action=None, show_name=False):
    if target is None:
        return None
    from packages.contracts.audit import AUDIT_ACTION_CATALOGUE, audit_summary
    action = getattr(target, 'edit_action', action)
    own = target.actor_id == actor.identity_id
    name = None
    if show_name and not own:
        from .people import visible_identity_names
        name = visible_identity_names(db, actor, [target.actor_id]).get(target.actor_id)
    return s.UndoEdit(
        id=target.id, revision=workspace.revision, own=own, author=name,
        label=audit_summary(action) if action in AUDIT_ACTION_CATALOGUE else 'changed the rota',
        at=aware(target.created_at),
    ).model_dump(mode='json')


def with_baseline_marker(db, workspace, current, snapshot):
    """An Undo or Redo across Use all defaults records the baseline it replaces, so the next step restores it."""
    if not snapshot.get('_baseline_id'):
        return current
    from apps.api.workspace_baselines import latest
    return {**current, '_baseline_id': latest(db, workspace.id, include_payload=False).id}


def put_back(db, actor, workspace, snapshot, current):
    """Make the draft what `snapshot` recorded (Undo and Redo). Only the sessions that differ are rewritten (proportional
    to the edit); returns whether the content changed."""
    before_shifts = {r['id']: r for r in snapshot['shifts']}
    same = {r['id'] for r in current['shifts'] if before_shifts.get(r['id']) == r}
    changed_ids = [r['id'] for r in current['shifts'] if r['id'] not in same]
    for chunk in chunks(changed_ids):
        input_changes.bulk_delete(db, m.Assignment, m.Assignment.shift_id.in_(chunk))
        db.execute(delete(m.ShiftService).where(m.ShiftService.shift_id.in_(chunk)))
        input_changes.bulk_delete(db, m.Shift, m.Shift.id.in_(chunk))
    db.flush()
    prior = snapshot['workspace']
    workspace.target_overrides = prior.get('target_overrides', [])
    workspace.rule_adjustments = prior.get('rule_adjustments', [])
    from .workspace_inputs import VALUE_ACTIONS, restore_baseline
    entries_before = [row for row in current['workspace'].get('input_entries') or () if row['action'] in VALUE_ACTIONS]
    workspace.input_entries = copy.deepcopy(prior.get('input_entries')) or None
    # Use all defaults recorded the baseline it replaced; this step's own edit is the next revision.
    restored_baseline = (restore_baseline(db, actor, workspace, snapshot['_baseline_id'], revision=workspace.revision + 1)
                         if snapshot.get('_baseline_id') else None)
    workspace.accepted_issues = prior.get('accepted_issues', [])
    workspace.starts_on = date.fromisoformat(str(prior['starts_on']))  # a placement beside a published rota is undone too
    workspace.replaces_publication_id = prior.get('replaces_publication_id')
    context_id = prior.get('context_draft_id')
    if context_id is not None and context_id != workspace.context_draft_id:
        try:
            scoped(db, m.Workspace, context_id, actor)
        except Problem as error:
            if error.code != 'NOT_FOUND' or workspace.context_draft_id is not None:
                raise
            # Retained edit history may still refer to an earlier draft deleted after unlinking.
            context_id = None
    workspace.context_draft_id = context_id
    restored = record(workspace)
    copy_snapshot_into(db, actor, workspace, {'shifts': [r for i, r in before_shifts.items() if i not in same]}, preserve_ids=True)
    entries_after = [row for row in workspace.input_entries or () if row['action'] in VALUE_ACTIONS]
    return (len(same) != len(before_shifts) or len(same) != len(current['shifts']) or any(
        current['workspace'][key] != restored[key]
        for key in ('target_overrides', 'rule_adjustments', 'starts_on', 'replaces_publication_id', 'context_draft_id'))
        or entries_before != entries_after or restored_baseline is not None)


def undo(db, actor, command):
    value = s.WorkspaceUndoInput.model_validate(command.payload)
    workspace = draft(db, actor, command.target_id, command.expected_revision)
    lock_jobs = not db.info.get('_planner_preview') and db.info.get('_planning_preparation', {}).get('replay', True)
    if lock_jobs:
        db.refresh(workspace, with_for_update={'key_share': True, 'of': m.Workspace})
        draft(db, actor, command.target_id, command.expected_revision)
    target = undo_target(db, workspace)
    require(value.undo_of is None or target is not None and value.undo_of == target.id,
            "STALE_UNDO", "This edit can no longer be undone", 409)
    require(target is not None, "NO_UNDO", "Nothing left to undo", 409)
    change = db.get(m.ChangeSet, target.id)
    current = with_baseline_marker(db, workspace, workspace_content(db, workspace), change.before_snapshot)
    require_change_authority(db, actor, workspace, current, after=change.before_snapshot)
    from .workspace_inputs import require_history_safety
    require_history_safety(db, workspace, current, change.before_snapshot)
    content_changed = put_back(db, actor, workspace, change.before_snapshot, current)
    change.undone = True
    unapplied = []
    # Undoing an applied auto-schedule proposal: it is no longer applied (the panel then offers a fresh run).
    if content_changed:
        receipt_column, raw_revision, current_revision = job_reconciliation_columns()
        jobs = select(m.Job, receipt_column, raw_revision).options(
            defer(m.Job.input_snapshot), defer(m.Job.result)).where(
            m.Job.workspace_id == workspace.id, m.Job.status == 'applied',
            current_revision == change.resulting_content_revision).order_by(m.Job.id)
        if lock_jobs:
            jobs = jobs.with_for_update(of=m.Job).execution_options(populate_existing=True)
        for job, receipt, revision in db.execute(jobs):
            result = job_result_with_reconciliation(job, {'reconciliation': receipt,
                                                          'applied_content_revision': revision})
            if result['applied_content_revision'] == change.resulting_content_revision:
                job.status = 'succeeded'
                if result['reconciliation']:
                    retain_job_reconciliation(job, {**result['reconciliation'], 'status': 'undone'})
                job.progress = job_progress_record(job.progress)
                job.revision += 1
                unapplied.append(job.id)
    # Record which original edit was undone. Undo follows that edit's
    # pre-state; Redo follows the arrangement this Undo replaced.
    current = {**current, '_undo_of': change.id, '_unapplied_job_ids': unapplied}
    reverses_apply = bool(unapplied) and change.before_snapshot.get('_edit_action') == 'generation.apply'
    return changed(db, actor, workspace, current, value.reason, content_changed=content_changed, undoable=False,
                   allow_large_reply_delta=reverses_apply, defer_assignments=bool(db.info.get('_assignment_reply')))


def edit_availability(db, actor, workspace):
    """Read the exact Undo edit and Redo availability with the same history lookup as both commands. Only a reader who
    may change this draft learns of its edits: never another person's sandbox, nor a scoped planner with no group left."""
    if (not actor.permits('coordinator') or workspace.status != 'draft' or workspace.archived_at is not None
            or not may_edit(db, actor, workspace)):
        return {'can_undo': False, 'undo_edit': None}, False
    row = edit_history_head(db, workspace)
    target = undo_target(db, workspace, row) if row is not None else None
    return ({'can_undo': target is not None,
             'undo_edit': describe_undo_target(db, actor, workspace, target, show_name=True)},
            _has_redo(row, actor.identity_id))


def redo_available(db, actor, workspace):
    if workspace.status != 'draft' or workspace.archived_at is not None:
        return False
    return _has_redo(edit_history_head(db, workspace), actor.identity_id)


def _has_redo(row, identity_id):
    return row is not None and row.undo_of is not None and row.actor_id == identity_id


def require_pairing_authority(db, actor, workspace, rows, saved, automatic=None):
    """Final named-supervisor pairings on `rows` (session records), checked together across every session and day of
    the command by `supervisor_options.require_final_pairings`, before it is kept. `saved(row)` is the same session's
    record before the command, or None for a copied or carried session; `automatic` maps a session id to the pairs
    this command named itself, which are never retained."""
    from .supervisor_options import require_final_pairings
    automatic = automatic or {}
    require_final_pairings(db, actor, workspace, [(row, row['participants'], saved(row), automatic.get(row['id'], ()))
                                                  for row in rows])


def saved_sessions(before):
    """`saved` for require_pairing_authority: each session's record in `before`, by id."""
    held = {row['id']: row for row in before['shifts']}
    return lambda row: held.get(row['id'])


def require_redo_placements(db, actor, workspace, snapshot, current):
    """Redo places people again: the same absence, rotation, restriction and zero-limit check as a forward edit
    (write_shift). A placement it now blocks must carry the reason recorded with it, else nothing is redone."""
    now = {r['id']: r for r in current['shifts']}
    rows = [r for r in snapshot['shifts'] if now.get(r['id']) != r and not r.get('cancelled') and r['participants']]
    previous, kept, services = {}, {}, {}
    # One bounded query per kind for the whole redo, never one per session (sessions, their clinics, their people).
    for chunk in chunks([r['id'] for r in rows if r['id'] in now]):
        for a in db.scalars(select(m.Assignment).where(m.Assignment.shift_id.in_(chunk))):
            previous.setdefault(a.shift_id, {})[a.person_id] = a
        kept.update((row.id, row) for row in db.scalars(select(m.Shift).where(m.Shift.id.in_(chunk))))
        for shift_id, service_id in db.execute(select(m.ShiftService.shift_id, m.ShiftService.service_id)
                                               .where(m.ShiftService.shift_id.in_(chunk))):
            services.setdefault(shift_id, set()).add(service_id)
    known = {'organisation': db.get(m.Organisation, actor.organisation_id), 'shift_services': services,
             'zero_limit_trials': []}
    reasons, blocked, owners = {}, set(), []
    for row in rows:
        typ = db.get(m.AssignmentType, row['assignment_type_id'])
        known.setdefault(('snapshot', typ.id), record(typ))
        value = s.ShiftInput.model_validate({**{key: row[key] for key in (
            'assignment_type_id', 'location_id', 'service_ids', 'attributes', 'start', 'end')},
            'participants': [{key: p[key] for key in s.ParticipantInput.model_fields if key in p} for p in row['participants']]})
        reasons[row['id']] = {p['person_id']: p.get('override_reason') for p in row['participants']}
        row_blocked = assignment_override_people(db, workspace, value, previous.get(row['id'], {}),
                                                 kept.get(row['id']), typ, known)
        allowed = known.get('override_allowed_people', set())
        blocked |= {pid for pid in row_blocked
                    if not reasons[row['id']].get(pid) or pid not in allowed}
        owners += [row['id']] * (len(known['zero_limit_trials']) - len(owners))
    for owner, checked in zip(owners, zero_limit_trial_results(db, known['zero_limit_trials'])):
        blocked |= {f['person_id'] for f in checked['person_findings']
                    if f['severity'] == 'error' and f['code'] in ZERO_LIMIT_FINDING_CODES
                    and (not reasons[owner].get(f['person_id'])
                         or not assignment_reason_allowed(known['assignment_inputs'], f))}
    if blocked:
        names = sorted(db.scalars(select(m.Person.display_name).where(m.Person.id.in_(blocked))))
        require(False, 'REDO_BLOCKED', f"Nothing was redone: {', '.join(names)} can no longer be placed there (leave, rotation "
                "or a restriction changed since). Make the edit again, with a reason if it must stand.", 409,
                {'person_ids': sorted(blocked)})


def redo(db, actor, command):
    """Redo is the inverse of the latest Undo (SW3-A-06): the same person, only while nothing changed the rota since (any
    edit moves its content revision, so a new edit ends Redo). It re-runs the forward edit's placement check and the
    whole rota check, and is itself an edit: audited, and undoable again."""
    value = s.Decision.model_validate(command.payload)
    workspace = draft(db, actor, command.target_id, command.expected_revision)
    lock_jobs = not db.info.get('_planner_preview') and db.info.get('_planning_preparation', {}).get('replay', True)
    if lock_jobs:
        db.refresh(workspace, with_for_update={'key_share': True, 'of': m.Workspace})
        draft(db, actor, command.target_id, command.expected_revision)
    step = db.scalar(latest_change(workspace, m.ChangeSet))
    require(step is not None and step.before_snapshot.get('_undo_of') and step.actor_id == actor.identity_id, 'NO_REDO',
            'Nothing to redo: Redo follows your own Undo, until the rota changes again', 409)
    current = with_baseline_marker(db, workspace, workspace_content(db, workspace), step.before_snapshot)
    require_change_authority(db, actor, workspace, current, after=step.before_snapshot)
    # Redo places people again: every association it restores needs authority now, before REDO_BLOCKED can name
    # anyone. A cancelled session's links count too: Reopen later makes them active without naming anyone again.
    present = {row['id']: row for row in current['shifts']}
    require_pairing_authority(db, actor, workspace, [row for row in step.before_snapshot['shifts']
                                                     if present.get(row['id']) != row], saved_sessions(current))
    from .workspace_inputs import require_history_safety
    require_history_safety(db, workspace, current, step.before_snapshot)
    require_redo_placements(db, actor, workspace, step.before_snapshot, current)
    content_changed = put_back(db, actor, workspace, step.before_snapshot, current)
    # An auto-schedule proposal its Undo took off the draft is applied again, at the content Redo just made.
    receipt_column, _, _ = job_reconciliation_columns()
    revision = workspace.content_revision + int(content_changed)
    jobs = select(m.Job, receipt_column).options(defer(m.Job.input_snapshot), defer(m.Job.result)).where(
        m.Job.id.in_(step.before_snapshot.get('_unapplied_job_ids') or []),
        m.Job.workspace_id == workspace.id, m.Job.status == 'succeeded').order_by(m.Job.id)
    if lock_jobs:
        jobs = jobs.with_for_update(of=m.Job).execution_options(populate_existing=True)
    for job, receipt in db.execute(jobs):
        receipt = job_result_with_reconciliation(job, {'reconciliation': receipt})['reconciliation']
        job.status = 'applied'
        retain_job_reconciliation(job, {**receipt, 'status': 'applied', 'applied_content_revision': revision}
                                  if receipt else None, applied_revision=revision)
        job.progress = job_progress_record(job.progress)
        job.revision += 1
    return changed(db, actor, workspace, current, value.reason, content_changed=content_changed,
                   defer_assignments=bool(db.info.get('_assignment_reply')))


def series_occurrences(snapshot, series, definition, start, end, *, time_issues=None, invalid_choice_dates=None):
    """Date-set openings filter templates through the same calendar evaluator as validation."""
    from .time_resolution import require_series_times
    if start >= end:
        return []
    timing = {'unresolved_times': [], 'invalid_duration_dates': []} if time_issues is None else time_issues
    issues = timing['unresolved_times']
    invalid_dates = timing['invalid_duration_dates']
    try:
        occurrences = expand_dated(definition, start, end, issues, invalid_choice_dates=invalid_choice_dates)
        usable = usable_occurrences(snapshot, series.location_id, series.assignment_type_id, definition,
                                    occurrences, issues, invalid_dates)
        issues.sort(key=lambda issue: (issue['occurrence_on'], issue['field'] == 'end'))
        if time_issues is None:
            require_series_times(issues, invalid_dates)
        return usable
    except SeriesResourceUnknown as error:
        require(False, 'RESOURCE_UNKNOWN', str(error), 422, {'resource_pool_id': error.pool_id})
    except DateSetRangeError as error:
        require(False, 'DATE_SET_RANGE', f'Cannot expand recurring template: {error}')
    except LocalTimeChoiceMismatch as error:
        require(False, 'SERIES_TIME_UNRESOLVED', str(error))
    except ValueError as error:
        require(False, 'SERIES_TIME_UNRESOLVED', f'Cannot expand recurring template: {error}')


def materialise_occurrence(db, actor, workspace, series, definition, occurrence, snapshot, batch=None):
    from packages.domain.validation import index_person_rows
    if '_template_bookings' not in snapshot:
        snapshot['_person_rows'] = index_person_rows(snapshot)
        snapshot['_template_bookings'] = template_bookings(snapshot)
    a, b = occurrence['start'], occurrence['end']
    participants, skipped = occurrence_participants(definition, occurrence, snapshot, snapshot['_template_bookings'])
    row = write_shift(db, actor, workspace, s.ShiftInput(assignment_type_id=series.assignment_type_id,
        location_id=series.location_id, service_ids=definition.service_ids, attributes=definition.attributes,
        participants=participants, start=a, end=b), series_id=series.id, batch=batch, source='recurring',
        source_people=definition.default_person_ids)
    row.template_skipped = skipped
    series_snapshots = batch.setdefault('series_snapshots', {}) if batch is not None else {}
    key = series.id, series.revision
    if key not in series_snapshots:
        series_snapshots[key] = record(series)
    row.series_snapshot = series_snapshots[key]
    if batch is None:
        snapshot['shifts'].append(shift_record(db, row))
    for p in participants:
        snapshot['_template_bookings'].setdefault(p.person_id, []).append((row.id, p.start, p.end))
    return row


def expand_series(db, actor, command):
    value = s.SeriesExpand.model_validate(command.payload)
    workspace = draft(db, actor, value.workspace_id, command.expected_revision)
    if (db.info.get('_planning_preparation') or {}).get('kind') == 'series.expand':
        snapshots.precondition_snapshot(db, workspace, for_series_expansion=True)
    held = snapshots.take_precondition(db, workspace)
    before = held.get('content') or workspace_content(db, workspace)
    require_change_authority(db, actor, workspace, before, session_definitions=True)
    count = 0
    organisation = db.get(m.Organisation, actor.organisation_id)
    edit_sources = held.get('edit_sources')
    if edit_sources is None:
        shared_inputs = held.get('inputs')
        if shared_inputs is None:
            shared_inputs = snapshots.prepared_snapshot_inputs(db, organisation)
        edit_sources = {'shared_inputs': shared_inputs}
    template_data = held.get('data')
    if template_data is None:
        template_data = domain_snapshot(db, workspace, edit_sources=edit_sources)
    skipped_people, batch, created_ids, left_out = [], {'inputs': {'organisation': organisation}}, [], []
    series_rows = selected_series(db, actor, value.series_ids or [value.series_id])
    prime_series_batch(db, actor, batch, series_rows)
    series_ids = {r.id for r in series_rows}
    previous_rows = list(db.scalars(select(m.Shift).where(m.Shift.workspace_id == workspace.id,
        m.Shift.series_id.in_(series_ids)))) if any(r['series_id'] in series_ids for r in before['shifts']) else []
    for series in series_rows:
        require(series.active, "SERIES_INACTIVE", "This recurring series is inactive")
        start, end = max(workspace.starts_on, series.starts_on), min(workspace.ends_on, series.ends_on or workspace.ends_on)
        require(start < end, "NO_OCCURRENCES", "The series and workspace do not intersect")
        definition = stored_series_definition(series.definition)
        previous = [r for r in previous_rows if r.series_id == series.id]
        require(all(r.occurrence_on is not None and r.series_revision is not None for r in previous),
                "SERIES_LINEAGE_UNKNOWN", "Legacy instances have unknown template provenance. Edit them individually; do not infer occurrence identities.", 409)
        require(all(r.series_revision == series.revision for r in previous),
                "SERIES_CHANGED", "The template changed. Use the reviewed following-occurrence update instead of duplicating old instances.", 409)
        existing = {r.occurrence_on for r in previous}
        occurrences = [row for row in series_occurrences(template_data, series, definition, start, end)
                       if row['occurrence_on'] not in existing]
        if fault := series_left_out(db, actor, series, definition, occurrences):
            left_out.append(fault)
            continue
        for occurrence in occurrences:
            day = occurrence['occurrence_on']
            row = materialise_occurrence(db, actor, workspace, series, definition, occurrence, template_data, batch=batch)
            row.series_revision, row.occurrence_on = series.revision, day
            skipped_people.extend({'shift_id': row.id, **r} for r in row.template_skipped)
            created_ids.append(row.id)
            count += 1
    require_added(count, left_out)
    flush_shift_batch(db, batch)
    require(count > 0, "NO_NEW_OCCURRENCES", "No new occurrences; existing series instances were not duplicated", 409)
    auto_closed = (_apply_automatic_closures_to_rows(db, workspace, shift_ids=created_ids)
                   if _department_has_absence_closure_policy(db, actor.department_id) else [])
    # Only this draft's sessions changed; reuse its catalogues and published rows within the same write lock.
    result = changed(db, actor, workspace, before, "Materialise reviewed recurring series",
                     external_snapshot=template_data, edit_sources=edit_sources,
                     session_count=len(before['shifts']) + count)
    result["created_count"] = count
    result['left_out'] = left_out
    result['template_skipped'] = skipped_people
    if auto_closed:
        result['closed_shift_ids'] = [d['shift_id'] for d in auto_closed]
        result['closure_policy_ids'] = sorted({d['closure_policy_id'] for d in auto_closed if d.get('closure_policy_id')})
        result['closure_provenance'] = {
            d['shift_id']: {'closure_policy_id': d.get('closure_policy_id'),
                            'closure_source_absences': d.get('source_absences') or []}
            for d in auto_closed
        }
    return result


def replaced_sessions_words(rows, records, shown=5):
    """Which sessions an update of their series would replace, and why each one asks first."""
    def why(row):
        people = len(records[row.id]["participants"])
        return ', '.join(filter(None, (
            'closed' if row.cancelled else 'changed by hand' if row.series_modified else '',
            f"{people} {'person' if people == 1 else 'people'}" if people else '')))
    rows = sorted(rows, key=lambda row: row.occurrence_on)
    named = [f"{row.occurrence_on:%a} {row.occurrence_on.day} {row.occurrence_on:%b} ({why(row)})" for row in rows[:shown]]
    more = f" and {len(rows) - shown} more" if len(rows) > shown else ''
    return (f"This would replace {len(rows)} session{'s' if len(rows) != 1 else ''}: {'; '.join(named)}{more}. "
            "Tick the box to replace them, or choose a later date.")


def reconcile_series(db, actor, command):
    """Replace a bounded future logical-date slice, atomically, on explicit review.

    Occurrence identity is the stored series-local date, not an inferred start
    instant. Earlier dates and historical publications are never rewritten.
    """
    value = s.SeriesReconcile.model_validate(command.payload)
    workspace = draft(db, actor, value.workspace_id, command.expected_revision)
    series = scoped(db, m.RecurringSeries, value.series_id, actor)
    expected(series, value.expected_series_revision)
    require(workspace.starts_on <= value.from_on < workspace.ends_on, "OUTSIDE_WORKSPACE",
            "The following-occurrence date must lie within this workspace")
    before = workspace_content(db, workspace)
    require_change_authority(db, actor, workspace, before, session_definitions=True)
    previous = list(db.scalars(select(m.Shift).where(m.Shift.workspace_id == workspace.id,
        m.Shift.series_id == series.id).order_by(m.Shift.start, m.Shift.id)))
    require(all(r.occurrence_on is not None and r.series_revision is not None for r in previous),
            "SERIES_LINEAGE_UNKNOWN", "Legacy instances have unknown template provenance. Edit them individually; do not infer occurrence identities.", 409)
    selected = {r.occurrence_on: r for r in previous if r.occurrence_on >= value.from_on}
    require(not any(r.locked for r in selected.values()), "ASSIGNMENT_LOCKED",
            "Following-occurrence updates never change locked sessions. Unlock them explicitly or choose a later boundary.", 409)
    old_records = {r["id"]: r for r in before["shifts"]}
    touched = [r for r in selected.values() if r.series_modified or r.cancelled or old_records[r.id]["participants"]]
    require(not touched or value.replace_modified, "SERIES_MODIFIED",
            replaced_sessions_words(touched, old_records), 409)
    definition = stored_series_definition(series.definition)
    start, end = max(value.from_on, series.starts_on), min(workspace.ends_on, series.ends_on or workspace.ends_on)
    template_data = snapshots.take_precondition(db, workspace).get('data') or domain_snapshot(db, workspace)
    occurrences = series_occurrences(template_data, series, definition, start, end) if series.active else []
    planned = {row['occurrence_on']: row for row in occurrences}
    # Refuse ambiguity even if a future recurrence definition permits >1 per day.
    require(len(planned) == len(occurrences), "SERIES_AMBIGUOUS", "An occurrence date must have one unambiguous session", 409)
    carried = {}
    for day, occurrence in planned.items():
        row = selected.get(day)
        if row is None or value.participant_policy != "preserve_offsets":
            continue
        delta, carried[day] = occurrence["start"] - aware(row.start), []
        for person in old_records[row.id]["participants"]:
            a, b = aware(person["start"]) + delta, aware(person["end"]) + delta
            require(occurrence["start"] <= a < b <= occurrence["end"], "SERIES_PARTICIPANT_OUTSIDE",
                    "A retained participation interval will not fit the new session. Edit it individually or explicitly clear people; no interval was truncated.", 409)
            carried[day].append(s.ParticipantInput(person_id=person["person_id"], start=a, end=b,
                participation=person["participation"], overtime=person["overtime"],
                fixed=person.get('fixed', False),
                supervisor_person_id=person.get('supervisor_person_id'), team_lead=person.get('team_lead', False),
                segments=shifted_segments(person, delta)))
    # Retimed occurrences carry their saved links: every final pairing of the slice, on each occurrence's local day,
    # is checked together before anything is removed or written. Each is issued the live type again.
    from .supervisor_options import require_final_pairings
    require_final_pairings(db, actor, workspace, [(
        {'id': selected[day].id, 'assignment_type_id': series.assignment_type_id, 'type_snapshot': None,
         'start': planned[day]['start'], 'end': planned[day]['end']}, participants,
        {'start': selected[day].start, 'participants': old_records[selected[day].id]['participants']}, ())
        for day, participants in sorted(carried.items())])
    created = updated = removed = 0
    for day, row in selected.items():
        if day not in planned:
            input_changes.bulk_delete(db, m.Assignment, m.Assignment.shift_id == row.id)
            db.execute(delete(m.ShiftService).where(m.ShiftService.shift_id == row.id))
            db.delete(row)
            removed += 1
    db.flush()
    template_data, skipped_people = domain_snapshot(db, workspace) if removed else template_data, []
    if definition.usual_assignees_fixed and planned:
        from packages.domain.validation import index_person_rows
        template_data['_person_rows'] = index_person_rows(template_data)
    for day, occurrence in sorted(planned.items()):
        row = selected.get(day)
        if row is None:
            row = materialise_occurrence(db, actor, workspace, series, definition, occurrence, template_data)
            row.series_revision, row.occurrence_on = series.revision, day
            skipped_people.extend({'shift_id': row.id, **r} for r in row.template_skipped)
            created += 1
            continue
        participants = list(carried.get(day, []))
        if definition.usual_assignees_fixed:
            usual = set(definition.default_person_ids)
            participants = [p.model_copy(update={'fixed': True}) if p.person_id in usual else p for p in participants]
            present = {p.person_id for p in participants}
            forced, skipped = fixed_series_participants(definition, occurrence, template_data, present)
            participants.extend(forced)
        data = s.ShiftInput(assignment_type_id=series.assignment_type_id, location_id=series.location_id,
            service_ids=definition.service_ids, attributes=definition.attributes, participants=participants,
            start=occurrence['start'], end=occurrence['end'])
        row = write_shift(db, actor, workspace, data, existing=row, series_id=series.id, preserve_source=True,
                          source_people=definition.default_person_ids)
        row.series_revision, row.occurrence_on = series.revision, day
        row.series_snapshot = record(series)
        if definition.usual_assignees_fixed:
            row.template_skipped = skipped
            skipped_people.extend({'shift_id': row.id, **r} for r in skipped)
        # New template timing does not erase the provenance of retained manual assignments.
        row.series_modified = bool(old_records[row.id].get('series_modified') and participants
                                   and value.participant_policy == 'preserve_offsets')
        row.cancelled = False
        row.cancellation_reason = None
        row.closure_source_absences = None
        row.closure_policy_id = None
        row.auto_closed = False
        template_data['shifts'] = [r for r in template_data['shifts'] if r['id'] != row.id]
        current = shift_record(db, row)
        template_data['shifts'].append(current)
        if '_template_bookings' in template_data:
            bookings = template_data['_template_bookings']
            for pid in {p['person_id'] for p in [*old_records[row.id]['participants'], *current['participants']]}:
                bookings[pid] = [r for r in bookings.get(pid, []) if r[0] != row.id]
            for p in current['participants']:
                bookings.setdefault(p['person_id'], []).append((row.id, aware(p['start']), aware(p['end'])))
        updated += 1
    require(created or updated or removed, "NO_OCCURRENCES", "There are no existing or proposed occurrences in this slice", 409)
    reconciled_ids = [r.id for r in db.scalars(select(m.Shift).where(
        m.Shift.workspace_id == workspace.id, m.Shift.series_id == series.id, m.Shift.occurrence_on >= value.from_on))]
    auto_closed = (_apply_automatic_closures_to_rows(db, workspace, shift_ids=reconciled_ids)
                   if reconciled_ids and _department_has_absence_closure_policy(db, actor.department_id) else [])
    result = changed(db, actor, workspace, before, value.reason)
    result.update({"created_count": created, "updated_count": updated, "removed_count": removed,
                   "preserved_count": len(previous) - len(selected), "series_revision": series.revision,
                   'template_skipped': skipped_people})
    if auto_closed:
        result['closed_shift_ids'] = [d['shift_id'] for d in auto_closed]
        result['closure_policy_ids'] = sorted({d['closure_policy_id'] for d in auto_closed if d.get('closure_policy_id')})
        result['closure_provenance'] = {
            d['shift_id']: {'closure_policy_id': d.get('closure_policy_id'),
                            'closure_source_absences': d.get('source_absences') or []}
            for d in auto_closed
        }
    return result


def validation_workspace(db, actor, command, *, check_revision=True):
    require_role(actor, 'coordinator')
    workspace = scoped(db, m.Workspace, command.target_id, actor)
    if check_revision:
        expected(workspace, command.expected_revision)
    s.WorkspaceValidation.model_validate(command.payload)
    require(workspace.archived_at is None, 'WORKFLOW_STATE', 'This draft was discarded; restore it first', 409)
    require(workspace.status not in {'published', 'superseded'}, 'WORKFLOW_STATE', 'Use operational coverage for a published rota', 409)
    return workspace


def validation_stamp(db, workspace):
    """Bind this request's repeatable read to its short writer, never to a cached check.

    Scheduling/configuration and published-context writers bump the organisation's input
    revisions; local edits bump the workspace revision. A first baseline capture moves no
    counter, so the baseline hint is part of the stamp. A changed stamp is resolved from
    canonical inputs outside the lock before any result can be stored.
    """
    department = db.get(m.Department, workspace.department_id)
    organisation = db.get(m.Organisation, department.organisation_id)
    # Callers drop the last four (workspace) fields to share sources across a draft's own edits.
    return (snapshots._baseline_hint(db, workspace), snapshots.context_draft_hint(db, workspace),
            organisation.revision, organisation.input_revision,
            organisation.availability_revision, department.revision, department.catalogue_revision,
            workspace.revision, workspace.content_revision, workspace.status, workspace.archived_at)


def read_stamp(db, workspace, data, since):
    """The validation stamp of a read, with the instant before it started and the window it projected events over."""
    selection = data['input_manifest']['selection']
    return since, validation_stamp(db, workspace), (selection['start'], selection['end'])


def read_stamp_holds(db, workspace, stamp):
    """True under the writer when nothing a read stamped has moved, the clock-dependent occurrences included."""
    since, recorded, window = stamp
    return (validation_stamp(db, workspace) == recorded
            and snapshots.occurrences_unchanged_since(db, workspace, since, window))


def _publication_approval(db, workspace, data):
    """Check the recorded approval after the final publication validation."""
    require(reviews.inputs_match(workspace, data), 'STALE_INPUTS', reviews.STALE_APPROVAL_MESSAGE, 409)
    if workspace.review_snapshot:
        reviews.require_complete(db, workspace)
        return
    approval = db.scalar(select(m.Approval).where(
        m.Approval.workspace_id == workspace.id,
        m.Approval.content_revision == workspace.content_revision,
        m.Approval.fingerprint == workspace.submitted_fingerprint,
    ).order_by(m.Approval.created_at.desc(), m.Approval.seq.desc()))
    require(approval is not None, 'STALE_APPROVAL', reviews.STALE_APPROVAL_MESSAGE, 409)
    approver_identity = db.get(m.Identity, approval.approved_by)
    require(not approver_identity.disabled and 'approver' in current_roles(
        db, approval.approved_by, workspace.department_id),
        'APPROVER_REVOKED', 'The approving authority is no longer active; obtain a new review', 409)


def require_verified_rounds(data, result):
    from packages.domain.weekly_rounds import strict_order_words, verified_rounds
    if not verified_rounds(data, result):
        raise Problem(409, 'CHECK_NOT_CURRENT', f'Check and resolve {strict_order_words(data)} before review or publication.')


def review_gate_check(db, workspace, *, reuse=False, current_openings=False):
    """Keep one review fingerprint while publication also enforces current openings."""
    acquired = []
    result = revalidate(db, workspace, data_out=acquired, include_internal=True, reuse=reuse, store=False,
                        current_mandatory=True, current_openings=current_openings)
    return result, acquired[0]


def _lock_review_check_inputs(db, actor, data):
    # Refresh under a row lock before any review writes can advance these counters.
    organisation = db.get(m.Organisation, actor.organisation_id, populate_existing=True,
                          with_for_update={'key_share': True})
    revisions = organisation.input_revision, organisation.availability_revision
    hint = data['input_manifest']['dirty_hint']
    require(revisions == (hint['input_revision'], hint['availability_revision']), 'STALE_INPUTS',
            'Scheduling inputs changed during the check. Check the rota and try again.', 409, {'recoverable': True})
    return organisation


def assignment_check_pending(workspace):
    return not workspace.base_publication_id and bool((workspace.validation or {}).get('display_pending'))


def require_assignment_check_settled(workspace):
    require(not assignment_check_pending(workspace), 'CHECK_NOT_CURRENT',
            'Finish checking this draft before submitting, approving or publishing it.', 409)


def require_official_context(db, workspace):
    require(not snapshots.context_draft_hint(db, workspace), 'CONTEXT_DRAFT_UNPUBLISHED',
            'Publish the earlier draft or remove it as context before continuing with this rota', 409)


def lifecycle(db, actor, command, *, validation=None, shared_inputs=None):
    if command.kind == 'workspace.validate':
        workspace = validation_workspace(db, actor, command, check_revision=validation is None)
        if validation is None:
            revalidate(db, workspace)
        else:
            workspace.validation = validation
        # A manual retry also retires any missed start, without disturbing a running check.
        from .job_slots import expire_validation
        expire_validation(db, m.Job.workspace_id == workspace.id, m.now())
        # A check stores derived findings without invalidating edits open elsewhere.
        db.flush()
        return {'workspace': record(workspace, exclude=('validation',)), 'validation': workspace.validation,
                'fix_list': rota_fix_list(workspace), 'fix_list_delta': workspace.validation.get('fix_list_delta', {'cleared': [], 'new': []})}
    workspace = scoped(db, m.Workspace, command.target_id, actor)
    expected(workspace, command.expected_revision)
    value = (s.ReviewDecisionInput if command.kind == "workspace.approve" else
             s.WorkspaceSubmitInput if command.kind == 'workspace.submit' else s.Decision).model_validate(command.payload)
    from . import acknowledged_gaps
    action = command.kind.removeprefix("workspace.")
    review_organisation = None
    if action == 'approve' and 'rejected_review_item_ids' in value.model_fields_set:
        current_items = acknowledged_gaps.review_items(workspace)
        rejected = set(value.rejected_review_item_ids)
        require(rejected <= {item['id'] for item in current_items}, 'REVIEW_ITEM_CHANGED',
                'Select current review items once each', 409)
        value = value.model_copy(update={'decisions': [s.RotaItemDecision(
            item_id=item['id'], kind='gap' if item['kind'] == 'acknowledged_gap' else 'adjustment',
            accept=item['id'] not in rejected, reason=value.recorded_reason if item['id'] in rejected else None)
            for item in current_items]})
    from .workspace_access import access_record
    require(access_record(db, workspace)['purpose'] != 'sandbox', 'SANDBOX_INTEGRATION_REQUIRED',
            'Merge or designate this draft as the rota before submitting it', 409)
    require(workspace.archived_at is None, "WORKFLOW_STATE", "This draft was discarded; restore it first", 409)
    if action == "approve":
        require_role(actor, "approver", "programme_lead")
    elif action == "publish":
        require_role(actor, "coordinator", "approver")
    elif action == "reopen" and "coordinator" not in actor.roles:
        # An approver returns a submitted rota to the coordinator: back to draft, with the reason in the audit log.
        require_role(actor, "approver", "programme_lead")
        require(workspace.status == "submitted", "WORKFLOW_STATE", "Only a rota in review can be returned to the coordinator", 409)
        outbox(db, actor, f"returned:{workspace.id}:{workspace.content_revision}", "returned", {"workspace_id": workspace.id})
        identity = db.get(m.Identity, actor.identity_id)
        workspace.return_note = {"by": actor.identity_id, "by_name": identity.display_name if identity else None,
                                 "at": m.now().isoformat(), "reason": value.reason}
    else:
        require_role(actor, "coordinator")
    if action in {'submit', 'approve', 'publish'}:
        require_official_context(db, workspace)
        # A reviewer who rejects an item returns the rota to its coordinator: that never needs free days.
        if action != 'approve' or all(item.accept for item in value.decisions):
            schedule.require_free_days(db, actor, workspace)
    if action == "reopen":
        require(workspace.status in {"submitted", "approved"}, "WORKFLOW_STATE", "Only a reviewed candidate can be reopened", 409)
        return_note = workspace.return_note
        if "coordinator" not in actor.roles:
            identity = db.get(m.Identity, actor.identity_id)
            return_note = {"by": actor.identity_id, "by_name": identity.display_name if identity else None,
                           "at": m.now().isoformat(), "reason": value.reason}
        # Reopening and archive withdrawal share the same review reset path.
        reviews.withdraw(db, actor, workspace, value.reason, return_note=return_note)
    elif action == "submit":
        from .planning_groups import require_submission_target
        require_submission_target(db, actor, workspace)
        from .planning_groups import require_submitter
        require_submitter(db, actor, workspace)
        require(workspace.status == "draft", "WORKFLOW_STATE", "Only a draft can be submitted", 409)
        require_assignment_check_settled(workspace)
        from packages.domain.rota_summary import submission_prerequisite
        has_session = db.scalar(select(m.Shift.id).where(m.Shift.workspace_id == workspace.id).limit(1)) is not None
        if prerequisite := submission_prerequisite(int(has_session)):
            require(False, prerequisite['code'], prerequisite['message'], 422, prerequisite)
        result, data = review_gate_check(db, workspace, reuse=True) if validation is None else validation
        require_verified_rounds(data, result)
        acknowledged_gaps.submit(db, actor, workspace, result, value.acknowledgements, value.reason,
                                 changed_rules=frozenset(data.get('_changed_department_rules', ())))
        swaps.validate_publication(db, workspace)
        review_organisation = _lock_review_check_inputs(db, actor, data)
        check = {**result, 'wishes': data['wishes']}
        from packages.domain.rota_summary import remember_fix_list
        remember_fix_list(result, check, submitted=True)
        from .wishes import _applied_reasons
        receipt = _applied_reasons(db, workspace, data, data['wishes'])
        if receipt is not None:
            check['wish_receipt'] = receipt
        workspace.validation = check
        workspace.review_snapshot = reviews.resolve_route(db, workspace)
        workspace.submitted_at = m.now()
        workspace.status = "submitted"
        workspace.return_note = None
        from .published_changes import on_reviewed
        on_reviewed(db, actor, workspace, value.reason)
        # Submission can change preference reservations. Preserve the checked inputs when there are none.
        if data['wishes']:
            data = domain_snapshot(db, workspace)
        workspace.submitted_fingerprint = data['fingerprint']
        workspace.review_snapshot = {**workspace.review_snapshot,
                                     'input_fingerprint': data['input_manifest']['review_token']}
        workspace.validation = {**workspace.validation, 'fingerprint': workspace.submitted_fingerprint,
                                'input_manifest': _check_manifest(data['input_manifest'])}
    elif action == "approve":
        require(workspace.status == "submitted", "WORKFLOW_STATE", "Only a submitted candidate can be approved", 409)
        require_assignment_check_settled(workspace)
        if validation is None:
            acquired = []
            result = revalidate(db, workspace, include_internal=True, reuse=True, store=False, data_out=acquired)
            data = acquired[0]
        else:
            result, data = validation
        require(reviews.inputs_match(workspace, data), "STALE_INPUTS",
                "The inputs used for submission have changed. Reopen this rota, check it and submit it again before review.", 409)
        # This check save stamps a settled rota's wish reservation at flush; keep that own
        # advance after the input lock so the lock compares only other writers' changes.
        with db.no_autoflush:
            workspace.validation = {**result, 'input_manifest': _check_manifest(data['input_manifest'])}
            acknowledged_gaps.validate_item_decisions(db, actor, workspace, value)
            if any(not item.accept for item in value.decisions):
                # A rejection stamps no check currency, so it needs no input lock.
                return acknowledged_gaps.reject_items(db, actor, workspace, value)
            require_verified_rounds(data, result)
            acknowledged_gaps.require_gap_decisions(workspace, result, value)
            swaps.validate_publication(db, workspace)
            review_organisation = _lock_review_check_inputs(db, actor, data)
        decision = reviews.approve_step(db, actor, workspace, value)
        from .published_changes import on_reviewed
        on_reviewed(db, actor, workspace, value.recorded_reason)
        acknowledged_gaps.record_decision(actor, workspace, value, decision)
    elif action == "publish":
        require(workspace.status == "approved", "WORKFLOW_STATE", "Only an approved candidate can be published", 409)
        require_assignment_check_settled(workspace)
        from .notification_audience import is_test_identity, non_test_assignee_count
        settings = db.get_bind().get_execution_options().get("rota_write_settings")
        publisher = db.get(m.Identity, actor.identity_id)
        if settings and settings.publish_test_people_only and is_test_identity(publisher, db):
            real_people = non_test_assignee_count(db, workspace.id, actor.organisation_id)
            require(real_people == 0, "PUBLISH_TEST_PEOPLE_ONLY",
                    f"DEV test accounts publish only test people: {real_people} non-test people assigned", 422)
        swap_request = swaps.validate_publication(db, workspace)
        # Publication mutates duties, availability and ledgers, never these raw configuration rows.
        # Each transaction acquires them independently; post-publication snapshots still read current history.
        # The writer flushes pending writes before revalidating current mandatory rules.
        checked, acquired = review_gate_check(db, workspace, current_openings=True)
        require_verified_rounds(acquired, checked)
        fp = acquired['fingerprint']
        from apps.api.serialization import without_round_evidence
        result = {key: value for key, value in without_round_evidence(checked).items() if key not in INTERNAL_CHECK_KEYS}
        # Revalidate before reading the review receipt.  A stale approval must
        # still run the current evaluator so publication can never bypass a
        # newly introduced mandatory finding.
        approval_error = None
        try:
            _publication_approval(db, workspace, acquired)
        except Problem as error:
            if error.code not in {'STALE_APPROVAL', 'STALE_INPUTS'}:
                raise
            approval_error = error
        try:
            acknowledged_gaps.require_accepted(workspace, result, reviewed=True)
        except Problem as error:
            if error.code == 'VALIDATION_FAILED' and approval_error is not None:
                # Keep the stale-approval evidence alongside the specific unsafe findings.
                error.details = {**(error.details or {}), 'stale_approval': {
                    'code': 'STALE_APPROVAL', 'message': approval_error.message,
                    'details': approval_error.details}}
            raise
        if approval_error is not None:
            raise approval_error
        from .approved_rules import compare, recorded, used_rules
        rule_changes = recorded(compare(db, workspace, checked=used_rules(acquired['policies'])))
        focus = set(acquired['focus_ids'])
        own = [row for row in acquired['shifts'] if row['id'] in focus]
        from .published_changes import change_list, draft_changes, materialize_absences, on_published
        change_row = change_list(db, workspace.base_publication_id) if workspace.base_publication_id else None
        preparation = db.info.get('_planning_preparation')
        if preparation is not None and not preparation['replay']:
            if not draft_changes(change_row):
                # Unsent changes need successor checks later in this handler; ordinary publication has no more pure work.
                from .planning_preparation import RollbackPreparation
                raise RollbackPreparation()
        workspace.validation = checked
        result['gap_acknowledgements'] = acknowledged_gaps.audit_rows(workspace)
        result['review_items'] = acknowledged_gaps.review_items(workspace)
        result['review_item_decisions'] = (workspace.validation or {}).get('review_item_decisions', [])
        freed = schedule.free_archived_days(db, workspace)
        superseded, trimmed, effective_until = schedule.make_room(db, workspace)
        sequence = (db.scalar(select(func.max(m.Publication.sequence)).where(m.Publication.department_id == actor.department_id)) or 0) + 1
        from apps.api.db import bump_snapshot_input_revisions, isolated_publication
        publication_id = command_id(db)
        isolated = not freed and isolated_publication(db, workspace, acquired)
        if isolated:
            db.info['_isolated_publication'] = publication_id, workspace.id
        workspace.status = "published"
        workspace.context_draft_id = None
        workspace.revision += 1
        snapshot = publication_snapshot(db, workspace, result, own_shifts=own, data=acquired)
        # The immutable check needs the counters after this publication and its
        # change list are written. Their flushes share this transaction's bumps.
        if not isolated:
            bump_snapshot_input_revisions(db, (actor.organisation_id,), availability=change_row is not None)
        organisation = db.get(m.Organisation, actor.organisation_id)
        manifest = result['input_manifest']
        result['input_manifest'] = {**manifest, 'dirty_hint': {**manifest['dirty_hint'],
            'input_revision': organisation.input_revision, 'availability_revision': organisation.availability_revision}}
        workspace.validation = {**checked, 'input_manifest': result['input_manifest']}
        publication = m.Publication(id=publication_id, department_id=actor.department_id, workspace_id=workspace.id,
                                    sequence=sequence, starts_on=workspace.starts_on, ends_on=workspace.ends_on,
                                    supersedes_id=superseded.id if superseded else None, published_by=actor.identity_id,
                                    effective_until=effective_until, calendar_lineage=True,
                                    snapshot=snapshot, validation=result, fingerprint=fp)
        db.add(publication)
        db.flush()
        from apps.api import publication_rules
        publication_rules.keep(db, publication, acquired['_checked_rules'])
        db.flush()
        for person_id in sorted({a["person_id"] for s in publication.snapshot["shifts"] for a in s["participants"] if a.get("person_id")}):
            db.add(m.PublicationPerson(publication_id=publication.id, person_id=person_id))
        materialized_absences = materialize_absences(db, actor, workspace, change_row, value.reason)
        zone = db.get(m.Organisation, actor.organisation_id).timezone
        from . import wishes
        if trimmed:
            # The replaced rota's ledgers now cover only the days it is still in force.
            wishes.published(db, actor, db.get(m.Workspace, trimmed.workspace_id), trimmed, zone)
        from .fairness import on_publish, rebuild
        for pub in freed:
            if pub.current:  # It ends earlier now, and so do its ledgers.
                wishes.published(db, actor, db.get(m.Workspace, pub.workspace_id), pub, zone)
                rebuild(db, pub, shared_inputs=shared_inputs)
        # With no new availability or changed issued window, final writer-checked inputs remain
        # exact. Ledger rebuilding still refreshes canonical history after removing the predecessor.
        same_window = superseded is None or (superseded.starts_on, superseded.ends_on) == (workspace.starts_on, workspace.ends_on)
        ledger_data = acquired if same_window and not (materialized_absences or workspace.replaces_publication_id
                                                             or trimmed or freed or effective_until) else None
        on_publish(db, publication, trimmed, own_shifts=own, data=ledger_data, shared_inputs=shared_inputs)
        swaps.published(db, actor, swap_request, publication.id, value.reason)
        person_changes = on_published(db, actor, workspace, publication, change_row, value.reason)
        wishes.published(db, actor, workspace, publication, zone)
        db.flush()
        db.info.pop('_isolated_publication', None)
        from .common import neutral_rota_name
        outbox(db, actor, "publication:" + publication.id, "publication",
               {"publication_id": publication.id, "sequence": sequence, "workspace_name": neutral_rota_name(workspace.name),
                "supersedes_id": publication.supersedes_id, 'person_changes': person_changes})
        # Other rotas planned for these days are now out of date: they overlap a published rota without a decision.
        outdated = schedule.overlaps(db, workspace.department_id, workspace)["drafts"]
        return {"workspace": record(workspace), "publication_id": publication.id, "sequence": sequence,
                # SW3-B-07: everything the web needs to switch to the published view at once, without a re-read.
                "published_view": {"publication_id": publication.id, "workspace_id": workspace.id, "sequence": sequence,
                                   "starts_on": publication.starts_on.isoformat(), "ends_on": publication.ends_on.isoformat()},
                "replaced": {"publication_id": trimmed.id, "effective_until": trimmed.effective_until.isoformat()} if trimmed else None,
                "outdated_drafts": outdated, 'fix_list': acknowledged_gaps.projection(workspace, result),
                'gap_acknowledgements': acknowledged_gaps.audit_rows(workspace),
                'review_items': acknowledged_gaps.review_items(workspace),
                'review_item_decisions': result.get('review_item_decisions', []),
                'rule_changes': rule_changes,
                "message": "Publication committed. Notifications are queued, not acknowledged."}
    workspace.revision += 1
    if workspace.status != 'draft':
        from .generation_resume import clear_generation_resume
        clear_generation_resume(db, workspace_id=workspace.id)
    db.flush()
    if (review_organisation is not None and (manifest := workspace.validation.get('input_manifest'))
            and (hint := manifest.get('dirty_hint'))):
        # The locked counters can only have advanced through this review's own writes.
        dirty = {**hint, 'input_revision': review_organisation.input_revision,
                 'availability_revision': review_organisation.availability_revision}
        if workspace.base_publication_id and 'department_revisions' in dirty:
            department = db.get(m.Department, workspace.department_id)
            dirty['department_revisions'] = [
                [ident, revision, department.catalogue_revision if ident == department.id else catalogue]
                for ident, revision, catalogue in dirty['department_revisions']]
        if dirty != hint:
            workspace.validation = {**workspace.validation, 'input_manifest': {**manifest, 'dirty_hint': dirty}}
    if action == "approve" and workspace.status == "approved" and db.get(m.Department, workspace.department_id).swap_auto_publish:
        swap = db.scalar(select(m.SwapRequest).where(m.SwapRequest.workspace_id == workspace.id))
        if swap:
            result = swaps.automatically_publish(db, swap)
            if result:
                return result
    from .published_changes import review_payload
    return {"workspace": record(workspace, exclude=("validation",)), "validation": workspace.validation,
            **review_payload(db, workspace, actor),
            **({'approval_base_revision': command.expected_revision,
                'review_progress': reviews.viewer_progress(db, actor, workspace, stale_inputs=False)}
               if action == 'approve' else {}),
            'fix_list': acknowledged_gaps.projection(workspace),
            'review_items': acknowledged_gaps.review_items(workspace),
            'review_item_decisions': (workspace.validation or {}).get('review_item_decisions', []),
            'fix_list_delta': (workspace.validation or {}).get('fix_list_delta', {'cleared': [], 'new': []}),
            'gap_acknowledgements': acknowledged_gaps.audit_rows(workspace)}
