"""Changed-line periods and observed effects; shared by review, impact and activation."""
import json
from copy import deepcopy
from datetime import date, timedelta
from itertools import chain, islice
from math import ceil
from uuid import NAMESPACE_URL, uuid4, uuid5

from sqlalchemy import Text, and_, case, cast, func, or_, select, true, tuple_
from sqlalchemy.orm import defer, undefer

from apps.api import models as m
from apps.api.auth import require_role, person_access
from apps.api.errors import require
from apps.api.serialization import json_value, record
from apps.api.snapshots import domain_snapshot, input_current, line_trial_snapshot, snapshot_inputs
from packages.contracts import schemas as s
from packages.contracts.schemas import DUTY_RUN_MAX_DAYS, DUTY_RUN_MAX_REST_HOURS, MAX_DUTY_DURATION_MINUTES
from packages.domain.duty_runs import CAP, REST, rest_tail_days
from packages.domain.rule_lines import _kinds, named_people, unconditional_people, when
from packages.domain.solver_rules import COMPILER_VERSION
from packages.domain.validation import evaluate, finding_observations
from .common import scoped
from .workspace_access import shared_clause


def effect_projection(before_data, before_validation, after_data, after_validation):
    """Shared saved-assignment comparison; maintenance attaches its owned Fix-list projection/delta here."""
    from packages.domain.rule_effects import observed_effect
    from packages.domain import rota_summary as summaries
    def phase(data, validation):
        focus = set(data['focus_ids'])
        shifts = [row for row in data['shifts'] if row['id'] in focus]
        return {'validation': validation, 'summary': summaries.rota_summary(validation, shifts)}
    effect = observed_effect(before_validation, after_validation)
    hook = getattr(summaries, 'fix_list_effect_projection', None)
    projections = (hook(before_data, before_validation, after_data, after_validation) if hook else
                   {'before': phase(before_data, before_validation), 'after': phase(after_data, after_validation)})
    return {**projections,
            'effect': effect, 'cleared_checks': effect['clears'], 'new_must_checks': effect['mandatory']['adds'],
            'summary': effect['summary']}


def adjustment_snapshot(base, policy, rows):
    """The base omits only this policy's rota adjustments; other policy scopes are already projected."""
    from .planning import adjusted_rules
    materialized = next((p for p in base['policies'] if p['id'] == policy['id']), None)
    adjusted = adjusted_rules(materialized, rows) if materialized else None
    return {**base, 'workspace': {**base['workspace'], 'rule_adjustments': rows},
            'policies': [p for p in (adjusted if p['id'] == policy['id'] else p for p in base['policies']) if p is not None]}


def ranked_adjustment_fit(base, before_validation, policy, workspace, value, identity_id):
    """A checked greedy lower bound for the explicit shortlist, reusing staffing and the D6 comparison."""
    from zoneinfo import ZoneInfo
    from apps.api.errors import Problem
    from packages.domain.conditions import active_rules
    from packages.domain.recurrence import inactive
    from packages.domain.rule_effects import observed_effect
    from packages.domain.rule_map import numeric_limit
    from packages.domain.rota_summary import rota_summary
    from packages.domain.time import aware, local_midnight
    from packages.domain.validation import policy_applies
    from .planning import rule_adjustment_rows
    from .staffing import check_people, people_index
    adjustment = value.adjustment
    bindings = [p for p in active_rules([p for p in base['policies'] if p['id'] == policy['id']], context=base)
                if (p.get('template_line') or {}).get('id') == adjustment.line_id and
                (p.get('template_line') or {}).get('slot') == adjustment.number]
    require(adjustment.mode == 'set' and bindings and all(numeric_limit(p['definition']['rule']) for p in bindings),
            'FIT_CAP_REQUIRED', 'Rank people for a numeric cap on a catalogue line', 422)
    department_people = {r['person_id'] for r in base['memberships'] if r['department_id'] == workspace.department_id}
    require(set(value.fit_person_ids) <= department_people & base['people'].keys(),
            'NOT_FOUND', 'Fit candidate not found in this department', 404)
    focus = set(base['focus_ids'])
    open_ids = {r['shift_id'] for r in rota_summary(before_validation, [r for r in base['shifts'] if r['id'] in focus])['sessions']
                if r['places_open'] > 0}
    candidates, excluded = [], []
    zone = ZoneInfo(base['organisation']['timezone'])
    for person_id in value.fit_person_ids:
        trial_input = adjustment.model_copy(update={'person_id': person_id})
        try:
            rows = rule_adjustment_rows(workspace, policy, trial_input, identity_id)
        except Problem as error:
            excluded.append({'person_id': person_id, 'code': error.code})
            continue
        candidate = adjustment_snapshot(base, policy, rows)
        current = evaluate(candidate, _skip_rounds=True)
        adjustment_effect = observed_effect(before_validation, current)
        if adjustment_effect['status'] != 'ready' or adjustment_effect['mandatory']['adds']:
            excluded.append({'person_id': person_id, 'code': 'NEW_MANDATORY_CHECKS' if adjustment_effect['mandatory']['adds'] else 'CHECK_INCOMPLETE'})
            continue
        entry = next(row for row in rows if row['policy_id'] == policy['id'] and row.get('person_id') == person_id
                     and row.get('line_id') == adjustment.line_id and row.get('number') == adjustment.number
                     and (not adjustment.starts_on or row.get('starts_on') == str(adjustment.starts_on)))
        first, last = (local_midnight(date.fromisoformat(entry[key]), zone.key) for key in ('starts_on', 'ends_on'))
        index, fitted = people_index(candidate), []
        for shift in sorted((r for r in base['shifts'] if r['id'] in open_ids), key=lambda r: (r['start'], r['id'])):
            a, b = aware(shift['start']), aware(shift['end'])
            if (shift.get('locked') or inactive(shift) or not first <= a < b <= last or
                    not any(policy_applies(base, p, person_id, shift, a, b) for p in bindings)):
                continue
            choices, slot = check_people(candidate, shift, None, [person_id], best=True, index=index)
            if not choices:
                continue
            chosen = choices[0]
            participant = (chosen.get('supervision') or {}).get('proposal') or {**slot, 'person_id': person_id}
            participant = {**participant, 'id': str(uuid4()), 'shift_id': shift['id'], 'fixed': False}
            proposed = {**candidate, 'shifts': [dict(row, participants=[*row['participants'], participant])
                        if row['id'] == shift['id'] else row for row in candidate['shifts']]}
            validation = evaluate(proposed, _skip_rounds=True)
            incremental = observed_effect(current, validation)
            if incremental['status'] != 'ready' or incremental['mandatory']['adds']:
                continue
            candidate, current = proposed, validation
            fitted.append(shift['id'])
            index = people_index(candidate)
        if not fitted:
            excluded.append({'person_id': person_id, 'code': 'NO_ELIGIBLE_OPEN_PLACES'})
            continue
        effect = observed_effect(before_validation, current)
        candidates.append({'person_id': person_id, 'display_name': base['people'][person_id]['display_name'],
            'eligible_open_places': len(fitted), 'shift_ids': fitted, 'cleared_checks': effect['clears'],
            'new_must_checks': effect['mandatory']['adds'], 'adjustment_effect': adjustment_effect, 'effect': effect, 'estimated': True})
    candidates.sort(key=lambda r: (-r['eligible_open_places'], -r['cleared_checks'], r['new_must_checks'],
                                   r['display_name'].casefold(), r['person_id']))
    return {'candidates': candidates, 'excluded': excluded, 'complete': True, 'optimal': False,
            'basis': 'Supplied shortlist; checked greedy fills in session date/ID order, keeping every existing assignment. Not an optimality or whole-rota feasibility proof.'}


