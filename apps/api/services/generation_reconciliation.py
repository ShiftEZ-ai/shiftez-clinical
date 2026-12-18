"""Prepare a current-input plan outside the writer lock; compare-and-commit owns writes."""
from copy import deepcopy
from functools import partial
from time import monotonic
from uuid import uuid5, NAMESPACE_URL
from sqlalchemy import literal_column, select
from sqlalchemy.orm import defer, load_only
from sqlalchemy.orm.attributes import set_committed_value
from packages.contracts import schemas as s
from packages.domain.proposal_reconciliation import reconcile
from packages.domain.generation_outcome import unvalidated_checkpoint
from packages.domain.generation_scope import selected_session_ids
from packages.domain.quotas import allocation_quality_limits, allocation_quality_receipt
from apps.api import models as m
from apps.api.errors import require
from apps.api.snapshots import (context_draft_hint, currency_hint, currency_match, domain_snapshot,
                                preparation_stamp, snapshot_hash, workspace_content)
from apps.api.input_changes import changed_facts, rules_changed
from apps.api.settings import Settings
from .common import expected, scoped
from .planning import draft


class GenerationInputsChanged(Exception):
    """Reacquire changed proposal inputs outside the global writer."""


def refresh_inputs(db, actor, command, plan):
    value = s.GenerationApply.model_validate(command.payload)
    workspace = scoped(db, m.Workspace, value.workspace_id, actor)
    current = domain_snapshot(db, workspace, own_shifts=workspace_content(db, workspace)['shifts'])
    return {**plan, 'current_data': current, 'current_stamp': preparation_stamp(db, workspace)}


def load_apply_job(db, actor, job_id):
    if db.get_bind().dialect.name != 'postgresql':
        return scoped(db, m.Job, job_id, actor), None
    xmin, ctid = literal_column('jobs.xmin::text'), literal_column('jobs.ctid::text')
    query = select(m.Job, xmin, ctid).where(m.Job.id == job_id).execution_options(populate_existing=True)
    prepared = (db.info.get('_generation_plan') or {}).get('job_payload')
    if prepared is not None and prepared[0] == job_id:
        _, (prepared_xmin, prepared_ctid), frozen, result = prepared
        row = db.execute(query.options(defer(m.Job.input_snapshot), defer(m.Job.result)).where(
            xmin == prepared_xmin, ctid == prepared_ctid)).one_or_none()
        if row is not None:
            job = scoped(db, m.Job, job_id, actor)
            set_committed_value(job, 'input_snapshot', frozen)
            set_committed_value(job, 'result', result)
            return job, (row[1], row[2])
    # A changed version must be read with its current payloads in the same statement.
    row = db.execute(query).one_or_none()
    job = scoped(db, m.Job, job_id, actor)
    return job, (row[1], row[2]) if row is not None else None


def proposal_body(result):
    return {key: value for key, value in result.items() if key != 'reconciliation'}


def proposal_guard(result, version):
    body = proposal_body(result)
    return version, body if version is not None else snapshot_hash(body)


def proposal_guard_matches(result, version, guard):
    prepared_version, expected = guard
    if prepared_version is not None:
        if version == prepared_version:
            return True
        # A different row can still contain the same proposal. Compare all original guarded content.
        expected = snapshot_hash(expected)
    return snapshot_hash(proposal_body(result)) == expected


def prepare(db, actor, command, *, full_check=False):
    return solve_selection(**read_selection(db, actor, command, full_check=full_check))


