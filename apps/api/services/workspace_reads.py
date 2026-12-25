"""Compact stored-check metadata; one owner for write-time and legacy streaming projection."""
from collections import OrderedDict
import hashlib
import pickle
from threading import Lock
from types import SimpleNamespace
from weakref import ref
from zoneinfo import ZoneInfo

from sqlalchemy import Integer, String, case, cast, func, inspect, literal, select, true, union_all
from sqlalchemy.orm import object_session
from apps.api import models as m
from apps.api.snapshots import (DRAFT_POLICY_BASIS, REVIEW_CURRENCY_PROJECTION, UNPUBLISHED_ROTA_STATES,
                                context_draft_hint, current_toolchain_digest, draft_policy_hint)
from packages.domain.input_manifest import advice_cache_hint, digest
from .planning import health
from .conditional_reads import revision_etag, row_revision_stamp
from .read_projections import _store, source_identity, CANONICAL_AUDIENCE, FINGERPRINT_VERSION


def fingerprint_environment(db, actor, workspace=None):
    """Inputs that can change without moving a workspace or organisation revision."""
    from apps.api.snapshots import _baseline_hint
    from apps.api.publication_rules import SUPPORTED
    from .events import projection_expiry

    baseline = _baseline_hint(db, workspace) if workspace is not None else None
    return digest([FINGERPRINT_VERSION, current_toolchain_digest(), SUPPORTED,
                   projection_expiry(db, actor.organisation_id), baseline,
                   *advice_cache_hint(workspace.status if workspace is not None else 'draft').values()])


def stored_check_stamp(workspace_id):
    return select(m.WorkspaceReadProjection.stamp).where(
        m.WorkspaceReadProjection.workspace_id == workspace_id,
        m.WorkspaceReadProjection.audience == CANONICAL_AUDIENCE,
        m.WorkspaceReadProjection.kind == 'stored_check').correlate_except(m.WorkspaceReadProjection).scalar_subquery()