def adjustment_effect(db, actor, workspace_id, value):
    from .planning import draft, rule_adjustment_rows
    from .policies import effective_source
    workspace = draft(db, actor, workspace_id, value.expected_revision)
    row = db.scalar(select(m.Policy).where(m.Policy.id == value.adjustment.policy_id, m.Policy.department_id == actor.department_id))
    if row is None:
        from . import scheduling_facts
        fact = db.scalar(scheduling_facts.scoped_query(db, actor).where(m.SchedulingFact.id == value.adjustment.policy_id))
        if fact is not None:
            require(False, 'RULE_NOT_ADJUSTABLE',
                    "Personal scheduling facts cannot be adjusted per rota; propose a versioned change on the person's record instead.", 409)
        row = scoped(db, m.Policy, value.adjustment.policy_id, actor)
    policy = effective_source(db, actor, row)
    if value.adjustment.person_id:
        person_access(db, actor, value.adjustment.person_id)
    rows = rule_adjustment_rows(workspace, policy, value.adjustment, actor.identity_id, db=db)
    # Existing rule overrides suppress exactly this policy's adjustments and retain the complete dated context.
    base = domain_snapshot(db, workspace, policy_overrides=[policy])
    before = adjustment_snapshot(base, policy, workspace.rule_adjustments)
    after = adjustment_snapshot(base, policy, rows)
    previous, proposed = evaluate(before, _skip_rounds=True), evaluate(after, _skip_rounds=True)
    result = {'workspace_id': workspace.id, 'revision': workspace.revision, 'fingerprint': base['fingerprint'],
        'preview': True, 'committed': False, 'adjustment': value.adjustment.model_dump(mode='json'),
        **effect_projection(before, previous, after, proposed)}
    if value.fit_person_ids:
        result['ranked_fit'] = ranked_adjustment_fit(base, previous, policy, workspace, value, actor.identity_id)
    return result


def draft_line_effect(db, actor, catalogue_id, value):
    """Compare an admitted, unsaved line with the draft's current saved assignments."""
    from packages.domain.rule_effects import observed_effect
    from packages.domain.rule_map import line_check_scope
    from .rule_catalogue import catalogue_version, check
    from .common import expected
    from .independence import today
    from .planning import complete_check
    require_role(actor, 'coordinator', 'approver')
    current = catalogue_version(db, actor, catalogue_id, 'active')
    require((current.id if current else None) == value.expected_policy_id,
            'STALE_REVISION', 'Reload the current rule before previewing its line', 409)
    if current:
        expected(current, value.expected_revision)
        require(current.definition['rule'].get('catalogue_version', 1) == value.catalogue_version,
                'CATALOGUE_VERSION', 'Use the current catalogue version', 422)
    original = current.definition['rule'] if current else {}
    line = {**value.line.model_dump(mode='json', exclude_unset=True), 'id': value.line.id}
    lines = [line if row['id'] == line['id'] else row for row in original.get('lines', [])]
    if not any(row['id'] == line['id'] for row in original.get('lines', [])):
        lines.append(line)
    body = {**original, 'catalogue_version': value.catalogue_version, 'lines': lines,
            'balance_between_people': current.definition.get('balance_between_people', True) if current else True}
    checked = check(db, actor, catalogue_id, body)
    require(not checked['issues'] and not checked['duplicates'], 'RULE_CHECK_FAILED',
            'Resolve this line’s settings before checking its effect', 422,
            {'issues': checked['issues'], 'duplicates': checked['duplicates']})
    candidate = m.Policy(id=current.id if current else m.uid(), department_id=actor.department_id,
        kind='catalogue', status='active', active=True, revision=current.revision if current else 1,
        name=current.name if current else catalogue_id,
        starts_on=current.starts_on if current else today(db, actor.department_id),
        ends_on=current.ends_on if current else None,
        definition={**(current.definition if current else {}), 'balance_between_people': body['balance_between_people'],
            'merged_ids': [current.id] if current else [],
            'rule': {'kind': 'catalogue', 'id': catalogue_id, 'catalogue_version': value.catalogue_version,
                'on': original.get('on', True), 'settings': original.get('settings') or {}, 'lines': checked['lines']}})
    effects = []
    proposed_policy = record(candidate)
    workspaces = affected_workspaces(db, actor, [candidate])
    if not workspaces:
        return {'effects': {line['id']: effects}}
    department = db.get(m.Department, actor.department_id)
    organisation = db.get(m.Organisation, department.organisation_id)
    shared = snapshot_inputs(db, organisation)
    for workspace in workspaces:
        planned_intervals = []
        before = domain_snapshot(db, workspace, mandatory_rules=False, shared_inputs=shared,
                                 planned_publication_intervals_out=planned_intervals)
        previous = workspace.validation
        if not complete_check(previous, before, before['department'].get('generation_defaults')):
            previous = evaluate(before, session_parts=True)
        after = line_trial_snapshot(before, workspace, proposed_policy, organisation.timezone, shared,
                                    planned_publication_intervals=planned_intervals)
        if after is None:
            after = domain_snapshot(db, workspace, policy_overrides=[proposed_policy], mandatory_rules=False,
                                    include_manifest=False, shared_inputs=shared)
        elif scope := line_check_scope(before, after, previous, candidate.id):
            after['_partial'] = scope
        effect = observed_effect(previous, evaluate(after, _skip_rounds=True))
        effects.append({'workspace_id': workspace.id, 'name': workspace.name,
                        'effect': {key: effect[key] for key in ('status', 'clears', 'adds', 'effect')}})
    return {'effects': {line['id']: effects}}


# SW3-B-19: a check job's frozen input (~20 MB) and full result (~90 MB at department scale, mostly candidate
# evidence) are never loaded to review or decide a rule change; read_metadata and result_summary carry every receipt
# field. Parsing the full rows held the GIL past uvicorn's worker health ping, so the review poll was killed mid-request.
CHECK_RECEIPT = (defer(m.Job.input_snapshot), defer(m.Job.result), undefer(m.Job.result_summary))


def check_result(job):
    """A check job's result without its candidate evidence (models.Job.result_summary); None until it finishes."""
    summary = job.result_summary
    value = summary.get('result') if isinstance(summary, dict) else None
    return value if isinstance(value, dict) else None


def receipt_current(job, receipt, currency, source_hashes, checked_hashes, *, safety_selectors=None):
    """Review and activation accept only the same current, unmodified rule bindings."""
    bindings = receipt.get('bindings') if isinstance(receipt, dict) else None
    if not isinstance(bindings, list) or not all(
            isinstance(b, dict) and isinstance(b.get('policy_id'), str)
            and b.get('temporary_change', False) is False for b in bindings):
        return False
    return (input_current(job.input_fingerprint, currency) is True
        and receipt.get('compiler_version') == COMPILER_VERSION
        and len(bindings) == len(source_hashes)
        and {b.get('policy_id') for b in bindings} == source_hashes.keys()
        and all(b.get('source_hash') == source_hashes[b['policy_id']]
            and b.get('checked_hash') == checked_hashes[b['policy_id']]
            and b.get('safety_selector_currency') == (safety_selectors or {}).get(b['policy_id'])
            and not b.get('temporary_change') for b in bindings))


