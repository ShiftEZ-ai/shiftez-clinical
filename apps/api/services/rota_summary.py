"""Read-only, current rota summaries and department date gaps."""
from sqlalchemy import func, select
from apps.api import models as m
from apps.api.snapshots import cheap_fingerprints, domain_snapshot, fingerprints, workspace_shifts
from apps.api.workspace_baselines import workspace_generation_context, workspace_generation_defaults
from packages.domain.rota_summary import cause_summary, rota_summary, rota_coverage_gaps, fix_list_context, remember_fix_list
from packages.domain.score import schedule_score, score_dependencies, settings_of, VERSION as SCORE_VERSION
from packages.domain.validation import evaluate


def coverage_gaps(db, department_id):
    rows = db.execute(select(m.Workspace.id, m.Workspace.starts_on, m.Workspace.ends_on).where(
        m.Workspace.department_id == department_id, m.Workspace.archived_at.is_(None)))
    return rota_coverage_gaps([dict(row._mapping) for row in rows])


def validation_job_stamp(db, *, department_id=None, workspace_id=None):
    """Bounded validation-only stamp; the general job stamp is job_reads.job_stamp."""
    scope = m.Job.department_id == department_id if department_id is not None else m.Job.workspace_id == workspace_id
    in_flight = tuple((job_id, status) for job_id, status in db.execute(
        select(m.Job.id, m.Job.status).where(
            scope, m.Job.kind == 'validation', m.Job.status.in_(('queued', 'running')))
        .order_by(m.Job.id)))
    newest = db.scalar(select(m.Job.id).where(
        scope, m.Job.kind == 'validation').order_by(
            m.Job.created_at.desc(), m.Job.seq.desc()).limit(1))
    return in_flight, newest


def checking_workspaces(db, workspace_ids):
    if not workspace_ids:
        return {}
    ranked = select(
        m.Job.workspace_id, m.Job.status, m.Job.created_at,
        func.row_number().over(partition_by=m.Job.workspace_id,
                               order_by=(m.Job.created_at.desc(), m.Job.seq.desc())).label('position')
    ).where(m.Job.workspace_id.in_(workspace_ids), m.Job.kind == 'validation').subquery()
    rows = db.execute(select(ranked.c.workspace_id, ranked.c.status, ranked.c.created_at).where(ranked.c.position == 1))
    return {workspace_id: {'status': status, 'queued_at': queued_at,
                           'checking': status in {'queued', 'running'}}
            for workspace_id, status, queued_at in rows}


def reusable_check(check, current_fingerprint, options):
    """Legacy causes, partial checks and incomplete scores require a current read-only evaluation."""
    from packages.domain.input_manifest import FORMAT as MANIFEST_FORMAT
    from packages.contracts.schemas import ScheduleScore
    from packages.domain.finding_causes import DIAGNOSTIC_VERSION
    from packages.domain.validation import ENGINE_VERSION, check_contracts
    from pydantic import ValidationError
    input_manifest = (check or {}).get('input_manifest') or {}
    manifest_components = input_manifest.get('components') or {}
    manifest_current = (input_manifest.get('format') == MANIFEST_FORMAT
                        and input_manifest.get('token') == current_fingerprint
                        and input_manifest.get('token') == (check or {}).get('fingerprint')
                        and all(isinstance(manifest_components.get(key), str)
                                for key in ('content', 'mandatory_inputs', 'objective_inputs', 'toolchain')))
    if (not check or not manifest_current or check.get('fingerprint') != current_fingerprint or check.get('engine_version') != ENGINE_VERSION
            or 'sessions' not in (check.get('fix_list_context') or {})
            or check.get('diagnostic_version') != DIAGNOSTIC_VERSION or check.get('scope')
            or check.get('score_dependencies') != score_dependencies(options)
            or not check.get('evaluated_at') or '_session_parts' not in check
            or not all(k in check for k in ('valid', 'error_count', 'warning_count', 'findings', 'coverage', 'contracts'))
            or not isinstance(check['findings'], list) or not isinstance(check['coverage'], list)
            or not isinstance(check['_session_parts'], list) or check['contracts'] != check_contracts()
            or check.get('quota_report', {}).get('complete') is False):
        return False
    if (check['error_count'] != sum(f['severity'] == 'error' for f in check['findings'])
            or check['warning_count'] != sum(f['severity'] == 'warning' for f in check['findings'])
            or check['valid'] != (check['error_count'] == 0)):
        return False
    # Ungrouped historical findings count one issue several times: re-evaluate them instead of reusing their verdict.
    from packages.domain.rota_summary import normalized_check
    grouped = normalized_check(check)
    if (grouped['error_count'], grouped['warning_count']) != (check['error_count'], check['warning_count']):
        return False
    try:
        score = ScheduleScore.model_validate(check.get('score'))
    except ValidationError:
        return False
    return score.version == SCORE_VERSION and score.settings == settings_of(options)