def fast_etag(db, actor, workspace, *, include_check_state=False, include_job_state=False, metadata_out=None):
    """Validate detail and Fix list reads before acquiring a full scheduling snapshot."""
    department, organisation = m.Department, m.Organisation
    parent_inputs = db.execute(select(
        stored_check_stamp(workspace.id), department.revision, department.catalogue_revision, department.leave_reason_display,
        organisation.revision, organisation.input_revision, organisation.availability_revision, organisation.timezone,
    ).select_from(department).join(organisation, organisation.id == department.organisation_id)
        .where(department.id == workspace.department_id)).one()
    # What is said of a rule can change with the department's day (duty_relative.rota_notices).
    validation_stamp, *parent_revisions, timezone = parent_inputs
    parent_revisions.append(str(m.now().astimezone(ZoneInfo(timezone)).date()))
    if validation_stamp is None:
        # Legacy rows may lack the projection; use the writer's full validation stamp.
        validation_stamp = check_stamp(db, workspace)
    stamp = [REVIEW_CURRENCY_PROJECTION, workspace.revision, workspace.content_revision, workspace.status,
             validation_stamp, fingerprint_environment(db, actor, workspace), *parent_revisions,
             *draft_policy_hint(workspace).values(),
             *context_draft_hint(db, workspace).values()]
    if workspace.base_publication_id:
        from .rota_summary import display_contract
        base_until = db.scalar(select(m.Publication.effective_until).where(m.Publication.id == workspace.base_publication_id))
        stamp.extend((display_contract(), workspace.base_publication_id, base_until))
    if include_check_state:
        from .rota_summary import validation_job_stamp
        stamp.append(validation_job_stamp(db, workspace_id=workspace.id))
    if include_job_state:
        from .job_reads import job_stamp
        stamp.append(job_stamp(db, workspace_id=workspace.id))
    metadata_queries = []
    workspace_tables = ((m.Approval, m.Approval.workspace_id, 'approvals'),
                        (m.ReviewDecision, m.ReviewDecision.workspace_id, 'review_decisions'),
                        (m.ChangeSet, m.ChangeSet.workspace_id, 'change_sets'),
                        (m.WorkspaceForkBase, m.WorkspaceForkBase.workspace_id, 'fork_base'),
                        (m.WorkspaceAccessVersion, m.WorkspaceAccessVersion.workspace_id, 'access_versions'),
                        (m.SwapRequest, m.SwapRequest.workspace_id, 'swaps'),
                        (m.PublicationChangeList, m.PublicationChangeList.workspace_id, 'change_lists'))
    kind_names = {}
    for index, (cls, column, label) in enumerate(workspace_tables):
        kind_names[index] = label
        metadata_queries.append(select(literal(index).label('kind'), func.max(cls.revision).label('revision'),
                                       func.max(cls.created_at).label('created_at')).where(column == workspace.id))
    for cls, label in ((m.AuditEvent, 'audit_events'), (m.ReviewRoute, 'review_routes'),
                       (m.ReviewDelegation, 'review_delegations'), (m.Publication, 'publications')):
        kind_idx = len(metadata_queries)
        kind_names[kind_idx] = label
        query = select(literal(kind_idx).label('kind'), func.max(cls.revision).label('revision'),
                       func.max(cls.created_at).label('created_at')).where(cls.department_id == actor.department_id)
        if cls is m.AuditEvent:
            query = query.where(cls.target_id == workspace.id)
        metadata_queries.append(query)
    rows = sorted(db.execute(union_all(*metadata_queries)))
    if metadata_out is not None:
        for kind_idx, revision, created_at in rows:
            metadata_out[kind_names[kind_idx]] = (revision is not None or created_at is not None)
    stamp.extend((revision, created_at) for _, revision, created_at in rows)
    has_fork = any(kind_names[kind_idx] == 'fork_base' and (rev is not None or at is not None)
                   for kind_idx, rev, at in rows)
    parent = (db.execute(select(m.Workspace.revision, m.Workspace.content_revision).join(
        m.WorkspaceForkBase, m.Workspace.id == m.WorkspaceForkBase.source_workspace_id).where(
            m.WorkspaceForkBase.workspace_id == workspace.id)).first() if has_fork else None)
    stamp.append(tuple(parent) if parent is not None else None)
    return revision_etag("workspace-detail-v2", workspace.id, actor.organisation_id, actor.department_id,
                        actor.identity_id, actor.person_id, sorted(actor.roles), actor.is_test, stamp)


def collection_fingerprint_stamp(db, actor):
    """Neither background checks nor the first baseline require a workspace revision."""
    from apps.api.workspace_baselines import latest_baseline_id
    from .rota_summary import display_contract

    W, B, P = m.Workspace, m.WorkspaceBaseline, m.Publication
    C = m.WorkspaceReadProjection
    # As in the rule map, give each projection its own SELECT scope. The workspace
    # visibility predicate refers to the mapped table, which an aliased join hides.
    revision = (func.coalesce(stored_check_stamp(W.id), '') + '|' + func.coalesce(C.stamp, '') + '|'
                + func.coalesce(B.id, '') + '|' + func.coalesce(B.payload_hash, '') + '|'
                + func.coalesce(P.id, '') + '|' + func.coalesce(P.effective_until.cast(String), ''))
    rows = (select(W.id, revision.label('revision')).select_from(W)
            .outerjoin(C, (C.workspace_id == W.id) & (C.audience == CANONICAL_AUDIENCE)
                       & (C.kind == 'fingerprint'))
            .outerjoin(B, B.id == latest_baseline_id())
            .outerjoin(P, (P.id == W.base_publication_id) & (P.department_id == W.department_id))
            .where(W.department_id == actor.department_id, W.status.in_(UNPUBLISHED_ROTA_STATES),
                   W.archived_at.is_(None)))
    return row_revision_stamp(db, rows).concat(digest([fingerprint_environment(db, actor), display_contract()]))