def inconsistent_check(result):
    """A damaged proof is a contradiction, never an ordinary unresolved comparison."""
    checks = result.get('checks')
    if not isinstance(checks, dict) or set(checks) != {'baseline', 'proposed'}:
        return True
    if any(not isinstance(phase, dict) or not isinstance(phase.get('status'), str)
           or phase.get('solver_status') is not None and not isinstance(phase['solver_status'], str)
           for phase in checks.values()):
        return True
    effect = result.get('effect', {'status': 'unresolved'})
    if not isinstance(effect, dict) or not isinstance(effect.get('status'), str):
        return True
    from packages.domain.feasibility import check_outcome
    baseline, proposed = checks['baseline'], checks['proposed']
    allowed = {'candidate_feasible': ('FEASIBLE', 'OPTIMAL'), 'requirements_conflict': ('INFEASIBLE',),
               'unknown_time_limit': ('UNKNOWN',)}
    for phase in (baseline, proposed):
        if phase['status'] in allowed and phase.get('solver_status') not in allowed[phase['status']]:
            # Incomplete old comparisons need not contain a solver receipt. Never allow a contrary literal.
            if (phase.get('solver_status') is not None or result.get('comparison_complete') is not False
                    or result.get('full_feasibility_established') is not False):
                return True
    # The writer can still compare saved assignments for a fact-only check.
    # A rule comparison requires two conclusive search phases.
    bindings = result.get('bindings')
    facts_only = isinstance(bindings, list) and bindings and all(
        isinstance(row, dict) and 'fact_id' in row for row in bindings)
    if not facts_only and result.get('comparison_complete') is True:
        if result.get('saved_assignments_compared') is not True:
            return True
        for phase in checks.values():
            count = phase.get('candidate_evidence_count')
            if (phase['status'] not in ('candidate_feasible', 'requirements_conflict')
                    or not isinstance(phase.get('diagnostics'), list)
                    or phase['status'] == 'requirements_conflict' and not phase['diagnostics']
                    or type(count) is not int or count < 0):
                return True
        if baseline['candidate_evidence_count'] != proposed['candidate_evidence_count']:
            return True
    conflict = baseline['status'] == 'requirements_conflict'
    feasible = proposed['status'] == 'candidate_feasible'
    introduced = baseline['status'] == 'candidate_feasible' and proposed['status'] == 'requirements_conflict'
    if (result.get('status') != check_outcome(proposed['status'])
            or result.get('pre_existing_conflict') is not conflict
            or result.get('full_feasibility_established') is not feasible
            or result.get('conflict_resolved') is not (conflict and feasible)
            or result.get('newly_introduced_contradiction') is not introduced):
        return True
    if 'repair_evidence' in result:
        return repair_evidence(result) is None
    return conflict and (feasible or proposed['status'] == 'unknown_time_limit') and (
        result.get('comparison_complete') is not False or result.get('no_new_problems') is not False)


def checked_comparison(result):
    """Observed assignments alone cannot establish a complete rule comparison."""
    from packages.domain.feasibility import repair_evidence_required

    repair = repair_evidence(result)
    # An unproven repair is incomplete, so only non-safety changes can acknowledge it.
    complete = result.get('comparison_complete') is True and (
        repair is not None or not repair_evidence_required(result.get('checks', {})))
    effect = result.get('effect') or {'status': 'unresolved'}
    if repair:
        effect = {**effect, 'summary': 'Previous rules proved infeasible; the repair found a valid rota and preserved safety.'}
    elif not complete:
        timed_out = any(check.get('status') == 'unknown_time_limit' for check in result.get('checks', {}).values())
        effect = {**effect, 'status': 'unresolved',
                  'summary': ('Time limit reached; the effect comparison is incomplete.' if timed_out else
                              'Effect comparison incomplete; full findings, candidate and quota evidence was not established.')}
    return complete, effect, repair


def no_new_problems(result):
    return (result.get('comparison_complete') is True and result.get('no_new_problems') is True
            and result.get('new_or_worse_findings') == [])


def valid_repair_validation(validation):
    if not isinstance(validation, dict) or not isinstance(validation.get('findings'), list):
        return False
    quota = validation.get('quota_report')
    if 'quota_report' in validation and (not isinstance(quota, dict) or quota.get('complete') is not True):
        return False
    try:
        return all(isinstance(row, dict) and row.get('severity') == 'warning'
                   for row in finding_observations({'findings': validation['findings']}))
    except (AttributeError, TypeError, RecursionError):
        return False


def repair_evidence(result):
    from packages.domain.feasibility import INFEASIBLE_BASELINE_REPAIR

    evidence = result.get('repair_evidence') or {}
    checks = result.get('checks')
    if not isinstance(evidence, dict) or not evidence or not isinstance(checks, dict):
        return None
    baseline, proposed = (checks.get(phase) for phase in ('baseline', 'proposed'))
    if not all(isinstance(part, dict) for part in (baseline, proposed, result.get('effect'))):
        return None
    proposed_status = proposed.get('solver_status')
    validation = proposed.get('validation') or {}
    if (valid_repair_validation(validation) and result.get('status') == 'feasible'
            and result.get('pre_existing_conflict') is True and result.get('conflict_resolved') is True
            and baseline.get('status') == 'requirements_conflict' and baseline.get('solver_status') == 'INFEASIBLE'
            and proposed.get('status') == 'candidate_feasible' and proposed_status in ('FEASIBLE', 'OPTIMAL')
            and result.get('full_feasibility_established') is True and no_new_problems(result)
            and (result.get('effect') or {}).get('status') == 'ready'
            and validation.get('valid') is True and type(validation.get('error_count')) is int
            and validation['error_count'] == 0
            and not proposed.get('conflict') and not proposed.get('diagnostics') and not proposed.get('fixed_breaches')
            and result.get('newly_introduced_contradiction') is False and result.get('protected_assignment_conflicts') == []
            and evidence == {'kind': INFEASIBLE_BASELINE_REPAIR, 'safety': 'preserved',
                             'baseline_solver_status': 'INFEASIBLE', 'proposed_solver_status': proposed_status}):
        return evidence
    return None


def confirmed_receipt_revisions(hint, projection, expected):
    """Only compare revisions in the same verified baseline, policy, event and context scope."""
    from apps.api.snapshots import currency_match

    if not isinstance(hint, dict) or not currency_match(hint, projection):
        return None
    baseline = hint.get('baseline')
    if not (isinstance(baseline, list) and len(baseline) == 2
            and (baseline == [None, None] or all(isinstance(value, str) and value for value in baseline))):
        return None
    fields = ('input_revision', 'availability_revision', 'content_revision')
    if not all(type(source.get(key)) is int and 0 <= source[key] <= expected[key]
               for source in (hint, projection) for key in fields):
        return None
    revisions = {key: hint[key] for key in fields}
    # The workspace writer determines the applicable fields, including the draft policy basis.
    # A missing field or an unrecognised extension cannot establish a different set of inputs.
    return revisions if currency_match(hint, {**expected, **revisions}) else None


def repair_bindings(rows, *, allow_empty=False):
    """Canonicalise only complete identities written by the feasibility request."""
    required = {'policy_id', 'revision', 'source_hash', 'checked_hash', 'temporary_change'}
    allowed = required | {'fact_id', 'safety_selector_currency'}
    if not isinstance(rows, list) or not rows and not allow_empty:
        return None
    by_id = {}
    for row in rows:
        if not isinstance(row, dict) or not required <= row.keys() <= allowed:
            return None
        ident = row['policy_id']
        if (not isinstance(ident, str) or not ident.strip() or ident in by_id
                or row.get('fact_id', ident) != ident or type(row['revision']) is not int or row['revision'] < 1
                or type(row['temporary_change']) is not bool or 'fact_id' in row and row['temporary_change']):
            return None
        for key in ('source_hash', 'checked_hash', 'safety_selector_currency'):
            if key in row and not (isinstance(row[key], str) and len(row[key]) == 64
                                   and all(c in '0123456789abcdef' for c in row[key])):
                return None
        by_id[ident] = row
    return by_id