def _validation_contract():
    from packages.domain.input_manifest import FORMAT
    from packages.domain.validation import ENGINE_VERSION, check_contracts
    return [ENGINE_VERSION, check_contracts(), FORMAT]


def amendment_contract():
    from .published_changes import PUBLISHED_CHECK_VERSION
    return [PUBLISHED_CHECK_VERSION, *_validation_contract()]


def amendment_evidence(check):
    """Keep the scope proof and covered IDs, without copying findings or duty details into lists."""
    if not check or check.get('scope') != 'published_changes':
        return None
    manifest = check.get('input_manifest') or {}
    components = manifest.get('components') or {}
    quota = check.get('quota_report') or {}
    if not ('base_effective_until' in check and check.get('evaluated_at')
            and isinstance(check.get('findings'), list) and isinstance(check.get('coverage'), list)
            and all(isinstance(row, dict) and isinstance(row.get('shift_id'), str) for row in check['coverage'])
            and all(isinstance(components.get(key), str)
                    for key in ('content', 'mandatory_inputs', 'objective_inputs', 'toolchain'))
            and quota.get('context_complete', quota.get('complete', True))
            and manifest.get('token') and manifest['token'] == check.get('fingerprint')):
        return None
    hint = manifest.get('dirty_hint') or {}
    return {'base': check.get('base_publication_id'), 'until': check['base_effective_until'],
            'input': hint.get('input_revision'), 'availability': hint.get('availability_revision'),
            'contract': [check.get('published_check_version'), check.get('engine_version'),
                         check.get('contracts'), manifest.get('format')],
            'token': manifest['token'], 'covered': [row['shift_id'] for row in check['coverage']]}


def amendment_coverage(proof, current, base_id, until, organisation):
    # Change-list ownership can move the availability revision without changing the full token.
    # Surrounding duties of affected people may also appear in the amendment check.
    if (proof and current and proof['token'] == current and proof['contract'] == amendment_contract()
            and proof['base'] == base_id and proof['until'] == (until.isoformat() if until else None)
            and proof['input'] == organisation.input_revision
            and proof['availability'] == organisation.availability_revision):
        return set(proof['covered'])
    return None


def whole_check_contract():
    from packages.domain.finding_causes import DIAGNOSTIC_VERSION
    return [*_validation_contract(), DIAGNOSTIC_VERSION, SCORE_VERSION]


def display_contract():
    from .published_changes import PUBLISHED_CHECK_VERSION
    return [PUBLISHED_CHECK_VERSION, whole_check_contract()]


def whole_amendment_evidence(check):
    """Validate a complete score once. The reader still has to prove its settings and mode."""
    from packages.domain.input_manifest import digest
    if (not check or check.get('scope') or check.get('checking') or check.get('display_pending')
            or check.get('stale') or check.get('partial')):
        return None
    token = check.get('fingerprint')
    dependencies = check.get('score_dependencies')
    options = dependencies.get('options') if isinstance(dependencies, dict) else None
    if (not token or not isinstance(options, dict) or not isinstance(check.get('coverage'), list)
            or not all(isinstance(r, dict) and isinstance(r.get('shift_id'), str) for r in check['coverage'])):
        return None
    # The options here are historical JSON, not validated live department settings.
    from pydantic import ValidationError
    try:
        if not reusable_check(check, token, options):
            return None
    except ValidationError:
        return None
    hint = check['input_manifest'].get('dirty_hint') or {}
    return {'token': token, 'input': hint.get('input_revision'), 'availability': hint.get('availability_revision'),
            'dependencies': digest([whole_check_contract(), dependencies]),
            'covered': [row['shift_id'] for row in check['coverage']]}


