"""Read projections leave immutable job inputs and detailed solver evidence in storage."""
from sqlalchemy import Integer, JSON, and_, case, cast, column, func, literal, select, true, tuple_, type_coerce
from sqlalchemy.dialects.postgresql import aggregate_order_by

from apps.api import models as m
from apps.api.errors import require
from apps.api.serialization import (CANDIDATE_EVIDENCE_REF, JOB_RESULT_VISIBILITY, candidate_evidence_count,
                                    effective_input_fingerprint, job_read_metadata, job_reconciliation_columns,
                                    job_result_metadata, job_result_projection, job_result_with_reconciliation,
                                    job_run_context, public_generation_result, public_job_reconciliation)
from packages.domain.generation_outcome import unvalidated_checkpoint


def job_stamp(db, *, department_id=None, workspace_id=None):
    """Bounded revision stamp shared by the jobs list and conditional workspace reads."""
    scope = (m.Job.department_id == department_id if department_id is not None
             else m.Job.workspace_id == workspace_id)
    return tuple(db.execute(select(func.count(m.Job.id), func.coalesce(func.sum(m.Job.revision), 0),
        func.max(m.Job.revision), func.max(m.Job.created_at)).where(scope)).one())


def unvalidated_checkpoint_column(db):
    # Older projections omit the flag. Treat only a JSON boolean on the source receipt as validation.
    if db.get_bind().dialect.name == 'sqlite':
        valid = func.json_type(m.Job.result, '$.validation.valid').in_(('true', 'false'))
    else:
        valid = func.json_typeof(m.Job.result['validation', 'valid']) == 'boolean'
    return and_(m.Job.kind == 'generation', m.Job.result['checkpointed'].as_boolean().is_(True), valid.is_not(True))


def _search_seconds_column(db, source, path):
    if db.get_bind().dialect.name == 'sqlite':
        # Extract JSON directly because JSON_QUOTE(JSON_EXTRACT(...)) rounds floats.
        return source.op('->', return_type=JSON)('$.' + '.'.join(path))
    return source[path]


def legacy_generation_results(db, jobs, *, detail=False):
    # Inspect only already selected generation rows whose compact projection has no classification.
    if not jobs:
        return {}
    job, raw = m.Job, m.Job.result
    stop, conflict = raw['search_stop'], raw['conflict']
    unvalidated = unvalidated_checkpoint_column(db)
    strict = and_(raw['status'].as_string() == 'requirements_conflict',
                  func.coalesce(conflict['input_fingerprint'].as_string(), job.input_fingerprint) == job.input_fingerprint,
                  conflict['strict_status'].as_string() == 'INFEASIBLE',
                  conflict['implementation_error'].as_boolean().is_not(True))
    explanation = case((strict, conflict), else_=literal(None, JSON)) if detail else literal(None, JSON)
    resumable = and_(raw['resume_available'].as_boolean().is_(True), job.resume_state.is_not(None),
                     job.resume_checkpoint.is_not(None), job.status.in_(['succeeded', 'failed']))
    rows = db.execute(select(job.id, raw['status'].as_string(), raw['algorithm_version'].as_string(),
        raw['on_conflict'].as_string(), unvalidated, raw['stop_reason'].as_string(), stop['reason'].as_string(),
        _search_seconds_column(db, raw, ('search_stop', 'search_seconds')), strict, explanation, resumable)
        .where(tuple_(job.id, job.revision).in_(jobs), job.kind == 'generation',
               job.read_metadata[JOB_RESULT_VISIBILITY].as_boolean().is_(None))).all()
    # A changed row cannot authorize disclosure through its earlier projection.
    overrides = dict.fromkeys(job_id for job_id, _ in jobs)
    for job_id, status, algorithm, on_conflict, private, stopped, reason, seconds, proved, proof, can_resume in rows:
        if not private:
            overrides.pop(job_id)
        else:
            overrides[job_id] = public_generation_result({'checkpointed': True, 'status': status,
                'algorithm_version': algorithm, 'on_conflict': on_conflict, 'stop_reason': stopped,
                'search_stop': {'reason': reason, 'search_seconds': seconds},
                'conflict': proof or ({'strict_status': 'INFEASIBLE'} if proved else {})}, can_resume=can_resume)
    return overrides