def comparison_columns(db, source, joins, *, path=()):
    """Read only the claims used to decide a repair, excluding both phases' candidate pools."""
    from .job_reads import json_fields
    claims = json_fields(db, source, (
        'compiler_version', 'input_fingerprint', 'bindings', 'status', 'repair_evidence', 'checks',
        'pre_existing_conflict', 'conflict_resolved', 'full_feasibility_established', 'comparison_complete',
        'newly_introduced_contradiction', 'no_new_problems', 'new_or_worse_findings', 'protected_assignment_conflicts',
        'saved_assignments_compared', 'effect'), joins, path=path)
    phases = json_fields(db, claims.pop('checks'), ('baseline', 'proposed'), joins)
    for phase, value in phases.items():
        keys = ['status', 'solver_status']
        if phase == 'proposed':
            keys.extend(('validation', 'diagnostics', 'conflict', 'fixed_breaches'))
        fields = json_fields(db, value, keys, joins)
        if phase == 'proposed':
            validation = json_fields(db, fields.pop('validation'), ('valid', 'error_count', 'quota_report', 'findings'), joins)
            claims.update(validation)
            # Diagnostic rows in a summary omit candidates. Only absence can support a repair.
            for key in ('diagnostics', 'conflict', 'fixed_breaches'):
                claims[key] = func.coalesce(cast(fields.pop(key), Text), 'null').not_in(('null', '[]', '{}'))
        claims.update({phase + '_' + key: field for key, field in fields.items()})
    return claims


def disputed_receipts(db, jobs, hints):
    """Compare both directions of a conflict in one batch, including the chosen attempts."""
    from .job_reads import json_fields
    selected = {}
    for job in jobs:
        result = check_result(job)
        if job.status == 'succeeded' and result and job.workspace_id in hints:
            selected.setdefault((job.department_id, job.workspace_id, job.input_fingerprint), []).append(job)
    if not selected:
        return set()
    # These are scalar, table-valued JSON projections. ORM result adaptation can
    # confuse the same field name from separate PostgreSQL lateral records.
    J, staged = m.Job.__table__.c, m.JobFeasibilityResult.__table__.c
    ids = {job.id for group in selected.values() for job in group}
    scope = (J.department_id, J.workspace_id, J.input_fingerprint)
    joins = []
    source = case((staged.job_id.is_not(None), staged.payload), else_=J.result)
    raw = comparison_columns(db, source, joins)
    summary = comparison_columns(db, J.result_summary, joins, path=('result',))
    frozen = json_fields(db, J.input_snapshot, ('bindings', 'currency_hint', 'compiler_version', 'fingerprint'), joins)
    indexed = J.read_metadata['input_snapshot']
    same = and_(*(cast(raw[key], Text).is_not_distinct_from(cast(value, Text)) for key, value in summary.items()))
    # Collapse duplicate peers in storage. Only selected jobs need individual identities.
    fields = {'frozen': frozen['bindings'], 'indexed': indexed['bindings'], 'saved': summary['bindings'],
              'actual': raw['bindings'], 'compiler': raw['compiler_version'], 'frozen_compiler': frozen['compiler_version'],
              'saved_compiler': summary['compiler_version'], 'fingerprint': raw['input_fingerprint'],
              'frozen_fingerprint': frozen['fingerprint'],
              'hint': frozen['currency_hint'], 'projected_hint': indexed['currency_hint'],
              'baseline': summary['baseline_status'], 'proposed': summary['proposed_status']}
    proof = func.nullif(cast(summary['repair_evidence'], Text), 'null')
    proof_keys = ('status', 'pre_existing_conflict', 'conflict_resolved', 'full_feasibility_established',
                  'newly_introduced_contradiction', 'comparison_complete', 'no_new_problems', 'effect',
                  'baseline_solver_status', 'proposed_solver_status', 'valid', 'error_count', 'findings',
                  'quota_report', 'new_or_worse_findings', 'protected_assignment_conflicts')
    sensitive = or_(*(cast(claim[key], Text) == '"requirements_conflict"' for claim in (raw, summary)
                      for key in ('baseline_status', 'proposed_status')),
                    *(claim['repair_evidence'].is_not(None) for claim in (raw, summary)))
    disqualified = or_(summary['conflict'], summary['diagnostics'], summary['fixed_breaches'])
    selected_id = case((J.id.in_(ids), J.id)).label('selected_id')
    rows = select(*scope, selected_id, same.label('matches'), sensitive.label('sensitive'),
                  proof.label('proof'), disqualified.label('disqualified'),
                  *(case((proof.is_not(None), cast(summary[key], Text))).label(key) for key in proof_keys),
                  *(cast(field, Text).label(name) for name, field in fields.items())).select_from(m.Job.__table__).outerjoin(
                      m.JobFeasibilityResult.__table__, and_(staged.job_id == J.id, staged.attempt == J.attempts))
    for record in joins:
        rows = rows.join(record, true())
    rows = rows.where(tuple_(*scope).in_(list(selected)), J.kind == 'feasibility', J.status == 'succeeded')
    rows = rows.distinct().order_by(selected_id.desc().nulls_last())

    def decoded(value):
        return json.loads(value) if value is not None else None

    def revisions(row):
        return confirmed_receipt_revisions(decoded(row.hint), decoded(row.projected_hint), hints[row.workspace_id])

    # Retain just the selected attempts. Contradictions can occur anywhere in
    # the remaining stream, including after many distinct historical revisions.
    stream = db.execute(rows.execution_options(yield_per=32))
    chosen = list(islice(stream, len(ids)))
    verified = {row.selected_id: revisions(row) for row in chosen if row.selected_id is not None}
    blocked = ids - verified.keys()
    for row in chain(chosen, stream):
        scope_key = (row.department_id, row.workspace_id, row.input_fingerprint)
        ident, matches, relevant, proof = row.selected_id, row.matches, row.sensitive, row.proof
        frozen_rows, index_rows, saved = decoded(row.frozen), decoded(row.indexed), decoded(row.saved)
        baseline, proposed = decoded(row.baseline), decoded(row.proposed)
        if proof is not None:
            claim = {key: decoded(row._mapping[key]) for key in proof_keys}
            validation = {key: claim.pop(key) for key in ('valid', 'error_count', 'findings', 'quota_report')}
            if validation['quota_report'] is None:
                del validation['quota_report']
            claim['repair_evidence'] = json.loads(proof)
            claim['checks'] = {
                'baseline': {'status': baseline, 'solver_status': claim.pop('baseline_solver_status')},
                'proposed': {'status': proposed, 'solver_status': claim.pop('proposed_solver_status'),
                             'validation': validation}}
            matches = matches and not row.disqualified and repair_evidence(claim) is not None
        # Only a corroborated identity can exclude a peer. An empty or old
        # projection alone says nothing about the current staged attempt.
        identity = repair_bindings(decoded(row.actual), allow_empty=True)
        compiler = decoded(row.compiler)
        bound = (identity is not None and repair_bindings(frozen_rows, allow_empty=True) == identity
                 and repair_bindings(saved, allow_empty=True) == identity
                 and isinstance(compiler, str) and compiler and compiler == decoded(row.frozen_compiler)
                 and compiler == decoded(row.saved_compiler)
                 and decoded(row.fingerprint) == decoded(row.frozen_fingerprint) == row.input_fingerprint)
        indexed_identity = repair_bindings(index_rows, allow_empty=True)
        peer = revisions(row)
        for job in selected[scope_key]:
            if job.id in blocked:
                continue
            result = check_result(job)
            bindings = repair_bindings(result.get('bindings'), allow_empty=True)
            if ident == job.id:
                retained = job.read_metadata.get('input_snapshot') if isinstance(job.read_metadata, dict) else None
                if (not bound or not matches or bindings is None or identity != bindings
                        or isinstance(retained, dict) and indexed_identity != identity
                        or result.get('input_fingerprint') != row.input_fingerprint):
                    blocked.add(job.id)
                continue
            if peer is not None and verified[job.id] is not None and peer != verified[job.id]:
                continue
            checks = result.get('checks')
            before = checks.get('baseline') if isinstance(checks, dict) else None
            after = checks.get('proposed') if isinstance(checks, dict) else None
            if not isinstance(before, dict) or not isinstance(after, dict):
                blocked.add(job.id)
                continue
            if not (relevant or 'repair_evidence' in result or before.get('status') == 'requirements_conflict'):
                continue
            if not bound or indexed_identity != identity:
                blocked.add(job.id)
            elif compiler == COMPILER_VERSION and bindings and identity == bindings:
                contrary = any('requirements_conflict' in (left, right) and 'candidate_feasible' in (left, right)
                               for left, right in ((before.get('status'), baseline), (after.get('status'), proposed)))
                if contrary or not matches or proof is not None and 'repair_evidence' not in result:
                    blocked.add(job.id)
    return blocked