def workspace_list_etag(db, actor, representation):
    """Return the validator and its local day so the page cannot roll over mid-request."""
    department, organisation = db.execute(select(m.Department, m.Organisation).join(
        m.Organisation, m.Organisation.id == m.Department.organisation_id).where(
        m.Department.id == actor.department_id)).one()
    from .job_reads import job_stamp
    workspace_stamp = db.execute(select(
        func.count(m.Workspace.id), func.coalesce(func.sum(m.Workspace.revision), 0),
        func.coalesce(func.sum(m.Workspace.content_revision), 0),
        func.max(m.Workspace.revision), func.max(m.Workspace.content_revision),
        func.max(m.Workspace.created_at),
        func.max(m.Workspace.starts_on), func.max(m.Workspace.ends_on),
        collection_fingerprint_stamp(db, actor)
    ).where(m.Workspace.department_id == actor.department_id)).one()
    def stamp_rows(model):
        return select(func.count(model.id), func.coalesce(func.sum(model.revision), 0),
                      func.max(model.revision), func.max(model.created_at)).where(
                          model.department_id == actor.department_id).subquery()

    publications = stamp_rows(m.Publication)
    change_lists = stamp_rows(m.PublicationChangeList)
    fork_bases = stamp_rows(m.WorkspaceForkBase)
    related = db.execute(select(publications, change_lists, fork_bases).select_from(publications)
                         .join(change_lists, true()).join(fork_bases, true())).one()
    # Access versions are immutable history. Every access transition also
    # increments the owning workspace revision, so workspace_stamp already
    # invalidates this ETag; scanning the full access history here was a
    # repeated 3M-row read on large departments.
    today = m.now().astimezone(ZoneInfo(organisation.timezone)).date()
    tag = revision_etag("workspace-list-6", actor.department_id, actor.identity_id, actor.person_id,
                        sorted(actor.roles), representation,
                        (department.revision, department.catalogue_revision, organisation.revision,
                         organisation.input_revision, organisation.availability_revision,
                         today, tuple(workspace_stamp), job_stamp(db, department_id=actor.department_id),
                         related[:4], related[4:8], related[8:], DRAFT_POLICY_BASIS,
                         REVIEW_CURRENCY_PROJECTION))
    return tag, today


def summary_etag(db, actor, workspace, view, group_version_id):
    """One-row validator for summary projections, before validation hydration."""
    C = m.WorkspaceReadProjection
    stored_join = (C.workspace_id == m.Workspace.id) & (C.audience == CANONICAL_AUDIENCE) & (C.kind == 'stored_check')
    row = db.execute(
        select(m.Workspace.revision, m.Workspace.content_revision, m.Workspace.status,
               case((C.stamp.is_not(None), C.value['evaluated_at'].as_string()),
                    else_=m.Workspace.validation['evaluated_at'].as_string()),
               case((C.stamp.is_not(None), C.value['fingerprint'].as_string()),
                    else_=m.Workspace.validation['fingerprint'].as_string()),
               m.Department.revision, m.Department.catalogue_revision,
               m.Organisation.revision, m.Organisation.input_revision,
               m.Organisation.availability_revision, m.Organisation.timezone)
        .select_from(m.Workspace)
        .outerjoin(C, stored_join)
        .join(m.Department, m.Department.id == m.Workspace.department_id)
        .join(m.Organisation, m.Organisation.id == m.Department.organisation_id)
        .where(m.Workspace.id == workspace.id)
    ).one()
    periods = db.execute(select(
        func.count(m.Workspace.id), func.coalesce(func.sum(m.Workspace.revision), 0),
        func.coalesce(func.sum(m.Workspace.content_revision), 0), func.max(m.Workspace.revision),
        func.max(m.Workspace.content_revision), func.max(m.Workspace.created_at)
    ).where(m.Workspace.department_id == workspace.department_id, m.Workspace.archived_at.is_(None))).one()
    from packages.domain.validation import ENGINE_VERSION
    from .operations import worker_state
    from .rota_summary import display_contract, validation_job_stamp
    now = m.now()
    day = now.astimezone(ZoneInfo(row.timezone)).date()
    versions = (ENGINE_VERSION,)
    if workspace.base_publication_id:
        base_until = db.scalar(select(m.Publication.effective_until).where(m.Publication.id == workspace.base_publication_id))
        versions += (display_contract(), workspace.base_publication_id, base_until)
    return revision_etag("workspace-summary-v7", workspace.id, actor.organisation_id, actor.department_id,
                         actor.identity_id, actor.person_id, sorted(actor.roles), actor.is_test,
                         view, group_version_id, tuple(row), tuple(periods), day, *versions,
                         fingerprint_environment(db, actor, workspace), validation_job_stamp(db, workspace_id=workspace.id),
                         worker_state(db, now)['worker_liveness'],
                         workspace.rule_adjustments or [], workspace.target_overrides or [],
                         workspace.accepted_issues or [], *draft_policy_hint(workspace).values(),
                         *context_draft_hint(db, workspace).values())