def legacy_projection_versions(jobs):
    return [(job.id, job.revision) for job in jobs if job.kind == 'generation' and
            (job.read_metadata or {}).get(JOB_RESULT_VISIBILITY) is None and
            ((job.read_metadata or {}).get('result') or job.read_metadata is None and job.status in {'succeeded', 'failed'})]


def metadata(job, *, load_legacy=True, legacy_results=None):
    projection = job.read_metadata
    if projection is None:
        projection = job_read_metadata(job.input_snapshot, job_result_with_reconciliation(job, job.result)) if load_legacy else {'input_snapshot': {}, 'result': None}
    # Missing retained context is unknown, not a request to reload the frozen input blob.
    result = projection['result']
    if legacy_results and job.id in legacy_results:
        manifest = (result or {}).get('generation_manifest')
        result = job_result_metadata(legacy_results[job.id])
        if manifest:
            result = {**(result or {}), 'generation_manifest': manifest}
    return {**projection, 'input_snapshot': {'run_context': None, **projection['input_snapshot']}, 'result': result}


def _reconciliation_query(db):
    receipt, _, _ = job_reconciliation_columns()
    return select(m.Job.id, receipt).where(m.Job.kind == 'generation', ~unvalidated_checkpoint_column(db))


def valid_job_reconciliation_ids(db, jobs):
    """Validate only the receipt JSON for the selected versions of projected jobs."""
    versions = [(job.id, job.revision) for job in jobs]
    if not versions:
        return set()
    rows = db.execute(_reconciliation_query(db).where(tuple_(m.Job.id, m.Job.revision).in_(versions)))
    return {job_id for job_id, raw in rows if public_job_reconciliation(raw) is not None}


def projected_job_metadata(db, jobs):
    legacy = legacy_generation_results(db, legacy_projection_versions(jobs))
    projections = {job.id: metadata(job, load_legacy=False, legacy_results=legacy) for job in jobs}
    with_receipts = [job for job in jobs if job.kind == 'generation'
                     and 'reconciliation' in (projections[job.id]['result'] or {})]
    valid_ids = valid_job_reconciliation_ids(db, with_receipts)
    for job in with_receipts:
        projection = projections[job.id]
        result = projection['result']
        if job.id not in valid_ids or public_job_reconciliation(result['reconciliation']) is None:
            projection['result'] = {key: value for key, value in result.items() if key != 'reconciliation'}
    return projections


def legacy_run_context(db, job):
    """Rebuild the old detail context from selected duty headers and dates only."""
    source = m.Job.input_snapshot
    version = (m.Job.id == job.id, m.Job.revision == job.revision)
    row = db.execute(select(source['workspace', 'starts_on'].as_string(), source['workspace', 'ends_on'].as_string(),
        source['generation_session_ids'], source['focus_ids']).where(*version)).one_or_none()
    if row is None:
        return None
    start, end, selected, focus = row
    ids = selected if selected is not None else focus
    if not (start and end) or ids is None:
        return None
    postgres = db.bind.dialect.name == 'postgresql'
    if postgres:
        shifts = case((func.json_typeof(source['shifts']) == 'array', source['shifts']), else_=literal([], JSON))
        entries = func.json_array_elements(shifts).table_valued(column('value', JSON)).render_derived()
    else:
        entries = func.json_each(source, '$.shifts').table_valued(column('value', JSON))
    shift = entries.c.value
    fields = [shift[key].as_string().label(key) for key in ('id', 'start', 'end')]
    fields.append(shift['service_ids'].label('service_ids'))
    shifts = db.execute(select(*fields).select_from(m.Job).join(entries, true()).where(
        *version, fields[0].in_(ids))).mappings().all() if ids else []
    return job_run_context({'workspace': {'starts_on': start, 'ends_on': end}, 'focus_ids': ids, 'shifts': shifts})