def predecessor_rows(db, actor, policies, *, replaces_ids=()):
    ids = set(replaces_ids) | {ident for p in policies
        for ident in [*(p.definition.get('merged_ids') or []), p.definition.get('replaces_id')] if ident}
    return list(db.scalars(select(m.Policy).where(m.Policy.department_id == actor.department_id, m.Policy.id.in_(ids)))) if ids else []


def touches_safety_rules(db, actor, policies, *, predecessors=None, replaces_ids=()):
    if any(s.safety_rule(p.definition) for p in policies):
        return True
    if predecessors is None:
        predecessors = predecessor_rows(db, actor, policies, replaces_ids=replaces_ids)
    if any(p.status == 'active' and s.safety_rule(p.definition) for p in predecessors):
        return True
    entries = {p.definition['calendar_entry_id'] for p in policies if p.definition.get('calendar_entry_id')}
    if not entries:
        return False
    from .policies import policies_with_status
    return any(p.definition.get('calendar_entry_id') in entries and s.safety_rule(p.definition)
               for p in policies_with_status(db, actor, 'active'))


# Ending or extending a retained line changes these always-mandatory, never-outranked kinds only on the dates between
# its old and new end; every other kind (quotas, goals, weekly/run counts, duty pairs, preferences) keeps both full spans.
NARROWED_KINDS = frozenset({'restriction', 'minimum_cover', 'maximum_participants', 'team_lead_requirement',
                            'supervision_limit', CAP, REST})
# Earlier rotas a changed day can still reach: a duty overlapping it starts up to two local days before, a duty run
# (cap or rest) spans up to DUTY_RUN_MAX_DAYS earlier days, and a weekly spread bucket six.
NARROWED_BEFORE = timedelta(days=DUTY_RUN_MAX_DAYS + ceil(MAX_DUTY_DURATION_MINUTES / (24 * 60)))
# Later rotas: the longest rest after a run ending on the last changed day, which also covers a weekly spread bucket.
NARROWED_AFTER = timedelta(days=rest_tail_days(DUTY_RUN_MAX_REST_HOURS))


def _clamped(p, first, last):
    """A line's (first, last) inside its policy row's dates, or None when it never applies there."""
    first = max(p.starts_on, date.fromisoformat(str(first)) if first else p.starts_on)
    last = min([d for d in (p.ends_on, date.fromisoformat(str(last)) if last else None) if d is not None], default=None)
    return (first, last) if last is None or first < last else None


def _ended_span(rule, before, after, previous, policy):
    """The dates on which only one of two versions of a retained line applies, when they differ only in `ends_on`;
    None when the line must keep both full spans (another field, a kind outside NARROWED_KINDS, a bound source, or a
    version that never applies)."""
    if ({**before, 'ends_on': None} != {**after, 'ends_on': None} or after.get('source_bindings')
            or after.get('source_default') or not set(_kinds(rule, after)) <= NARROWED_KINDS):
        return None
    old, new = _clamped(previous, *when(rule, before)), _clamped(policy, *when(rule, after))
    if old is None or new is None:
        return None
    if old == new:
        return ()  # Both ends fall beyond the policy's own end.
    lo = min(d for d in (old[1], new[1]) if d is not None)
    hi = None if None in (old[1], new[1]) else max(old[1], new[1])
    return lo - NARROWED_BEFORE, hi and hi + NARROWED_AFTER


def _only_person(line, comparable):
    people = (named_people(line) if comparable and unconditional_people(line)
              and not line.get('source_bindings') and not line.get('source_default') else [])
    return people[0] if len(people) == 1 else None


def changed_periods(db, actor, policies, *, skipped_people=None, predecessors=None):
    if predecessors is None:
        predecessors = predecessor_rows(db, actor, policies)
    by_id = {p.id: p for p in predecessors}
    periods = []
    person_spans = []
    for policy in policies:
        previous = [by_id[ident] for ident in dict.fromkeys([*(policy.definition.get('merged_ids') or []), policy.definition.get('replaces_id')])
                    if ident in by_id]
        rows = [*previous, policy]
        # Historical sparse definitions and current default-filled proposals mean the same thing.
        definitions = [s.PolicyDefinition.model_validate(p.definition, context={'historical': True}).model_dump(mode='json') for p in rows]
        rules = [definition['rule'] for definition in definitions]
        catalogue = all(rule['kind'] == 'catalogue' for rule in rules)
        metadata = {'rule', 'merged_ids', 'replaces_id', 'seeded_line_ids', 'legacy_lead_conversion'}
        comparable = catalogue and len(previous) == 1 and all(
            {k: v for k, v in definition.items() if k not in metadata} ==
            {k: v for k, v in definitions[-1].items() if k not in metadata}
            and {k: v for k, v in rule.items() if k != 'lines'} ==
            {k: v for k, v in rules[-1].items() if k != 'lines'}
            and (p.starts_on, p.ends_on, p.active) == (policy.starts_on, policy.ends_on, policy.active)
            for p, definition, rule in zip(previous, definitions, rules))
        changed = None
        narrowed = {}
        if comparable:
            before, after = ({line['id']: s.RuleLine.model_validate(line).model_dump(mode='json') for line in rule.get('lines') or []}
                             for rule in (rules[0], rules[-1]))
            changed = {ident for ident in before.keys() | after.keys() if before.get(ident) != after.get(ident)}
            for ident in sorted(changed & before.keys() & after.keys()):
                span = _ended_span(rules[-1], before[ident], after[ident], previous[0], policy)
                if span is not None:
                    narrowed[ident] = span
                    if span:
                        periods.append((*span, policy.definition.get('workspace_id')))
                        person_spans.append((_only_person(after[ident], comparable), span[0]))
        for p in rows:
            rule = p.definition['rule']
            spans = [(line, when(rule, line)) for line in rule.get('lines') or []
                     if changed is None or line['id'] in changed and line['id'] not in narrowed] if catalogue else [(None, (None, None))]
            for line, (first, last) in spans:
                if clamped := _clamped(p, first, last):
                    first, last = clamped
                    if last is not None and (rule['kind'] == REST or rule.get('id') == REST):
                        hours = (line.get('numbers', {}).get('min', {}).get('value') if line else rule.get('hours'))
                        if hours:
                            last += timedelta(days=rest_tail_days(hours))
                    periods.append((first, last, p.definition.get('workspace_id')))
                    person_spans.append((_only_person(line, comparable), first))
    if person_spans and all(pid for pid, _ in person_spans):
        from packages.domain.time import local_midnight
        from packages.domain.validation import valid_dates
        people = {pid for pid, _ in person_spans}
        M = m.Membership
        ends = {pid: last for pid, count, dated, last in db.execute(select(
            M.person_id, func.count(), func.count(M.ends_on), func.max(M.ends_on)).where(
                M.department_id == actor.department_id, M.person_id.in_(people)).group_by(M.person_id)) if count == dated}
        department = db.get(m.Department, actor.department_id)
        zone = db.get(m.Organisation, department.organisation_id).timezone
        # A positive duty interval reuses the solver's membership end boundary, including its exclusive last day.
        starts = [(pid, local_midnight(first, zone)) for pid, first in person_spans]
        if all(pid in ends and not valid_dates({'ends_on': str(ends[pid])}, at,
                   at + timedelta(microseconds=1), zone) for pid, at in starts):
            # Saved placements can still carry rule findings after membership ends; keep those checks.
            A, S, W = m.Assignment, m.Shift, m.Workspace
            last = None if any(last is None for _, last, _ in periods) else max(last for _, last, _ in periods)
            placed = db.scalar(select(A.id).join(S, S.id == A.shift_id).join(W, W.id == S.workspace_id).where(
                W.department_id == actor.department_id, A.person_id.in_(people), A.end > min(at for _, at in starts),
                *([A.start < local_midnight(last, zone)] if last else [])).limit(1))
            if placed is None:
                if skipped_people is not None:
                    skipped_people.update(ends)
                return []
    return sorted(set(periods), key=lambda span: (span[0], span[1] or date.max, span[2] or ''))