def worker_summary_etag(db, actor, workspace):
    """Validator for the bounded worker evidence projection."""
    from .operations import worker_heartbeat_max_age_seconds, worker_state
    now = m.now()
    return revision_etag("workspace-summary-worker-v1", workspace.id, workspace.revision,
                         actor.organisation_id, actor.department_id, actor.identity_id, actor.person_id,
                         sorted(actor.roles), worker_state(db, now)['worker_liveness'],
                         worker_heartbeat_max_age_seconds(db))


def rule_map_etag(db, actor, workspace):
    """Revision validator for rule-map rechecks; no domain snapshot is built."""
    from .rota_summary import display_contract
    C = m.WorkspaceReadProjection
    row = db.execute(
        select(stored_check_stamp(m.Workspace.id), C.stamp, C.value, m.Publication.id, m.Publication.effective_until,
               m.Workspace.revision, m.Workspace.content_revision, m.Workspace.status,
               m.Department.revision, m.Department.catalogue_revision,
               m.Organisation.revision, m.Organisation.input_revision,
               m.Organisation.availability_revision)
        .select_from(m.Workspace)
        .outerjoin(m.Publication, (m.Publication.id == m.Workspace.base_publication_id)
                   & (m.Publication.department_id == m.Workspace.department_id))
        .outerjoin(C, (C.workspace_id == m.Workspace.id) & (C.audience == CANONICAL_AUDIENCE)
                   & (C.kind == 'fingerprint'))
        .join(m.Department, m.Department.id == m.Workspace.department_id)
        .join(m.Organisation, m.Organisation.id == m.Department.organisation_id)
        .where(m.Workspace.id == workspace.id)
    ).one()
    saved, *inputs = row
    return revision_etag("workspace-rule-map-v5", workspace.id, actor.identity_id, actor.person_id,
                         sorted(actor.roles), saved or check_stamp(db, workspace), inputs,
                         fingerprint_environment(db, actor, workspace), display_contract(),
                         workspace.rule_adjustments or [], *draft_policy_hint(workspace).values(),
                         workspace.target_overrides or [], _policy_stamp(db, workspace, 'proposed'),
                         *context_draft_hint(db, workspace).values())


def _policy_stamp(db, workspace, status):
    """Detect inserts, deletes and edits without clock-precision timestamps."""
    P = m.Policy
    return tuple(db.execute(select(func.count(P.id), func.coalesce(func.sum(P.revision), 0), func.max(P.revision),
                                   func.max(P.id)).where(P.department_id == workspace.department_id,
                                                         P.status == status)).one())


def rule_map_content_stamp(db, actor, workspace):
    """Key the shared rule-map body by what `rule_map(data, originals)` reads, never the viewer or the stored check.

    Organisation input revisions cover people, leave and every policy row; the active-policy stamp repeats that
    for the rules this map lists. A new proposal still moves the input revision, so it rebuilds the body once."""
    row = db.execute(
        select(m.Workspace.revision, m.Workspace.content_revision, m.Workspace.status, m.Workspace.starts_on,
               m.Workspace.ends_on, m.Department.revision, m.Department.catalogue_revision,
               m.Organisation.revision, m.Organisation.input_revision, m.Organisation.availability_revision)
        .join(m.Department, m.Department.id == m.Workspace.department_id)
        .join(m.Organisation, m.Organisation.id == m.Department.organisation_id)
        .where(m.Workspace.id == workspace.id)
    ).one()
    return digest(['rule-map-content-v2', workspace.id, *(str(value) for value in row),
                   workspace.rule_adjustments or [], workspace.target_overrides or [],
                   fingerprint_environment(db, actor, workspace),
                   *draft_policy_hint(workspace).values(), *context_draft_hint(db, workspace).values(),
                   _policy_stamp(db, workspace, 'active')])