def status_metadata(db, job_id):
    """Select status facts only; retained reconciliation checks and manifests can be arbitrarily large."""
    from apps.api.serialization import JOB_INPUT_FIELDS, JOB_SUMMARY_FIELDS
    inputs = [key for key in JOB_INPUT_FIELDS if key not in {'bindings', 'currency_hint', 'input_manifest', 'generation_manifest'}]
    paths = [('generation_outcome',), ('status',), ('algorithm_version',), ('diagnostic_proposal',), ('change_count',),
             ('solver_status',), ('score',), ('score_completed',), ('search_elapsed_seconds',), ('search_stop',),
             ('stop_reason',), ('continuation',), ('on_conflict',), ('resume_available',),
             ('planning_group_version_id',), ('planning_context',), ('lookahead',), ('proof_scope',), ('completion',),
             ('error_detail',), ('generation_scope',), ('generation_scope_source',),
             *[('validation', key) for key in ('valid', 'error_count', 'warning_count')],
             *[('summary', key) for key in JOB_SUMMARY_FIELDS]]
    result_columns = []
    for path in paths:
        result_path = ('result', *path)
        if path == ('search_elapsed_seconds',):
            column = _search_seconds_column(db, m.Job.read_metadata, result_path)
        else:
            column = m.Job.read_metadata[result_path]
        result_columns.append(column)
    engine_type = (func.json_type(m.Job.read_metadata, '$.input_snapshot.generation_engine')
                   if db.get_bind().dialect.name == 'sqlite'
                   else func.json_typeof(m.Job.read_metadata['input_snapshot', 'generation_engine']))
    values = db.execute(select(*[m.Job.read_metadata['input_snapshot', key] for key in inputs],
        *result_columns, engine_type,
        m.Job.read_metadata['input_fingerprint'].as_string(), m.Job.input_fingerprint,
        m.Job.read_metadata['input_snapshot'].as_string().is_(None),
        m.Job.read_metadata[JOB_RESULT_VISIBILITY].as_boolean(), m.Job.kind, m.Job.status, m.Job.revision
        ).where(m.Job.id == job_id)).one()
    snapshot = {key: value for key, value in zip(inputs, values[:len(inputs)]) if value is not None}
    engine_index = len(inputs) + len(paths)
    if values[engine_index] == 'null':
        snapshot['generation_engine'] = None
    result = {}
    metadata_offset = len(inputs) + len(paths) + 1
    for path, value in zip(paths, values[len(inputs):metadata_offset]):
        if value is not None:
            if path in {('validation', 'valid'), ('score_completed',)}:
                value = bool(value)
            if len(path) == 1:
                result[path[0]] = value
            else:
                result.setdefault(path[0], {})[path[1]] = value
    metadata_fingerprint, column_fingerprint, metadata_missing, visible, kind, status, revision = values[metadata_offset:]
    if kind == 'generation' and visible is None and (result or metadata_missing and status in {'succeeded', 'failed'}):
        result = legacy_generation_results(db, [(job_id, revision)]).get(job_id, result)
    if metadata_missing or snapshot.get('_deferred_generation'):
        fingerprint = None
    elif metadata_fingerprint is not None:
        fingerprint = metadata_fingerprint
    else:
        # Legacy retained projections have the frozen value only on the row.
        fingerprint = column_fingerprint if snapshot else None
    return {'input_snapshot': snapshot,
            'result': job_result_metadata(result, include_error_detail=True) if result else None,
            # A null projection has no safe fingerprint.  In particular, never expose
            # the deferred request token stored in jobs.input_fingerprint.
            'input_fingerprint': fingerprint}