def affected_workspaces(db, actor, policies, *, periods=None):
    periods = changed_periods(db, actor, policies) if periods is None else periods
    if not periods:
        return []
    W = m.Workspace
    # One date envelope in SQL (a rule may have ~1,000 dated lines: an OR per line exceeds SQLite's expression depth
    # and bloats the statement); each rota is then kept only when a changed period overlaps it.
    first = min(p[0] for p in periods)
    last = None if any(p[1] is None for p in periods) else max(p[1] for p in periods)
    scoped_ids = {p[2] for p in periods}
    rows = [w for w in db.scalars(select(W).where(shared_clause(), W.department_id == actor.department_id,
        W.status.in_(('draft', 'submitted', 'approved')), W.archived_at.is_(None), W.ends_on > first,
        *([W.starts_on < last] if last else []), *([] if None in scoped_ids else [W.id.in_(scoped_ids)])).order_by(W.starts_on, W.id))
        if any(w.ends_on > a and (b is None or w.starts_on < b) and (ws is None or w.id == ws) for a, b, ws in periods)]
    rows = reachable_workspaces(db, actor, policies, rows)
    require(len(rows) <= 100, 'IMPACT_LIMIT', 'Too many affected current rotas for an interactive review', 409)
    return rows


def reachable_workspaces(db, actor, policies, workspaces):
    """Prune only proven disjoint duty scopes; zero-count quotas and unknown contexts remain reviewable."""
    if not workspaces:
        return []
    def policy_record(policy):
        # Contextual fact checks use a lightweight policy adapter rather than an ORM row.
        if isinstance(policy, m.Policy):
            return record(policy)
        if isinstance(policy, dict):
            return json_value(policy)
        return json_value(vars(policy))
    sources = [*predecessor_rows(db, actor, policies), *policies]
    if any(line.get('source_bindings') for policy in sources
           for line in policy.definition['rule'].get('lines') or []):
        return workspaces  # Bound catalogue sources require the complete scheduling context.
    # The public helper is also used by bounded impact tests with a department-only
    # actor adapter.  Resolve organisation through the department, which is the
    # authoritative visibility boundary for this query.
    department = db.get(m.Department, actor.department_id)
    organisation = db.get(m.Organisation, department.organisation_id)
    from apps.api.snapshots import tag_data
    from packages.domain.conditions import active_rules, with_tags
    from packages.domain.validation import session_matches, session_scope
    context = {'organisation': record(organisation),
        'tags': tag_data(db, [actor.department_id]),
        'locations': {row.id: record(row) for row in db.scalars(select(m.Location).where(
            m.Location.department_id == actor.department_id))},
        'policies': [{**policy_record(p), 'status': 'active', 'active': True}
                     for p in sources]}
    copies = active_rules(with_tags(context), overrides=False)
    # Period counts and goals can introduce obligations even without a matching duty.
    if not copies or any(p['kind'] not in {'restriction', 'minimum_cover', 'maximum_participants'} for p in copies):
        return workspaces
    # Dated catalogue lines share the same duty scope.  Keep one copy per
    # session projection so a thousand-line rule remains linear in line count.
    scopes = list({json.dumps(session_scope(p['definition']['scope']), sort_keys=True):
                   session_scope(p['definition']['scope']) for p in copies}.values())
    from packages.domain.conditions import has_session_lines, scope_tree
    if any(has_session_lines(scope_tree(scope), {'date', 'date_set_ids', 'usual_assignee_ids'}) for scope in scopes):
        return workspaces  # These selectors need recurrence/date-set context; keep their review conservative.
    S, SS = m.Shift, m.ShiftService
    shifts = {}
    for wid, sid, typ, location, service in db.execute(select(S.workspace_id, S.id, S.assignment_type_id,
            S.location_id, SS.service_id).outerjoin(SS, SS.shift_id == S.id).where(
            S.workspace_id.in_([w.id for w in workspaces]))):
        row = shifts.setdefault(wid, {}).setdefault(sid, {'id': sid, 'assignment_type_id': typ,
            'location_id': location, 'service_ids': []})
        if service:
            row['service_ids'].append(service)
    return [w for w in workspaces if w.id not in shifts or any(
        session_matches(context, scope, shift) for scope in scopes for shift in shifts[w.id].values())]


def effects_allow_decision(effects):
    return all(e['status'] not in {'queued', 'running'} and not e['activation_blocker'] for e in effects)