def publication_coverage_etag(db, actor, publication, workspace, organisation, department):
    """Revision validator for publication coverage before loading its snapshot."""
    from apps.api.publication_rules import SUPPORTED
    return revision_etag("publication-coverage-v6", SUPPORTED, publication.id, actor.identity_id, actor.person_id,
                         sorted(actor.roles), publication.revision, publication.effective_until,
                         workspace.revision, workspace.content_revision, department.revision,
                         department.catalogue_revision, organisation.revision,
                         organisation.input_revision, organisation.availability_revision)


def check_projection(workspace, check, *, retained=None, summary_cache=None):
    from .acknowledged_gaps import review_items
    from apps.api.serialization import CHECK_SUMMARY
    from .rota_summary import amendment_evidence, whole_amendment_evidence
    manifest = (check or {}).get('input_manifest') or {}
    context = SimpleNamespace(id=workspace.id, validation=check, accepted_issues=workspace.accepted_issues,
                              rule_adjustments=workspace.rule_adjustments, target_overrides=workspace.target_overrides)
    if retained is None:
        current = None if any(row.get('cause_id') for row in workspace.accepted_issues or []) else {'causes': []}
        items = review_items(context, current=current)
        check_health = health(context, summary_cache=summary_cache)
    else:
        items = retained.get('review_items')
        if items is None:
            items = review_items(context, current={'causes': []})
        check_health = {**retained.get('health', {}), 'checked': bool(check), 'score': None,
                        'uncapped_score': None, 'capped': False}
    return {'checked': bool(check),
        'validation': {key: check[key] for key in CHECK_SUMMARY if key in (check or {})},
        'review_items': items,
        **{key: (check or {}).get(key) for key in ('fingerprint', 'evaluated_at')},
        **({'amendment': amendment_evidence(check)} if (check or {}).get('scope') == 'published_changes' else {}),
        **({'whole_amendment': whole_amendment_evidence(check)}
           if check and not check.get('scope') and workspace.base_publication_id else {}),
        **({'published_check_version': check['published_check_version']}
           if check and 'published_check_version' in check else {}),
        'input_manifest': {key: manifest[key] for key in ('token', 'dirty_hint', 'components', 'review_token') if key in manifest},
        'health': check_health}