def complete_validation_delta(db, job, workspace):
    """Return the compact terminal-check envelope used by the planner settle path.

    The retained projection is the public validation result without private
    evaluator inputs/evidence. Missing projections intentionally return None so
    callers fall back to the authoritative workspace read.
    """
    if job.kind != 'validation' or job.status != 'succeeded':
        return None
    projection = job.result_summary or {}
    result = projection.get('result')
    if not isinstance(result, dict):
        return None
    checked_revision = result.get('checked_revision')
    if type(checked_revision) is not int:
        return None
    validation = result.get('validation') if isinstance(result.get('validation'), dict) and 'findings' not in result else result
    if not isinstance(validation, dict) or not isinstance(validation.get('findings'), list) or not isinstance(validation.get('coverage'), list):
        return None
    from apps.api.snapshots import cheap_fingerprints
    watermark = validation.get('fingerprint')
    current = (workspace.status == 'draft' and workspace.archived_at is None and checked_revision == workspace.revision
               and bool(watermark) and watermark == cheap_fingerprints(
                   db, [workspace], checks={workspace.id: projection}).get(workspace.id))
    partial = bool(validation.get('scope') or validation.get('checking'))
    if current and workspace.base_publication_id:
        from .rota_summary import saved_check_fresh
        stored = workspace.validation or {}
        current = (stored.get('scope') == validation.get('scope')
                   and stored.get('evaluated_at') == validation.get('evaluated_at')
                   and saved_check_fresh(db, workspace, watermark))
    summary = None
    if current and not partial:
        from .planning import health
        # Fix list grouping needs the stored check's context, which the job projection omits.
        stored = workspace.validation or {}
        if (stored.get('fingerprint') == watermark and stored.get('evaluated_at') == validation.get('evaluated_at')
                and not (stored.get('scope') or stored.get('checking'))):
            summary = {**health(workspace, validation=stored), 'fresh': True}
    return {'kind': 'complete_check', 'workspace_id': workspace.id, 'revision': checked_revision,
            'current_fingerprint': watermark, 'partial': partial, 'stale': not current,
            'validation': validation, 'health': summary}


def result_stale(job, projection, current_fingerprint, source_digest, *, input_fingerprint=...):
    """One currency classifier for history, Home and detail; absent evidence is unknown."""
    from packages.domain.solver_rules import COMPILER_VERSION
    from packages.domain.generation import ALGORITHM_VERSION
    from apps.api.snapshots import input_current
    if (isinstance(projection.get('input_snapshot'), dict)
            and projection['input_snapshot'].get('_deferred_generation')):
        return None
    if input_fingerprint is ...:
        input_fingerprint = effective_input_fingerprint(job, projection=projection)
    if input_fingerprint is None:
        return None
    snapshot, result = projection['input_snapshot'], projection['result'] or {}
    engine = snapshot.get('generation_engine')
    if engine not in {'cp_sat', 'legacy'}:
        return None
    version = COMPILER_VERSION if engine == 'cp_sat' else ALGORITHM_VERSION
    version_stale = engine == 'cp_sat' and snapshot.get('compiler_version') != version or (
        result.get('algorithm_version') and result['algorithm_version'] != version)
    current = input_current(input_fingerprint, current_fingerprint)
    if current is None:
        return True if version_stale else None
    if not current or version_stale:
        return True
    if not result.get('algorithm_version'):
        return None
    if snapshot.get('generation_scope') is not None:
        if not snapshot.get('generation_scope_source') or not result.get('generation_scope_source') or result.get('generation_scope') is None:
            return None
        return (source_digest is None or snapshot['generation_scope_source'] != source_digest
                or result['generation_scope_source'] != source_digest or result['generation_scope'] != snapshot['generation_scope'])
    return False


def generation_currency(job, projection, *, stale, can_recheck=False, superseded=False, deferred=None):
    """Classify one generation read; deferred preparation always wins over stale checks."""
    if deferred is None:
        snapshot = projection.get('input_snapshot') if isinstance(projection, dict) else None
        deferred = isinstance(snapshot, dict) and snapshot.get('_deferred_generation') is True
    if deferred:
        return 'preparing'
    if superseded:
        return 'superseded'
    if stale is None or (stale and not can_recheck):
        return 'unknown'
    return 'revalidation_required' if stale else 'current'


def current_source_digest():
    from .jobs import catalogue_proof_identity
    identity = catalogue_proof_identity()
    return identity['source_digest'] if identity else None