def review(db, actor, policy_id, *, decision=None):
    require_role(actor, 'coordinator', 'approver')
    policy = scoped(db, m.Policy, policy_id, actor)
    require(policy.status in {'active', 'proposed'}, 'WORKFLOW_STATE', 'Review an active or proposed rule', 409)
    if decision is not None:
        require(policy.status == 'proposed', 'WORKFLOW_STATE', 'Only a proposed policy can be activated', 409)
    from .policies import activation_weakens_safety, deferred_activation_retirements, independent_policy_approver
    replaces_ids = decision.replaces_ids if decision is not None else ()
    predecessors = predecessor_rows(db, actor, [policy], replaces_ids=replaces_ids)
    weakens = policy.status == 'proposed' and activation_weakens_safety(db, actor, policy, replaces_ids, predecessors=predecessors)
    protection = {'policy_id': policy.id}
    if decision is not None:
        waiting = sorted(deferred_activation_retirements(db, actor, policy, replaces_ids, predecessors=predecessors))
        return {**protection, 'weakens_safety': weakens, **({'pending_retirement_ids': waiting} if waiting else {})}
    if weakens:
        protection['weakens_safety'] = True
    safety = touches_safety_rules(db, actor, [policy], predecessors=predecessors)
    skipped_people = {}
    periods = changed_periods(db, actor, [policy], skipped_people=skipped_people, predecessors=predecessors)
    workspaces = affected_workspaces(db, actor, [policy], periods=periods)
    from apps.api.snapshots import cheap_fingerprints, currency_hint, currency_match, snapshot_hash
    source_hash, checked_hash = snapshot_hash(record(policy)), snapshot_hash({**record(policy), 'status': 'active'})
    frozen = m.Job.read_metadata['input_snapshot']
    from .generation_resume import generation_boolean

    def matches(source, root):
        first = source['bindings'][0]
        return and_(first['policy_id'].as_string() == policy.id,
                    first['source_hash'].as_string() == source_hash,
                    first['checked_hash'].as_string() == checked_hash,
                    generation_boolean(db, *root, 'bindings', 0, 'temporary_change') == 'false',
                    source['bindings'][1]['policy_id'].as_string().is_(None),
                    source['compiler_version'].as_string() == COMPILER_VERSION)

    # Either projection can identify the check for scrutiny. Neither alone
    # can establish a repair, even when the other projection has been damaged.
    candidate = [m.Job.department_id == actor.department_id, m.Job.kind == 'feasibility',
        m.Job.workspace_id.in_([workspace.id for workspace in workspaces]),
        or_(matches(frozen, (m.Job.read_metadata, 'input_snapshot')),
            matches(m.Job.result_summary['result'], (m.Job.result_summary, 'result')))]
    safety_selectors = {}
    from apps.api.workspace_baselines import binds_on_todays_lists
    if binds_on_todays_lists(policy.definition):
        from apps.api.workspace_baselines import safety_selector_currency
        selector_currency = safety_selector_currency(db, actor)
        safety_selectors[policy.id] = selector_currency
        candidate.append(or_(frozen['bindings'][0]['safety_selector_currency'].as_string() == selector_currency,
            m.Job.result_summary['result']['bindings'][0]['safety_selector_currency'].as_string() == selector_currency))
    # Read the latest matching job and just its baseline manifest, leaving both large job columns deferred.
    jobs, checks = {}, {}
    if workspaces:
        latest = select(m.Job.id, func.row_number().over(partition_by=m.Job.workspace_id,
            order_by=(m.Job.created_at.desc(), m.Job.seq.desc())).label('position')).where(*candidate).subquery()
        for job, manifest in db.execute(select(m.Job, m.Job.input_snapshot['baseline']['input_manifest'])
                .options(*CHECK_RECEIPT).join(latest, latest.c.id == m.Job.id).where(latest.c.position == 1)):
            jobs[job.workspace_id] = job
            checks[job.workspace_id] = {'input_manifest': manifest}
    currencies = cheap_fingerprints(db, workspaces, checks=checks, feasibility=True)
    # Recurring blocking events can change the check inputs at midnight without a revision write.
    hints = {workspace.id: currency_hint(db, workspace) for workspace in workspaces if workspace.id in currencies}

    def current_hint(workspace_id, recorded):
        expected = hints.get(workspace_id)
        return (expected is not None and isinstance(recorded, dict)
            and recorded.get('input_manifest_format') == expected['input_manifest_format']
            and currency_match({'event_local_date': recorded.get('event_local_date')},
                               {'event_local_date': expected.get('event_local_date')}))

    # A failed or unrelated later attempt cannot erase a proven contradiction for identical inputs.
    contradictions = set()
    if currencies:
        rows = db.execute(select(m.Job.workspace_id, m.Job.input_fingerprint, frozen['currency_hint']).where(
            *candidate, m.Job.status == 'succeeded',
            m.Job.result_summary['result']['compiler_version'].as_string() == COMPILER_VERSION,
            m.Job.result_summary['result']['newly_introduced_contradiction'].as_boolean().is_(True)))
        contradictions = {wid for wid, fingerprint, hint in rows
                          if input_current(fingerprint, currencies.get(wid)) and current_hint(wid, hint)}
    disputes = disputed_receipts(db, jobs.values(), hints)
    effects = []
    for workspace in workspaces:
        matching = jobs.get(workspace.id)
        result = check_result(matching) if matching else None
        broken = bool(matching and matching.status == 'succeeded' and result and inconsistent_check(result))
        disputed = broken or bool(matching and matching.id in disputes)
        if matching:
            metadata = matching.read_metadata.get('input_snapshot') if isinstance(matching.read_metadata, dict) else None
            metadata = metadata if isinstance(metadata, dict) else {}
            if (not current_hint(workspace.id, metadata.get('currency_hint'))
                    or not receipt_current(matching, result or metadata, currencies.get(workspace.id),
                                           {policy.id: source_hash}, {policy.id: checked_hash},
                                           safety_selectors=safety_selectors)):
                matching = None
        from .policies import context_check_blocker
        if broken:
            completed_result, complete, repair, blocker = {}, False, None, 'RULE_INTRODUCES_CONFLICT'
            effect = {'status': 'unresolved'}
        elif matching and matching.status == 'succeeded':
            completed_result = result or {}
            complete, effect, repair = checked_comparison(completed_result)
            blocker = context_check_blocker(completed_result)
        else:
            completed_result, complete, repair, blocker = {}, False, None, None
            effect = {'status': matching.status if matching else 'not_checked'}
        if workspace.id in contradictions or disputed:
            blocker = 'RULE_INTRODUCES_CONFLICT'
        if not blocker and safety and not complete:
            blocker = 'RULE_CHECK_UNRESOLVED'
        effects.append({'workspace_id': workspace.id, 'name': workspace.name, 'revision': workspace.revision,
            'starts_on': str(workspace.starts_on), 'ends_on': str(workspace.ends_on),
            'job_id': matching.id if matching else None, 'started_at': json_value(matching.started_at) if matching else None,
            'created_at': json_value(matching.created_at) if matching else None,
            'comparison_complete': complete,
            'activation_blocker': blocker, **effect, **({'repair_evidence': repair} if repair else {}),
            'new_or_worse_count': len(completed_result.get('new_or_worse_findings') or []) if complete else 0,
            'requires_acknowledgement': effect['status'] != 'ready' or not no_new_problems(completed_result),
            'summary': effect.get('summary') or 'Effect not established; an approver may decide with a recorded reason.'})
    relations, leaving = {}, {}
    if policy.kind == 'catalogue' and policy.status == 'proposed':
        from .rule_leavers import of_proposal
        leaving = {'leavers': of_proposal(db, actor, policy.definition, predecessors, policy.ends_on)}
    if policy.kind == 'catalogue':
        # Use the editor's dated population reach as well as its limit resolver;
        # an unrelated rank's line must not be described as binding this person.
        from .rule_catalogue import _check
        from packages.contracts.rule_catalogue import catalogue_entry
        rule = policy.definition['rule']
        relations = _check(db, actor, catalogue_entry(rule['id'], rule.get('catalogue_version', 1)),
            {**rule, 'balance_between_people': policy.definition.get('balance_between_people', True)},
            policy_ends_on=policy.ends_on).get('relations', {})
    summary = {}
    not_checked_count = sum(effect['status'] == 'not_checked' for effect in effects)
    # A policy with no retained check has historically returned no summary
    # (for example an uncertain ended-person span). Keep that response shape;
    # stale or legacy retained receipts get the explicit re-check prompt.
    if not_checked_count and jobs:
        summary.update({'not_checked_count': not_checked_count,
                        'summary': f'{not_checked_count} drafts not yet re-checked · Check now'})
    if skipped_people:
        if len(skipped_people) == 1:
            from .people import visible_person
            person_id, ends_on = next(iter(skipped_people.items()))
            person = visible_person(actor, record(person_access(db, actor, person_id)))
            reason = f"No check needed: {person['display_name']} left on {ends_on - timedelta(days=1)} and has no later placements."
        else:
            reason = f'No check needed: {len(skipped_people)} people left before these lines start and have no later placements.'
        summary.setdefault('summary', reason)
    may_approve = (not any(e.get('repair_evidence') for e in effects)
                   or independent_policy_approver(db, actor, policy))
    return {**protection, 'relations': relations, **leaving, **summary, 'effect': effects,
            'ready': all(e['status'] == 'ready' and not e['activation_blocker'] for e in effects),
            'can_decide': may_approve and effects_allow_decision(effects),
            'requires_acknowledgement': any(e['requires_acknowledgement'] for e in effects)}