def _validation_stamp_summary(val):
    """Compact semantic stamp for a structured rota check without sorting multi-MB JSON."""
    from apps.api.serialization import CHECK_SUMMARY
    from packages.domain.coverage import PENDING_ASSIGNMENT_COVERAGE
    manifest = val.get('input_manifest')
    manifest_part = ({key: manifest[key] for key in ('format', 'token', 'dirty_hint', 'components', 'review_token')
                      if key in manifest} if isinstance(manifest, dict) else manifest)
    score = val.get('score')
    score_part = ({key: score[key] for key in ('score', 'uncapped_score', 'capped', 'publishable', 'version', 'settings')
                   if key in score} if isinstance(score, dict) else score)
    quota = val.get('quota_report')
    quota_part = (quota.get('complete'), quota.get('context_complete')) if isinstance(quota, dict) else quota
    findings = val['findings']
    coverage = val['coverage']
    f_hash = hashlib.sha256()
    for f in findings:
        if isinstance(f, dict):
            detail = f.get('detail')
            cause_id = detail.get('cause_id') if isinstance(detail, dict) else None
            f_hash.update((f"{f.get('code')}|{f.get('severity')}|{f.get('shift_id')}|"
                           f"{f.get('person_id')}|{f.get('rule_id')}|{cause_id}|{f.get('message')}\n").encode('utf-8'))
        else:
            f_hash.update(repr(f).encode('utf-8'))
    c_hash = hashlib.sha256()
    for c in coverage:
        if isinstance(c, dict):
            c_hash.update((f"{c.get('shift_id')}|{c.get('status')}|{c.get('required')}|"
                           f"{c.get('available')}|{c.get('extra_cover_places_open')}\n").encode('utf-8'))
        else:
            c_hash.update(repr(c).encode('utf-8'))
    pending_cov = val.get(PENDING_ASSIGNMENT_COVERAGE)
    pending_part = ([(c.get('shift_id'), c.get('status'), c.get('required'), c.get('available'))
                     for c in pending_cov if isinstance(c, dict)]
                    if isinstance(pending_cov, list) else pending_cov)
    fix_ctx = val.get('fix_list_context')
    return [
        'compact-check-stamp-v1',
        *(val.get(key) for key in CHECK_SUMMARY),
        val.get('published_check_version'),
        val.get('diagnostic_version'),
        val.get('_rounds_pending'),
        val.get('_ranked_pending'),
        val.get('display_pending'),
        val.get('checking'),
        val.get('stale'),
        val.get('partial'),
        val.get('base_publication_id'),
        val.get('base_effective_until'),
        val.get('contracts'),
        val.get('score_dependencies'),
        '_session_parts' in val,
        isinstance(fix_ctx, dict) and 'sessions' in fix_ctx,
        quota_part,
        manifest_part,
        score_part,
        pending_part,
        len(findings), f_hash.hexdigest(),
        len(coverage), c_hash.hexdigest(),
    ]


def check_stamp(db, workspace, *, validation=...):
    val = workspace.validation if validation is ... else validation
    if (isinstance(val, dict) and 'fingerprint' in val
            and isinstance(val.get('findings'), list) and isinstance(val.get('coverage'), list)):
        return digest([source_identity(db), workspace.revision,
                       getattr(workspace, 'content_revision', None), workspace.accepted_issues,
                       _validation_stamp_summary(val)])
    return digest([source_identity(db), workspace.revision, workspace.accepted_issues, val])


def stored_checks(db, workspaces):
    workspaces = {w.id: w for w in workspaces}
    if not workspaces:
        return {}
    writing = db.connection().info.get('rota_write') or db.new or db.dirty
    projection = m.WorkspaceReadProjection
    # A check can commit without moving the workspace revision. Read the stamp and value together so a list
    # straddling that commit cannot put the old ETag back onto the new check.
    stored = {} if writing else {wid: (stamp, value) for wid, stamp, value in db.execute(
        select(projection.workspace_id, projection.stamp, projection.value).where(
            projection.workspace_id.in_(workspaces), projection.audience == CANONICAL_AUDIENCE,
            projection.kind == 'stored_check'))}
    # Stream old amendment projections once to recover the scope proof from the saved check.
    legacy = {}
    for wid, (stamp, value) in stored.items():
        scope = (value.get('validation') or {}).get('scope')
        if ((scope == 'published_changes' and 'amendment' not in value)
                or (not scope and value.get('checked') and 'whole_amendment' not in value
                    and workspaces[wid].base_publication_id)):
            legacy[wid] = stamp
    checks = {wid: value for wid, (_, value) in stored.items() if wid not in legacy}
    backfill = {}
    for wid, workspace in workspaces.items():
        if 'validation' in workspace.__dict__:
            stamp = check_stamp(db, workspace)
            if wid not in checks or stored[wid][0] != stamp:
                checks[wid] = check_projection(workspace, workspace.validation)
                if wid not in stored or wid in legacy:
                    backfill[wid] = stamp
    if missing := workspaces.keys() - checks.keys():
        # Strip and Home defer adjustments. Stream those fields alongside legacy validation
        # so rebuilding a compact row never triggers a lazy read per workspace.
        W = m.Workspace
        rows = db.execute(select(W.id, W.validation, W.base_publication_id, W.rule_adjustments, W.target_overrides, W.accepted_issues,
                                 W.revision, W.content_revision).where(W.id.in_(missing)).execution_options(yield_per=1))
        for row in rows:
            checks[row.id] = check_projection(row, row.validation)
            backfill[row.id] = check_stamp(db, row)
    # ORM writers own existing rows. A writer that fills a missing row while a reader streams its legacy
    # validation keeps its projection.
    if backfill and not writing and not db.info.get('_activation_read'):
        for ids, seen in ((backfill.keys() - legacy.keys(), None), (legacy.keys(), legacy)):
            if ids:
                _store(db, CANONICAL_AUDIENCE, 'stored_check', {wid: checks[wid] for wid in ids}, backfill, seen=seen)
    return checks