def proposals(db, actor, workspaces):
    """Read ranked job metadata for at most one eligible candidate per visible draft."""
    from sqlalchemy.orm import load_only
    from apps.api.serialization import job_outcome
    if not actor.permits('coordinator'):
        return {}
    drafts = {w.id: w for w in workspaces if w.status == 'draft'}
    if not drafts:
        return {}
    ranked = select(m.Job.id, func.row_number().over(partition_by=m.Job.workspace_id,
        order_by=(m.Job.created_at.desc(), m.Job.seq.desc())).label('position')).where(
            m.Job.department_id == actor.department_id, m.Job.workspace_id.in_(drafts),
            m.Job.kind == 'generation', m.Job.status == 'succeeded').subquery()
    from .jobs import superseded_flag
    rows = db.execute(select(m.Job, superseded_flag(db, m.Job))
                      .join(ranked, ranked.c.id == m.Job.id)
                      .where(ranked.c.position == 1).options(
                          load_only(m.Job.id, m.Job.kind, m.Job.status, m.Job.revision, m.Job.workspace_id, m.Job.input_fingerprint,
                                    m.Job.read_metadata, m.Job.created_at))).all()
    projections = projected_job_metadata(db, [job for job, _ in rows])
    found = {}
    for job, superseded in rows:
        projection = projections[job.id]
        result = projection['result'] or {}
        outcome = job_outcome('succeeded', result)
        if outcome in {'complete', 'partial'} and not result.get('applied'):
            found[job.workspace_id] = {'job_id': job.id, 'outcome': outcome, 'created_at': job.created_at,
                                       'summary': result.get('summary') or {},
                                       'currency': generation_currency(job, projection, stale=None,
                                                                        superseded=superseded),
                                       'reconciliation': result.get('reconciliation')}
    return found


def completed_feasibility_payload():
    payload = m.JobFeasibilityResult
    return select(payload.payload).where(
        payload.job_id == m.Job.id, payload.attempt == m.Job.attempts,
        m.Job.kind == 'feasibility', m.Job.status == 'succeeded',
    ).correlate(m.Job).scalar_subquery()


def full_job_result(db, job):
    if job.kind == 'feasibility' and job.status == 'succeeded':
        stored = db.scalar(select(completed_feasibility_payload()).select_from(m.Job).where(m.Job.id == job.id))
        if stored is not None:
            return stored
    return job.result


