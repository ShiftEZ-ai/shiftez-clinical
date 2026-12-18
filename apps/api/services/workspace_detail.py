"""Small first read and windowed detail, using the existing review/check owners."""
from sqlalchemy import or_, select
from sqlalchemy.orm import load_only

from apps.api import models as m
from apps.api.errors import require
from apps.api.serialization import record
from apps.api.snapshots import fingerprints, full_shifts, project_draft_type_labels, project_series_shifts, shift_records
from packages.domain.time import aware
from .common import local_date_span, visible_rota_name
from . import reviews
from .planning import allowed_actions, edit_availability
from .planning_groups import unrestricted
from .workspace_access import access_record
from .workspace_reads import check_projection, stored_checks


def reader_validation(db, actor, workspace, current_fingerprint=None):
    from copy import deepcopy
    from .rota_summary import workspace_validation
    from .series_conflicts import finding_actions
    from .leave_disclosure import disclose_leave
    # Leave presentation writes into the projection, never into the stored check.
    return disclose_leave(db, actor, finding_actions(
        db, actor, deepcopy(workspace_validation(db, workspace, current_fingerprint))))


def approval_reply(db, actor, result, *, current_fingerprint=None):
    """Keep the committed workspace stable and attach a patch only for its current revision."""
    from apps.api.serialization import projection_json_value, schedule_check
    from apps.api.snapshots import cheap_fingerprints
    from .acknowledged_gaps import review_items
    from .common import scoped
    from .people import with_adjustment_names
    from .planning import health
    from .rota_summary import current_check, saved_check_fresh

    saved = result['workspace']
    workspace = scoped(db, m.Workspace, saved['id'], actor)
    name = visible_rota_name(db, actor, workspace.id, saved['name'])
    result = {**result, 'workspace': with_adjustment_names(db, actor, {**saved, 'name': name})}
    if result.get('approval_base_revision') is None or workspace.revision != saved['revision']:
        return result

    # Fresh approvals already verified the inputs under the writer. Only reuse a
    # recovered reply as a patch when the stored input hints still prove currency.
    check = workspace.validation
    if current_fingerprint is None:
        current_fingerprint = cheap_fingerprints(db, [workspace], checks={workspace.id: check}).get(workspace.id)
        if current_fingerprint is None:
            return result
        _, outdated = reviews.read_input_status(db, [workspace], checks={workspace.id: check})
        if workspace.id in outdated:
            return result
        result['review_progress'] = projection_json_value(
            reviews.viewer_progress(db, actor, workspace, stale_inputs=False))

    org = db.get(m.Organisation, actor.organisation_id)
    fields = {key: result['workspace'][key] for key in ('name', 'status', 'revision', 'submitted_at', 'accepted_issues')}
    fields['allowed_actions'] = allowed_actions(db, actor, workspace)
    validation_current = current_check(db, workspace, current_fingerprint)
    fresh = (validation_current if workspace.base_publication_id and (check or {}).get('scope') else
             saved_check_fresh(db, workspace, current_fingerprint))
    detail = {
        'workspace': fields, 'review_snapshot': workspace.review_snapshot,
        'current_fingerprint': current_fingerprint, 'current_input_revision': org.input_revision,
        'current_availability_revision': org.availability_revision,
        'approvals': [record(row) for row in db.scalars(select(m.Approval).where(m.Approval.workspace_id == workspace.id))],
        'validation_current': validation_current,
        'validation': schedule_check(reader_validation(db, actor, workspace, current_fingerprint=current_fingerprint)),
        'health': {**health(workspace), 'fresh': fresh},
    }
    if saved['purpose'] == 'integrated':
        from .rota_summary import workspace_summary
        combined = workspace_summary(db, actor, workspace)['fix_list']
        detail.update(review_items=combined['review_items'], planning_context=combined['planning_context'],
                      linked_summary=combined['planning_context']['held'])
    else:
        detail['review_items'] = review_items(workspace)
    return {**result, 'approval_detail': projection_json_value(detail)}