def read_selection(db, actor, command, *, full_check):
    value = s.GenerationApply.model_validate(command.payload)
    workspace = draft(db, actor, value.workspace_id, command.expected_revision)
    job, version = load_apply_job(db, actor, value.job_id)
    require(job.workspace_id == workspace.id and job.kind == 'generation' and job.status == 'succeeded',
            'JOB_STATE', 'Select a completed proposal for this rota', 409)
    result = job.result or {}
    from .jobs import require_application_toolchain, require_latest_run
    require(not unvalidated_checkpoint(result)
            and result.get('status') in {'candidate_feasible', 'candidate_with_gaps', 'unknown_time_limit'},
            'NO_CANDIDATE', 'This job did not produce an applicable proposal')
    promotions = require_application_toolchain(job)
    from packages.domain.weekly_rounds import verified_rounds
    require(verified_rounds(job.input_snapshot, result.get('validation') or {}),
            'NO_CANDIDATE', 'Generate a fresh proposal with verified weekly trainee rounds', 409)
    require_latest_run(db, job)
    def indexes(kind, requested):
        rows = result.get(kind, [])
        selected = list(range(len(rows))) if requested is None else sorted(set(requested))
        require(all(0 <= i < len(rows) for i in selected), 'SCHEMA_INVALID', 'Select suggestions from this proposal', 422)
        return selected
    ai, ri = indexes('additions', value.addition_indexes), indexes('removals', value.removal_indexes)
    require(ai or ri, 'NO_ADDITIONS', 'Choose at least one suggestion to apply')
    selected_additions, selected_removals = set(ai), set(ri)
    require(all((addition in selected_additions) == (removal in selected_removals)
                for addition, removal in promotions.values()),
            'INCOMPLETE_REPLACEMENT', 'Select both parts of the team lead change', 422)
    before = workspace_content(db, workspace)
    current = domain_snapshot(db, workspace, own_shifts=before['shifts'])
    captured = deepcopy(current)
    stamp = preparation_stamp(db, workspace)
    frozen = job.input_snapshot
    selected = set(selected_session_ids(frozen))
    require(all(result['additions'][i]['shift_id'] in selected for i in ai)
            and all(result['removals'][i]['shift_id'] in selected for i in ri),
            'INVALID_SCOPE', 'The proposal contains a session outside this run', 409)
    removed = {result['removals'][i]['assignment_id'] for i in ri}
    replacements = {(r['shift_id'], r['person_id']) for r in result.get('removals', []) if r['assignment_id'] not in removed}
    require(not any((result['additions'][i]['shift_id'], result['additions'][i]['participant']['person_id']) in replacements for i in ai),
            'INCOMPLETE_REPLACEMENT', 'Select the matching removal before applying a replacement assignment', 422)
    from packages.domain.generation_scope import union_population, run_population_people
    contribution = run_population_people(frozen)
    contribution = None if contribution is None else sorted(contribution)
    population = union_population(current, [{'population_recorded': True, 'population_people': contribution}])
    population_changed = current.get('applied_planning_population') != population
    current['applied_planning_population'] = population
    promotion_ids = {addition: ident for ident, (addition, _) in promotions.items()}
    assignment_ids = {i: promotion_ids.get(i) or str(uuid5(NAMESPACE_URL, job.id + ':' + str(i))) for i in ai}
    normalized = result
    if assignment_ids:
        additions = list(result['additions'])
        for index, ident in assignment_ids.items():
            addition = additions[index]
            additions[index] = {**addition, 'participant': {**addition['participant'], 'id': ident}}
        normalized = {**result, 'additions': additions}
    from . import planning
    defaults = current['department'].get('generation_defaults')
    baseline = workspace.validation if (not workspace.base_publication_id
        and not population_changed and planning.complete_check(workspace.validation, current, defaults)) else None
    settings = db.get_bind().get_execution_options().get('rota_write_settings') or Settings()
    allow_partial = (not full_check and not population_changed and not workspace.base_publication_id
                     and planning.background_checks_available(db))
    facts = changed_facts(db, frozen, current, actor.department_id, frozen.get('audit_watermark', 0))
    identity = {'assignment_ids': assignment_ids, 'result_guard': proposal_guard(result, version),
                'job_payload': (job.id, version, frozen, result) if version is not None else None,
                'actor_id': actor.identity_id, 'department_id': actor.department_id, 'workspace_id': workspace.id,
                'population_contribution': contribution, 'currency_hint': currency_hint(db, workspace),
                'current_data': captured, 'current_stamp': stamp}
    return dict(current=current, frozen=frozen, normalized=normalized, ai=ai, ri=ri,
                baseline=baseline, previous=workspace.validation, accepted_issues=workspace.accepted_issues or [],
                subset_search_percent=settings.proposal_subset_search_percent, allow_partial=allow_partial,
                job_id=job.id, source_fingerprint=job.input_fingerprint, content_revision=workspace.content_revision,
                facts=facts, identity=identity, check_budget=db.info.get('_check_budget'))