def _whole_coverage(db, candidates, checks, current):
    """An unscoped amendment is a full check only while another workspace owns active changes."""
    from apps.api.workspace_baselines import seed_generation_defaults
    from packages.domain.input_manifest import digest
    from .published_changes import change_list_owners, has_active_changes, publication_swap

    W, P, D, O, L = m.Workspace, m.Publication, m.Department, m.Organisation, m.PublicationChangeList
    scopes = db.execute(select(W.id, P.id.label('base_id'), D.generation_defaults,
                               O.input_revision, O.availability_revision)
        .select_from(W).join(P, (P.id == W.base_publication_id) & (P.department_id == W.department_id))
        .join(D, D.id == W.department_id).join(O, O.id == D.organisation_id)
        .where(W.id.in_(candidates), ~publication_swap(W.id, P.id).exists())).all()
    if not scopes:
        return {}
    # Read each list once, even for many amendments of one publication.
    ownership = {row.publication_id: set(change_list_owners(row)) for row in db.execute(
        select(L.publication_id, L.workspace_id, L.changes).join(P, (P.id == L.publication_id)
            & (P.department_id == L.department_id)).where(P.id.in_({row.base_id for row in scopes})))
        if all(c.get('status') for c in row.changes) and has_active_changes(row)}
    seed_generation_defaults(db, [candidates[row.id] for row in scopes])
    covered = {}
    for row in scopes:
        proof = checks[row.id]['whole_amendment']
        owners = ownership.get(row.base_id)
        if (not owners or row.id in owners or proof['token'] != current[row.id]
                or proof['input'] != row.input_revision or proof['availability'] != row.availability_revision):
            continue
        options = workspace_generation_defaults(db, candidates[row.id], row)
        if proof['dependencies'] == digest([whole_check_contract(), score_dependencies(options)]):
            covered[row.id] = set(proof['covered'])
    return covered


def current_amendments(db, candidates, checks, current):
    """Batched display eligibility. Whole-rota evidence never grants command reuse."""
    if not candidates:
        return set()
    whole = {wid: workspace for wid, workspace in candidates.items() if checks[wid].get('whole_amendment')}
    covered = _whole_coverage(db, whole, checks, current) if whole else {}
    scoped = candidates.keys() - whole.keys()
    W, P, D, O = m.Workspace, m.Publication, m.Department, m.Organisation
    scopes = db.execute(select(W.id, P.id.label('base_id'), P.effective_until,
                               O.input_revision, O.availability_revision)
        .select_from(W).join(P, (P.id == W.base_publication_id) & (P.department_id == W.department_id))
        .join(D, D.id == W.department_id).join(O, O.id == D.organisation_id)
        .where(W.id.in_(scoped))).all() if scoped else ()
    for row in scopes:
        ids = amendment_coverage(checks[row.id].get('amendment'), current[row.id],
                                 row.base_id, row.effective_until, row)
        if ids is not None:
            covered[row.id] = ids
    fresh = set(covered)
    if covered:
        for wid, shift in db.execute(select(m.Shift.workspace_id, m.Shift.id)
                                     .where(m.Shift.workspace_id.in_(covered))):
            if shift not in covered[wid]:
                fresh.discard(wid)
            elif wid in whole:
                covered[wid].remove(shift)
    # Only scoped checks may carry surrounding duties.
    return {wid for wid in fresh if wid not in whole or not covered[wid]}


def saved_check_fresh(db, workspace, current):
    """Label stored evidence only after proving input currency and any amendment scope."""
    check = workspace.validation or {}
    if not current or check.get('fingerprint') != current:
        return False
    if not workspace.base_publication_id:
        return check.get('scope') != 'published_changes'
    if check.get('scope'):
        return current_check(db, workspace, current)
    proof = whole_amendment_evidence(check) if live_amendment(workspace) else None
    wid = workspace.id
    return bool(proof and wid in current_amendments(db, {wid: workspace}, {wid: {'whole_amendment': proof}},
                                                    {wid: current}))


def current_check(db, workspace, current_fingerprint=None):
    """Stored evidence must match both current inputs and the evaluator contract."""
    check = workspace.validation
    current = current_fingerprint or fingerprints(db, [workspace])[workspace.id]
    department = db.get(m.Department, workspace.department_id)
    if workspace.base_publication_id:
        proof = amendment_evidence(check)
        if not proof:
            return False
        organisation = db.get(m.Organisation, department.organisation_id)
        base = db.execute(select(m.Publication.effective_until).where(
            m.Publication.id == workspace.base_publication_id,
            m.Publication.department_id == workspace.department_id)).one_or_none()
        if base is None:
            return False
        covered = amendment_coverage(proof, current, workspace.base_publication_id, base.effective_until, organisation)
        if covered is None:
            return False
    else:
        if not reusable_check(check, current, workspace_generation_defaults(db, workspace, department)):
            return False
        covered = {row['shift_id'] for row in check['coverage']}
    owned = set(db.scalars(select(m.Shift.id).where(m.Shift.workspace_id == workspace.id)))
    return owned <= covered if workspace.base_publication_id else owned == covered