def compact(db, actor, workspace, *, current=None, review_progress=None):
    from apps.api.workspace_baselines import attach as attach_baseline
    from .rota_summary import current_check, live_amendment, summary_check
    if live_amendment(workspace):
        current, validation, _, _ = summary_check(db, workspace, include_shifts=False, current_fingerprint=current)
        check = check_projection(workspace, validation)
    else:
        check = stored_checks(db, [workspace])[workspace.id]
    if review_progress is None:
        review_inputs, outdated = reviews.read_input_status(db, [workspace], checks={workspace.id: check})
        if current is None:
            current = review_inputs.get(workspace.id) or fingerprints(
                db, [workspace], checks={workspace.id: check}, reload=False)[workspace.id]
        review_progress = reviews.viewer_progress(db, actor, workspace, stale_inputs=workspace.id in outdated,
                                                         resubmit_cause=outdated.get(workspace.id))
    elif current is None:
        current = fingerprints(db, [workspace], checks={workspace.id: check}, reload=False)[workspace.id]
    org = db.get(m.Organisation, actor.organisation_id)
    metadata = attach_baseline(db, workspace, record(workspace, exclude=('validation', 'review_snapshot')))
    from .people import with_adjustment_names
    metadata = with_adjustment_names(db, actor, metadata)
    publication_id = db.scalar(select(m.Publication.id).where(m.Publication.workspace_id == workspace.id))
    historical = db.scalar(select(m.AuditEvent.id).where(
        m.AuditEvent.department_id == actor.department_id, m.AuditEvent.target_id == workspace.id,
        m.AuditEvent.action.in_({'workspace.submit', 'workspace.publish'})).limit(1)) is not None
    metadata.update(name=visible_rota_name(db, actor, workspace.id, workspace.name),
        publication_id=publication_id, validation=check['validation'],
        allowed_actions=allowed_actions(db, actor, workspace, historical=historical,
                                        published=publication_id is not None))
    undo, can_redo = edit_availability(db, actor, workspace)
    metadata.update(undo)
    fork = db.scalar(select(m.WorkspaceForkBase).options(load_only(m.WorkspaceForkBase.id,
        m.WorkspaceForkBase.source_workspace_id, m.WorkspaceForkBase.source_revision,
        m.WorkspaceForkBase.source_content_revision)).where(m.WorkspaceForkBase.workspace_id == workspace.id))
    if fork:
        parent_revision = db.scalar(select(m.Workspace.revision).where(m.Workspace.id == fork.source_workspace_id))
        metadata['fork_base'] = {'id': fork.id, 'source_workspace_id': fork.source_workspace_id,
            'source_revision': fork.source_revision, 'source_content_revision': fork.source_content_revision,
            'parent_changed_since': max(0, (parent_revision or fork.source_revision) - fork.source_revision)}
    health = {**check['health'], 'fresh': bool(check['checked'] and check['fingerprint'] == current)}
    metadata['validation_current'] = health['fresh'] and current_check(db, workspace, current)
    review_items, extra = check['review_items'], {}
    if metadata.get('purpose') == 'integrated':
        from .rota_summary import workspace_summary
        # The same grouped review owner as the whole read, so group scope and Submit authority show on first paint.
        combined = workspace_summary(db, actor, workspace)['fix_list']
        review_items = combined['review_items']
        extra = {'planning_context': combined['planning_context']}
    return {'view': 'compact', 'workspace': metadata, **extra,
        'current_input_revision': org.input_revision, 'current_availability_revision': org.availability_revision,
        'current_fingerprint': current, 'health': health, 'summary': health.get('summary'),
        'review_progress': review_progress,
        'review_items': review_items, 'reviewer_involved': reviews.contributed(db, workspace, actor.identity_id),
        'can_change_fixed': actor.permits('coordinator') and unrestricted(db, actor, access_record(db, workspace)),
        'can_redo': can_redo,
        'swap_id': db.scalar(select(m.SwapRequest.id).where(m.SwapRequest.workspace_id == workspace.id)),
        'approvals': [record(row) for row in db.scalars(select(m.Approval).where(m.Approval.workspace_id == workspace.id))]}