def solve_selection(*, current, frozen, normalized, ai, ri, baseline, previous, accepted_issues,
                    subset_search_percent, allow_partial, job_id, source_fingerprint, content_revision,
                    facts, identity, check_budget):
    """Reconcile a detached read. The caller rechecks identity and currency before disclosure."""
    from . import planning
    from packages.domain.generation import requires_weekly_solver
    defaults = current['department'].get('generation_defaults')
    current_fingerprint = current['fingerprint']
    quality_limits = allocation_quality_limits(current)
    if allow_partial and not quality_limits and not requires_weekly_solver(current):
        from packages.domain.validation_scope import assignment_scope, evaluate_assignments
        from packages.domain.proposal_reconciliation import overlay
        candidate = overlay(current, normalized, ai, ri)
        touched = {normalized['additions'][i]['shift_id'] for i in ai} | {normalized['removals'][i]['shift_id'] for i in ri}
        scope = assignment_scope(current, [r for r in current['shifts'] if r['id'] in touched],
                                 [r for r in candidate['shifts'] if r['id'] in touched])
        # Both comparisons use the same closure, including everyone added or removed by the selected batch.
        plan = reconcile(current, frozen, normalized, ai, ri,
                         subset_search_percent=subset_search_percent, evaluator=lambda data: evaluate_assignments(data, scope))
    else:
        evaluator = planning.evaluate
        if any(limit['scope'] == 'allocation_round' for limit in quality_limits.values()):
            # Only the round opportunities use the run's audience. Safety still sees
            # the full draft and quotas retain the union of applied passes.
            evaluator = partial(evaluator, allocation_round_source=frozen)
        plan = reconcile(current, frozen, normalized, ai, ri, subset_search_percent=subset_search_percent,
                         baseline=baseline, evaluator=evaluator, check_budget=check_budget)
    from packages.domain.score import schedule_score, score_dependencies
    from packages.domain.finding_causes import DIAGNOSTIC_VERSION
    if not plan['validation'].get('scope'):
        plan['validation'].update(score=schedule_score(plan['data'], plan['validation'], defaults),
            diagnostic_version=DIAGNOSTIC_VERSION, score_dependencies=score_dependencies(defaults))
    from packages.domain.overlap import per_session_overlaps
    flags = (per_session_overlaps(plan['data'], focus_ids=set(current['focus_ids'])),
             per_session_overlaps(current, focus_ids=set(current['focus_ids'])))
    receipt = {key: plan[key] for key in ('status', 'addition_indexes', 'removal_indexes', 'conflicting_placements',
                                         'retention_optimal', 'solver_status', 'reconciliation_allowance_exhausted')}
    has_changes = bool(receipt['addition_indexes'] or receipt['removal_indexes'])
    rule_hold = has_changes and (rules_changed(facts) or quality_limits != allocation_quality_limits(frozen))
    if rule_hold:
        receipt.update(status='revalidation_required', addition_indexes=[], removal_indexes=[])
    elif has_changes and quality_limits:
        quota_report = plan['validation'].get('quota_report')
        rounds = plan['validation'].get('allocation_rounds', ())
        quality = allocation_quality_receipt(quality_limits, quota_report, rounds=rounds)
        if any(row['scope'] == 'person_window' and row['decision'] == 'over_limit' for row in quality):
            # Compare saved assignments over the same audience as the proposal.
            baseline_report = planning.evaluate(current, quota_only=True).get('quota_report') or {}
            quality = allocation_quality_receipt(quality_limits, quota_report, rounds=rounds, baseline_report=baseline_report)
        receipt['allocation_quality'] = quality
        if any(row['decision'] != 'passed' for row in quality):
            receipt.update(status='allocation_quality_held', addition_indexes=[], removal_indexes=[])
    receipt.update(format=1, job_id=job_id, source_fingerprint=source_fingerprint,
                   current_fingerprint=current_fingerprint, prepared_fingerprint=current_fingerprint,
                   validation_current=not rule_hold, content_revision=content_revision,
                   changed_facts=facts, changed_fact_count=len(facts),
                   conflicting_placement_count=len(receipt['conflicting_placements']),
                   validation={key: plan['validation'].get(key) for key in ('valid', 'error_count', 'warning_count', 'score', 'fingerprint')})
    # Named evidence belongs only to the detail receipt. History, Home and
    # status read a compact validation summary that never carries these links.
    if receipt['validation_current']:
        if 'weekly_rounds' in plan['validation'] and (receipt['addition_indexes'] or receipt['removal_indexes']):
            receipt['weekly_rounds'] = plan['validation']['weekly_rounds']
        if 'rejected_rounds' in plan:
            receipt['rejected_rounds'] = plan['rejected_rounds']
    receipt['id'] = snapshot_hash(receipt)
    summary_cache = {}
    evaluated_at = m.now().isoformat()
    if not plan['validation'].get('scope'):
        from packages.domain.rota_summary import fix_list_context, remember_fix_list
        plan['validation'].update(evaluated_at=evaluated_at, fix_list_context=fix_list_context(plan['data']),
            input_manifest={key: plan['data']['input_manifest'][key] for key in ('format', 'token', 'components', 'dirty_hint')})
        remember_fix_list(previous, plan['validation'], accepted_issues=accepted_issues,
                          summary_cache=summary_cache)
    return {**identity, 'receipt': receipt, 'validation': plan['validation'], 'data': plan['data'],
            'overlap_flags': flags, 'summary_cache': summary_cache}