def store_check(_mapper, connection, workspace):
    state = inspect(workspace)
    projection_changed = any(state.attrs[key].history.has_changes() for key in
                             ('validation', 'accepted_issues', 'rule_adjustments', 'target_overrides'))
    if 'validation' not in workspace.__dict__ and not projection_changed:
        return  # Unrelated metadata edits need no deferred validation read.
    db = object_session(workspace)
    preparation = db.info.get('_planning_preparation') if db is not None else None
    assignment_reply = db is not None and db.info.get('_assignment_reply')
    if assignment_reply or (preparation and preparation.get('kind') == 'shift.update'):
        if not projection_changed or (preparation and not preparation['replay']):
            return  # The intermediate flush still holds the same display evidence.
    check = workspace.__dict__.get('validation', ...)
    if check is ...:
        workspace_table = m.Workspace.__table__
        check = connection.scalar(select(workspace_table.c.validation).where(workspace_table.c.id == workspace.id))
    if connection.dialect.name == 'postgresql':
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    C = m.WorkspaceReadProjection.__table__
    retained = None
    if assignment_reply and (check or {}).get('display_pending'):
        # Keep the last complete display projection with the new pending validation metadata.
        retained = connection.scalar(select(C.c.value).where(C.c.workspace_id == workspace.id,
            C.c.audience == CANONICAL_AUDIENCE, C.c.kind == 'stored_check')) or {}
    value = dict(workspace_id=workspace.id, audience=CANONICAL_AUDIENCE, kind='stored_check',
                 stamp=check_stamp(db, workspace, validation=check),
                 # The command that stored this check has usually summarised it already.
                 value=check_projection(workspace, check, retained=retained, summary_cache=(
                     preparation or db.info.get('_generation_plan') or {}).get('summary_cache') if db is not None else None))
    connection.execute(insert(C).values(**value).on_conflict_do_update(
        index_elements=['workspace_id', 'audience', 'kind'], set_={key: value[key] for key in ('stamp', 'value')}))
    if projection_changed:
        connection.execute(C.delete().where(C.c.workspace_id == workspace.id, C.c.kind == 'warm'))


_SHARED_INPUTS_CACHE: OrderedDict = OrderedDict()
_SHARED_INPUTS_LOCK = Lock()