def part(db, actor, workspace, query, settings):
    require(0 < (query.end - query.start).days <= settings.workspace_read_max_days,
            'WORKSPACE_READ_WINDOW', f'Choose 1 to {settings.workspace_read_max_days} days', 422)
    limit = query.limit or settings.workspace_read_page_size
    require(limit <= settings.workspace_read_page_size, 'WORKSPACE_READ_LIMIT',
            f'Read at most {settings.workspace_read_page_size} items at a time', 422)
    org = db.get(m.Organisation, actor.organisation_id)
    lo, hi = local_date_span(query.start, query.end, org.timezone)
    shifts = select(m.Shift).where(m.Shift.workspace_id == workspace.id, m.Shift.start < hi, m.Shift.end > lo)
    coverage, wishes = [], []
    if query.part == 'shifts':
        from .series_conflicts import session_actions
        selected = list(db.scalars(shifts.order_by(m.Shift.start, m.Shift.id)))
        focus = {row.id for row in selected}
        peers = []
        if selected:
            first, last = min(aware(row.start) for row in selected), max(aware(row.end) for row in selected)
            if first < lo or last > hi:
                # Overnight tails can meet an own session outside the displayed day, just as external ones can.
                peers = list(db.scalars(select(m.Shift).where(m.Shift.workspace_id == workspace.id,
                    m.Shift.start < last, m.Shift.end > first, or_(m.Shift.start >= hi, m.Shift.end <= lo))))
        # Project all overlapping sessions before paging so a page edge cannot hide a conflict.
        projected = project_series_shifts(db, workspace, shift_records(db, [*selected, *peers]), window=(lo, hi))
        rows = [row for row in projected if row['id'] in focus]
        total = len(rows)
        from .people import duty_ranks
        items = duty_ranks(db, actor.department_id, rows[query.offset:query.offset + limit], org.timezone)
        items = session_actions(db, actor, project_draft_type_labels(db, workspace, items))
        from .wishes import planner_effects, snapshot_wishes
        rota_wishes = snapshot_wishes(db, [workspace.department_id], workspace)
        if rota_wishes:
            planner_effects({'workspace': {'starts_on': workspace.starts_on, 'ends_on': workspace.ends_on},
                             'wishes': rota_wishes, 'shifts': items}, org.timezone, outcomes=False)
            if not query.offset:
                start, end = query.start.isoformat(), query.end.isoformat()
                wishes = [{k: v for k, v in row.items() if k != 'outcome_reasons'} for row in rota_wishes
                          if row['first_day'] < end and row['last_day'] >= start]
    else:
        from .rota_summary import workspace_validation
        from .series_conflicts import finding_actions
        from .leave_disclosure import disclose_leave
        from packages.domain.validation import finding_observations
        ids = set(db.scalars(shifts.with_only_columns(m.Shift.id)))

        def in_window(finding):
            for row in finding_observations({'findings': [finding]}):
                related = set((row.get('detail') or {}).get('affected_shift_ids') or [])
                if row.get('shift_id'):
                    related.add(row['shift_id'])
                if related:
                    if related & ids:
                        return True
                elif not row.get('start') or not row.get('end') or (aware(row['start']) < hi and aware(row['end']) > lo):
                    return True  # Unlocated, rota-wide findings must never disappear.
            return False

        validation = workspace_validation(db, workspace) or {}
        rows = [row for row in validation.get('findings', []) if in_window(row)]
        coverage = [row for row in validation.get('coverage', []) if row['shift_id'] in ids
            and (not row.get('start') or not row.get('end') or (aware(row['start']) < hi and aware(row['end']) > lo))]
        total = len(rows)
        projected = finding_actions(db, actor, {'findings': rows[query.offset:query.offset + limit]})
        disclose_leave(db, actor, projected)
        items = projected['findings']
    return {'workspace_id': workspace.id, 'revision': workspace.revision, 'part': query.part,
        'start': query.start, 'end': query.end, 'items': items, 'total': total, 'offset': query.offset,
        'limit': limit, 'has_more': query.offset + len(items) < total,
        'coverage': coverage[query.offset:query.offset + limit], 'coverage_total': len(coverage),
        'coverage_has_more': query.offset + limit < len(coverage), 'wishes': wishes}