def relax_seed(db, actor, policy_id, value):
    require_role(actor, 'coordinator')
    person_access(db, actor, value.person_id)
    policy = db.scalar(select(m.Policy).where(m.Policy.id == policy_id, m.Policy.department_id == actor.department_id))
    if policy is None:
        from . import scheduling_facts
        fact = db.scalar(scheduling_facts.scoped_query(db, actor).where(m.SchedulingFact.id == policy_id))
        if fact is not None:
            require(False, 'RULE_NOT_ADJUSTABLE',
                    "Personal scheduling facts cannot be adjusted per rota; propose a versioned change on the person's record instead.", 409)
        policy = scoped(db, m.Policy, policy_id, actor)
    require(policy.status == 'active' and policy.kind == 'catalogue', 'RULE_NOT_ADJUSTABLE',
            'Only active catalogue rule lines support scoped rota allowances; open the rule to propose a versioned change.', 409)
    line = next((line for line in policy.definition['rule']['lines'] if line['id'] == value.binding_line_id), None)
    require(line is not None, 'NOT_FOUND', 'Rule line not found', 404)
    from packages.domain.rule_map import weakens_safety
    selected = value.number or (next(iter(line['numbers'])) if len(line['numbers']) == 1 else None)
    require(selected is None or selected in line['numbers'], 'BINDING_LINE_REQUIRED',
            'Choose a number on this binding line', 409)
    require(not (weakens_safety(record(policy), {'mode': 'off', 'line_id': line['id'], 'number': selected})
                 if selected else s.safety_rule({**policy.definition, 'rule': {**policy.definition['rule'], 'lines': [line]}})),
            'SAFETY_EXCEPTION', 'Safety rules cannot be relaxed for a person', 422)
    workspace = scoped(db, m.Workspace, value.workspace_id, actor)
    require(workspace.status == 'draft' and workspace.archived_at is None, 'WORKFLOW_STATE', 'Only a current draft can be adjusted', 409)
    require(workspace.starts_on <= value.starts_on < value.ends_on <= workspace.ends_on,
            'RELAX_PERIOD', 'Choose the blocker period inside this rota', 422)
    data = domain_snapshot(db, workspace)
    validation = evaluate(data, _skip_rounds=True)
    no = policy.definition['rule']['lines'].index(line)
    blockers = [f for f in finding_observations(validation) if f.get('severity') == 'error' and
        f.get('rule_id') == policy.id and f.get('person_id') == value.person_id and
        ((f.get('detail') or {}).get('line') == no or (f.get('detail') or {}).get('line_id') == line['id'])]
    require(blockers, 'BINDING_LINE_REQUIRED', 'Choose the binding line of this person’s current blocker', 409)
    numbers = {key for finding in blockers for key in (finding.get('detail', {}).get('slot') or '').split('+')
               if key in line['numbers']}
    numbers = numbers or set(line['numbers'])
    number = value.number or (next(iter(numbers)) if len(numbers) == 1 else None)
    require(number in numbers, 'BINDING_LINE_REQUIRED', 'Choose the number of this binding blocker', 409)
    a, b = when(policy.definition['rule'], line)
    require((not a or str(a) <= str(value.starts_on)) and (not b or str(value.ends_on) <= str(b)),
            'RELAX_PERIOD', 'Choose dates within the binding line', 422)
    # What the line counts, as the rule's own page reads it: from the line itself, never from the week below.
    from packages.contracts.rule_catalogue import workload_fields
    rule = policy.definition['rule']
    lines = [{**deepcopy(row), **workload_fields(rule, row)} for row in rule['lines']]
    seed = {**lines[no], 'id': str(uuid4()), 'who': {'match': 'all', 'conditions': [
        {'field': 'person_ids', 'op': 'any', 'values': [value.person_id]}]},
        'starts_on': str(value.starts_on), 'ends_on': str(value.ends_on), 'source_bindings': {}, 'source_default': None}
    return {'catalogue_id': policy.definition['rule']['id'],
            'catalogue_version': policy.definition['rule'].get('catalogue_version', 1),
            'expected_policy_id': policy.id, 'expected_revision': policy.revision,
            'binding_line_id': line['id'], 'binding_line_no': no + 1, 'line': seed,
            'lines': [*lines, seed], 'scope': 'rota', 'needs_approval': False,
            'adjustment': {'policy_id': policy.id, 'line_id': line['id'], 'person_id': value.person_id,
                'starts_on': str(value.starts_on), 'ends_on': str(value.ends_on), 'mode': 'set',
                'number': number, 'amount': line['numbers'][number].get('value')},
            'permanent_change': {'needs_approval': True}}


def promote_adjustment_seed(db, actor, policy_id, value):
    """Prepare a catalogue proposal from one saved rota line adjustment without writing anything."""
    require_role(actor, 'coordinator', 'admin')
    workspace = scoped(db, m.Workspace, value.workspace_id, actor)
    require(workspace.status == 'draft' and workspace.archived_at is None,
            'WORKFLOW_STATE', 'Only a current draft can promote an adjustment', 409)
    policy = scoped(db, m.Policy, policy_id, actor)
    require(policy.status == 'active' and policy.kind == 'catalogue',
            'WORKFLOW_STATE', 'Choose an active catalogue rule', 409)
    adjustment = next((row for row in workspace.rule_adjustments or [] if row.get('id') == value.adjustment_id), None)
    require(adjustment is not None, 'NOT_FOUND', 'Rota adjustment not found', 404)
    require(adjustment.get('policy_id') == policy.id and adjustment.get('line_id')
            and adjustment.get('mode') == 'set' and adjustment.get('amount') is not None,
            'ADJUSTMENT_INVALID', 'Choose one catalogue line number adjustment', 409)
    require(adjustment.get('policy_revision') == policy.revision,
            'STALE_REVISION', 'The department rule changed; reload this rota before promoting the adjustment', 409)
    from packages.domain.rule_map import weakens_safety
    require(not weakens_safety(record(policy), adjustment),
            'SAFETY_EXCEPTION', 'A safety rule can only be promoted when the rota is stricter', 422)

    source_rule = policy.definition['rule']
    source_line = next((line for line in source_rule.get('lines') or []
                        if line['id'] == adjustment['line_id']), None)
    require(source_line is not None and adjustment.get('number') in source_line.get('numbers', {}),
            'NOT_FOUND', 'Rule line not found', 404)
    from .planning import adjusted_rule
    projected = adjusted_rule(record(policy), adjustment)
    adjusted_id = str(uuid5(NAMESPACE_URL, f"{source_line['id']}:{adjustment['id']}:adjusted"))
    projected_lines = [s.RuleLine.model_validate({key: item[key] for key in item if not key.startswith('_')}).model_dump(mode='json')
                       for item in projected['definition']['rule'].get('lines') or []]
    require(any(line.get('id') == adjusted_id for line in projected_lines),
            'ADJUSTMENT_INVALID', 'The rota adjustment no longer resolves to a proposal line', 409)

    from .rule_catalogue import _check
    from packages.contracts.rule_catalogue import catalogue_entry
    catalogue = catalogue_entry(source_rule['id'], source_rule.get('catalogue_version', 1))
    checked = _check(db, actor, catalogue, {
        'on': source_rule.get('on', True), 'settings': source_rule.get('settings') or {},
        'catalogue_version': source_rule.get('catalogue_version', 1), 'lines': projected_lines,
        'balance_between_people': policy.definition.get('balance_between_people', True)},
        policy_ends_on=policy.ends_on)
    require(not checked.get('issues') and not checked.get('duplicates'), 'RULE_CHECK_FAILED',
            'The adjusted line needs review before it can be proposed', 422,
            {'issues': checked.get('issues', []), 'duplicates': checked.get('duplicates', [])})
    lines = [s.RuleLine.model_validate(line).model_dump(mode='json') for line in checked.get('lines') or projected_lines]
    line = next((line for line in lines if line['id'] == adjusted_id), None)
    require(line is not None, 'ADJUSTMENT_INVALID', 'The rota adjustment no longer resolves to a proposal line', 409)
    return {'catalogue_id': source_rule['id'], 'expected_policy_id': policy.id,
            'expected_revision': policy.revision, 'line': line, 'lines': lines,
            'relation': checked.get('relations', {}).get(adjusted_id)}