def live_amendment(workspace):
    from .schedule import LIVE
    return bool(workspace.base_publication_id and workspace.archived_at is None and workspace.status in LIVE)


def summary_check(db, workspace, *, include_shifts=True, current_fingerprint=None):
    # Hold the parent rows for the fingerprint and snapshot reads in this session.
    department, organisation, defaults = workspace_generation_context(db, workspace)
    if current_fingerprint is None:
        current_fingerprint = cheap_fingerprints(db, [workspace], checks={workspace.id: workspace.validation}).get(workspace.id)
    if current_fingerprint is None:
        current_fingerprint = fingerprints(db, [workspace])[workspace.id]
    validation = workspace.validation
    check_job = checking_workspaces(db, [workspace.id]).get(workspace.id)
    checking = bool(check_job and check_job['checking'])
    amendment = live_amendment(workspace)
    reuse = (saved_check_fresh(db, workspace, current_fingerprint) if amendment else
             not workspace.base_publication_id and reusable_check(validation, current_fingerprint, defaults))
    shifts = workspace_shifts(db, workspace.id) if reuse and include_shifts else None
    # A complete full check covers even cancelled/closed focus sessions. Missing rows are not a fresh summary.
    reuse = reuse and (amendment or not include_shifts or
                       {r['shift_id'] for r in validation['coverage']} == {s['id'] for s in shifts})
    retain = (not amendment
              and (checking or (validation or {}).get('scope') == 'command_changes')
              and (not workspace.base_publication_id or (validation or {}).get('scope') == 'published_changes')
              and isinstance((validation or {}).get('coverage'), list)
              and isinstance((validation or {}).get('findings'), list)
              and (validation.get('scope') == 'command_changes' or validation.get('evaluated_at')))
    if reuse or retain:
        if shifts is None and include_shifts:
            shifts = workspace_shifts(db, workspace.id)
        if include_shifts:
            # The fresh check already resolved derived recurrence closure without rebuilding all domain inputs.
            if validation.get('scope') == 'command_changes':
                from packages.domain.recurrence import inactive
                shifts = [s for s in shifts if not inactive(s)]
            else:
                active = {r['shift_id'] for r in validation['coverage'] if r['status'] not in {'closed', 'cancelled'}}
                shifts = [s for s in shifts if s['id'] in active]
        checked_at = validation.get('evaluated_at')
    else:
        from .read_projections import cached
        from packages.domain.input_manifest import digest
        # Scoped checks also compare against the base's mutable in-force window, outside the draft manifest.
        base_until = db.scalar(select(m.Publication.effective_until).where(
            m.Publication.id == workspace.base_publication_id,
            m.Publication.department_id == workspace.department_id)) if workspace.base_publication_id else None
        def build(_wid):
            data = db.info.get('read_snapshots', {}).get(workspace.id)
            if data is not None and data['fingerprint'] != current_fingerprint:
                data = None
            if workspace.base_publication_id:
                # The same amendment scope as the command gates, including current availability.
                from .planning import revalidate
                captured = []
                check = revalidate(db, workspace, store=False, data_out=captured, acquired_data=data)
                data = captured[0]
            else:
                if data is None:
                    data = domain_snapshot(db, workspace)
                check = evaluate(data)
                check['score'] = schedule_score(data, check, data['department'].get('generation_defaults'))
                check['fix_list_context'] = fix_list_context(data)
                check['evaluated_at'] = m.now().isoformat()
                remember_fix_list(workspace.validation, check, accepted_issues=workspace.accepted_issues or [])
            focus = set(data['focus_ids'])
            return {'validation': check, 'shifts': [s for s in data['shifts'] if s['id'] in focus]}
        # Invalidate amendment projections when their check scope changes.
        stamp = [current_fingerprint, defaults, workspace.validation,
                 workspace.status, workspace.submitted_fingerprint, workspace.base_publication_id,
                 base_until.isoformat() if base_until else None]
        if workspace.base_publication_id:
            stamp.extend((display_contract(), organisation.input_revision, organisation.availability_revision))
        value = cached(db, {workspace.id: workspace}, 'summary_check', {workspace.id: digest(stamp)}, build)[workspace.id]
        validation, shifts = value['validation'], value['shifts']
        checked_at = validation['evaluated_at']
    return current_fingerprint, {**validation, 'checking': checking,
        'check_status': check_job['status'] if check_job else None,
        'check_queued_at': check_job['queued_at'] if check_job else None}, shifts or [], checked_at