def evidence_page(db, job, *, phase, diagnostic_index, shift_id, offset, limit):
    path = ['checks', phase] if phase else []
    diagnostics = [*path, 'diagnostics']
    rows = [*diagnostics, diagnostic_index, 'candidates'] if diagnostic_index is not None else [*path, 'candidate_evidence']
    group = [*diagnostics, diagnostic_index] if diagnostic_index is not None else [*path, 'candidate_evidence']
    stats_path = [*group, *(['shifts', shift_id] if shift_id else ['all'])]
    top_level = job.kind == 'generation' and phase is None and diagnostic_index is None
    raw = (job.result or {}) if job.read_metadata is None else None
    if job.kind == 'generation' and unvalidated_checkpoint(raw):
        raw = {}
    if raw is not None and not (top_level and CANDIDATE_EVIDENCE_REF in raw):
        # Legacy null projections page the same loaded payload their counts came from, without a second read.
        source = (job_result_projection(job.kind, raw) or {}).get('evidence', {})
        for key in path:
            source = source.get(key, {})
            raw = raw.get(key, {})
        count = len(source.get('diagnostics', []))
        value = ((source.get('diagnostics') or [])[diagnostic_index]
                 if diagnostic_index is not None and diagnostic_index < count
                 else source.get('candidate_evidence', {}))
        stats = value.get('shifts', {}).get(shift_id) if shift_id else value.get('all')
        candidates = ((raw.get('diagnostics') or [])[diagnostic_index].get('candidates', [])
                      if diagnostic_index is not None and diagnostic_index < count else raw.get('candidate_evidence', []))
        if shift_id:
            candidates = [row for row in candidates if row.get('shift_id', value.get('shift_id')) == shift_id]
        return {**(stats or {'total': 0, 'eligible': 0, 'reasons': {}}),
                'candidates': candidates[offset:offset + limit], 'diagnostic_count': count}
    stats = m.Job.result_summary['evidence', *stats_path]
    fallback = m.Job.result_summary['evidence', *group, 'shift_id'].as_string() if diagnostic_index is not None else literal(None)
    count = func.json_array_length(m.Job.result_summary['evidence', *diagnostics]) if diagnostic_index is not None else literal(0)
    # The same statement picks the format and reads its rows, including during worker completion.
    reference = m.Job.result[CANDIDATE_EVIDENCE_REF] if top_level else literal(None, JSON)
    summary = select(stats.label('stats'), fallback.label('evidence_shift'), count.label('diagnostic_count'),
                     reference.label('reference'), unvalidated_checkpoint_column(db).label('unvalidated'))
    summary = summary.where(m.Job.id == job.id).cte('metadata')
    result = func.coalesce(completed_feasibility_payload(), m.Job.result) if phase else m.Job.result
    sqlite = db.bind.dialect.name == 'sqlite'
    if sqlite:
        json_path = '$' + ''.join(f'[{part}]' if isinstance(part, int) else '.' + part for part in rows)
        entries = func.json_each(result, json_path).table_valued('key', column('value', JSON))
        candidate, ordinal, first = entries.c.value, cast(entries.c.key, Integer), 0
        candidate_shift = case((func.json_type(candidate, '$.shift_id').is_(None), summary.c.evidence_shift),
                               else_=func.json_extract(candidate, '$.shift_id'))
    else:
        entries = func.json_array_elements(func.coalesce(result[tuple(rows)], literal([], JSON))).table_valued(
            column('candidate', JSON), with_ordinality='ordinal').render_derived()
        candidate, ordinal, first = entries.c.candidate, entries.c.ordinal, 1
        candidate_shift = case((func.json_typeof(candidate['shift_id']).is_(None), summary.c.evidence_shift),
                               else_=candidate['shift_id'].as_string())
    page = select(candidate.label('candidate'), ordinal.label('ordinal')).select_from(m.Job).join(entries, true()).join(
        summary, true()).where(m.Job.id == job.id)
    if shift_id:
        page = page.where(candidate_shift == shift_id).offset(offset)
    else:
        page = page.where(ordinal >= offset + first, ordinal < offset + limit + first)

    def page_payload(page):
        page = page.limit(limit).subquery()
        aggregate = (func.json_group_array(func.json(page.c.candidate)) if sqlite
                     else func.coalesce(func.json_agg(aggregate_order_by(page.c.candidate, page.c.ordinal)),
                                        literal([], JSON)))
        return select(type_coerce(aggregate, JSON)).select_from(page).scalar_subquery()

    candidates = page_payload(page.order_by(ordinal))
    artifact_present = literal(True)
    if top_level:
        evidence = m.JobCandidateEvidence
        saved = select(evidence.payload.label('candidate'), evidence.ordinal).where(evidence.job_id == job.id)
        if shift_id:
            saved = saved.where(evidence.shift_id == shift_id).offset(offset)
        else:
            saved = saved.where(evidence.ordinal >= offset)
        external = summary.c.reference['version'].as_integer().is_not(None)
        candidates = case((external, page_payload(saved.order_by(evidence.ordinal))), else_=candidates)
        first_row = select(evidence.ordinal).where(evidence.job_id == job.id, evidence.ordinal == 0).exists()
        artifact_present = case((external, first_row), else_=artifact_present)
    # Counts, diagnostic context and candidate rows share one PostgreSQL READ COMMITTED statement snapshot.
    stats, count, reference, candidates, artifact_present, unvalidated = db.execute(select(
        summary.c.stats, summary.c.diagnostic_count, summary.c.reference,
        type_coerce(candidates, JSON), artifact_present, summary.c.unvalidated)).one()
    if unvalidated:
        return {'total': 0, 'eligible': 0, 'reasons': {}, 'candidates': [], 'diagnostic_count': 0}
    stats = stats or {'total': 0, 'eligible': 0, 'reasons': {}}
    if reference is not None:
        row_count = candidate_evidence_count(reference)
        require(row_count is not None and (row_count == 0 or artifact_present)
                and (shift_id is not None or stats['total'] == row_count)
                and len(candidates) == min(limit, max(0, stats['total'] - offset)),
                'EVIDENCE_NOT_FOUND', 'This explanation is unavailable', 404)
    return {**stats, 'candidates': candidates, 'diagnostic_count': count or 0}


def reconciliation_page(db, job_id, section, offset, limit):
    """Validate the whole receipt before selecting a page from that same snapshot."""
    row = db.execute(_reconciliation_query(db).where(m.Job.id == job_id)).one_or_none()
    receipt = public_job_reconciliation(row[1]) if row is not None else None
    if receipt is None:
        return None, 0, []
    rows = receipt.get(section, [])
    return receipt['id'], len(rows), rows[offset:offset + limit]