def cached_shared_inputs(db, organisation):
    """Read-only per-process memo of organisation snapshot_inputs, stored as immutable pickle bytes.

    Keyed by engine ref, organisation_id, workspace visibility actor_scope, org/department revisions,
    and a union_all aggregate over every department input model, Person, RotationAttachment, and
    WorkspaceAccessVersion. Every call returns a freshly deserialized copy (or fresh cold build after
    serializing the cache blob), so callers and baseline overlays can never alias or mutate cached rows.
    """
    from apps.api.snapshots import SNAPSHOT_INPUT_SOURCE_SPECS, snapshot_inputs
    if db.new or db.dirty or db.deleted or db.connection().info.get('rota_write'):
        return snapshot_inputs(db, organisation)
    engine_ref = ref(db.get_bind().engine)
    actor = db.info.get('workspace_actor')
    actor_scope = ((actor.identity_id, bool(actor.permits('coordinator') and not db.info.get('workspace_shared_only')))
                   if actor is not None else None)
    depts = tuple(sorted(db.execute(select(
        m.Department.id, m.Department.revision, m.Department.catalogue_revision, m.Department.leave_reason_display
    ).where(m.Department.organisation_id == organisation.id)).all()))
    dept_ids = [d[0] for d in depts]
    dept_models = list(dict.fromkeys([
        spec.model for spec in SNAPSHOT_INPUT_SOURCE_SPECS
        if spec.scope == 'department' and spec.shape in {'keyed', 'listed', 'date_set', 'tag', 'tag_member', 'scheduling'}
    ] + [m.Rotation]))
    queries = []
    for idx, cls in enumerate(dept_models):
        withdrawn_col = (func.coalesce(func.sum(cast(cls.withdrawn, Integer)), 0)
                         if issubclass(cls, m.Withdrawable) else literal(0))
        queries.append(
            select(literal(idx).label('k'), func.count(cls.id).label('c'),
                   func.coalesce(func.sum(cls.revision), 0).label('r'),
                   func.coalesce(func.max(cls.revision), 0).label('m'),
                   withdrawn_col.label('w'),
                   cast(func.max(cls.created_at), String).label('t'))
            .where(cls.department_id.in_(dept_ids))
        )
    queries.append(
        select(literal(len(queries)).label('k'), func.count(m.Person.id).label('c'),
               func.coalesce(func.sum(m.Person.revision), 0).label('r'),
               func.coalesce(func.max(m.Person.revision), 0).label('m'),
               literal(0).label('w'),
               cast(func.max(m.Person.created_at), String).label('t'))
        .where(m.Person.organisation_id == organisation.id)
    )
    rot_ids = select(m.Rotation.id).where(m.Rotation.department_id.in_(dept_ids))
    queries.append(
        select(literal(len(queries)).label('k'), func.count(m.RotationAttachment.rotation_id).label('c'),
               func.coalesce(func.sum(m.RotationAttachment.synced_revision), 0).label('r'),
               func.coalesce(func.max(m.RotationAttachment.synced_revision), 0).label('m'),
               literal(0).label('w'),
               cast(func.max(m.RotationAttachment.mentorship_id), String).label('t'))
        .where(m.RotationAttachment.rotation_id.in_(rot_ids))
    )
    ws_ids = select(m.Workspace.id).where(m.Workspace.department_id.in_(dept_ids))
    queries.append(
        select(literal(len(queries)).label('k'), func.count(m.WorkspaceAccessVersion.id).label('c'),
               func.coalesce(func.sum(m.WorkspaceAccessVersion.revision), 0).label('r'),
               func.coalesce(func.max(m.WorkspaceAccessVersion.revision), 0).label('m'),
               literal(0).label('w'),
               cast(func.max(m.WorkspaceAccessVersion.created_at), String).label('t'))
        .where(m.WorkspaceAccessVersion.workspace_id.in_(ws_ids))
    )
    agg = tuple((k, c, r, mx, w, t) for k, c, r, mx, w, t in sorted(db.execute(union_all(*queries))))
    key = (engine_ref, organisation.id, actor_scope, organisation.revision, organisation.input_revision,
           organisation.availability_revision, organisation.timezone, depts, agg)
    with _SHARED_INPUTS_LOCK:
        found = _SHARED_INPUTS_CACHE.get(key)
        if found is not None:
            _SHARED_INPUTS_CACHE.move_to_end(key)
            return pickle.loads(found)
    built = snapshot_inputs(db, organisation)
    payload = pickle.dumps(built, protocol=pickle.HIGHEST_PROTOCOL)
    with _SHARED_INPUTS_LOCK:
        for old_key in [k for k in _SHARED_INPUTS_CACHE
                        if k[0]() is None or (k[0] == engine_ref and k[1] == organisation.id
                                              and k[2] == actor_scope and k != key)]:
            _SHARED_INPUTS_CACHE.pop(old_key, None)
        _SHARED_INPUTS_CACHE[key] = payload
        _SHARED_INPUTS_CACHE.move_to_end(key)
        while len(_SHARED_INPUTS_CACHE) > 16:
            _SHARED_INPUTS_CACHE.popitem(last=False)
    return built