def _score_fingerprint(data):
    from packages.domain.input_manifest import manifest
    # Score-only cache: effective safety facts/rules are already hashed; the live staleness marker also
    # includes frozen-out department advisories. Authoritative check currency must retain that marker.
    return manifest({**data, '_live_safety_staleness': None})['token']


def workspace_validation(db, workspace, current_fingerprint=None):
    """Read the current amendment check or the stored draft check and its current score."""
    from copy import deepcopy
    from apps.api.settings import quota_policy_limit
    from packages.domain.input_manifest import digest, toolchain
    from packages.domain.rota_summary import normalized_check
    from .read_projections import cached, CANONICAL_AUDIENCE
    if live_amendment(workspace):
        _, validation, _, _ = summary_check(db, workspace, include_shifts=False, current_fingerprint=current_fingerprint)
        return normalized_check(validation)
    check = workspace.validation or {}
    validation = normalized_check(check) or {}
    if validation.get('display_pending'):
        from packages.domain.coverage import PENDING_ASSIGNMENT_COVERAGE, replace_session_coverage
        if coverage := check.get(PENDING_ASSIGNMENT_COVERAGE):
            # The held findings have already been projected and must not add old deficits to the admitted rows.
            validation['coverage'] = replace_session_coverage(validation.get('coverage', []), coverage)
        return validation
    score = validation.get('score')
    if (validation.get('scope') != 'command_changes' or isinstance(score, dict) or not validation.get('evaluated_at')):
        return validation
    data = db.info.get('read_snapshots', {}).get(workspace.id)
    if data is None:
        data = domain_snapshot(db, workspace)
    defaults = data['department'].get('generation_defaults')
    def build(_wid):
        complete = evaluate(data)
        return schedule_score(data, complete, defaults)
    # Summary checks own complete findings/shifts; stored checks own compact retained evidence.
    # This actor-independent score has one replaceable row per workspace, never one row per stamp/reader.
    score = cached(db, [workspace.id], 'workspace_score', {workspace.id:
        digest([_score_fingerprint(data), workspace.validation, defaults, toolchain(quota_policy_limit())])}, build,
        audience=CANONICAL_AUDIENCE)[workspace.id]
    return {**validation, 'score': deepcopy(score)}


def workspace_summary(db, actor, workspace, *, group_version_id=None):
    from .people import current_people_counts
    from .operations import worker_heartbeat_max_age_seconds, worker_state
    current_fingerprint, validation, shifts, checked_at = summary_check(db, workspace)
    people = current_people_counts(db, actor)
    summary = rota_summary(validation, shifts, workspace.accepted_issues or [])
    summary['fix_list'].update(workspace_id=workspace.id, revision=workspace.revision, fingerprint=current_fingerprint)
    summary['fix_list']['summary'].update(check_status=validation.get('check_status'),
                                          check_queued_at=validation.get('check_queued_at'))
    from .acknowledged_gaps import review_items
    summary['fix_list']['review_items'] = review_items(workspace, current=summary['fix_list'])
    from .planning_groups import fix_list_context
    summary['fix_list'] = fix_list_context(db, actor, workspace, summary['fix_list'],
        group_version_id=group_version_id, validation=validation)
    liveness = worker_state(db, m.now())
    return {'workspace_id': workspace.id, 'revision': workspace.revision, 'fingerprint': current_fingerprint,
            'as_of': m.now().isoformat(), 'checked_at': checked_at,
            'worker_liveness': liveness['worker_liveness'],
            'worker_heartbeat_max_age_seconds': worker_heartbeat_max_age_seconds(db), **summary,
            'people': {key: people[key] for key in ('active_people', 'people_without_current_rank')},
            'coverage_gaps': [gap for gap in coverage_gaps(db, workspace.department_id)
                              if workspace.id in (gap['before_workspace_id'], gap['after_workspace_id'])]}