def require_current_selection(db, actor, value, revision, plan):
    from .jobs import require_latest_run

    require((actor.identity_id, actor.department_id) == (plan['actor_id'], plan['department_id']),
            'PLANNER_CONTEXT_CHANGED', 'The signed-in department changed. Check again.', 409)
    workspace = draft(db, actor, value.workspace_id, revision)
    job, version = load_apply_job(db, actor, value.job_id)
    require_latest_run(db, job)
    require(job.status == 'succeeded' and job.kind == 'generation' and job.workspace_id == workspace.id
            and job.input_fingerprint == plan['receipt']['source_fingerprint']
            and proposal_guard_matches(job.result, version, plan['result_guard'])
            and currency_match(plan['current_stamp'], preparation_stamp(db, workspace))
            and currency_match(plan['currency_hint'], currency_hint(db, workspace)),
            'STALE_INPUTS', 'The proposal or scheduling inputs changed during the check', 409)


def require_context_link(earlier, later, hint):
    require(later.status == 'draft' and later.archived_at is None
            and hint.get('context_draft', {}).get('id') == earlier.id,
            'INVALID_CONTEXT_DRAFT', 'Choose a later draft that uses this earlier draft as context', 409)


def continuation_drafts(db, actor, value):
    earlier = draft(db, actor, value.proposal.workspace_id, value.earlier_revision)
    later = scoped(db, m.Workspace, value.later_workspace_id, actor)
    expected(later, value.later_revision)
    require_context_link(earlier, later, context_draft_hint(db, later))
    return earlier, later


def continuation_currency(db, actor, earlier, later, job_id):
    from .jobs import require_latest_run
    job = scoped(db, m.Job, job_id, actor, options=(
        load_only(m.Job.kind, m.Job.status, m.Job.created_at, m.Job.revision, m.Job.workspace_id),))
    require_latest_run(db, job)
    return preparation_stamp(db, earlier), preparation_stamp(db, later), job.revision


def prepare_continuation(db, actor, value, *, plan):
    earlier, later = continuation_drafts(db, actor, value)
    require_current_selection(db, actor, value.proposal, value.earlier_revision, plan)
    receipt = plan['receipt']
    require(receipt['status'] != 'allocation_quality_held', 'ALLOCATION_QUALITY_HELD',
            'The selected changes could not pass an advisory Apply deficit limit on the earlier draft', 409,
            receipt.get('allocation_quality'))
    require(receipt['status'] == 'ready', 'RECONCILIATION_REQUIRED',
            'Review the current proposal selection before checking continuation', 409)
    after = plan['data']
    focus = set(after['focus_ids'])
    # Reconciliation already captures the exact after-state in memory. Only the selected earlier
    # draft can supply these rows; the usual later snapshot still sets the history window and rules.
    context_shifts = {row['id']: row for row in after['shifts'] if row['id'] in focus}
    data = domain_snapshot(db, later, context_shifts=context_shifts, include_fairness=False,
                           include_objectives=False, include_fairness_history=False)
    return data, continuation_currency(db, actor, earlier, later, value.proposal.job_id)


def require_current_continuation(db, actor, value, before):
    earlier, later = continuation_drafts(db, actor, value)
    current = continuation_currency(db, actor, earlier, later, value.proposal.job_id)
    require(all(currency_match(old, new) for old, new in zip(before, current, strict=True)),
            'STALE_INPUTS', 'The proposal or scheduling inputs changed during the check', 409)


def solve_continuation(data, *, cancelled=None, budget_seconds=None):
    from packages.domain.cp_sat import generate
    from .jobs import FEASIBILITY_CHECK_SECONDS

    budget = FEASIBILITY_CHECK_SECONDS if budget_seconds is None else budget_seconds
    if budget <= 0:
        return 'inconclusive', 'UNKNOWN'
    deadline = monotonic() + budget
    result = generate(data, budget, workers=1, feasibility_only=True,
                      cancelled=lambda: monotonic() >= deadline or (cancelled is not None and cancelled()))
    validation = result.get('validation') or {}
    status = 'inconclusive'
    if result['status'] == 'requirements_conflict':
        status = 'requirements_conflict'
    elif (result['status'] == 'candidate_feasible' and validation.get('valid') is True
          and (validation.get('quota_report') or {}).get('complete', True)):
        status = 'feasible'
    from packages.domain.generation_outcome import solver_status
    return status, solver_status(result)