def lean_fix_list(value):
    """Bounded reader projection over the canonical Fix-list causes."""
    from packages.contracts.schemas import FIX_ACTION_LABELS
    summary = value['summary']
    summary_keys = ('must', 'could', 'checking', 'check_status', 'check_queued_at', 'population_note', 'since', 'checked_at',
                    'places_filled', 'places_total', 'places_open', 'checks_must', 'checks_could',
                    'fairness_checks', 'acknowledged', 'submit_blocked', 'submission_issue', 'score', 'uncapped_score')

    def action(row, cause_shift_ids):
        full_scope = row.get('scope') or {}
        scope = {
            'person_ids': list(full_scope.get('person_ids') or []),
            'dates': full_scope.get('dates') or {
                'starts_on': full_scope.get('starts_on'), 'ends_on': full_scope.get('ends_on')},
            'classification': full_scope.get('classification'),
            'prefills': list(full_scope.get('prefills') or []),
        }
        shift_ids = list(full_scope.get('shift_ids') or [])
        if shift_ids != list(cause_shift_ids or []):
            scope['shift_ids'] = shift_ids
        for key in ('shift_id', 'keep_existing'):
            if key in full_scope:
                scope[key] = full_scope[key]
        return {'kind': row['kind'], 'label': FIX_ACTION_LABELS[row['kind']],
                'available': row.get('available', True), 'unavailable_reason': row.get('unavailable_reason'),
                'scope': scope}

    def attribution(cause):
        value = cause.get('attribution')
        if not value:
            return None
        return {'kind': value.get('classification'), **{key: value.get(key) for key in (
            'classification', 'group_ids', 'responsible_group_ids', 'required_group_ids', 'complete')}}

    def first_rule(cause):
        for row in cause.get('rule_lines') or ():
            if row.get('rule_id'):
                return row
        for row in cause.get('evidence') or ():
            if row.get('rule_id'):
                detail = row.get('detail') or {}
                return {'rule_id': row['rule_id'], 'line_id': row.get('line_id') or detail.get('line_id'),
                        'slot': row.get('slot') or detail.get('slot')}
        return {}

    def cause_row(cause):
        where = cause.get('where')
        session_findings = dict(cause.get('session_findings') or {})
        session_keys = set(session_findings.values())
        finding_keys = []
        seen = set()
        for key in cause.get('finding_keys') or ():
            if key in session_keys or key in seen:
                continue
            seen.add(key)
            finding_keys.append(key)
        rule = first_rule(cause)
        return {
            'id': cause['id'], 'level': cause['level'], 'sentence': cause['sentence'],
            'shift_ids': list(cause.get('shift_ids') or []), 'group': cause.get('group'),
            'action': action(cause['action'], cause.get('shift_ids') or []),
            'fixes': [action(row, cause.get('shift_ids') or []) for row in cause.get('fixes', [])],
            'safety': cause['safety'], 'acknowledgeable': cause['acknowledgeable'], 'new': cause['new'],
            'detail_line': cause.get('detail_line', ''),
            'where': {'label': where['label']} if isinstance(where, dict) and 'label' in where else None,
            'session_findings': session_findings, 'finding_keys': finding_keys,
            'person_ids': list(cause.get('person_ids') or []), 'rule_id': rule.get('rule_id'),
            'line_id': rule.get('line_id'), 'slot': rule.get('slot'), 'attribution': attribution(cause),
            'acknowledgement': cause.get('acknowledgement'),
        }

    return {**{key: value.get(key) for key in ('workspace_id', 'revision', 'fingerprint')},
            'summary': {key: summary.get(key) for key in summary_keys},
            'causes': [cause_row(cause) for cause in value['causes']],
            'review_items': value.get('review_items', []), 'planning_context': value.get('planning_context')}


def workspace_cause_summary(db, actor, workspace, *, group_version_id=None):
    """Project only the fields used by the Fix-cause panel.

    The full summary retains session rows and evidence for command/lifecycle
    callers. The cause panel needs only the bounded references below.
    """
    current_fingerprint, validation, _, _ = summary_check(db, workspace, include_shifts=False)
    projected = cause_summary(validation, workspace.accepted_issues or [])
    return {'workspace_id': workspace.id, 'revision': workspace.revision,
            'fingerprint': current_fingerprint, **projected}
