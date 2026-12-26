"""CP-SAT assignment translation.

Unsupported rules fail closed. Every proposal is checked by the canonical validator;
scoped proposals may retain unchanged outside-scope findings. New unexpected errors
are solver/validator disagreement, never a usable proposal.
"""
import copy
import time
import uuid
import zlib
from math import gcd, lcm
from fractions import Fraction
from collections import defaultdict, deque
from dataclasses import dataclass
from functools import cache
from datetime import date, timedelta
from itertools import chain
from zoneinfo import ZoneInfo

from ortools import __version__ as solver_version
from ortools.sat.python import cp_model

from .candidate_evidence import candidate_evidence, direct_coverage_shortages, focused_candidate_people
from . import leadership
from .handover import handover_issue, handovers
from .validation import (answers_for_rest, effective_type_definition, forbidden_transition_pairs, is_open_extra_cover, pair_scope,
                         staffing_peers, staffing_policy_key)
from .participation import presence_intervals
from .generation import (COVERAGE_CODES, allocation_index, allocation_overtime_allowed, duty_labels, assignment_fixed,
                         keep_assignment,
                         replacement_summary, citation_finding_key, coverage_findings, can_promote_usual_assignee,
                         companion_pairing_required, companion_selectors, recorded_pair_fixed,
                         lead_options, generation_protection, has_supervisor_preference, repair_minima)
from .time import DEFAULT_TIME_ZONE, aware, duration_hours, overlaps
from .conditions import (active_rules, counting_views, cover_trigger_ids, policy_rule_ids, reported_rule_id,
                         safety_scope_inputs, scope_matches_throughout)
from .validation import attached_to, evaluate, finding_observations, capabilities_for, categories_for, exception_for, named_people, policy_applies, applicable_restriction_intervals, scope_intervals, session_scope, within_dates, qualified_supervisor, lead_qualified, rule_coverage_people
from .validation import validate_session_setup, capabilities_during, index_person_rows, person_rows, workload_gap_blockers, staffing_credit, companion_population
from .validation import coverage_boundaries, coverage_boundary_inputs
from .validation import participation_for, trainee_intervals, is_trainee, supervision_commitments, trainee_cap, weekly_spread, supervision_opportunity, qualified
from .supervision_levelling import session_spread_groups, spread_gap
from .weekly_rounds import compile_rounds, matching_groups, rank_for, strict_rules
from .fairness import goal_applies, ranked_turns
from packages.contracts.schemas import safety_rule

from .solver_rules import COMPILER_VERSION, SUPPORTED_RULES, compatibility_issues, PLANNING_LIMITS, session_span_days
from .solver_control import SolverControl, Cancelled, TimeLimit, StopGraceExpired
from .solver_progress import precheck_issues
from .solver_provenance import policy_name
from .generation_scope import pooled_anchor, population_allows, protects_existing, scope_receipt, selected_session_ids
from .generation_outcome import DIAGNOSTIC_PROPOSAL_MESSAGE, safety_count_conflict
from .cp_sat_score import ScorePrecisionError
from .cp_sat_weekly_spread import add_weekly_spread
from .recurrence import inactive, with_series_state, series_placement_allowed, series_definition
from .rota_summary import issue_key
from .fill_priority import (FIRST_TRAINEE_STAGE_PREFIX, STAGE_ORDER, allocation_order_rules, allocation_week,
                            ranked_place_comparison, stage_label, trainee_place_ordinal)
from .rule_lines import protected_transition_conflicts, protected_transition_sides
from .staffing_combinations import union_requirements, membership_classes

CHECKPOINT_INTERVAL_SECONDS = 60
_PERMITTED_DIAGNOSTIC_DEFICITS = frozenset({
    'COVERAGE_GAP', 'CAPABILITY_GAP', 'DISTINCT_PERSON_GAP', 'SCOPED_COVERAGE_GAP', 'QUOTA_BELOW_MINIMUM', 'LEAD_GAP',
})
OBJECTIVE_BOUNDARY = 'Coverage first, then the score-weighted'
DIAGNOSTIC_BOUNDARY = 'Coverage first, then the number and total depth of mandatory minimum shortfalls, then the score-weighted'


def _coverage_floor_key(row):
    start, end = row.get('start'), row.get('end')
    if isinstance(start, str):
        start = aware(start)
    if isinstance(end, str):
        end = aware(end)
    return (*_coverage_base_key(row), start, end)


def _coverage_base_key(row):
    # Captured and current lead obligations can cite the same public rule and still have separate floors.
    sources = (row.get('detail') or {}).get('lead_sources', ())
    lead_source = row.get('_lead_source') or (sources[0] if sources else {})
    lead_key = tuple(lead_source.get(field) for field in ('policy_id', 'revision', 'line_id', 'line_index', 'slot',
                                                          'legacy_type_id', 'legacy_type_revision'))
    return row.get('shift_id'), row.get('code'), row.get('rule_id'), row.get('_scoped_cover_key'), lead_key


def _required_coverage_deficit(validation):
    """Measure only recorded coverage floors in the same seat-minutes as the objective."""
    floor_rows = {_coverage_floor_key(row): row for row in validation.get('_coverage_floor_rows', ())}
    rows_by_base = defaultdict(list)
    for row in floor_rows.values():
        rows_by_base[_coverage_base_key(row)].append(row)
    total = 0
    for finding in chain(finding_observations(validation), validation.get('_scoped_cover_gaps', ())):
        if finding['code'] == 'SCOPED_COVERAGE_GAP' and finding.get('severity') == 'warning':
            continue
        if not finding.get('start') or not finding.get('end'):
            continue
        detail = finding.get('detail') or {}
        if 'required' not in detail or 'available' not in detail:
            continue
        deficit = max(0, detail['required'] - detail['available'])
        if not deficit:
            continue
        finding_start, finding_end = aware(finding['start']), aware(finding['end'])
        for row in rows_by_base[_coverage_base_key(finding)]:
            row_start, row_end = row.get('start'), row.get('end')
            if row_start is None or row_end is None:
                minutes = (finding_end - finding_start) // timedelta(minutes=1)
            else:
                minutes = (min(finding_end, aware(row_end)) - max(finding_start, aware(row_start))) // timedelta(minutes=1)
            if minutes > 0:
                total += minutes * deficit * row.get('weight', 1)
    return total


def generate(snapshot, time_budget_seconds=None, workers=1, *, progress=None, cancelled=None, feasibility_only=False, diagnostic_proposal=False,
             deterministic=False, _on_model=None, _on_objectives=None,
             resume_state=None, checkpoint=None, search_control=None, close_search=None,
             _diagnostic_continuation=False, _candidate_evidence=None, _control=None, _recovering_checkpoint=False,
             _prepared_cache=None, release_memory=None):
    """`deterministic`: the budget is CP-SAT deterministic time (work units, about seconds on a reference machine) instead
    of wall-clock seconds, and the plateau stop is off, so a run gives the same schedule whatever else the machine is
    doing. For reproducible checks (tests, benchmarks); department runs keep the wall clock people wait on.
    `_on_model` is an internal structural-proof handoff: after validation, return without searching. It is not a
    generation option, and `model_ready` does not claim a feasible schedule.
    `_diagnostic_continuation`: live generation jobs reuse this preparation for a diagnostic proposal after a proof
    of infeasibility; direct solver and rule-proof callers retain strict results by default.
    `_prepared_cache`: a caller-owned dict that lets a later feasibility-only call with identical inputs reuse this
    call's prepared model. The caller scopes and clears it; it is never shared between tenants or rule sets.
    `release_memory`: called once the final check no longer needs the model, so its memory can go back to the system."""
    control = _control or SolverControl(progress, cancelled, search_control=search_control, close_search=close_search)
    if release_memory is not None:
        control.release_memory = release_memory
    control.context['diagnostic_proposal'] = diagnostic_proposal
    from packages.contracts.schemas import GenerationOptions, AUTO_SCHEDULE_LIMITS
    options = GenerationOptions.model_validate(snapshot.get('generation_options', {}))
    # The frozen run option is the policy owner.  The private flag remains an
    # escape hatch for existing proof callers and for a resumed "continue" run.
    _diagnostic_continuation = _diagnostic_continuation or options.on_conflict == 'continue_flagged'
    control.configure_stop_conditions(options, (snapshot.get('organisation') or {}).get('timezone', DEFAULT_TIME_ZONE))
    if time_budget_seconds is None:
        time_budget_seconds = options.search_minutes * 60
    if not 0 < time_budget_seconds <= AUTO_SCHEDULE_LIMITS['maximum_minutes'] * 60 or not 1 <= workers <= 8:
        raise ValueError('Search budget is outside the supported range or workers are outside 1-8')
    if diagnostic_proposal and feasibility_only:
        raise ValueError("A diagnostic proposal cannot certify feasibility")
    if _on_model is not None and not feasibility_only:
        raise ValueError('Model capture requires feasibility-only compilation')
    if _on_objectives is not None and feasibility_only:
        raise ValueError('Objective capture requires full compilation')
    from .generation_outcome import GENERATION_RUN_ERROR_RESULTS
    coupled = snapshot.get('planning_group_id') and snapshot.get('lookahead') == 'coupled' and not feasibility_only
    stop_message = result = final_checkpoint = None
    try:
        if coupled:
            from .group_generation import generate as group_generate, witness_progress
            def solve_joint(joint):
                report = control.progress
                control.progress = witness_progress(progress) or report
                try:
                    joint_result = generate(joint, time_budget_seconds, workers, cancelled=cancelled,
                        deterministic=deterministic, diagnostic_proposal=diagnostic_proposal,
                        _diagnostic_continuation=_diagnostic_continuation, _control=control)
                    return joint_result, control.validated_result
                finally:
                    control.progress = report
                    # A joint witness is not an applyable actual-only proposal.
                    control.validated_result = None
                    control.full_model_witness = False
                    control.flush_checkpoint_solution = None
            result = group_generate(snapshot, solve_joint, control=control)
        else:
            result, final_checkpoint = _generate(
                snapshot, time_budget_seconds, workers, control, options, feasibility_only, diagnostic_proposal,
                deterministic, _on_model, _on_objectives, resume_state, checkpoint, _diagnostic_continuation,
                _candidate_evidence, _recovering_checkpoint, _prepared_cache)
        if (not feasibility_only and '_minimum_repair_people' not in snapshot
                and '_group_witness_population' not in snapshot and snapshot.get('lookahead') != 'coupled'
                and result['status'] == 'candidate_with_gaps' and control.stop_reason in {'slice_limit', 'time_limit'}):
            def repair_cancelled():
                control.poll()
                return control.cancelled() or control.stopped or control.clock_stop_due()
            # It has its own allowance after the search time: named in the timings, never counted as search.
            result = repair_minima(snapshot, result, time_budget_seconds, cancelled=repair_cancelled, deterministic=deterministic,
                                   on_start=lambda: control.phase('minimum_repair'))
            if result.get('minimum_repair'):
                control.validated_result = result
        if result['status'] == 'requirements_conflict' and not feasibility_only and 'summary' not in result and not coupled:
            control.phase('summary')
            control.stage('summarizing')
            from .solver_summary import summarise
            current = canonical_order(copy.deepcopy(snapshot))
            current['_check_budget'] = control.check
            current['generation_options'] = options.model_dump(mode='json')
            selected = set(selected_session_ids(snapshot))
            editable = {s['id'] for s in current['shifts'] if s['id'] in selected and not s['locked']
                        and not snapshot['workspace'].get('base_publication_id')}
            result['summary'] = summarise(current, evaluate(current, _skip_rounds=True), result.get('candidate_evidence', []), editable,
                                           diagnostics=result.get('diagnostics', []))
        if not (result['status'] in GENERATION_RUN_ERROR_RESULTS
                or coupled and result['status'] == 'requirements_conflict'):
            control.check()
        elif control.cancelled():
            raise Cancelled()
    except ScorePrecisionError as error:
        result = {'algorithm_version': COMPILER_VERSION, 'solver_version': solver_version,
                'input_fingerprint': snapshot['fingerprint'], 'status': 'invalid_inputs',
                'additions': [], 'removals': [], 'optimality_proven': False, 'weighted_status': 'UNKNOWN',
                'issues': [{'code': 'SCORE_PRECISION_UNSUPPORTED', 'message': str(error)}]}
    except (Cancelled, TimeLimit) as exc:
        completed = result
        result = {'algorithm_version': COMPILER_VERSION, 'solver_version': solver_version,
                'input_fingerprint': snapshot['fingerprint'],
                'status': 'cancelled' if isinstance(exc, Cancelled) else 'unknown_time_limit' if feasibility_only else 'needs_more_time',
                'additions': [], 'removals': [], 'optimality_proven': False,
                'solver_status': 'UNKNOWN', 'weighted_status': 'UNKNOWN'}
        if control.preparation_reused:
            # Timing receipts still say an interrupted attempt started from a reused preparation.
            result['preparation_reused'] = True
        if coupled:
            from .group_generation import completion_receipt
            result.update(completion_receipt(snapshot))
        if isinstance(exc, StopGraceExpired):
            validated = control.validated_result
            if completed is not None:
                result = completed
            elif validated is not None:
                result = validated
            else:
                if control.full_model_witness:
                    result['solver_status'] = 'FEASIBLE'
                if control.flush_checkpoint_solution is not None:
                    control.flush_checkpoint_solution()
            if validated is not None and not result.get('score_completed'):
                stop_message = 'Stopped; final score not completed.'
                control.progress({**control.context, 'stage': 'ready', 'best_score': None,
                                  'shared_validation_passed': result['validation']['valid'],
                                  'elapsed_seconds': time.monotonic() - control.started,
                                  'search_elapsed_seconds': control.search_spent,
                                  'search_waited_seconds': control.search_waited(),
                                  'phase_timings': control.timings()})
            elif completed is None and validated is None:
                stop_message = 'Stopped; canonical validation not completed. The incumbent remains available to resume.'
    result.setdefault('score_completed', False)
    from .generation_outcome import SCORE_OPTIMISATION_UNFINISHED, generation_outcome, score_value, solver_status
    if not feasibility_only and result['status'] == 'candidate_feasible' and not result['score_completed']:
        if not result.get('optimality_proven'):
            stop_message = SCORE_OPTIMISATION_UNFINISHED
        if (saved := (result.get('summary') or {}).get('score_saved')) is not None:
            saved['score_completed'] = False
    if stop_message and stop_message not in (result.get('message') or ''):
        result['message'] = ' '.join(filter(None, (result.get('message'), stop_message)))
    control.phase(None)
    result['solver_status'] = solver_status(result)
    result['score'] = score_value(result)
    from .validation import failure_class_for, remediation_type_for
    if result.get('issues'):
        result['issues'] = [
            {**issue,
             'failure_class': issue.get('failure_class') or failure_class_for(issue.get('code')),
             'remediation_type': issue.get('remediation_type') or remediation_type_for(issue.get('code'), detail=issue.get('detail'))}
            if isinstance(issue, dict) else issue
            for issue in result['issues']
        ]
    status_kind = result.get('status')
    if status_kind in {'model_invalid', 'translation_error'}:
        result['failure_class'] = 'code'
    elif status_kind == 'invalid_inputs':
        issue_classes = {i.get('failure_class') for i in result.get('issues', ()) if isinstance(i, dict)}
        result['failure_class'] = ('code' if 'code' in issue_classes else
                                   'data' if issue_classes == {'data'} else 'configuration')
    elif status_kind in {'unsupported_rules', 'requirements_conflict'}:
        result['failure_class'] = 'code' if (result.get('conflict') or {}).get('implementation_error') else 'configuration'
    outcome = generation_outcome(result)
    final_stop_reason = 'optimal' if result.get('optimality_proven') else control.stop_reason
    if result.get('status') == 'requirements_conflict':
        search_stop_reason = 'conflict'
        search_stop_detail = (result.get('conflict') or {}).get('message', 'The strict requirements conflict.')
    elif result.get('status') == 'cancelled':
        search_stop_reason, search_stop_detail = 'cancelled', 'The run was cancelled.'
    elif result.get('status') in {'translation_error', 'model_invalid', 'invalid_inputs'}:
        search_stop_reason, search_stop_detail = 'failed', result.get('message', 'The run stopped with an error.')
    else:
        search_stop_reason = {'target_gap': 'gap', 'target_score': 'score', 'stop_by': 'clock',
                              'slice_limit': 'time_limit'}.get(final_stop_reason, final_stop_reason)
        if search_stop_reason == 'optimal' and outcome['status'] != 'OPTIMAL':
            search_stop_reason = 'model_proven'
        if search_stop_reason not in {'optimal', 'model_proven', 'time_limit', 'plateau', 'gap', 'score', 'clock', 'operator_stop', 'failed'}:
            search_stop_reason = 'no_search' if not control.search_spent and not control.improvements_found else 'time_limit'
        search_stop_detail = result.get('message', '')
    search_seconds = result.get('search_elapsed_seconds', control.search_spent)
    if not isinstance(search_seconds, (int, float)) or search_seconds < 0:
        search_seconds = 0
    result = {**result, 'on_conflict': options.on_conflict, 'stop_reason': final_stop_reason, 'search_stop': {
                'reason': search_stop_reason, 'search_seconds': search_seconds, 'detail': search_stop_detail},
            'generation_outcome': outcome, **scope_receipt(snapshot), 'phase_timings': control.timings(),
            'score_completion_seconds': control.completion_spent,
            'live_score_metrics': control.score_metrics,
            'improvements_found': control.improvements_found,
            'search_elapsed_seconds': control.search_spent,
            **({'search_waited_seconds': control.search_waited()} if control.search_began is not None else {}),
            'time_limit_seconds': control.search_budget if control.search_budget is not None else time_budget_seconds,
            'elapsed_seconds': time.monotonic() - control.started}
    if final_checkpoint is not None and result['status'] in {'candidate_feasible', 'candidate_with_gaps'}:
        checkpoint({**final_checkpoint, 'search_elapsed_seconds': control.search_spent, 'result': result})
    return result


def validation_reserve(data, measured_seconds):
    """Three final-check passes, scaled from measured input validation to the projected assignment count.

    Final validation, score-context validation and summaries share this allowance; expiry still fails closed.
    """
    shifts = data['shifts']
    existing = sum(len(s['participants']) for s in shifts)
    projected = sum(max(len(s['participants']), sum(r.get('maximum') or r.get('target') or r['minimum']
                    for r in s['type_snapshot']['definition']['requirements'])) for s in shifts)
    return 3 * measured_seconds * (len(shifts) + projected) / max(1, len(shifts) + existing)


def keep_no_worse(model, exempt, exempt_indexes=()):
    """A scoped run cannot change work outside its sessions. A hard constraint that kept work already breaks whatever
    the run decides (two kept duties too close, a kept week over its hours, an understaffed session outside the
    scope) would make every proposal impossible, so it is loosened to "no worse than now": the bound moves to the
    best value the run can still reach. Variable bounds come from the domains plus the max/min flags the builders use
    ("some duty in this window"), so a breach behind such a condition is found too. Linear, at-most-one and
    folded-constant constraints are loosened, never the ones named in `exempt` or listed in `exempt_indexes`.
    Returns how many were.
    shortcut: bound propagation through lin_max only; a breach implied through other derived constraints still blocks
    the run (the final validation reports nothing new either way). Extend `tighten` if one shows up."""
    known = [(list(v.domain)[0], list(v.domain)[-1]) for v in model.proto.variables]

    def bounds(ref):
        lo, hi = known[ref if ref >= 0 else -ref - 1]
        return (lo, hi) if ref >= 0 else (-hi, -lo)

    def span(expr):
        low = high = expr.offset
        for ref, coeff in zip(expr.vars, expr.coeffs):
            lo, hi = bounds(ref)
            low, high = low + min(coeff * lo, coeff * hi), high + max(coeff * lo, coeff * hi)
        return low, high

    def tighten():
        """target = max(exprs): the target lies between the largest lower and the largest upper bound."""
        changed = False
        for constraint in model.proto.constraints:
            if not constraint.has_lin_max() or constraint.enforcement_literal or len(constraint.lin_max.target.vars) != 1:
                continue
            spans = [span(e) for e in constraint.lin_max.exprs]
            if not spans:
                continue
            target = constraint.lin_max.target
            ref, coeff, offset = target.vars[0], target.coeffs[0], target.offset
            lo, hi = max(x for x, _ in spans), max(y for _, y in spans)
            index = ref if ref >= 0 else -ref - 1
            sign = coeff if ref >= 0 else -coeff
            if abs(sign) != 1:
                continue
            new = (lo - offset, hi - offset) if sign == 1 else (offset - hi, offset - lo)
            old = known[index]
            merged = (max(old[0], new[0]), min(old[1], new[1]))
            if merged != old and merged[0] <= merged[1]:
                known[index], changed = merged, True
        return changed
    for _ in range(4):  # the builders nest these flags at most a couple of levels deep
        if not tighten():
            break

    def fixed_true(literal):
        lo, hi = bounds(literal) if literal >= 0 else (1 - bounds(-literal - 1)[1], 1 - bounds(-literal - 1)[0])
        return lo == hi == 1
    loosened = 0
    for index, constraint in enumerate(model.proto.constraints):
        strict_floor = constraint.name in exempt and not (
            constraint.has_linear() and constraint.linear.domain[0] < 0)
        if index in exempt_indexes or strict_floor or not all(fixed_true(literal) for literal in constraint.enforcement_literal):
            continue
        if constraint.has_linear() and len(constraint.linear.domain) == 2:
            low = high = 0
            for ref, coeff in zip(constraint.linear.vars, constraint.linear.coeffs):
                lo, hi = bounds(ref)
                low, high = low + min(coeff * lo, coeff * hi), high + max(coeff * lo, coeff * hi)
            floor, ceiling = list(constraint.linear.domain)
            if high < floor or low > ceiling:
                constraint.linear.domain.clear()
                constraint.linear.domain.extend([min(floor, high), max(ceiling, low)])
                loosened += 1
        elif constraint.has_at_most_one() and sum(fixed_true(literal) for literal in constraint.at_most_one.literals) > 1:
            # Two kept duties already overlap: nothing else in the group may be chosen.
            free = [-literal - 1 for literal in constraint.at_most_one.literals if not fixed_true(literal)]
            constraint.clear_at_most_one()
            constraint.bool_and.literals.extend(free)
            loosened += 1
        elif constraint.has_bool_or() and all(fixed_true(-literal - 1) for literal in constraint.bool_or.literals):
            constraint.clear_bool_or()  # a constant shortfall in kept work (Python folded it to False)
            loosened += 1
    return loosened


def runs(rows, key):
    """Merge equivalent rows in each time slot into a choice equal to their sum.

    Rows are sorted by start/end; sharing a non-None key must mean the same
    rule-relevant facts and mutually exclusive choices. Regular/overtime forms
    can interleave those keys across parallel clinics, so adjacency is not enough.
    """
    merged, groups, last_times = [], {}, None
    for row in rows:
        times = row[2], row[3]
        if times != last_times:
            groups = {}
            last_times = times
        # Kept focus duties may already overlap: their choices are both one,
        # so they must stay separate in the latest-end sweep and advisory bounds.
        domain = row[4].domain
        k = None if domain.min() == domain.max() == 1 else key(row)
        if k is not None and k in groups:
            groups[k].append(row)
        else:
            group = [row]
            merged.append(group)
            if k is not None:
                groups[k] = group
    return [group[0] if len(group) == 1 else (*group[0][:4], sum(row[4] for row in group)) for group in merged]


def supervised_goal(policy):
    rule = policy['definition']['rule']
    return rule['kind'] == 'balance_goal' and (rule['metric'] == 'supervision' or
            rule['metric'] == 'pair_exposure' and rule.get('pairing') == 'supervised')


def mix(parts):
    """Soft parts with integer multipliers up to a million; apply them only after the objective bound check."""
    ratios = [(weight / max(1, worst) if weight else 0, terms) for weight, worst, terms in parts if terms]
    top = max((r for r, _ in ratios), default=0) or 1
    return [(max(1, round(1_000_000 * r / top)), terms) for r, terms in ratios if r]


def objective_bound(best, tolerance):
    """The runtime and structural proof share the exact tier-tolerance rounding."""
    return best + int(best * Fraction(str(tolerance)) / 100)


def canonical_order(data):
    """Same meaning, same schedule: the model is built walking people, sessions and rules in order and CP-SAT breaks ties
    by it, so that order is by id, never the order rows happened to come back from the database (an update moves a
    Postgres row, so editing an unrelated field such as a pager number used to change the rota)."""
    data['people'] = dict(sorted(data['people'].items()))
    data['shifts'] = sorted(data['shifts'], key=lambda s: s['id'])
    data['policies'] = sorted(data['policies'], key=lambda p: p['id'])
    return data


def _proposal_checks(data, selected, tolerated, gap_before, *, editable=None):
    shifts = [shift for shift in data['shifts'] if not inactive(shift)]
    by_id, local = {s['id']: s for s in shifts}, ZoneInfo(data['organisation']['timezone'])
    editable = set(selected if editable is None else editable)
    workspace_id = (data.get('workspace') or {}).get('id')
    context_ids = {s['id'] for s in shifts if s['id'] not in editable and s.get('workspace_id') and workspace_id
                   and s['workspace_id'] != workspace_id}

    def where(f):
        shift = by_id.get(f['shift_id'])
        person = data['people'].get(f['person_id'] or '', {}).get('display_name')
        label = shift and f"{shift['type_snapshot']['name']} {aware(shift['start']).astimezone(local):%a %d %b %H:%M}"
        return ' · '.join(x for x in (label, person) if x)
    # Only problems inside the chosen sessions block a run. A problem elsewhere in a large rota (a rest breach on a
    # kept duty last week) is reported with the proposal, not a dead end: the run cannot change it, and the final
    # validation below still refuses any proposal that adds or worsens a problem (unchanged ones are tolerated).
    scope_shifts = [s for s in shifts if s['id'] in selected]
    scope_from = min((aware(s['start']) for s in scope_shifts), default=None)
    scope_to = max((aware(s['end']) for s in scope_shifts), default=None)

    def in_scope(f):
        detail = f.get('detail') or {}
        if f['code'] == leadership.LEAD_COUNT_CONFLICT:
            return not selected.isdisjoint(detail['affected_shift_ids'])
        if f['code'] == 'SUPERVISION_LEVEL' and detail.get('within') == 'calendar_week':
            return not selected.isdisjoint(detail['affected_shift_ids'])
        if f.get('shift_id') in by_id:
            return f['shift_id'] in selected
        return not f.get('start') or not f.get('end') or scope_from is None or overlaps(
            aware(f['start']), aware(f['end']), scope_from, scope_to)
    def issue(f, *, classification='protected'):
        severity = f.get('severity') or ('error' if classification == 'blocking' else 'warning')
        row = {**{k: f[k] for k in ('code', 'shift_id', 'person_id', 'start', 'end', 'rule_id')},
               'severity': severity,
               **({'rule_version': f['rule_version']} if f.get('rule_version') is not None else {}),
               'message': (where(f) + ': ' if where(f) else '') + f['message'], 'detail': f['detail'], 'protected': True}
        if f['code'] == 'HANDOVER_OVERLAP' and in_scope(f) and editable.isdisjoint(f['detail']['affected_shift_ids']):
            row = {**handover_issue(data, by_id, editable, f), 'severity': severity}
        if f.get('shift_id') in context_ids:
            shift = by_id[f['shift_id']]
            month = aware(shift['start']).astimezone(local).strftime('%B')
            row['context'] = True
            row['message'] = f'{month} (context, fixed): {row["message"]}'
        return row

    def issues_where(check, applies, *, classification='protected'):
        return [issue(f, classification=classification) for f in (check or {}).get('findings', [])
                if any(applies(observation) for observation in finding_observations({'findings': [f]}))]

    def kept_finding(f):
        shift = by_id.get(f.get('shift_id'))
        if (shift and shift.get('locked') and f.get('code') == 'SUPERVISOR_SCOPED_CAPACITY'
                and _mandatory_supervision_finding(data, f)):
            return False
        if citation_finding_key(f) in tolerated:
            return True
        detail = f.get('detail') or {}
        if f.get('code') == 'BALANCE_GOAL' and detail.get('status') == 'above':
            balance_key = f"BALANCE_GOAL:{f.get('rule_id')}:{f.get('person_id')}:{detail.get('goal_id')}"
            previous_excess = gap_before.get(balance_key)
            actual, expected = detail.get('actual'), detail.get('expected')
            if previous_excess is not None and actual is not None and expected is not None:
                return (actual - expected) <= previous_excess + 1e-9
        previous = gap_before.get(citation_finding_key({**f, 'detail': {**detail, 'available': None}}))
        return previous is not None and detail.get('available', -1) >= previous

    return in_scope, issues_where, kept_finding


def _locked_supervision_keys(locked_staffing):
    return {citation_finding_key(f) for f in locked_staffing if f['code'] == 'SUPERVISOR_SCOPED_CAPACITY'}


def _mandatory_supervision_finding(data, finding):
    return any(finding.get('rule_id') in policy_rule_ids(policy)
               and policy['definition']['severity'] == 'mandatory'
               and policy['definition']['rule']['kind'] == 'supervision_limit'
               for policy in data.get('policies', ()))


def _proposal_has_unexpected_errors(data, observations, kept_finding, locked_supervision_keys, diagnostic_proposal):
    policies_by_id = defaultdict(list)
    for policy in data.get('policies', ()):
        for rule_id in policy_rule_ids(policy):
            policies_by_id[rule_id].append(policy)
    safety_codes = {'TIME_OVERLAP', 'MIN_REST', 'TRAVEL_BUFFER', 'FORBIDDEN_TRANSITION',
                    'RESTRICTION', 'SCOPED_PARTICIPANT_LIMIT', 'MAXIMUM_PARTICIPANTS',
                    'SUPERVISION_GAP', 'SUPERVISION_PAIRING', 'SUPERVISION_RANK', 'SUPERVISOR_CAPACITY',
                    'WEEKLY_TRAINEE_ROUNDS',
                    'SUPERVISOR_SCOPED_CAPACITY', 'LEAD_GAP', 'LEAD_NOT_QUALIFIED', 'HANDOVER_OVERLAP'}

    def safety_finding(finding):
        code = finding['code']
        if code in _PERMITTED_DIAGNOSTIC_DEFICITS and not (
                code == 'LEAD_GAP' and 'maximum' in (finding.get('detail') or {})):
            return False
        try:
            return code in safety_codes or any(safety_rule(policy.get('definition') or {})
                                               for policy in policies_by_id.get(finding.get('rule_id'), ()))
        except (KeyError, TypeError, ValueError):
            return True

    return any(f['severity'] == 'error' and not kept_finding(f)
               and citation_finding_key(f) not in locked_supervision_keys
               and (not diagnostic_proposal or safety_finding(f))
               for f in observations)


def checkpoint_has_unexpected_errors(snapshot, validation, prepared, diagnostic_proposal):
    """Check canonical errors against the translator's frozen baseline."""
    data = {**snapshot, 'policies': prepared['data']['policies']}
    _, _, kept_finding = _proposal_checks(data, set(), prepared['tolerated'], prepared['gap_before'])
    return _proposal_has_unexpected_errors(data, finding_observations(validation), kept_finding,
                                           _locked_supervision_keys(prepared['locked_staffing']), diagnostic_proposal)


def required_cover_repair_stages(model, desired_coverage, moves, additions, place_rows, options, editable):
    """The required-cover repair's priorities, searched in order, each held while the next runs.

    The first stage is the repair's earlier objective: desired cover, then kept greedy placements, then added work,
    each weight exceeding the full range of the lower terms. Trainee places follow as their own stages, so their count
    never multiplies a weight. They are the places the basic scheduler fills (tiered ones, and weighted ones while
    preferences carry weight), in its order: higher rank first, then the earlier place, each supervisor place once.
    A later stage never worsens the first stage's value. Once the first stage is proven optimal its desired cover,
    kept placements and added work stay fixed, though who is added or linked may change among equal choices. While it
    is only feasible, a later stage may still improve it, which can change those counts in the first stage's order.
    """
    from .fill_priority import first_trainee_place_objectives

    move_weight = len(additions) + 1
    desired_weight = (len(moves) + 1) * move_weight
    stages = [('feasibility', [desired_weight * cp_model.LinearExpr.sum(desired_coverage),
                               move_weight * cp_model.LinearExpr.sum(moves), *additions], 0)]
    # Every enabled place is ranked, as in the basic scheduler.
    stages.extend(first_trainee_place_objectives(_repair_place_rows(place_rows, options), 'tiered', model, editable))
    return stages


def _repair_place_rows(place_rows, options):
    """The places the basic scheduler fills: tiered ones, and weighted ones while preferences carry weight."""
    from .conditions import trainee_place_placement

    prefer_places = options.scoring.weights.preferences > 0
    return [row for row in place_rows
            if prefer_places or trainee_place_placement(row[3], options.allocation_order) == 'tier']


def repair_place_counts(data, shifts, order_rules, options, editable):
    """The repair's trainee places filled by the links recorded in `shifts`: {(rank, place): filled places}."""
    from .fill_priority import first_trainee_place_counts, trainee_place_pairs, trainee_place_rows

    rows = trainee_place_rows(data, shifts, trainee_place_pairs(data, shifts), order_rules)
    return first_trainee_place_counts(_repair_place_rows(rows, options), 'tiered', editable)


def _start_lookup_tables(data):
    """Empty answers and fresh row indexes about people, dates and scopes, filled while they are used."""
    for key in ('_categories_cache', '_capabilities_cache', '_scope_interval_cache', '_bucket_keys_cache',
                '_person_dates_cache', '_cover_trigger_cache'):
        data[key] = {}
    data['_person_rows'] = index_person_rows(data)
    data['_scope_membership_index'] = defaultdict(list)
    for field, rows in (('programme_id', data.get('programme_memberships', [])),
                        ('rotation_type_id', data.get('rotations', []))):
        for row in rows:
            data['_scope_membership_index'][field, row['person_id'], row.get(field)].append(row)


@dataclass(frozen=True, slots=True)
class ModelPosition:
    """Where a model variable stands in a solution: all a checkpoint reads once the search is over."""
    index: int


def _discard_model(prepared):
    """Drop the searched model and every expression on it: each variable keeps the whole model alive."""
    for name in ('choices', 'pairings', 'overtime_choices', 'lead_vars'):
        variables = prepared[name]  # changed in place: the search holds these same tables
        for key, variable in variables.items():
            variables[key] = ModelPosition(variable.index)
    for name in ('model', 'objectives', 'components', 'live_coverage', 'diagnostic_objectives', 'coverage_deficits',
                 'repair_shortfalls', 'round_pools'):
        del prepared[name]


def _discard_build_tables(data):
    """The final check works out for itself who may work: a wrong answer from the model build must not reach it."""
    from .date_sets import prepare_date_sets
    for key in [key for key in data if key.startswith('_') and key.endswith('_cache')]:
        del data[key]  # by name, so a table added to the build later goes too
    if hasattr(data, '_fair_share_measurement_cache'):
        del data._fair_share_measurement_cache
    for key in ('_supervision_commitments', '_candidate_evidence_policy_source', '_policy_name_static', '_resource_sessions'):
        data.pop(key, None)
    _start_lookup_tables(data)
    data['_date_set_cache'] = prepare_date_sets(data)
    leadership.prepare(data)


def _prepare(snapshot, time_budget_seconds, workers, control, options, feasibility_only, diagnostic_proposal, deterministic=False, _on_model=None, _on_objectives=None, _diagnostic_continuation=False, _candidate_evidence=None, rule_issues=None, *, _for_reconciliation=False, _round_check=False, _ranked_check=False):
    started = time.monotonic()
    result = {'algorithm_version': COMPILER_VERSION, 'solver_version': solver_version,
              'input_fingerprint': snapshot['fingerprint'], 'additions': [], 'removals': [],
              'effective_options': options.model_dump(mode='json'),
              'solver_workers': workers, 'diagnostic_proposal': diagnostic_proposal,
              'weighted_status': 'UNKNOWN', 'optimality_proven': False}
    control.stage("checking")
    def publish_issues(findings, classification, stage='checking'):
        if findings:
            control.context['precheck_issues'] = precheck_issues(findings, classification,
                previous=control.context.get('precheck_issues', []))
            control.stage(stage)

    issues = rule_issues if rule_issues is not None else compatibility_issues({**snapshot, '_check_budget': control.check})
    if issues:
        publish_issues(issues, 'blocking')
        return {**result, 'status': 'unsupported_rules', 'issues': issues}
    period = snapshot['workspace']
    focus = set(snapshot['focus_ids'])
    selected = set(selected_session_ids(snapshot))
    # The limit is on the sessions being scheduled, so a long rota is scheduled a month at a time; sessions outside
    # the chosen month keep their assignments and still count for the rules.
    days = session_span_days([s for s in snapshot['shifts'] if s['id'] in selected])
    if not selected <= focus or not days <= PLANNING_LIMITS['max_period_days'] + 1 or len(selected) > PLANNING_LIMITS['max_sessions'] or len(snapshot['people']) > PLANNING_LIMITS['max_people']:
        return {**result, 'status': 'unsupported_size', 'message': 'Choose up to a month of sessions (31 days), 1,500 duties and 500 people at a time.'}
    # Only ordering and top-level preparation state are mutable here. Copy the
    # person records because tag materialisation writes their tag lists; avoid
    # cloning every nested shift/policy row on every probe.
    data = canonical_order({**snapshot,
                            'people': {pid: dict(person) for pid, person in snapshot['people'].items()},
                            'shifts': [{**shift, 'participants': [dict(participant)
                                                                    for participant in shift.get('participants', [])]}
                                       for shift in snapshot['shifts']],
                            'policies': list(snapshot['policies'])})
    data['_check_budget'] = control.check
    data['_qualification_cache'] = {}
    data['_qualification_failures_cache'] = {}
    data['_qualification_evidence_cache'] = data['_qualification_cache']
    data['_participation_cache'] = {}
    data['_series_candidate_cache'] = {}
    data['_candidate_absence_cache'] = {}
    from .date_sets import prepare_date_sets
    data['_date_set_cache'] = prepare_date_sets(data)
    data = with_series_state(data, cache=True)
    data['generation_options'] = options.model_dump(mode='json')
    _start_lookup_tables(data)
    data['_line_index_cache'] = {}
    from .conditions import resolved_rule_context
    data = resolved_rule_context(data)
    order_rules = allocation_order_rules(data['policies'])
    if snapshot.get('_repair_first_stage_bound') is not None:
        ranked = any(trainee_place_ordinal(p['definition']['rule']) for p in order_rules)
        if not ranked or options.fill_tier_time_share == 0:
            # No trainee places to fill after the required-cover repair (an empty list), or no fill time for them.
            return {**result, 'status': 'model_ready', 'optimality_proven': False,
                    'ranked_trainee_places': [] if not ranked else None}
    round_rules = strict_rules(data['policies'])
    relative_fair_share = not feasibility_only and options.scoring.weights.fairness > 0 and any(
        p['definition']['rule']['kind'] == 'balance_goal'
        and p['definition']['rule'].get('aim', 'equal_share') in {'equal_share', 'max_min', 'least_used_lead'}
        and p['definition'].get('strength') != 'off'
        for p in data['policies'])
    mode_balance = []
    if not feasibility_only and options.scoring.weights.preferences > 0:
        mode_balance = [p for p in data['policies']
                        if p['definition']['rule']['kind'] == 'allocation_preference'
                        and p['definition']['rule'].get('balance_by') == 'service_mode'
                        and p['definition'].get('strength') != 'off']
    data['_candidate_evidence_cache'] = {}
    data['_candidate_evidence_policy_source'] = data['policies']
    data['_policy_name_static'] = {}
    leadership.prepare(data)
    shifts = [s for s in data['shifts'] if not inactive(s)]
    count_conflicts, _ = leadership.count_conflicts(data, (s for s in shifts if s['id'] in selected))
    if count_conflicts:
        publish_issues(count_conflicts, 'blocking')
        return {**result, **safety_count_conflict(data, count_conflicts)}
    setup_issues = []
    def setup_issue(code, message, shift=None, person=None, a=None, b=None, severity='error', rule=None, extra=None):
        if severity == 'error':
            setup_issues.append({'code': code, 'message': message, 'shift_id': shift,
                'start': a.isoformat() if a else None, 'end': b.isoformat() if b else None, 'detail': extra})
    validation_started = time.monotonic()
    for shift in shifts:
        control.check()
        if shift['id'] in selected:
            validate_session_setup(data, shift, shifts, shift['type_snapshot']['definition'], setup_issue)
    setup_seconds = time.monotonic() - validation_started
    if setup_issues:
        publish_issues(setup_issues, 'blocking')
        return {**result, 'status': 'invalid_inputs', 'issues': setup_issues,
                'phase_timings': {'preparation_seconds': time.monotonic() - started, 'search_seconds': 0}}
    # Existing publication content and explicitly protected work are never rebalanced.
    editable = {s['id'] for s in shifts if s['id'] in focus & selected and not s['locked']
                and not period.get('base_publication_id')}
    if not feasibility_only and _on_model is None:
        from .validation import record_completeness_issues
        completeness = record_completeness_issues(
            data, [s for s in shifts if s['id'] in selected],
            population_filter=lambda shift, pid: population_allows(data, shift, pid))
        if completeness:
            result['record_completeness_issues'] = completeness
            publish_issues([
                {'code': row['code'], 'person_id': pid, 'failure_class': row['failure_class'],
                 **{key: row[key] for key in ('remediation_type', 'evidence_state', 'owner_roles', 'remediation_path')}}
                for row in completeness for pid in (row['sample_person_ids'] or [None])
            ], 'unresolved')
            result['precheck_issues'] = control.context['precheck_issues']
        from .finding_causes import quota_shortfalls
        shortfalls = quota_shortfalls(data)
        if shortfalls:
            fact_ids = {reported_rule_id(p) for p in data['policies'] if p.get('_fact_source')}
            publish_issues([{'code': row['code'], 'person_id': row['person_ids'][0],
                             'failure_class': row.get('failure_class', 'configuration'),
                             'remediation_type': 'configuration',
                             'rule_id': None if row['rule_ids'][0] in fact_ids else row['rule_ids'][0]}
                            for row in shortfalls], 'unresolved' if diagnostic_proposal or _diagnostic_continuation
                            else 'blocking')
            result['precheck_issues'] = control.context['precheck_issues']
    # Work auto-schedule must keep (fixed, locked, outside the chosen sessions) and session-level setup it
    # cannot change (opening hours, resource pools) are checked now, so a problem there is reported as
    # what it is rather than surfacing after the search as a solver/validator disagreement. Rule checks
    # (feasibility only) keep reporting a rule that contradicts protected work as a requirements conflict.
    if round_rules:
        # The comparison can only move selected strict trainees. Preserve other
        # attendance as booked (including times, overtime and breaks), so the
        # observed and alternative distributions share the same context.
        weeks = {allocation_week(data, s) for s in shifts if s['id'] in focus}
        missing = []
        for duty in shifts:
            control.check()
            if allocation_week(data, duty) not in weeks:
                continue
            for person in duty['participants']:
                pid = person['person_id']
                if not (trainee_intervals(data, duty, person) and matching_groups(data, round_rules, duty, pid)):
                    if _round_check:
                        person['_witness_fixed'] = True
                    continue
                if (not person.get('supervisor_person_id')
                        and (duty['id'] not in editable or keep_assignment(data, duty, person))):
                    missing.append({'code': 'SUPERVISION_PAIRING', 'shift_id': duty['id'], 'person_id': pid,
                                    'message': 'Name an eligible supervisor for this protected trainee before scheduling.'})
        if missing:
            publish_issues(missing, 'blocking')
            return {**result, 'status': 'invalid_inputs', 'issues': missing,
                    'message': 'Protected trainees need named supervisors before scheduling.'}
    # Kept work must mean the same here as in the model below. A rule check can move every seat that is not fixed,
    # so a breach held only by such a seat is not a fixed breach and must not excuse an open place.
    generating = generation_protection(snapshot, feasibility_only, round_rules)
    kept_seat = keep_assignment if generating else lambda _, shift, participant: assignment_fixed(shift, participant)
    protected = {**data, 'shifts': [{**s, 'participants': [p for p in s['participants'] if s['id'] not in editable
                 or kept_seat(data, s, p)]} for s in data['shifts']]}
    if any(p['definition']['severity'] == 'mandatory' for p in order_rules):
        data['_order_kept_assignments'] = protected['_order_kept_assignments'] = {
            (s['id'], p['person_id']) for s in protected['shifts'] for p in s['participants']}
    keep_all = all(s['participants'] == kept['participants'] for s, kept in zip(data['shifts'], protected['shifts']))
    fillable = {'COVERAGE_GAP', 'CAPABILITY_GAP', 'DISTINCT_PERSON_GAP', 'SCOPED_COVERAGE_GAP', 'QUOTA_BELOW_MINIMUM',
                'SUPERVISION_PAIRING', 'SUPERVISION_GAP', 'LEAD_GAP', 'HANDOVER_OVERLAP', 'ALLOCATION_ORDER'}
    tolerated, gap_before = set(), {}
    in_scope, issues_where, kept_finding = _proposal_checks(data, selected, tolerated, gap_before, editable=editable)
    validation_started = time.monotonic()
    # Strict probes still need the fixed-context findings so unchanged
    # published/locked breaches can be reported without becoming a false model
    # conflict.  The selected editable sessions remain strict below.
    commitments = supervision_commitments(protected)
    protected_validation = evaluate({**protected, '_supervision_commitments': commitments,
                                     '_reuse_supervision_commitments': True}, explain_findings=False, _skip_rounds=True)
    control.reserve_seconds = validation_reserve(data, setup_seconds if feasibility_only else time.monotonic() - validation_started)
    kept_findings = [f for f in finding_observations(protected_validation or {}) if f['severity'] == 'error']
    data['_kept_overlap_pairs'] = {(f['shift_id'], f['person_id']) for f in kept_findings if f['code'] == 'TIME_OVERLAP'}
    repairable_attachments = {(s['id'], p['person_id']) for s in shifts if s['id'] in editable
                             for p in s['participants'] if not (assignment_fixed(s, p) or protects_existing(data, s, p))}
    locked_ids = {s['id'] for s in shifts if s['locked'] and s['id'] in selected}
    locked_staffing = [f for f in coverage_findings(protected_validation or {'findings': []})
                      if f['severity'] == 'error' and f['shift_id'] in locked_ids and f['code'] in {
        'COVERAGE_GAP', 'CAPABILITY_GAP', 'DISTINCT_PERSON_GAP', 'SCOPED_COVERAGE_GAP', 'LEAD_GAP'}]
    locked_staffing.extend(f for f in kept_findings
                            if f['severity'] == 'error' and f['shift_id'] in locked_ids
                            and f['code'] == 'SUPERVISOR_SCOPED_CAPACITY'
                            and _mandatory_supervision_finding(data, f))
    locked_gap_ids = {f['shift_id'] for f in locked_staffing}
    def repairable_spread(f):
        if f['code'] != 'SUPERVISION_LEVEL':
            return False
        detail = f.get('detail') or {}
        if detail.get('within') == 'calendar_week':
            return not editable.isdisjoint(detail['affected_shift_ids'])
        return f['shift_id'] in editable

    kept_issues = [f for f in kept_findings if f['code'] not in fillable and in_scope(f)
                   and not repairable_spread(f)
                   and not (f['code'] == 'ATTACHMENT_PAIRING'
                            and (f['shift_id'], f['person_id']) in repairable_attachments)]
    assignment_limits = {'MAXIMUM_PARTICIPANTS', 'SCOPED_PARTICIPANT_LIMIT'}
    configuration = [i for i in kept_issues if i['code'] == 'ATTACHMENT_PAIRING'
                     or not i.get('person_id') and i['code'] not in assignment_limits]
    if configuration:
        publish_issues(configuration, 'blocking')
        configuration_keys = {citation_finding_key(f) for f in configuration}
        return {**result, 'status': 'invalid_inputs',
                'issues': issues_where(protected_validation, lambda f: citation_finding_key(f) in configuration_keys,
                                       classification='blocking'),
                'message': 'Fix these first: they are in work or settings auto-schedule must keep.',
                'phase_timings': {'preparation_seconds': time.monotonic() - started, 'search_seconds': 0}}
    outside = [f for f in kept_findings if not in_scope(f)]
    context_ids = {s['id'] for s in shifts if s['id'] not in editable and s.get('workspace_id') and period.get('id')
                   and s['workspace_id'] != period['id']}
    if any(f['code'] not in fillable or f.get('shift_id') in context_ids for f in outside):
        outside_keys = {citation_finding_key(f) for f in outside
                        if f['code'] not in fillable or f.get('shift_id') in context_ids}
        result['outside_scope_issues'] = issues_where(protected_validation, lambda f: citation_finding_key(f) in outside_keys,
                                                      classification='outside_scope')
        publish_issues([f for f in outside if f['code'] not in fillable or f.get('shift_id') in context_ids], 'outside_scope')
    # A pooled anchor can be locked even when the other duty can still be staffed.
    # Report immovable transfers, but never tolerate them as retained breaches.
    protected_handovers = [f for f in kept_findings if f['code'] == 'HANDOVER_OVERLAP' and in_scope(f)
                           and editable.isdisjoint(f['detail']['affected_shift_ids'])]
    protected_conflicts = [f for f in kept_findings if f['code'] != 'HANDOVER_OVERLAP'
        and in_scope(f) and not repairable_spread(f) and (
        f.get('person_id') and f['code'] not in fillable or f['code'] in assignment_limits
        or f.get('shift_id') in selected - editable)
        and not (f['code'] == 'ATTACHMENT_PAIRING'
                 and (f['shift_id'], f['person_id']) in repairable_attachments)]
    if protected_conflicts or protected_handovers:
        reported = protected_conflicts + protected_handovers
        protected_keys = {citation_finding_key(f) for f in reported}
        result['issues'] = issues_where(protected_validation, lambda f: citation_finding_key(f) in protected_keys,
                                        classification='protected')
        publish_issues(reported, 'protected')
    tolerated.update(citation_finding_key(f) for f in [*outside, *protected_conflicts])
    for f in protected_conflicts:
        detail = f.get('detail') or {}
        if (f.get('code') == 'BALANCE_GOAL' and detail.get('status') == 'above'
                and detail.get('actual') is not None and detail.get('expected') is not None):
            balance_key = f"BALANCE_GOAL:{f.get('rule_id')}:{f.get('person_id')}:{detail.get('goal_id')}"
            gap_before[balance_key] = detail['actual'] - detail['expected']
    kept_sessions = {f['shift_id'] for f in protected_conflicts}
    # Greedy repair uses the original generation boundaries and can move its own suggestions.
    greedy_repair = snapshot.get('_greedy_required_cover', False)
    minimum_repair_people = snapshot.get('_minimum_repair_people')
    rule_check = feasibility_only and not greedy_repair and not _round_check
    data['_quota_feasibility_only'] = feasibility_only
    greedy_placements = snapshot.get('_greedy_placements', frozenset())
    if generating:
        # Fixed usual pools cannot substitute absent members; retain only existing gaps as visible diagnostics.
        kept_sessions.update(s['id'] for s in shifts if s['id'] in selected
            and series_definition(s).get('usual_assignees_fixed') and s.get('usual_assignee_unavailability'))
    retained_gap_codes = {'COVERAGE_GAP', 'CAPABILITY_GAP', 'DISTINCT_PERSON_GAP', 'SCOPED_COVERAGE_GAP', 'LEAD_GAP'}
    transition_sides = {} if feasibility_only else protected_transition_sides(data['policies'])
    original_validation = (evaluate({**snapshot, '_check_budget': control.check}, explain_findings=False, _skip_rounds=True)
                           if kept_sessions or transition_sides else None)
    transition_conflicts = (protected_transition_conflicts(transition_sides, original_validation)
                            if transition_sides else {})
    retained_gaps = [f for f in coverage_findings(original_validation or {}) if f['severity'] == 'error'
        and f['code'] in retained_gap_codes and f.get('shift_id') in kept_sessions] if kept_sessions else []
    retained_gap_sessions = {f['shift_id'] for f in retained_gaps}
    retained_gap_sessions.update(locked_gap_ids)
    tolerated.update(citation_finding_key(f) for f in retained_gaps)
    tolerated.update(citation_finding_key(f) for f in locked_staffing)
    gap_before.update({citation_finding_key({**f, 'detail': {**f['detail'], 'available': None}}): f['detail']['available']
                       for f in retained_gaps if 'available' in (f.get('detail') or {})})

    if retained_gaps:
        retained_keys = {citation_finding_key(f) for f in retained_gaps} - {citation_finding_key(f) for f in protected_conflicts}
        publish_issues([f for f in retained_gaps if citation_finding_key(f) in retained_keys], 'protected')
        displayed = [*result.get('issues', []), *issues_where(original_validation, lambda f: citation_finding_key(f) in retained_keys)]
        result['issues'] = list({issue_key(f): f for f in displayed}.values())
    control.stage('preparing')
    data['_policy_applies_cache'] = {}  # model building only; the final validation below runs without it
    data['_allocation_match_cache'] = {}
    data['_workload_matches_cache'] = {}  # regular and overtime choices share the same dated scope facts
    has_overtime = any(p['definition']['rule']['kind'] == 'allocation_overtime' for p in data['policies'])
    # The named-person index is independent of duty dates. Dated and role checks still run for its audience.
    overtime_audience = (allocation_index(data, date.fromisoformat(str(period['starts_on'])),
                                          date.fromisoformat(str(period['ends_on'])))['overtime'] if has_overtime else {})
    wildcard_overtime = None in overtime_audience
    model = cp_model.CpModel()
    model._check_budget = control.check
    choices, participants, evidence, overtime_choices = {}, {}, [], {}
    reusable_evidence = {(row['shift_id'], row['person_id']): row for row in _candidate_evidence or []}
    result['candidate_evidence_reused'] = 0
    decisions = set()  # (sid, pid) whose assignment the search decides
    by_person, by_shift = defaultdict(list), defaultdict(list)
    # Coverage stays first; advisory instances feed the same normalized components as the score.
    coverage, desired_coverage, coverage_score_rows = [], [], []
    repair_shortfalls = defaultdict(list)
    diagnostic_minima, diagnostic_minimum_depth = [], []
    round_pools = defaultdict(list)
    requested_cover = []
    staffing_targets = [] if relative_fair_share or round_rules and not feasibility_only else None
    staffing_choices = []
    staffing_limits = {}
    capped = False
    # Fixed balance aims may need extra staffing, but only on duties they can count.
    fixed_goals = [] if feasibility_only or options.scoring.weights.fairness <= 0 else [
        p for p in data['policies'] if p['definition']['rule']['kind'] == 'balance_goal'
        and p['definition']['rule'].get('aim') in {'target', 'min_per_pair'}
        and p['definition'].get('strength') != 'off']
    coverage_floor_rows = []
    diagnostic_domains = {}
    # Only an independent diagnostic comparison may carry an existing breach.
    # _prove pins the observed roster and minimises these non-negative amounts,
    # then caps each occurrence separately before releasing the attendance.
    breaches = snapshot.get('_round_breaches', ()) if _round_check else ()
    comparison_excess = []

    def allowance(maximum):
        extra = model.new_int_var(0, maximum, 'observed_excess')
        diagnostic_domains[extra.index] = maximum
        comparison_excess.append(extra.index)
        return extra

    coverage_deficits = set()
    # Round verification uses the hard placement model plus a separate ceiling
    # for every observed staffing or quota shortfall. No quality scores are needed.
    variable_minima = not feasibility_only or _round_check
    live_coverage = []
    from .cp_sat_score import ScoreModel, SCORE_SCALE, rule_component, stability_component, coverage_component, weighted_component
    from .score import rule_copy_key
    score_math = ScoreModel(model, options.scoring.model_dump())
    score_breaches = defaultdict(list)
    combination_losses = defaultdict(list)
    quota_items, quota_strengths = [], []
    strengths = options.scoring.strengths.model_dump()
    data['_allocation_strengths'] = strengths

    def append_coverage_score_row(cover, requirements, duration):
        coverage_score_rows.append((cover, max((r['minimum'] for r in requirements), default=0),
            [r['target'] for r in requirements if r['target'] is not None], duration))

    def append_objective(terms, term):
        terms.append(term)
        return terms, term

    def penalise(expression, policy, worst=1, bound=1, subject=None, *, unit=1):
        if feasibility_only:
            return
        if policy['definition']['severity'] == 'mandatory':
            diagnostic_minima.append(score_math.positive(expression))
            # Convert each quota's integer scale back to common units before summing depths.
            depth_bound = -(-bound // unit) * SCORE_SCALE
            diagnostic_minimum_depth.append(score_math.ratio(expression, unit, depth_bound))
            return
        subject = subject or policy.get('_score_person')
        key = rule_copy_key(policy), subject
        return append_objective(score_breaches[key], score_math.positive(expression))
    # Only kept work occupies supervisors while candidate assignments are being prepared.
    data['_supervision_commitments'] = commitments
    lead_terms, lead_vars, lead_demand, ordered_lead_duties = {}, {}, set(), set()
    for done, shift in enumerate(shifts):
        control.stage('preparing', prepared_sessions=done, total_sessions=len(shifts))
        sid = shift['id']
        original = {p['person_id']: p for p in shift['participants']}
        a, b = aware(shift['start']), aware(shift['end'])
        definition = shift['type_snapshot']['definition']
        lead = leadership.summary(data, shift)
        if lead and lead['minimum']:
            lead_demand.add(sid)
        if lead and any(r.get('selection_order') for r in lead['_requirements']):
            ordered_lead_duties.add(sid)
        restriction_policies = []
        for policy in data['policies']:
            if (policy['definition']['rule']['kind'] != 'restriction'
                or policy['definition']['severity'] != 'mandatory'
                or policy['department_id'] != data['types'][shift['assignment_type_id']]['department_id']
                or not within_dates(policy, a, b, data['organisation']['timezone'])):
                continue
            selector = session_scope(policy['definition']['scope'])
            if scope_matches_throughout(data, selector, None, shift, a, b):
                restriction_policies.append(policy)
        candidate_data = {**data, 'policies': restriction_policies}
        fixed_people = {pid for pid, participant in original.items() if sid not in editable or (
            kept_seat(data, shift, participant))}
        candidate_people = focused_candidate_people(data, shift)
        if minimum_repair_people is not None and candidate_people:
            candidate_people = sorted((minimum_repair_people | original.keys()) & candidate_people.keys())
        reports = {}
        for pid in candidate_people:
            control.check()
            if generating and (not population_allows(data, shift, pid)
                    or pid not in fixed_people and (sid not in editable
                        or not series_placement_allowed(data, shift, pid, existing_people=original))):
                continue
            if _for_reconciliation and (pid in fixed_people or not qualified(
                    data, pid, shift, effective_type_definition(data, shift), a, b)):
                # These checks need no exclusion detail. Fixed work enters
                # below as booked, and failure of qualification is decisive.
                continue
            report = reusable_evidence.get((sid, pid))
            if (report is None or report.get('fixed') or report.get('start') != shift['start']
                    or report.get('end') != shift['end']):
                report = candidate_evidence(data if definition.get('extra_cover', False) else candidate_data, pid, shift)
            else:
                result['candidate_evidence_reused'] += 1
            if pid in fixed_people:
                reason = ('PUBLISHED_ASSIGNMENT' if period.get('base_publication_id') or period.get('status') == 'published'
                          else 'SESSION_LOCKED' if shift['locked']
                          else 'OUTSIDE_EDITABLE_SCOPE' if sid not in editable
                          else 'ASSIGNMENT_FIXED' if assignment_fixed(shift, original[pid])
                          else 'SCOPE_PROTECTED' if protects_existing(data, shift, original[pid])
                          else 'FILL_GAPS')
                report = {**report, 'fixed': True, 'fixed_reason': reason}
            reports[pid] = report
            evidence.append(report)
        for pid in candidate_people if sid in editable else original:
            control.check()
            if (pid not in original and not population_allows(data, shift, pid)
                    or not series_placement_allowed(data, shift, pid, existing_people=original)):
                continue
            fixed = pid in fixed_people
            if sid in editable and not fixed:
                if not population_allows(data, shift, pid):
                    continue
                if _for_reconciliation and pid not in reports:
                    continue
                report = reports[pid]
                if not report['eligible_and_available']:
                    continue
                role = participation_for(data, pid, shift, a, b)
                participant = {'id': str(uuid.uuid5(uuid.NAMESPACE_URL, snapshot['fingerprint'] + sid + pid)),
                    'shift_id': sid, 'person_id': pid, 'start': shift['start'], 'end': shift['end'],
                    'participation': role, 'overtime': definition.get('extra_cover', False), 'revision': 1,
                    'team_lead': bool(original.get(pid, {}).get('team_lead'))}
                if original.get(pid, {}).get('segments'):
                    # Rebalance may move people; it does not edit an existing person's booked breaks.
                    participant.update({k: original[pid][k] for k in ('start', 'end', 'segments')})
                if _round_check and not (trainee_intervals(data, shift, participant)
                                         and matching_groups(data, round_rules, shift, pid)):
                    continue
                x = model.new_bool_var(f'{sid}:{pid}')
                decisions.add((sid, pid))
                if greedy_repair:
                    model.add_hint(x, int((sid, pid) in snapshot.get('_repair_hint', greedy_placements)))
                elif pid in original:
                    model.add_hint(x, 1)
            else:
                participant, x = {**original[pid]}, model.new_constant(1)

            # Set lead eligibility before copying the participant into the workload rows.
            was_lead = bool(participant.get('team_lead'))
            may_lead, can_promote = lead_options(data, shift, participant, lead, sid in editable)
            if fixed and not can_promote:
                lead_terms[sid, pid] = int(was_lead)  # Kept as booked.
            elif not lead:
                lead_terms[sid, pid] = x if was_lead else 0
            elif may_lead:
                var = lead_terms[sid, pid] = lead_vars[sid, pid] = model.new_bool_var(f'lead:{sid}:{pid}')
                model.add(var <= x)
                model.add_hint(var, int(was_lead))
            else:
                lead_terms[sid, pid] = 0
                participant['team_lead'] = False

            choices[sid, pid], participants[sid, pid] = x, participant
            extra = definition.get('extra_cover', False)
            editable_candidate = sid in editable and not fixed
            editable_offer = editable_candidate and (wildcard_overtime or pid in overtime_audience)
            ordinary_role = editable_offer and allocation_overtime_allowed(
                data, shift, pid, participant={**participant, 'team_lead': False})
            needs_lead = (editable_offer and not ordinary_role and (may_lead or was_lead)
                          and allocation_overtime_allowed(data, shift, pid, participant={**participant, 'team_lead': True}))
            if editable_candidate and extra:
                if not ordinary_role:
                    model.add(x <= (lead_terms[sid, pid] if needs_lead else 0))
                overtime_choices[sid, pid] = x
                by_person[pid].append((shift, participant, aware(participant['start']), aware(participant['end']), x))
            elif ordinary_role or needs_lead:
                regular, overtime = model.new_bool_var('regular'), model.new_bool_var('overtime')
                model.add(regular + overtime == x)
                if needs_lead:
                    model.add(overtime <= lead_terms[sid, pid])
                overtime_choices[sid, pid] = overtime
                for is_overtime, choice in ((False, regular), (True, overtime)):
                    by_person[pid].append((shift, {**participant, 'overtime': is_overtime}, a, b, choice))
            else:
                by_person[pid].append((shift, participant, aware(participant['start']), aware(participant['end']), x))
            by_shift[sid].append(pid)

    control.context.update(prepared_sessions=len(shifts), total_sessions=len(shifts))
    shortages = (direct_coverage_shortages({**data, 'focus_ids': selected}, evidence, editable)
                 if minimum_repair_people is None and not _for_reconciliation else [])
    publish_issues(shortages, 'unresolved', 'preparing')
    if shortages:
        result.update(diagnostics=shortages, diagnostics_complete=False)
    # Overlap applies to the reserved envelope, not just presence/coverage segments.
    # Rows sorted by start: the rows overlapping row j are the earlier ones still running at its start, and those
    # all overlap each other too (an interval graph), so focus rows get one at-most-one per maximal clique instead of
    # one constraint per pair. A pair with a row outside the focus (fixed work) stays a pair: two such rows are never
    # exclusive of each other. Same-duty regular/overtime forms are exclusive already, so a clique may hold both.
    exclusive_rest, exclusive_transition = set(), set()
    transition_costs = {}
    for _, entries in sorted(by_person.items()):
        control.check()
        entries.sort(key=lambda row: (row[2], row[3]))
        running, pending = [], False  # pending: the current clique is maximal so far and not yet added
        for row in entries:
            still = [r for r in running if r[3] > row[2]]
            if pending and len(still) < len(running):
                model.add_at_most_one([r[4] for r in running if r[0]['id'] in focus])
                pending = False
            for r in still:
                if (row[0]['id'] in focus) != (r[0]['id'] in focus):
                    model.add(row[4] + r[4] <= 1)
            running = still + [row]
            pending = pending or row[0]['id'] in focus and sum(r[0]['id'] in focus for r in running) > 1
        if pending:
            model.add_at_most_one([r[4] for r in running if r[0]['id'] in focus])

    # The canonical latest-end sweep: nested work cannot replace a later occupied end.
    policies_by_severity = sorted(data['policies'], key=lambda p: p['definition']['severity'] != 'mandatory')
    pair_policies = [p for p in policies_by_severity if p['definition']['rule']['kind'] in {'min_rest', 'forbidden_transition'}]
    # (policy, person) -> the duties the rule names. One of them can stand in the rota before or after: a pair counts
    # when the rule names either duty and either duty is in focus (validation.pair_scope).
    focal_of = {}
    for policy in pair_policies:
        control.check()
        rule, named = policy['definition']['rule'], named_people(policy['definition']['scope'])
        for pid, entries in sorted(by_person.items()):
            control.check()
            if named is not None and pid not in named:
                continue  # the rule names other people
            # Regular and overtime forms of one duty share the answer: check each duty once.
            spans = [(a, b) for s, _, a, b, _ in entries if s['id'] in focus]
            if not spans:
                continue
            # A duty of another rota matters only this close to the person's own span here: less than the rest away, or
            # starting on the local day before or after (which can lie more than 48 hours apart when the clocks change).
            if rule['kind'] == 'min_rest':
                reach = timedelta(hours=rule['hours'])
                lo, hi = min(a for a, _ in spans) - reach, max(b for _, b in spans) + reach
            else:
                local = ZoneInfo(data['organisation']['timezone'])
                first = min(a for a, _ in spans).astimezone(local).date() - timedelta(days=1)
                last = max(a for a, _ in spans).astimezone(local).date() + timedelta(days=1)
            named_duties = {(s['id'], a, b): row for row in entries for s, _, a, b, _ in (row,)
                            if s['id'] in focus or (lo < b and a < hi if rule['kind'] == 'min_rest' else
                                                    first <= a.astimezone(local).date() <= last)}
            names = pair_scope(data, policy, pid)
            focal_of[id(policy), pid] = {key[0] for key, row in sorted(named_duties.items(), key=lambda item: item[0])
                                         if names(row)}
    # Per person, the pair rules run over "runs": focus duties at identical times that every pair rule treats alike
    # (type, overtime form, which rules apply) merge into one row whose choice is their sum. Rows at identical times
    # exclude each other, so a pair constraint over two runs is exactly the constraints over all their row pairs, and
    # parallel clinics cost one pair per pair of time slots instead of one per pair of sessions.
    timeline = {}
    for pid, entries in sorted(by_person.items()):
        control.check()
        flags = [focal_of[id(p), pid] for p in pair_policies if focal_of.get((id(p), pid))]
        if not flags:
            continue
        ordered = entries + [({'id': 'external:' + r['id']}, {}, aware(r['start']), aware(r['end']), model.new_constant(1))
            for r in person_rows(data, 'availability', pid) if r['person_id'] == pid and r['kind'] == 'external_commitment']
        ordered.sort(key=lambda row: (row[2], row[3]))
        timeline[pid] = runs(ordered, lambda row: (row[2], row[3], row[0]['assignment_type_id'], row[1]['overtime'],
                                                  tuple(row[0]['id'] in f for f in flags))
                             if row[0]['id'] in focus and row[2] < row[3] else None)
    for policy in policies_by_severity:
        control.check()
        rule = policy['definition']['rule']
        if rule['kind'] not in {'restriction', 'min_rest', 'forbidden_transition'}:
            continue
        named = named_people(policy['definition']['scope'])
        mandatory = policy['definition']['severity'] == 'mandatory'
        for pid, entries in sorted(by_person.items()):
            control.check()
            if named is not None and pid not in named:
                continue  # the rule names other people
            if rule['kind'] == 'restriction':
                if policy['definition']['severity'] != 'advisory':
                    continue  # Mandatory restrictions are excluded in shared preparation.
                for shift, _, a, b, x in entries:
                    if shift['id'] in focus:
                        for c, d in applicable_restriction_intervals(data, policy, pid, shift, a, b):
                            if not exception_for(data, policy, pid, c, d):
                                penalise(x, policy, subject=pid)
                continue
            focal = focal_of.get((id(policy), pid))
            if not focal:
                continue
            rows = timeline[pid]
            if rule['kind'] == 'forbidden_transition':
                local = ZoneInfo(data['organisation']['timezone'])
                for i, j in forbidden_transition_pairs(rule, rows, local, focus, lambda row: row[0]['id'] in focal):
                    s, _, a, b, x = rows[i]
                    t, _, c, d, y = rows[j]
                    if (exception_for(data, policy, pid, a, d)
                            or a < d and c < b and (s['id'] in focus or t['id'] in focus)):
                        continue
                    pair = pid, min(i, j), max(i, j)
                    if mandatory:
                        model.add(x + y <= 1).with_name(policy_name(policy, data=data, person_ids=[pid], session_ids=[s['id'], t['id']], start=a, end=d))
                        exclusive_transition.add(pair)
                        protected_side = transition_conflicts.get((pid, s['id'], t['id']))
                        if protected_side is not None and (s['id'], pid) in decisions and (t['id'], pid) in decisions:
                            other = t['id'] if s['id'] == protected_side else s['id']
                            transition_costs[other, pid] = choices[other, pid]
                    elif pair not in exclusive_transition:
                        violation = model.new_bool_var('transition_preference')
                        model.add(x + y <= 1 + violation)
                        model.add(x + y >= 2).only_enforce_if(violation)
                        penalise(violation, policy, subject=pid)
                for r in person_rows(data, 'availability', pid):
                    if r['person_id'] != pid or r['kind'] != 'external_commitment':
                        continue
                    day = aware(r['start']).astimezone(local).date()
                    for s, _, a, b, x in rows:
                        target_day = a.astimezone(local).date()
                        if s['id'] in focal and s['id'] in focus and (
                            s['assignment_type_id'] in rule['to_type_ids'] and (target_day - day).days == 1
                            or s['assignment_type_id'] in rule['from_type_ids'] and (day - target_day).days == 1):
                            if mandatory:
                                model.add(x == 0).with_name(policy_name(policy, data=data, person_ids=[pid], session_ids=[s['id']], start=a, end=b))
                            else:
                                penalise(x, policy, subject=pid)
                continue
            def exclusive(u, v):
                """Rows u < v are never both chosen: overlapping work, or the two forms of one duty."""
                (s, _, _, b, _), (t, _, c, _, _) = rows[u], rows[v]
                return s['id'] == t['id'] or c < b and (s['id'] in focus or t['id'] in focus)

            def rested(u, v):
                """The rule keeps rows u < v apart: too close, one of them in its scope, one in focus, no exception."""
                (s, _, _, b, _), (t, _, c, _, _) = rows[u], rows[v]
                return (duration_hours(b, c) < rule['hours'] and (s['id'] in focal or t['id'] in focal)
                        and (s['id'] in focus or t['id'] in focus)
                        and not exception_for(data, policy, pid, min(b, c), max(b, c)))
            window_end = -1  # the rows up to here are in the last window added
            for i, (s, _, a, b, x) in enumerate(rows):
                blockers = None
                last = i  # the rows starting too soon after this one ends
                while last + 1 < len(rows) and duration_hours(b, rows[last + 1][2]) < rule['hours']:
                    last += 1
                window = range(i, last + 1)
                if mandatory and 'MIN_REST' not in breaches and window_end < last > i and all(
                        exclusive(u, v) or rested(u, v) for u in window for v in window if u < v):
                    # When every pair in the window is kept apart, two chosen rows in it would include two with
                    # nothing chosen between them: the pairs mean exactly "at most one of the window".
                    model.add(sum(row[4] for row in rows[i:last + 1]) <= 1).with_name(policy_name(
                        policy, data=data, person_ids=[pid], session_ids=[row[0]['id'] for row in rows[i:last + 1]], start=a, end=rows[last][3]))
                    exclusive_rest.update((pid, u, v) for u in window for v in window if u < v)
                    window_end = last
                    continue
                for j in range(i + 1, last + 1):
                    if mandatory and j <= window_end or exclusive(i, j) or not rested(i, j):
                        continue  # in the last window, or exclusive already, or not the rule's concern
                    if blockers is None:
                        blockers = workload_gap_blockers(rows, i)
                    expression = x + rows[j][4] - sum(choice for k, choice in blockers if k < j and answers_for_rest(
                        rows[k], rows[i], rows[j], lambda row: row[0]['id'] in focal))
                    if mandatory:
                        bound = 1 + allowance(1) if 'MIN_REST' in breaches else 1
                        model.add(expression <= bound).with_name(policy_name(policy, data=data, person_ids=[pid], session_ids=[s['id'], rows[j][0]['id']], start=a, end=rows[j][3]))
                        exclusive_rest.add((pid, i, j))
                    elif (pid, i, j) not in exclusive_rest and (pid, i, j) not in exclusive_transition:
                        violation = model.new_bool_var('rest_preference')
                        model.add(expression <= 1 + violation)
                        model.add(expression >= 2).only_enforce_if(violation)
                        penalise(violation, policy, subject=pid)

    zone = data['organisation']['timezone']
    coverage_inputs = coverage_boundary_inputs(data)
    shared_boundaries = set(coverage_inputs[0])
    shared_boundaries.update(aware(s[k]) for s in shifts for k in ('start', 'end'))
    shared_boundaries.update(aware(p[k]) for p in participants.values() for k in ('start', 'end'))
    shift_lookup = {s['id']: s for s in shifts}
    @cache
    def presence(sid, pid):
        return presence_intervals(participants[sid, pid])

    @cache
    def is_supervisor(sid, pid, a, b):
        return qualified_supervisor(data, shift_lookup[sid], participants[sid, pid], a, b)

    def present_at(shift, a, b, available=False):
        return present_people(shift['id'], a, b, available)

    @cache
    def present_people(sid, a, b, available):
        # Shared coverage revisits the same intervals; inputs stay fixed during model construction.
        if not available:
            return [pid for pid in by_shift[sid] if any(lo <= a and b <= hi
                    for lo, hi in presence(sid, pid))]
        shift = shift_lookup[sid]
        # New choices already passed canonical whole-duty evidence. Kept work covers exactly when the check says so,
        # also during leave with a stored reason.
        covering = {p['person_id'] for p in rule_coverage_people(
            data, shift, a, b, definition=shift['type_snapshot']['definition'], overlap_pairs=data['_kept_overlap_pairs'])}
        return [pid for pid in present_people(sid, a, b, False) if (sid, pid) in decisions or pid in covering]

    def distinct(terms):
        grouped = defaultdict(list)
        for pid, x in terms:
            grouped[pid].append(x)
        counts = {}
        for pid, xs in sorted(grouped.items()):
            if len(xs) == 1:
                counts[pid] = xs[0]
            else:
                counts[pid] = model.new_bool_var('distinct_person')
                model.add_max_equality(counts[pid], xs)
        return counts

    def attendees(duty):
        sid = duty['id']
        return ((participants[sid, pid], presence(sid, pid)) for pid in by_shift[sid])

    strict_constraints = set()
    handover_sessions = set()
    for transfer in handovers(
            data, shifts, focus, selected, attendees, touched=selected, inputs=coverage_inputs):
        policy, ids = transfer.policy, transfer.ids
        handover_sessions.update(ids)
        if transfer.problem:
            issue = {'code': 'HANDOVER_AMBIGUOUS', 'message': transfer.problem, 'shift_id': transfer.anchor,
                     'rule_id': reported_rule_id(policy), 'start': transfer.start.isoformat(),
                     'end': transfer.end.isoformat(), 'detail': transfer.detail()}
            publish_issues([issue], 'blocking')
            return {**result, 'status': 'invalid_inputs', 'issues': [issue]}
        # One whole meeting must be staffed, even in diagnostic mode. Never pool disjoint slices.
        meetings = []
        for sides in transfer.windows():
            meeting = model.new_bool_var('handover')
            meetings.append(meeting)
            terms = []
            for sid, people in zip(ids, sides):
                side = [(pid, choices[sid, pid]) for pid in sorted(people)]
                model.add_bool_or([x for _, x in side]).only_enforce_if(meeting)
                terms.extend(side)
            model.add(sum(distinct(terms).values()) >= 2).only_enforce_if(meeting)
        name = policy_name(policy, data=data, session_ids=ids, start=transfer.start, end=transfer.end,
                           row={'amount': policy['definition']['rule']['minutes'], 'metric': 'minutes'})
        # An empty disjunction must stay infeasible even when one side is outside the selected scope.
        strict_constraints.add(model.add_bool_or(meetings).with_name(name).index)

    from .fill_priority import mandatory_order_groups
    for tiers in mandatory_order_groups({**data, '_check_budget': control.check}, shifts, focus):
        complete = None
        for index, rows in enumerate(tiers):
            tier_complete = [] if complete is None else [complete]
            for row in rows:
                occupants = [(row.shift_id, pid) for pid in present_at(
                    shift_lookup[row.shift_id], row.start, row.end) if pid in row.eligible]
                if complete is not None:
                    movable = [choices[key] for key in occupants if key in decisions]
                    if movable:
                        fixed = {pid for sid, pid in occupants if (sid, pid) not in decisions}
                        name = policy_name(row.policy, data=data, session_ids=[row.shift_id], start=row.start, end=row.end)
                        constraint = model.add(sum(movable) <= row.cover_allowance(fixed))
                        constraint.only_enforce_if(complete.Not()).with_name(name)
                        strict_constraints.add(constraint.index)
                if index + 1 < len(tiers):
                    total = sum(choices[key] for key in occupants)
                    filled = model.new_bool_var('ordered_place_filled')
                    model.add(total >= row.required).only_enforce_if(filled)
                    model.add(total < row.required).only_enforce_if(filled.Not())
                    tier_complete.append(filled)
            if index + 1 < len(tiers):
                complete = model.new_bool_var('earlier_places_filled')
                model.add_min_equality(complete, tier_complete)

    def limit(expression, bound, policy, capacity, minutes, kept_gap=False, editable_cover=False, subject=None,
              people=(), sessions=(), start=None, end=None, record_objective=True):
        mandatory = policy['definition']['severity'] == 'mandatory'
        diagnostic_cover = mandatory and policy['definition']['rule']['kind'] == 'minimum_cover' and variable_minima
        name = policy_name(policy, data=data, person_ids=people, session_ids=sessions, start=start, end=end) if mandatory else None
        if mandatory and not diagnostic_cover:
            model.add(expression <= bound).with_name(name)
            if editable_cover and policy['definition']['rule']['kind'] == 'minimum_cover':
                strict_constraints.add(len(model.proto.constraints) - 1)
            return
        deficit = model.new_int_var(0, max(0, capacity), 'preference_deficit')
        if mandatory:
            # Keep the dormant deficit in a linear bound so unchanged outside-scope gaps can be tolerated.
            constraint = model.add(expression - deficit <= bound).with_name(name)
            if editable_cover:
                strict_constraints.add(constraint.index)
            if not kept_gap or _round_check:
                diagnostic_domains[deficit.index] = max(0, capacity)
            if subject in selected:
                if kept_gap and capacity > 0:
                    repair_shortfalls[deficit.index].append(expression - bound)
                pooled_anchors = {sid for sid in sessions if sid in selected} or {subject}
                coverage_weight = len(pooled_anchors)
                coverage_floor_rows.append({'shift_id': subject, 'code': 'SCOPED_COVERAGE_GAP',
                                            'minimum': capacity, 'minutes': minutes,
                                            'weight': coverage_weight, 'start': start.isoformat(), 'end': end.isoformat(),
                                            'rule_id': reported_rule_id(policy), '_scoped_cover_key': staffing_keys[id(policy)]})
                coverage_deficits.add(deficit.index)
                term = minutes * deficit
                return append_objective(coverage, term) if record_objective else (coverage, term)
        else:
            model.add_max_equality(deficit, [0, expression - bound])
            if (staffing_targets is not None and options.scoring.weights.rules
                    and policy['definition']['rule']['kind'] == 'minimum_cover'):
                strength = strengths.get(policy['definition'].get('strength', 'medium'), 0)
                if strength:
                    staffing_targets.append(strength * score_math.ratio(deficit, max(1, capacity)))
            return penalise(deficit, policy, max(1, capacity), capacity, subject=subject)

    staffing = counting_views(data, [p for p in data['policies']
        if p['definition']['rule']['kind'] in {'minimum_cover', 'maximum_participants'}])
    staffing_keys = {id(policy): staffing_policy_key(policy) for policy in staffing
                     if policy['definition']['rule']['kind'] == 'minimum_cover'}
    combination_staffing = defaultdict(list)
    if not feasibility_only:
        for policy in counting_views(data, [p for p in data['policies']
                                           if p['definition']['rule']['kind'] == 'staffing_combinations']):
            combination_staffing[policy['department_id']].append((policy, session_scope(policy['definition']['scope'])))
    paired_staffing = companion_selectors(staffing)
    data['_staffing_selection_cache'] = {}
    supervision_limits = counting_views(data, [p for p in data['policies']
        if p['definition']['rule']['kind'] == 'supervision_limit'])
    spreads = counting_views(data, [p for p in data['policies']
        if p['definition']['rule']['kind'] == 'spread_evenly'])
    supervision_spread_terms = []
    weekly_supervision_loads = defaultdict(lambda: defaultdict(list))
    weekly_supervision_uppers = defaultdict(lambda: defaultdict(int))
    weekly_supervision_worked = defaultdict(lambda: defaultdict(list))
    weekly_supervision_seen = set()

    def conditional_credit(people, others, minimum):
        enough = model.new_bool_var('credit_companions')
        model.add(others >= minimum).only_enforce_if(enough)
        model.add(others < minimum).only_enforce_if(enough.Not())
        credited = {}
        for pid, chosen in people.items():
            credited[pid] = model.new_bool_var('conditional_credit')
            model.add_min_equality(credited[pid], [chosen, enough])
        return credited

    def places_to_keep(sid, minimum, start, end):
        """How many places movable people fill now that kept work alone would leave open. A check may not reopen them."""
        def gaps(findings, lo, hi):
            return sorted((max(lo, aware(f['start'])), min(hi, aware(f['end'])), minimum - f['detail']['available'])
                          for f in findings if f['shift_id'] == sid and f['code'] == 'COVERAGE_GAP'
                          and f['detail']['required'] == minimum and overlaps(aware(f['start']), aware(f['end']), lo, hi))
        needed = 0
        for lo, hi, kept_open in gaps(coverage_findings(protected_validation), start, end):
            reached, already_open = lo, kept_open
            for a, b, places in gaps(retained_gaps, lo, hi):
                if a > reached:
                    break
                reached, already_open = max(reached, b), min(already_open, places)
            needed = max(needed, kept_open - (already_open if reached >= hi else 0))
        return needed

    # Required and desired seat-minutes belong to separate lexicographic stages.
    def coverage_floor(expression, minimum, sid, minutes, open_extra=False, staffed=None, code='COVERAGE_GAP',
                       start=None, end=None, lead_requirement=None):
        may_keep_gap = open_extra or diagnostic_proposal or sid in retained_gap_sessions
        deficit = model.new_int_var(0, minimum, 'unfilled_coverage') if may_keep_gap or variable_minima else 0
        if _round_check or (not feasibility_only and not open_extra and sid not in retained_gap_sessions):
            diagnostic_domains[deficit.index] = minimum
        floor = model.add(expression + deficit >= minimum).with_name('duty:' + sid)
        if staffed is not None:
            floor.only_enforce_if(staffed)
        if not isinstance(deficit, int) and sid in selected:
            if minimum and (open_extra or sid in retained_gap_sessions):
                demand = minimum if staffed is None else minimum * staffed
                repair_shortfalls[deficit.index].append(demand - expression)
            coverage_deficits.add(deficit.index)
            coverage.append(minutes * deficit)
            policy = lead_requirement.get('policy') if lead_requirement else None
            coverage_floor_rows.append({'shift_id': sid, 'code': code, 'minimum': minimum, 'minutes': minutes,
                                        'start': start.isoformat(), 'end': end.isoformat(),
                                        'rule_id': reported_rule_id(policy) if policy else None,
                                        **({'_lead_source': leadership.source(lead_requirement)} if lead_requirement else {})})

    for shift in shifts:
        control.check()
        lead = leadership.summary(data, shift)
        if shift['id'] not in editable:
            continue
        local_requirements = [r for r in (lead or {}).get('_requirements', ())
                              if r.get('count_scope', 'duty') == 'duty']
        if local_requirements and lead and lead['continuity'] == 'whole_duty':
            sid = shift['id']
            maximums = [r['maximum'] for r in local_requirements if r['maximum'] is not None]
            if maximums:
                model.add(sum(lead_terms[sid, pid] for pid in by_shift[sid]) <= min(maximums)).with_name('duty:' + sid)
            for pid in by_shift[sid]:
                if not leadership.covers_required(data, participants[sid, pid], shift):
                    model.add(lead_terms[sid, pid] == 0).with_name('duty:' + sid)

    @cache
    def enforce_lead_order(sid, a, b):
        if sid not in ordered_lead_duties:
            return {}
        shift = shift_lookup[sid]
        lead = leadership.summary(data, shift, a, b)
        pool, orders = leadership.lead_order(data, shift, a, b,
            (participants[sid, pid] for pid in present_at(shift, a, b, True)), lead)
        memberships = {}
        for requirement, groups in orders:
            key = leadership.requirement_key(requirement)
            if sid not in editable:
                memberships[key] = leadership.first_eligible_group(groups)
                continue
            memberships[key] = set().union(*groups)
            for pid in sorted(pool - memberships[key]):
                model.add(lead_terms[sid, pid] == 0).with_name('duty:' + sid)
            higher_present = 0
            for group in filter(None, groups):
                for pid in sorted(group):
                    model.add(lead_terms[sid, pid] + higher_present <= 1).with_name('duty:' + sid)
                any_present = model.new_bool_var('higher_lead_group_present')
                model.add_max_equality(any_present, [higher_present, *(choices[sid, pid] for pid in sorted(group))])
                higher_present = any_present
        return memberships

    # A concurrent-duty line is one safety obligation over the matching duties.
    # Distinct-person ORs keep a duplicate flag on two duties from counting twice.
    shift_lookup = {s['id']: s for s in shifts}
    shared_seen = set()
    for shift in shifts:
        for group in leadership.concurrent_groups(data, shift, aware(shift['start']), aware(shift['end'])):
            control.check()
            marker = (group['key'], group['start'], group['end'])
            if marker in shared_seen:
                continue
            shared_seen.add(marker)
            if not any(duty['id'] in editable for duty, _ in group['duties']):
                continue
            req = group['requirement']
            leads_by_person = defaultdict(list)
            factual_flags = []
            for duty, duty_req in group['duties']:
                sid = duty['id']
                if sid not in shift_lookup:
                    continue
                membership = enforce_lead_order(sid, group['start'], group['end']).get(group['key'])
                for pid in by_shift.get(sid, ()):
                    term = lead_terms.get((sid, pid), 0)
                    if isinstance(term, int) and term == 0:
                        continue
                    if not any(lo <= group['start'] and group['end'] <= hi
                               for lo, hi in presence_intervals(participants[sid, pid])):
                        continue
                    if membership is not None:
                        factual_flags.append((pid, term))
                        if pid not in membership:
                            continue
                    if leadership.matches(data, pid, duty, duty_req, group['start'], group['end']):
                        if req['continuity'] == 'whole_duty' and not leadership.covers_required(data, participants[sid, pid], duty):
                            model.add(term == 0).with_name('duty:' + sid)
                            continue
                        leads_by_person[pid].append(term)
                    else:
                        model.add(term == 0).with_name('duty:' + sid)
            distinct_terms = {}
            for pid, terms in sorted(leads_by_person.items()):
                distinct_terms[pid] = terms[0] if len(terms) == 1 else model.new_bool_var('lead_shared_person')
                if len(terms) > 1:
                    model.add_max_equality(distinct_terms[pid], terms)
            expression = sum(distinct_terms.values())
            # The solver and validator share the same reporting duty.
            subject = leadership.group_anchor(group, selected, focus)
            if req['minimum']:
                coverage_floor(expression, req['minimum'], subject,
                               max(1, int((group['end'] - group['start']).total_seconds() // 60)),
                               code='LEAD_GAP', start=group['start'], end=group['end'],
                               lead_requirement=req)
            if req['maximum'] is not None:
                cap_count = sum(distinct(factual_flags).values()) if req.get('selection_order') else expression
                model.add(cap_count <= req['maximum']).with_name('duty:' + subject)

    pairings = {}
    pairs_by_trainee = defaultdict(dict)
    counted_shifts = {}  # sid -> (trainees, supervisor capacities, rule) for shifts paired by counting
    # Rules that care *which* supervisor a trainee has need one variable per trainee-supervisor pair.
    # `named_without_order` leaves out the ranked lines: which duties would name pairs without them. The order itself
    # always names them: it must know whose trainees a replaced supervisor had.
    named_without_order = bool(round_rules) or any(
        p['definition']['rule']['kind'] == 'max_duties' and p['definition']['rule'].get('group_by') == 'supervisor'
        or p['definition']['rule']['kind'] == 'allocation_preference' and (
            has_supervisor_preference(p['definition']['rule'])
            or generating and (p['definition']['rule'].get('first_trainee_places')
                               or p['definition']['rule'].get('trainee_place'))
            or p['definition']['rule'].get('balance_by') in {'supervisor', 'supervisor_group'})
        or supervised_goal(p) and not ranked_turns(p)
        for p in data['policies'])
    from .ranked_turns import (KEPT_LINKS, VOLUME_PREFIX, add_links, compile_ranked, held_places, level_terms, ranked_goals,
                               replaceable, total_links)
    ranked_lines = [] if feasibility_only else ranked_goals(data)
    ranked_policies = [p for p in data['policies'] if ranked_turns(p)] if ranked_lines else []
    unranked_policies = [p for p in data['policies'] if not ranked_turns(p)]
    pairing_sensitive = named_without_order or bool(ranked_lines)
    # Trainee-consultant attachments (mentorships): per session, each trainee candidate's attached consultants who are
    # candidates too. They pair the two (required: always when both are on; preferred: scored) and keep them together.
    attaching, attachment_cache = bool(data.get('mentorships')), {}

    def attachments_on(shift):
        sid = shift['id']
        if not attaching:
            return {}
        if sid not in attachment_cache:
            start, end = aware(shift['start']), aware(shift['end'])
            found = {}
            for pid in by_shift[sid]:
                if trainee_intervals(data, shift, participants[sid, pid]):
                    here = {q: s for q, s in attached_to(data, pid, shift, start, end).items() if (sid, q) in choices}
                    if here:
                        found[pid] = here
            attachment_cache[sid] = found
        return attachment_cache[sid]

    def counted_pairing(shift, supervision, intervals, *, sensitive):
        """Supervisor capacities when any trainee may pair with any supervisor present.

        Then a valid named pairing exists exactly when total capacity covers the trainees (the marriage theorem's
        condition on a complete bipartite graph), so the model counts and names pairs after solving.
        Anything that distinguishes supervisors or trainees keeps the exact pair model (None).
        """
        sid = shift['id']
        spread_present = any(p['definition']['rule']['kind'] in {'spread_evenly', 'supervision_continuity'}
                             and any(policy_applies(data, p, pid, shift, a, b)
                                     for pid in by_shift[sid] for a, b in intervals)
                             for p in data['policies'])
        if sensitive or spread_present or attachments_on(shift) or any((assignment_fixed(shift, p) or protects_existing(data, shift, p)) and (
                p['participation'] == 'trainee' or p.get('supervisor_person_id')) for p in shift['participants']):
            return None
        start, end = aware(shift['start']), aware(shift['end'])
        trainees = sorted(pid for pid in by_shift[sid] if participants[sid, pid]['participation'] == 'trainee')
        supervisors = sorted(pid for pid in by_shift[sid]
                             if is_supervisor(sid, pid, start, end))
        caps, named, named_sources = None, None, set()
        for a, b in intervals:
            available = present_at(shift, a, b, True)
            here = [pid for pid in available if is_trainee(data, supervision, participants[sid, pid], a, b)]
            leads = [pid for pid in available if pid not in here
                     and is_supervisor(sid, pid, a, b)]
            if sorted(here) != trainees or sorted(leads) != supervisors:
                return None
            interval_caps, interval_named = {}, None
            for supervisor in leads:
                cap = trainee_cap(supervision['trainees_per_supervisor'], len(here))
                for policy in supervision_limits:
                    rule = policy['definition']['rule']
                    if rule['kind'] != 'supervision_limit' or not policy_applies(data, policy, supervisor, shift, a, b):
                        continue
                    if 'count_bucket' in policy:
                        return None  # Keep an independently attributed constraint for each matching bucket.
                    ranks = set(rule['trainee_category_ids'])
                    scope_data = safety_scope_inputs(data, rule)
                    if rule['mode'] != 'capacity' or rule.get('overflow_maximum', 0) or ranks and any(
                            not ranks & categories_for(scope_data, pid, a, b) for pid in here):
                        return None
                    if rule['maximum'] < cap:
                        cap, interval_named = rule['maximum'], policy
                        line = policy.get('template_line') or {}
                        named_sources.add((policy['id'], line.get('id'), line.get('line'), line.get('slot')))
                        if len(named_sources) > 1:
                            return None  # Preserve separate source lines in the exact pairing constraints.
                interval_caps[supervisor] = cap
            if caps is not None and caps != interval_caps:
                return None
            caps, named = interval_caps, named or interval_named
        return trainees, caps or {}, named

    from .conditions import trainee_place_placement
    from .fill_priority import FillPriority, allocation_tier, first_trainee_place_objectives, trainee_place_policies
    ranked_recorded = []  # (duty, trainee, supervisor) saved links of work a fill-gaps run keeps: the order never swaps them
    later_links = {}  # duty -> what `start_order` needs to add the links that only the order reads (plain data)
    ranks = {}
    shifts_by_id = {s['id']: s for s in shifts}
    if generating and order_rules:
        for sid, pid in sorted(choices):
            control.check()
            ranks[sid, pid] = allocation_tier(data, shifts_by_id[sid], pid, rules=order_rules)
    has_tiered_places = (not feasibility_only and generating and any(
        trainee_place_ordinal(p['definition']['rule']) and trainee_place_placement(p, options.allocation_order) == 'tier'
        for p in order_rules))
    tiered_trainee_flags = {}

    def tiered_trainee_flag(key):
        sid, pid = key
        if key not in decisions or sid not in editable:
            return None
        if key not in tiered_trainee_flags:
            shift = shifts_by_id[sid]
            definition = effective_type_definition(data, shift)
            if not definition.get('supervision') or not trainee_intervals(data, shift, participants[key]):
                tiered_trainee_flags[key] = None
            else:
                tiered_trainee_flags[key] = model.new_bool_var('fill_tiered_trainee')
        return tiered_trainee_flags[key]

    fill_priority = FillPriority(model, ranks, choices, include_unranked=options.allocation_order == 'tiered',
                                 tiered_trainees=tiered_trainee_flag if has_tiered_places else None)
    cover_triggers = {}
    pooled_cover_cells = {}

    @cache
    def rule_boundaries(start, end):
        return {boundary for policy in data['policies']
                for interval in scope_intervals(data, policy['definition']['scope'], None, start, end)
                for boundary in interval}

    def combination_rank(policy, shift, a, b):
        sid = shift['id']
        rule = policy['definition']['rule']
        eligible = staffing_credit(data, policy, shift, a, b, {pid: choices[sid, pid]
                                   for pid in present_at(shift, a, b, True)})
        classes = membership_classes(data, rule['groups'], shift, a, b, eligible)
        totals = {mask: score_math.var(sum(terms), name='staffing_group_count') for mask, terms in classes.items()}
        unions = {subset: sum(total for mask, total in totals.items() if mask & subset)
                  for subset in range(1, 1 << len(rule['groups']))}

        @cache
        def enough(subset, demand):
            return score_math.positive(unions[subset] - demand + 1)

        alternatives = rule['combinations']
        credits = [(len(alternatives) - rank) * score_math.minimum(
            [enough(subset, demand) for subset, demand in union_requirements(row)], 1)
            for rank, row in enumerate(alternatives)]
        # The live score reads these variables even during mandatory-cover and quota stages.
        return len(alternatives) - score_math.maximum([0, *credits], len(alternatives))

    for shift in shifts:
        control.check()
        sid = shift['id']
        start, end = aware(shift['start']), aware(shift['end'])
        definition = effective_type_definition(data, shift)
        staffed = None
        if sid in editable and is_open_extra_cover(definition):
            staffed = model.new_bool_var('staffed:' + sid)
            for pid in by_shift[sid]:
                model.add(staffed >= choices[sid, pid])
            model.add(staffed <= sum(choices[sid, pid] for pid in by_shift[sid]))
        bounds = {start, end, *(t for lo, hi, _ in leadership.segments(data, shift, start, end) for t in (lo, hi))}
        bounds.update(t for t in shared_boundaries if start < t < end)
        bounds.update(rule_boundaries(start, end))
        if sid in ordered_lead_duties:
            bounds.update(coverage_boundaries(data, shift, start, end, inputs=coverage_inputs))
        for r in definition['requirements']:
            bounds.update(t for t in (start + timedelta(minutes=r['from_minute']),
                start + timedelta(minutes=r['to_minute']) if r.get('to_minute') is not None else end) if start < t < end)
        for pid in by_shift[sid]:
            for a, b in presence(sid, pid):
                bounds.update(t for t in (a, b) if start < t < end)
        edges = sorted(bounds)
        duty_intervals = list(zip(edges, edges[1:]))
        has_combinations = False
        if sid in focus:
            department = data['types'][shift['assignment_type_id']]['department_id']
            for policy, selector in combination_staffing.get(department, ()):
                for a, b in duty_intervals:
                    if not within_dates(policy, a, b, zone) or not scope_matches_throughout(data, selector, None, shift, a, b):
                        continue
                    has_combinations = True
                    rank = combination_rank(policy, shift, a, b)
                    count = len(policy['definition']['rule']['combinations'])
                    combination_losses[rule_copy_key(policy), sid].append(score_math.ratio(rank, count))
                    if sid in selected and sid in editable:
                        desired_coverage.append(max(1, (b - a) // timedelta(minutes=1)) * rank)
        if sid not in editable:
            if sid in focus:
                for a, b in duty_intervals:
                    interval_requirements = [r for r in definition['requirements']
                        if start + timedelta(minutes=r['from_minute']) <= a and b <= (
                            start + timedelta(minutes=r['to_minute']) if r.get('to_minute') is not None else end)]
                    append_coverage_score_row(sum(choices[sid, pid] for pid in present_at(shift, a, b, True)),
                        interval_requirements, (b - a) // timedelta(microseconds=1))
            continue
        repair_targets = {}
        supervision = definition.get('supervision')
        # Feasibility checks have no advisory scores to overfill a duty, so they need no staffing cap.
        mutable_people = [] if feasibility_only else [pid for pid in by_shift[sid] if (sid, pid) in decisions]
        whole_duty = bool(mutable_people) and all(presence(sid, pid) == [(start, end)] for pid in mutable_people)
        fixed_goal_demand = whole_duty and any(goal_applies(data, policy, pid, shift, start, end)
                                               for policy in fixed_goals for pid in mutable_people)
        can_cap = (whole_duty and not has_combinations and not fixed_goal_demand and not supervision and sid not in lead_demand
                   and not definition.get('lead')
                   and not is_open_extra_cover(definition) and all(not r['capabilities'] for r in definition['requirements']))
        places_to_fill = requested_places = 0
        maximum_places = len(mutable_people)
        companion_pairing = supervision and companion_pairing_required(
            data, shift, by_shift[sid], duty_intervals, paired_staffing)
        round_members = {}
        if supervision and round_rules:
            for pid in by_shift[sid]:
                if trainee_intervals(data, shift, participants[sid, pid]):
                    groups = matching_groups(data, round_rules, shift, pid)
                    if groups:
                        round_members[pid] = groups
        pair_readers = lambda policies: supervision and (round_members or companion_pairing or bool(attachments_on(shift)) or supervision.get('require_pairing') or any(
            (p['definition']['rule']['kind'] in {'supervision_limit', 'spread_evenly', 'supervision_continuity'} or
            p['definition']['rule']['kind'] == 'max_duties' and p['definition']['rule'].get('group_by') == 'supervisor'
            or p['definition']['rule']['kind'] == 'allocation_preference' and (
                has_supervisor_preference(p['definition']['rule'])
                or generating and (p['definition']['rule'].get('first_trainee_places')
                                   or p['definition']['rule'].get('trainee_place'))
                or p['definition']['rule'].get('balance_by') in {'supervisor', 'supervisor_group'}) or supervised_goal(p))
            and any(policy_applies(data, p, pid, shift, a, b)
                    for pid in by_shift[sid] for a, b in duty_intervals)
            for p in policies))
        read = pair_readers(unranked_policies)
        # A fixed trainee keeps the recorded link, so the order may not replace that supervisor either.
        needs_pairing = read or ranked_lines and supervision and (pair_readers(ranked_policies) or any(
            p.get('supervisor_person_id') and (assignment_fixed(shift, p) or protects_existing(data, shift, p))
            for p in shift['participants']))
        pairing = supervision and sid in editable and needs_pairing and not companion_pairing and counted_pairing(
            shift, supervision, duty_intervals, sensitive=pairing_sensitive)
        if (ranked_lines and not _for_reconciliation and sid in editable and needs_pairing and not companion_pairing):
            # Without the ranked lines this duty's links are named after the search (counted) or not at all. It is
            # compiled that way, and `start_order` adds the links the order reads once the places are settled.
            counted = read and counted_pairing(shift, supervision, duty_intervals, sensitive=named_without_order)
            if counted or not read:
                needs_pairing, pairing = read, counted
                intervals_for = {pid: trainee_intervals(data, shift, participants[sid, pid]) for pid in by_shift[sid]}
                saved = {p['person_id']: p for p in shift['participants'] if p['person_id'] in by_shift[sid]}
                fixed = sorted(pid for pid, p in saved.items() if assignment_fixed(shift, p) or protects_existing(data, shift, p))
                kept = {pid: p['supervisor_person_id'] for pid, p in sorted(saved.items())
                        if p.get('supervisor_person_id') and keep_assignment(data, shift, p)}
                linked = saved if pair_readers(ranked_policies) else {*fixed, *kept}  # unread links go as they do without the rule
                later_links[sid] = {
                    'eligible': {pid: [q for q in by_shift[sid] if q != pid
                                       and all(is_supervisor(sid, q, a, b) for a, b in intervals)]
                                 for pid, intervals in intervals_for.items() if intervals},
                    'names': {pid: saved[pid]['supervisor_person_id'] for pid in linked
                              if saved[pid].get('supervisor_person_id')},
                    'fixed': fixed, 'kept': kept, 'caps': []}
        if pairing:
            trainees, caps, named = pairing
            counted_shifts[sid] = (trainees, caps, named['id'] if named else None)
            constraint = model.add(sum(choices[sid, pid] for pid in trainees)
                                   <= sum(cap * choices[sid, pid] for pid, cap in sorted(caps.items())))
            strict_constraints.add(constraint.index)
            if named:
                constraint.with_name(policy_name(named, data=data, person_ids=[*trainees, *caps], session_ids=[sid], start=start, end=end))
        elif supervision and sid in editable and needs_pairing:
            required_intervals = {pid: trainee_intervals(data, shift, participants[sid, pid]) for pid in by_shift[sid]}
            for pid, intervals in required_intervals.items():
                if not intervals:
                    continue
                original = next((p for p in shift['participants'] if p['person_id'] == pid), None)
                keep_pair = original and recorded_pair_fixed(
                    data, shift, original, named=bool(original.get('supervisor_person_id')),
                    companion=companion_pairing, weekly=pid in round_members)
                if (ranked_lines and original and original.get('supervisor_person_id')
                        and keep_assignment(data, shift, original)):
                    ranked_recorded.append((sid, pid, original['supervisor_person_id']))

                def restrict(supervisor, pair):
                    if keep_pair:
                        model.add(pair == int(original.get('supervisor_person_id') == supervisor))
                    if any(rank_for(data, policies, shift, pid, supervisor) is None
                           for policies in round_members.get(pid, {}).values()):
                        model.add(pair == 0)
                links = add_links(model, sid, pid, [
                    supervisor for supervisor in by_shift[sid]
                    if supervisor != pid and all(is_supervisor(sid, supervisor, a, b) for a, b in intervals)],
                    choices, pairings, restrict)
                pairs_by_trainee[sid, pid].update(links)
                for q, strength in sorted(attachments_on(shift).get(pid, {}).items()):
                    pair = pairings.get((sid, pid, q))
                    if pair is None:
                        continue
                    if strength == 'required':  # both on: the trainee is the consultant's
                        model.add(pair >= choices[sid, pid] + choices[sid, q] - 1).with_name('attachment:' + sid)
                required = supervision.get('require_pairing') or pid in round_members
                constraint = total_links(model, links.values(), choices[sid, pid], required)
                if required:
                    strict_constraints.add(constraint.with_name('duty:' + sid).index)
        for a, b in duty_intervals:
            minutes = max(1, (b - a) // timedelta(minutes=1))
            present = present_at(shift, a, b)
            available = present_at(shift, a, b, True)
            total = sum(choices[sid, pid] for pid in present)
            # Availability filters the ordered present list, so equal length means the same terms.
            cover = total if len(available) == len(present) else sum(choices[sid, pid] for pid in available)
            capability_by_person = None
            for policy in staffing:
                rule, scope = policy['definition']['rule'], policy['definition']['scope']
                selector = session_scope(scope)
                if (policy['department_id'] != data['types'][shift['assignment_type_id']]['department_id']
                    or not within_dates(policy, a, b, zone) or not scope_matches_throughout(data, selector, None, shift, a, b)):
                    continue
                if rule['kind'] == 'minimum_cover':
                    # Scoped seats may need different people from the seats counted by the duty type.
                    can_cap = False
                if rule.get('companion_count') == 'supervisor':
                    supervisors, trainees = companion_population(data, rule, shift, a, b,
                        {pid: participants[sid, pid] for pid in available}, supervision)
                    if not supervisors:
                        continue
                    minimum = rule['minimum']
                    credits = []
                    for supervisor in sorted(supervisors):
                        active = choices[sid, supervisor]
                        counted = staffing_credit(data, policy, shift, a, b, {
                            pid: pairings[sid, pid, supervisor] for pid in sorted(trainees)
                            if (sid, pid, supervisor) in pairings}, conditional_credit=conditional_credit)
                        credit = sum(counted.values())
                        # Excess trainees under one supervisor cannot fill another supervisor's minimum.
                        if len(counted) > minimum:
                            paired_credit = model.new_int_var(0, minimum, 'paired_cover_credit')
                            model.add_min_equality(paired_credit, [minimum, credit])
                            credit = paired_credit
                        credits.append(minimum * active - credit)
                        fill_priority.target([(1, chosen, [((sid, pid), chosen)]) for pid, chosen in counted.items()],
                            minimum, active, stage='mandatory_cover' if policy['definition']['severity'] == 'mandatory' else 'desired')
                    limit(sum(credits), 0, policy, minimum * len(supervisors), minutes,
                          kept_gap=sid in retained_gap_sessions, editable_cover=True, subject=sid,
                          people=supervisors | trainees, sessions=[sid], start=a, end=b, record_objective=sid in selected)
                    continue
                if rule['kind'] == 'minimum_cover' and rule.get('aggregation') == 'service_group':
                    cell_key = (staffing_keys[id(policy)], a, b)
                    if cell_key in pooled_cover_cells:
                        limit_receipt, fill_receipt = pooled_cover_cells[cell_key]
                        # Keep every anchor's objective weight without rebuilding the pooled cell.
                        if limit_receipt is not None and sid in selected:
                            append_objective(*limit_receipt)
                        for costs, terms in fill_receipt:
                            costs.extend(terms)
                        continue
                peers = (staffing_peers(data, policy, a, b, shifts=shifts)
                         if rule.get('aggregation') in {'service', 'service_group'} else [shift])
                if rule['kind'] == 'minimum_cover':
                    cover_terms = [(s['id'], pid, chosen) for s in peers for pid, chosen in staffing_credit(
                        data, policy, s, a, b, {pid: choices[s['id'], pid] for pid in present_at(s, a, b, True)},
                        conditional_credit=conditional_credit).items()]
                    counted = distinct((pid, chosen) for _, pid, chosen in cover_terms)
                    active = 1
                    if rule.get('when_person_ids') or rule.get('when_conditions'):
                        trigger_terms = [choices[s['id'], pid] for s in peers
                                         for pid in sorted(cover_trigger_ids(data, rule, s, present_at(s, a, b)))]
                        key = frozenset(term.index for term in trigger_terms)
                        if key not in cover_triggers:
                            cover_triggers[key] = model.new_bool_var('cover_trigger')
                            model.add_max_equality(cover_triggers[key], trigger_terms or [0])
                        active = cover_triggers[key]
                    # The solver and validator share the same selected pooled subject.
                    subject = (pooled_anchor([s['id'] for s in peers], selected, focus)
                               if rule.get('aggregation') == 'service_group' else sid)
                    limit_receipt = limit(rule['minimum'] * active - sum(counted.values()), 0, policy, rule['minimum'], minutes,
                          kept_gap=all(s['id'] in retained_gap_sessions for s in peers),
                          editable_cover=any(s['id'] in editable for s in peers), subject=subject,
                          people=counted, sessions=[s['id'] for s in peers], start=a, end=b,
                          record_objective=sid in selected)
                    fill_receipt = ()
                    if fill_priority.enabled:
                        cover_sources = defaultdict(list)
                        for peer, pid, chosen in cover_terms:
                            cover_sources[pid].append(((peer, pid), chosen))
                        before = {stage: len(costs) for stage, costs in fill_priority.costs.items()}
                        fill_priority.target([(1, counted[pid], cover_sources[pid]) for pid in sorted(counted)],
                            rule['minimum'], active,
                            stage='mandatory_cover' if policy['definition']['severity'] == 'mandatory' else 'desired')
                        fill_receipt = tuple((costs, tuple(costs[before.get(stage, 0):]))
                                             for stage, costs in fill_priority.costs.items()
                                             if len(costs) > before.get(stage, 0))
                    if rule.get('aggregation') == 'service_group':
                        pooled_cover_cells[cell_key] = limit_receipt, fill_receipt
                else:
                    services = set(shift['service_ids']) & set(scope.get('service_ids') or
                        ([scope['service_id']] if scope.get('service_id') else shift['service_ids']))
                    groups = [[s for s in peers if service in s['service_ids']] for service in sorted(services)] if rule.get('aggregation') == 'service' else [peers]
                    for group in groups:
                        counted = distinct((pid, choices[s['id'], pid]) for s in group for pid in present_at(s, a, b)
                            if scope_matches_throughout(data, scope, pid, s, a, b))
                        extra = 0  # no overflow configured: no variable (most rules)
                        if rule.get('overflow_maximum', 0):
                            scope_data = safety_scope_inputs(data, rule)
                            extra = model.new_int_var(0, rule['overflow_maximum'], 'permitted_overflow')
                            model.add(extra <= sum(x for pid, x in counted.items()
                                if set(rule.get('overflow_category_ids', [])) & categories_for(scope_data, pid, a, b)))
                        limit(sum(counted.values()), rule['maximum'] + extra, policy, len(counted), minutes, subject=sid,
                              people=counted, sessions=[s['id'] for s in group], start=a, end=b)
            interval_requirements = []
            for i, r in enumerate(definition['requirements']):
                if not (start + timedelta(minutes=r['from_minute']) <= a and b <= (
                        start + timedelta(minutes=r['to_minute']) if r.get('to_minute') is not None else end)):
                    continue
                interval_requirements.append(r)
                coverage_floor(cover, r['minimum'], sid, minutes, is_open_extra_cover(definition),
                               code='OPEN_EXTRA_COVER' if is_open_extra_cover(definition) else 'COVERAGE_GAP',
                               start=a, end=b)
                if rule_check and sid in retained_gap_sessions and (needed := places_to_keep(sid, r['minimum'], a, b)):
                    model.add(sum(choices[sid, pid] for pid in available if (sid, pid) in decisions)
                              >= needed).with_name('duty:' + sid)
                fill_priority.target([(1, choices[sid, pid], [((sid, pid), choices[sid, pid])])
                    for pid in available], r['minimum'], stage='mandatory_cover')
                if r['target'] is not None and r['target'] > r['minimum']:
                    fill_priority.target([(1, choices[sid, pid], [((sid, pid), choices[sid, pid])])
                        for pid in available], r['target'])
                if r['maximum'] is not None:
                    model.add(total <= r['maximum']).with_name('duty:' + sid)
                    if whole_duty:
                        kept = sum((sid, pid) not in decisions for pid in present)
                        maximum_places = min(maximum_places, r['maximum'] - kept)
                if r['target'] is not None and r['target'] > r['minimum']:
                    if greedy_repair:
                        kept_target = min(r['target'], sum((sid, pid) in greedy_placements for pid in available))
                        if kept_target > r['minimum']:
                            if i not in repair_targets:
                                # Count the worst loss once across splits of this configured target.
                                repair_targets[i] = model.new_int_var(0, r['target'], 'dropped_desired_cover')
                                desired_coverage.append(repair_targets[i])
                            model.add(cover + repair_targets[i] >= kept_target)
                            repair_shortfalls[repair_targets[i].index].append(kept_target - cover)
                    else:
                        deficit = model.new_int_var(0, r['target'], 'desired_cover')
                        model.add(cover + deficit >= r['target'])
                        repair_shortfalls[deficit.index].append(r['target'] - cover)
                        desired_coverage.append(minutes * deficit)
                        if round_rules:
                            requested_cover.append(minutes * deficit)
                seats = defaultdict(list)
                if r['capabilities'] and capability_by_person is None:
                    capability_by_person = {pid: capabilities_for(data, pid, shift, a, b) for pid in available}
                for clause in r['capabilities']:
                    eligible = [pid for pid in available if clause['capability_id'] in capability_by_person[pid]]
                    coverage_floor(sum(choices[sid, pid] for pid in eligible), clause['minimum'], sid, minutes,
                                   staffed=staffed, code='CAPABILITY_GAP', start=a, end=b)
                    if r['distinct_capability_seats']:
                        allocated = []
                        for pid in eligible:
                            seat = model.new_bool_var('capability_seat')
                            model.add(seat <= choices[sid, pid])
                            seats[pid].append(seat)
                            allocated.append(seat)
                        coverage_floor(sum(allocated), clause['minimum'], sid, minutes,
                                       staffed=staffed, code='DISTINCT_PERSON_GAP', start=a, end=b)
                        fill_priority.target([(1, seat, [((sid, pid), choices[sid, pid])])
                            for pid, seat in zip(eligible, allocated)], clause['minimum'], stage='mandatory_cover')
                    else:
                        fill_priority.target([(1, choices[sid, pid], [((sid, pid), choices[sid, pid])])
                            for pid in eligible], clause['minimum'], stage='mandatory_cover')
                for same_person in seats.values():
                    model.add(sum(same_person) <= 1)
            if whole_duty:
                requested = max((max(r['minimum'], r['target'] or 0) for r in interval_requirements), default=0)
                kept = sum((sid, pid) not in decisions for pid in available)
                places_to_fill = max(places_to_fill, requested - kept)
                requested_places = max(requested_places, requested)
            append_coverage_score_row(cover, interval_requirements, (b - a) // timedelta(microseconds=1))
            if sid in selected:
                live_coverage.append((sid, cover, max((r['minimum'] for r in interval_requirements), default=0)))
            if supervision:
                trainees = [pid for pid in available if is_trainee(data, supervision, participants[sid, pid], a, b)]
                supervisors = [pid for pid in available if pid not in trainees
                    and is_supervisor(sid, pid, a, b)]
                if round_members and not _round_check:
                    # Scoped trainees have a weekly floor across services in compile_rounds.
                    booked = {p['person_id'] for p in shift['participants']
                              if any(lo <= a and b <= hi for lo, hi in presence_intervals(p))}
                    for cohort in (set(available) - round_members.keys(), supervisors):
                        minimum = len(booked.intersection(cohort))
                        if minimum:
                            strict_constraints.add(model.add(sum(choices[sid, pid] for pid in cohort) >= minimum).index)
                for trainee in trainees:
                    for supervisor in by_shift[sid]:
                        pair = pairings.get((sid, trainee, supervisor))
                        if pair is not None and supervisor not in supervisors:
                            model.add(pair == 0).with_name('duty:' + sid)
                cap = trainee_cap(supervision['trainees_per_supervisor'], len(trainees))
                if sid in later_links:  # the bounds every named link has below, for `start_order`
                    for trainee in trainees:
                        later_links[sid]['eligible'][trainee] = [
                            pid for pid in later_links[sid]['eligible'].get(trainee, ()) if pid in supervisors]
                    later_links[sid]['caps'].append([trainees, {pid: cap for pid in supervisors}])
                constraint = model.add(sum(choices[sid, pid] for pid in trainees) <=
                          cap * sum(choices[sid, pid] for pid in supervisors)
                          + (allowance(len(trainees)) if 'SUPERVISION_GAP' in breaches else 0)).with_name('duty:' + sid)
                if sid in selected:
                    strict_constraints.add(constraint.index)
                limited = []  # supervisors with a supervision limit: their trainees need a named pairing
                limits_by_supervisor = defaultdict(list)
                for supervisor in supervisors:
                    paired = {pid: pairings.get((sid, pid, supervisor), int(
                        participants[sid, pid].get('supervisor_person_id') == supervisor)) for pid in trainees}
                    used = sum(paired.values())
                    if not isinstance(used, int) or used > cap:
                        model.add(used <= cap + (allowance(len(trainees)) if 'SUPERVISOR_CAPACITY' in breaches else 0))
                    for policy in supervision_limits:
                        rule = policy['definition']['rule']
                        if rule['kind'] != 'supervision_limit' or not policy_applies(data, policy, supervisor, shift, a, b):
                            continue
                        limited.append(choices[sid, supervisor])
                        limits_by_supervisor[supervisor].append(policy)
                        ranks = set(rule['trainee_category_ids'])
                        scope_data = safety_scope_inputs(data, rule)
                        if rule['mode'] == 'allowed_ranks':
                            for pid, pair in sorted(paired.items()):
                                if not ranks & categories_for(scope_data, pid, a, b) and (
                                        not isinstance(pair, int) or pair):  # a kept pairing of 0 forbids nothing
                                    model.add(pair == 0).with_name(policy_name(policy, data=data, person_ids=[supervisor, pid], session_ids=[sid], start=a, end=b))
                        else:
                            counted = {pid: pair for pid, pair in sorted(paired.items())
                                if not ranks or ranks & categories_for(scope_data, pid, a, b)}
                            extra = 0
                            if rule.get('overflow_maximum', 0):
                                extra = model.new_int_var(0, rule['overflow_maximum'], 'supervision_overflow')
                                model.add(extra <= sum(pair for pid, pair in sorted(counted.items())
                                    if set(rule.get('overflow_category_ids', [])) & categories_for(scope_data, pid, a, b)))
                            used = sum(counted.values())
                            if not isinstance(used, int) or used > rule['maximum']:  # kept pairings within the limit: nothing to add
                                if 'SUPERVISOR_SCOPED_CAPACITY' in breaches:
                                    extra += allowance(len(counted))
                                model.add(used <= rule['maximum'] + extra).with_name(policy_name(
                                    policy, data=data, person_ids=[supervisor, *counted], session_ids=[sid], start=a, end=b))
                def _session_spread_bounds(target_members, target_loads, active_supervisors):
                    """Compute active-peer min/max trainee loads for session spread or tie-breaking."""
                    upper = len(target_members)
                    max_terms, min_terms = [], []
                    for supervisor in active_supervisors:
                        limits = limits_by_supervisor[supervisor]
                        eligible = [choices[sid, pid] for pid in target_members
                                    if supervision_opportunity(data, limits, pid, a, b) is not None]
                        if not eligible:
                            continue
                        sup_choice = choices[sid, supervisor]
                        if any(isinstance(x, int) and x == 1 for x in eligible):
                            elig_active = 1
                        elif len(eligible) == 1:
                            elig_active = eligible[0]
                        else:
                            elig_active = model.new_bool_var('spread_eligible_present')
                            model.add_max_equality(elig_active, eligible)
                        if isinstance(sup_choice, int) and isinstance(elig_active, int):
                            active = int(bool(sup_choice and elig_active))
                        elif isinstance(sup_choice, int):
                            active = elig_active if sup_choice else 0
                        elif isinstance(elig_active, int):
                            active = sup_choice if elig_active else 0
                        else:
                            active = model.new_bool_var('spread_peer_active')
                            model.add_min_equality(active, [sup_choice, elig_active])
                        load = target_loads[supervisor]
                        if isinstance(active, int):
                            if active:
                                max_terms.append(load)
                                min_terms.append(load)
                            continue
                        s_max = model.new_int_var(0, upper, 'spread_supervisor_max')
                        model.add(s_max == load).only_enforce_if(active)
                        model.add(s_max == 0).only_enforce_if(active.Not())
                        s_min = model.new_int_var(0, upper, 'spread_supervisor_min')
                        model.add(s_min == load).only_enforce_if(active)
                        model.add(s_min == upper).only_enforce_if(active.Not())
                        max_terms.append(s_max)
                        min_terms.append(s_min)
                    if not max_terms:
                        return None, None, upper
                    max_load = model.new_int_var(0, upper, 'spread_max_load')
                    min_load = model.new_int_var(0, upper, 'spread_min_load')
                    model.add_max_equality(max_load, max_terms)
                    model.add_min_equality(min_load, min_terms)
                    return max_load, min_load, upper

                for spread, members in session_spread_groups(
                        spreads, lambda policy, member, duty, lo, hi:
                        policy_applies(data, policy, member, duty, lo, hi), trainees, shift, a, b):
                    mandatory = spread['definition']['severity'] == 'mandatory'
                    if not mandatory and feasibility_only:
                        continue
                    gap = spread_gap(spread)
                    name = policy_name(spread, data=data, person_ids=members, session_ids=[sid], start=a, end=b)
                    pairs_by_supervisor = {supervisor: [] for supervisor in supervisors}
                    for member in members:
                        if pairs_by_trainee.get((sid, member)):
                            for supervisor, pair in pairs_by_trainee[sid, member].items():
                                if supervisor in pairs_by_supervisor:
                                    pairs_by_supervisor[supervisor].append(pair)
                        elif (sup := participants[sid, member].get('supervisor_person_id')) in pairs_by_supervisor:
                            pairs_by_supervisor[sup].append(choices[sid, member])
                    loads = {supervisor: cp_model.LinearExpr.sum(pairs)
                             for supervisor, pairs in pairs_by_supervisor.items()}
                    if mandatory:
                        # Each trainee has at most one pair; these loads must account for every selected member.
                        constraint = model.add(sum(loads.values()) == sum(choices[sid, pid] for pid in members))
                        strict_constraints.add(constraint.with_name(name).index)
                        if len(loads) > 1:
                            # One common window over attending supervisors, including those with zero pairs.
                            floor = model.new_int_var(0, len(members) if _round_check else min(cap, len(members)), 'session_spread_floor')
                            for supervisor, load in loads.items():
                                limits = limits_by_supervisor[supervisor]
                                eligible = [choices[sid, pid] for pid in members
                                            if supervision_opportunity(data, limits, pid, a, b) is not None]
                                if not eligible:
                                    continue
                                guards = [choices[sid, supervisor]]
                                if len(eligible) != len(members):
                                    # Only selected trainees can bring a restricted peer into the band.
                                    active = model.new_bool_var('eligible_trainee_present')
                                    model.add_max_equality(active, eligible)
                                    guards.append(active)
                                if 'SUPERVISION_LEVEL' in breaches:
                                    model.add(load >= floor).only_enforce_if(guards)
                                    constraint = model.add(load - floor <= gap + allowance(len(members)))
                                else:
                                    constraint = model.add_linear_constraint(load - floor, 0, gap)
                                constraint.only_enforce_if(guards)
                                constraint.with_name(name)
                                strict_constraints.add(constraint.index)
                    else:
                        # Advisory spread_evenly: compile exact breach indicator (unpaired or gap > maximum_gap).
                        breach_flags = []
                        total_members = sum(choices[sid, pid] for pid in members)
                        eligible_pairs = {
                            supervisor: cp_model.LinearExpr.sum([
                                pair for member in members
                                if supervision_opportunity(data, limits_by_supervisor[supervisor], member, a, b) is not None
                                for pair in (
                                    [pairs_by_trainee[sid, member][supervisor]]
                                    if supervisor in pairs_by_trainee.get((sid, member), {})
                                    else ([choices[sid, member]]
                                          if not pairs_by_trainee.get((sid, member))
                                          and participants[sid, member].get('supervisor_person_id') == supervisor
                                          else [])
                                )
                            ])
                            for supervisor in supervisors
                        }
                        paired_total = cp_model.LinearExpr.sum(list(eligible_pairs.values()))
                        unpaired_diff = total_members - paired_total
                        if isinstance(unpaired_diff, int):
                            if unpaired_diff > 0:
                                breach_flags.append(1)
                        else:
                            unpaired = model.new_bool_var('advisory_spread_unpaired')
                            model.add(unpaired_diff > 0).only_enforce_if(unpaired)
                            model.add(unpaired_diff <= 0).only_enforce_if(unpaired.Not())
                            breach_flags.append(unpaired)
                        if len(eligible_pairs) > 1:
                            max_load, min_load, _ = _session_spread_bounds(members, eligible_pairs, supervisors)
                            if max_load is not None:
                                spread_diff = max_load - min_load
                                if isinstance(spread_diff, int):
                                    if spread_diff > gap:
                                        breach_flags.append(1)
                                else:
                                    gap_breach = model.new_bool_var('advisory_spread_gap_breach')
                                    model.add(spread_diff > gap).only_enforce_if(gap_breach)
                                    model.add(spread_diff <= gap).only_enforce_if(gap_breach.Not())
                                    breach_flags.append(gap_breach)
                        if any(isinstance(flag, int) and flag == 1 for flag in breach_flags):
                            penalise(1, spread, subject=sid)
                        elif len(breach_flags) == 1:
                            penalise(breach_flags[0], spread, subject=sid)
                        elif breach_flags:
                            breach = model.new_bool_var('advisory_session_spread_breach')
                            model.add_max_equality(breach, breach_flags)
                            penalise(breach, spread, subject=sid)
                if (not feasibility_only and options.supervision_spread_tiebreak and sid in editable
                        and supervisors and trainees
                        and any(pairs_by_trainee.get((sid, tid)) for tid in trainees)):
                    all_loads = {
                        supervisor: cp_model.LinearExpr.sum([
                            pairs_by_trainee[sid, tid][supervisor]
                            for tid in trainees if supervisor in pairs_by_trainee.get((sid, tid), {})
                        ])
                        for supervisor in supervisors
                    }
                    if len(supervisors) >= 2 and len(trainees) >= 2:
                        max_load, min_load, upper = _session_spread_bounds(trainees, all_loads, supervisors)
                        if max_load is not None:
                            spread_var = model.new_int_var(0, upper, 'supervision_spread_tiebreak')
                            model.add_max_equality(spread_var, [0, max_load - min_load])
                            supervision_spread_terms.append(spread_var)
                    week_key = allocation_week(data, shift)
                    for supervisor in supervisors:
                        if (sid, supervisor) in weekly_supervision_seen:
                            continue
                        sup_pairs = [pairs_by_trainee[sid, tid][supervisor]
                                     for tid in trainees if supervisor in pairs_by_trainee.get((sid, tid), {})]
                        if sup_pairs:
                            weekly_supervision_seen.add((sid, supervisor))
                            weekly_supervision_loads[week_key][supervisor].extend(sup_pairs)
                            weekly_supervision_uppers[week_key][supervisor] += len(sup_pairs)
                            weekly_supervision_worked[week_key][supervisor].append(choices[sid, supervisor])
                if limited and sid in editable and sid not in counted_shifts:
                    # Any limited supervisor present means every trainee present needs a named pairing.
                    # One shared flag, not one copy of each trainee's pairing sum per supervisor.
                    flag = model.new_bool_var('limited_supervisor_present')
                    model.add_max_equality(flag, limited)
                    for trainee in trainees:
                        model.add(sum(pairs_by_trainee[sid, trainee].values()) == choices[sid, trainee]).only_enforce_if(flag)
            lead = leadership.summary(data, shift, a, b)
            if sid in ordered_lead_duties:
                enforce_lead_order(sid, a, b)
            local_requirements = [r for r in (lead or {}).get('_requirements', ())
                                  if r.get('count_scope', 'duty') == 'duty']
            if lead and local_requirements:
                for pid in present:
                    if not lead_qualified(data, pid, shift, lead, a, b):
                        model.add(lead_terms[sid, pid] == 0).with_name('duty:' + sid)
                local_minimum = max(r['minimum'] for r in local_requirements)
                # One floor binds the maximum minimum; key it to that requirement so other findings do not double-count.
                binding_requirement = max(local_requirements,
                                          key=lambda r: (r['minimum'], str((r.get('policy') or {}).get('id'))))
                local_maximums = [r['maximum'] for r in local_requirements if r['maximum'] is not None]
                coverage_floor(sum(lead_terms[sid, pid] for pid in available
                                   if lead_qualified(data, pid, shift, lead, a, b)), local_minimum, sid, minutes,
                               staffed=staffed, code='LEAD_GAP', start=a, end=b,
                               lead_requirement=binding_requirement)
                fill_priority.target([(1, lead_terms[sid, pid], [((sid, pid), lead_terms[sid, pid])])
                    for pid in available if lead_qualified(data, pid, shift, lead, a, b)], local_minimum,
                    stage='mandatory_cover')
                if local_maximums:
                    model.add(sum(lead_terms[sid, pid] for pid in present) <= min(local_maximums)).with_name('duty:' + sid)
        # Any advisory score (fair share, mode balance, wishes) can improve by adding work
        # to a filled duty, so every run caps ordinary duties at their requested staffing.
        # A duty that requests nobody is optional work bounded only by its maximum; balancing
        # goals would add work to it just to even out loads, so they still keep it unstaffed.
        if can_cap and maximum_places > places_to_fill and (requested_places or relative_fair_share or any(
                policy_applies(data, policy, pid, shift, start, end) for policy in mode_balance for pid in mutable_people)):
            # A mutable whole duty fills all its staffed intervals. Cover needed in
            # any interval may require a place even if another is already staffed.
            staffing_limits[sid] = ([choices[sid, pid] for pid in mutable_people], places_to_fill)
        elif relative_fair_share and not can_cap and (not whole_duty or maximum_places > places_to_fill):
            staffing_choices.extend(choices[sid, pid] for pid in mutable_people)

    if not feasibility_only and options.supervision_spread_tiebreak and weekly_supervision_loads:
        def _add_period_supervision_spread(loads_by_sup, uppers_by_sup, worked_by_sup, label):
            sups = sorted(loads_by_sup)
            if len(sups) < 2:
                return
            upper = max(uppers_by_sup[sup] for sup in sups)
            if upper <= 0:
                return
            max_load = model.new_int_var(0, upper, f'{label}_max')
            min_load = model.new_int_var(0, upper, f'{label}_min')
            for sup in sups:
                load_expr = cp_model.LinearExpr.sum(loads_by_sup[sup])
                worked_terms = worked_by_sup[sup]
                if any((w == 1 if isinstance(w, int) else w.domain.min() == 1) for w in worked_terms):
                    model.add(max_load >= load_expr)
                    model.add(min_load <= load_expr)
                else:
                    active_vars = [w for w in worked_terms if not isinstance(w, int) and w.domain.max() > 0]
                    if not active_vars:
                        continue
                    worked = active_vars[0] if len(active_vars) == 1 else model.new_bool_var(f'{label}_worked')
                    if len(active_vars) > 1:
                        model.add_max_equality(worked, active_vars)
                    model.add(max_load >= load_expr).only_enforce_if(worked)
                    model.add(min_load <= load_expr).only_enforce_if(worked)
            spread_var = model.new_int_var(0, upper, label)
            model.add_max_equality(spread_var, [0, max_load - min_load])
            supervision_spread_terms.append(spread_var)

        for week_key in sorted(weekly_supervision_loads):
            _add_period_supervision_spread(
                weekly_supervision_loads[week_key],
                weekly_supervision_uppers[week_key],
                weekly_supervision_worked[week_key],
                'weekly_supervision_spread_tiebreak',
            )
        if len(weekly_supervision_loads) > 1:
            rota_loads = defaultdict(list)
            rota_uppers = defaultdict(int)
            rota_worked = defaultdict(list)
            for week_key in sorted(weekly_supervision_loads):
                for sup, sup_terms in weekly_supervision_loads[week_key].items():
                    rota_loads[sup].extend(sup_terms)
                    rota_uppers[sup] += weekly_supervision_uppers[week_key][sup]
                    rota_worked[sup].extend(weekly_supervision_worked[week_key][sup])
            _add_period_supervision_spread(rota_loads, rota_uppers, rota_worked, 'rota_supervision_spread_tiebreak')

    weekly_policies = [p for p in data['policies'] if p['definition']['rule']['kind'] == 'spread_evenly'
                       and p['definition']['rule'].get('within') == 'calendar_week'
                       and (p['definition']['severity'] == 'mandatory' or not feasibility_only)]
    if weekly_policies:
        def spread_people(shift, definition, a, b):
            sid = shift['id']
            return [participants[sid, pid] for pid in present_at(shift, a, b, True)]

        def spread_pair(sid, tid, pid):
            if sid in editable:
                return pairings.get((sid, tid, pid))
            return int(participants[sid, tid].get('supervisor_person_id') == pid)

        weekly_views = counting_views(data, weekly_policies)
        buckets = weekly_spread(data, shifts, focus, [*weekly_views, *supervision_limits], spread_people,
                                lambda sid, pid: choices[sid, pid] if (sid, pid) in decisions else 1,
                                spread_pair, control.check)
        for policy, sessions, opportunities, loads, start, end in buckets:
            mandatory = policy['definition']['severity'] == 'mandatory'
            if mandatory and not editable.isdisjoint(sessions):
                first_constraint = len(model.proto.constraints)
                add_weekly_spread(model, data, policy, sessions, opportunities, loads, start, end, control.check,
                                  **({'allowance': allowance} if allowance is not None and 'SUPERVISION_LEVEL' in breaches else {}))
                strict_constraints.update(range(first_constraint, len(model.proto.constraints)))
            elif not mandatory:
                breach = add_weekly_spread(model, data, policy, sessions, opportunities, loads, start, end,
                                           control.check, advisory=True)
                if breach is not None:
                    penalise(breach, policy, subject=pooled_anchor(sessions, selected, focus))

    if any(p['definition']['rule']['kind'] == 'supervision_continuity' for p in data['policies']):
        from .supervision_continuity import add_supervision_continuity_constraints
        add_supervision_continuity_constraints(
            model, data, shifts, choices, participants, pairings, focus, editable, penalise,
            strict_constraints, diagnostic_domains, variable_minima, feasibility_only, control.check,
        )

    control.check()
    from .cp_sat_workload import add_workload_limits
    # Workload and quota translators need to distinguish mutable sessions from
    # fixed draft/publication context.  Keep the full focus set for scoring and
    # live previews, but expose the actual write scope for context baselines.
    data['_generation_editable'] = editable
    add_workload_limits(model, data, by_person, pairings, penalise,
                        **({'allowance': allowance} if allowance is not None and ('MAX_DUTIES' in breaches or 'MAX_HOURS' in breaches) else {}))
    # Sessions where a mandatory rule may need an extra place keep no staffing cap.
    # A handover may need a qualified person beyond the requested staffing on either side.
    place_demand = set(handover_sessions)
    from .duty_runs import add_duty_run_constraints
    add_duty_run_constraints(model, data, choices, participants, decisions,
                             staffing_demand=place_demand if staffing_limits else None)
    control.check()
    from .cp_sat_quotas import add_quotas
    quota_shortfalls = []
    issues = add_quotas(model, data, by_person, penalise, diagnostic_proposal=diagnostic_proposal, leads=lead_terms,
                        score_items=None if feasibility_only else quota_items,
                        score_strengths=quota_strengths, target_group=fill_priority.target if fill_priority.enabled else None, strict_minima=strict_constraints,
                        diagnostic_domains=diagnostic_domains if variable_minima else None,
                        staffing_targets=staffing_targets if options.scoring.weights.rules else None,
                        staffing_demand=place_demand if staffing_limits else None,
                        structural_shortfalls=quota_shortfalls, candidates=evidence)
    if quota_shortfalls:
        shortages.extend(quota_shortfalls)
        publish_issues(quota_shortfalls, 'unresolved', 'preparing')
        result.update(diagnostics=shortages, diagnostics_complete=False)
    if issues:
        return {**result, 'status': 'invalid_inputs', 'issues': issues}
    from .cp_sat_goals import add_mandatory_balance_goals
    share_excess = []
    add_mandatory_balance_goals(model, data, choices, participants, focus, strict_constraints=strict_constraints,
                                kept_excess=share_excess if rule_check else None)
    # Handovers, quota contributions and duty-run continuations decide where a rule can need an extra place.
    for sid, (mutable_choices, limit) in staffing_limits.items():
        if sid not in place_demand:
            model.add(sum(mutable_choices) <= limit).with_name('duty:' + sid)
            capped = True
        elif relative_fair_share:
            staffing_choices.extend(mutable_choices)
    control.check()
    components = {}
    score_baseline = {}
    score_program = None
    from .fill_priority import (RoundBookings, eligible_trainee_pair, trainee_place_pairs,
                                trainee_place_rows, weighted_trainee_place_rows)
    place_shifts, place_pairs = {}, {}
    place_rows = []
    if not feasibility_only and any(trainee_place_ordinal(p['definition']['rule']) for p in order_rules):
        place_shifts = {sid: shift_lookup[sid] for sid in focus if sid in shift_lookup}
        place_pairs = {key: pair for key, pair in pairings.items() if key[0] in place_shifts}
        # A retained breach can survive generation. Keep the pairing constraints
        # intact, but do not count ineligible links in the weekly matching.
        credit_pairs = trainee_place_pairs(data, place_shifts, place_pairs, editable)
        for sid, pid, supervisor in list(credit_pairs):
            control.check()
            if (sid, pid) in decisions and (sid, supervisor) in decisions:
                continue
            duty = place_shifts[sid]
            if not eligible_trainee_pair(data, duty, effective_type_definition(data, duty), pid,
                    trainee_intervals(data, duty, participants[sid, pid]), participants[sid, supervisor],
                    presence(sid, supervisor)):
                del credit_pairs[sid, pid, supervisor]
        place_rows = trainee_place_rows(data, place_shifts, credit_pairs, order_rules, model)
    for (sid, pid), flag in tiered_trainee_flags.items():
        if flag is None:
            continue
        shift = shifts_by_id[sid]
        matching_pairs = [
            pair for supervisor, pair in sorted(pairs_by_trainee[sid, pid].items())
            if any(trainee_place_placement(policy, options.allocation_order) == 'tier'
                   for policy in trainee_place_policies(data, shift, pid, {supervisor}, order_rules).values())]
        if matching_pairs:
            model.add_max_equality(flag, matching_pairs)
        else:
            model.add(flag == 0)
    round_cell_counts = {}
    rounds = compile_rounds(model, data, shifts_by_id, editable, round_rules, pairings,
                            choices, participants, control.check, strict_constraints, verifying=_round_check, cell_counts=round_cell_counts, round_pools=round_pools,
                            optimise=not (feasibility_only or _for_reconciliation) or _round_check or _ranked_check)
    ranked = compile_ranked(data, shifts_by_id, editable, ranked_lines, choices, {
        **pairings, **{(sid, pid, q): None for sid, links in later_links.items() for pid, eligible in links['eligible'].items()
                       for q in eligible}}, participants, control.check)
    ranked_stages, ranked_constants, ranked_places, ranked_eligible, ranked_people = ranked
    ranked_holds = []
    if _ranked_check:
        turn_levels, _ = level_terms(model, ranked_people)
        ranked_stages = [(name, turn_levels.get(name, terms)) for name, terms in ranked_stages]
        ranked_holds = held_places(data, shifts_by_id, ranked_lines, ranked_places, choices, pairings, participants,
                                   editable)
    score_variable_start = len(model.proto.variables)
    score_constraint_start = len(model.proto.constraints)
    lead_group_losses, lead_turn_losses, duty_alternation_losses = [], [], []

    def compile_components(target_model, target_data, target_options, *, stability, staffing_targets=None,
                           lead_objectives=None, saved_source=None, alternation_losses=None):
        from .cp_sat_score_preferences import add_score_preferences
        from .cp_sat_goals import add_score_goals
        q = ScoreModel(target_model, target_options.scoring.model_dump())
        levels = target_options.scoring.strengths.model_dump()
        saved = saved_source is not None and bool(place_shifts)
        scored_places = weighted_trainee_place_rows(
            target_data, place_shifts, order_rules, target_options.allocation_order,
            compiled_rows=place_rows, choices=choices, participants=participants,
            math=q, bookings=RoundBookings(target_data, saved_source,
                fixed_choices=choices.keys() - decisions) if saved else None,
            saved_pairs=place_pairs if saved else None)
        place_items = []
        for policy, available, filled in scored_places:
            loss = q.ratio(q.maximum([0, available - filled]), available)
            place_items.append((levels[policy['definition'].get('strength', 'medium')], loss, q.positive(available)))
        parts = {'coverage': coverage_component(target_model, coverage_score_rows,
                    target_options.scoring.desired_cover_factor, check=control.check),
                 'rules': rule_component(target_model, target_data, choices, participants, score_breaches,
                     [(levels[level], loss, present) for (_, loss, present), level in zip(quota_items, quota_strengths)],
                     levels, combination_losses=combination_losses)}
        goal_presence, fixed_goals = [], []
        goals = add_score_goals(target_model, target_data, choices, participants, overtime_choices, pairings,
                               focus, levels, leads=lead_terms, presence=goal_presence,
                               fixed_goals=fixed_goals if staffing_targets is not None else None)
        if fixed_goals:
            staffing_targets.append(q.mean(fixed_goals))
        # Normalize exact goal weights; the complete component is inactive until focused work exists.
        fairness_numerator = fairness_denominator = 0
        from fractions import Fraction
        from math import gcd, lcm
        from functools import reduce
        fractions = [Fraction(str(w)) for w, _ in goals]
        weight_unit = lcm(*(weight.denominator for weight in fractions))
        weights = [int(weight * weight_unit) for weight in fractions]
        divisor = reduce(gcd, weights, 0) or 1
        numerator_bound = sum(weight // divisor * q.bounds(loss)[1] for weight, (_, loss) in zip(weights, goals))
        if numerator_bound >= 2**62:
            raise ScorePrecisionError('Fair-share weights exceed supported integer precision; simplify their ratios.')
        for weight, (_, loss), present in zip(weights, goals, goal_presence):
            weight //= divisor
            fairness_numerator += weight * loss
            fairness_denominator += weight * present
        parts['fairness'] = q.divide(fairness_numerator, fairness_denominator), q.positive(fairness_denominator)
        parts['preferences'] = add_score_preferences(target_model, target_data, choices, participants, pairings,
                                                     overtime_choices, by_person, levels, leads=lead_terms,
                                                     lead_objectives=lead_objectives, place_items=place_items,
                                                     alternation_losses=alternation_losses)
        baseline = {}
        if stability:
            loss, present, baseline = stability_component(target_model, {**snapshot, '_check_budget': control.check},
                                                         choices, overtime_choices, lead_terms, participants=participants)
            parts['stability'] = loss, present
        assigned = q.any([choice for (sid, _), choice in choices.items() if sid in focus])
        for name in ('fairness', 'preferences'):
            loss, present = parts[name]
            parts[name] = loss, q.minimum([present, assigned], 1)
        return parts, baseline, assigned

    if not feasibility_only:
        from .cp_sat_score import begin_score_program, finish_score_program
        from .fairness_distribution import PairLimitBudgetExceeded
        begin_score_program(model, score_variable_start)
        try:
            components, score_baseline, any_assignment = compile_components(
                model, data, options, stability=True, staffing_targets=staffing_targets,
                lead_objectives=(lead_group_losses, lead_turn_losses, editable),
                alternation_losses=duty_alternation_losses)
        except PairLimitBudgetExceeded as error:
            return {**result, 'status': 'invalid_inputs', 'issues': [error.issue]}
    weighted = []
    weighted_prefix = []
    if components:
        # Exact weighted ties prefer fewer assignments; one loss tick always outweighs every possible addition.
        focused_choices = [choice for (sid, _), choice in choices.items() if sid in focus]
        losses, loss_scale = weighted_component(model, components, options.scoring.weights.model_dump(), len(focused_choices) + 1)
        weighted_prefix = [('weighted_prefix', [losses[0]], 0)] if len(losses) > 1 else []
        weighted = [(len(focused_choices) + 1) * losses[-1] + sum(focused_choices)]
        result['weighted_loss_scale'] = loss_scale
        result['weighted_tie_multiplier'] = len(focused_choices) + 1
        if weighted_prefix:
            from math import isqrt
            result['weighted_loss_radix'] = isqrt(loss_scale // SCORE_SCALE)
    score_constraint_end = len(model.proto.constraints)
    diagnostic_objectives = {'diagnostic_minima': diagnostic_minima, 'diagnostic_minimum_depth': diagnostic_minimum_depth} if diagnostic_minima else {}
    # Coverage is immutable first priority. Neither legacy order nor tolerance can move or relax it.
    stage_tiers = {
        STAGE_ORDER[0]: [('coverage', coverage, 0)],
        STAGE_ORDER[1]: ([(name, terms, 0) for name, terms in diagnostic_objectives.items()]
                         if diagnostic_proposal else []),
        STAGE_ORDER[2]: [('desired_coverage', desired_coverage, 0)] if desired_coverage else [],
    }
    if rounds and round_pools:
        # Measure the smallest joint roster that supplies the explicit requests.
        # These two temporary source scores measure quantity only. The search
        # releases their destinations before distributing that work by turn.
        work = stage_tiers[STAGE_ORDER[1]]
        if requested_cover:
            work.append(('requested_cover_at_source', requested_cover, 0))
        if staffing_targets:
            work.append(('requested_work_at_source', staffing_targets, 0))
        # Minimise strict attendance once per assignment. The proof and
        # search share every (local week, group) count, including overlaps.
        attendance = {term.index: term for pool in round_pools.values() for term in pool}
        work.append(('weekly_staffing', list(attendance.values()), 0))
    stage_tiers[STAGE_ORDER[1]].extend((key, [-score], 0) for key, score in rounds)
    tier_list = [tier for stage in STAGE_ORDER for tier in stage_tiers[stage]]
    # Fix demand before choosing who fills it, so minimum-seat credits cannot block requested extra seats.
    for stage in STAGE_ORDER:
        tier_list.extend(fill_priority.fixed_objectives(stage))
        tier_list.extend(fill_priority.objectives(stage))
    if (staffing_choices or rounds) and staffing_targets:
        tier_list.append(('staffing_targets', staffing_targets, 0))
    tier_list.extend(first_trainee_place_objectives(place_rows, options.allocation_order, model, editable))
    if staffing_choices:
        # Independent requests may require extra places. Find the smallest roster
        # that meets those requests before sharing the work by weighted score.
        tier_list.append(('staffing', staffing_choices, 0))
    ranked_at = len(tier_list)
    # Cost each movable placement once, even if it conflicts with more than one protected duty.
    protection = list(transition_costs.values())
    if protection:
        tier_list.append(('transition_protection', protection, 0))
    if lead_group_losses:
        tier_list.append(('lead_priority_groups', lead_group_losses, 0))
    if lead_turn_losses:
        tier_list.append(('least_used_leads', lead_turn_losses, 0))
    if duty_alternation_losses:
        tier_list.append(('duty_alternation', duty_alternation_losses, 0))
    tier_list.extend(weighted_prefix)
    tier_list.append(('weighted', weighted, 0))
    if supervision_spread_terms and not feasibility_only:
        tier_list.append(('supervision_spread_tiebreak', supervision_spread_terms, 0))
    if ranked_stages:
        # Ranked fair turns choose only who takes a place. The priorities below them first run exactly as they would
        # without a ranked line, on the same model (the search adds the turn credits afterwards), which settles each
        # duty's places and links; the order then runs on those, and the same priorities run again over whoever the
        # order leaves open. A check reads the places from the roster.
        volume, links = [], []
        if not _for_reconciliation:
            volume = [(VOLUME_PREFIX + name, terms, tolerance) for name, terms, tolerance in tier_list[ranked_at:]]
            together = replaceable(data, shifts_by_id, ranked_lines, participants)
            if later_links or any(sid in editable and together(sid, supervisor) for sid, _, supervisor in pairings):
                # Its own terms are added with the order; until then any of the order's keep the stage in the list.
                links = [(KEPT_LINKS, ranked_stages[0][1], 0)]
        tier_list[ranked_at:ranked_at] = [*volume, *((name, terms, 0) for name, terms in ranked_stages), *links]
    boundary = DIAGNOSTIC_BOUNDARY if diagnostic_objectives and diagnostic_proposal else OBJECTIVE_BOUNDARY
    result['optimality_boundary'] = boundary + ' objective at one-millionth component resolution; full-candidate proof only.'
    if fill_priority.enabled:
        result['optimality_boundary'] += ' Configured fill-priority stages precede weighted quality.'
    if staffing_choices or capped:
        result['optimality_boundary'] += ' Requested work and minimum staffing precede weighted quality.'
    if desired_coverage:
        result['optimality_boundary'] += ' Required cover and mandatory minima precede desired cover; no coverage weight ratio applies.'
    if protection:
        result['optimality_boundary'] += ' Protected duties take precedence after coverage and staffing.'
    if lead_group_losses or lead_turn_losses:
        result['optimality_boundary'] += ' Lead priority and earlier turn counts precede weighted quality.'
    if ranked_stages:
        result['optimality_boundary'] += (' Ranked fair turns fill each tier, then the fewest turns, after cover,'
                                          " first places and requested work, keeping each duty's places and links.")
    objective_order = [name for name, _, _ in tier_list]
    objectives = [penalties for _, penalties, _ in tier_list]
    if diagnostic_proposal:
        result['diagnostic_objective_order'] = objective_order
    if feasibility_only:
        if greedy_repair:
            moves = [1 - choices[pair] for pair in sorted(greedy_placements & decisions)]
            additions = [choices[pair] for pair in sorted(decisions - greedy_placements)]
            repair_rows = []
            # Trainee places are a separate, optional search after a validated repair (generation.py), which bounds
            # the first stage by that repair's value and hints its placements.
            place_bound = snapshot.get('_repair_first_stage_bound')
            if any(trainee_place_ordinal(p['definition']['rule']) for p in order_rules):
                repair_shifts = {sid: shift_lookup[sid] for sid in focus if sid in shift_lookup}
                repair_pairs = trainee_place_pairs(data, repair_shifts, {
                    key: pair if place_bound is not None else 0
                    for key, pair in pairings.items() if key[0] in repair_shifts}, editable)
                if place_bound is not None:
                    repair_rows = trainee_place_rows(data, repair_shifts, repair_pairs, order_rules, model)
                else:
                    # Candidate keys determine which ordinals exist. Zero credits keep the first model unchanged.
                    # A rank with zero filled places still has a key, unlike an undersized group.
                    from .fill_priority import first_trainee_place_counts
                    rows = trainee_place_rows(data, repair_shifts, repair_pairs, order_rules)
                    control.repair_has_places = bool(first_trainee_place_counts(
                        _repair_place_rows(rows, options), 'tiered', editable))
            elif place_bound is None:
                control.repair_has_places = False
            stages = required_cover_repair_stages(model, desired_coverage, moves, additions, repair_rows, options,
                                                  editable)
            objective_order = [name for name, _, _ in stages]
            objectives = [terms for _, terms, _ in stages]
            # Validation below checks the first stage; each later one is a sum of place credits.
            model.minimize(cp_model.LinearExpr.sum(objectives[0]))
            if place_bound is not None:
                if len(stages) == 1:
                    return {**result, 'status': 'model_ready', 'optimality_proven': False, 'ranked_trainee_places': []}
                model.add(cp_model.LinearExpr.sum(objectives[0]) <= place_bound)
        else:
            # A gap or share-cap excess beside kept work is a fixed breach only when no permitted change removes it, so
            # prove the least. Without one the objective is zero. The structural proof captures the same objective.
            objectives = [[] if variable_minima else [*coverage, *share_excess]]
            model.minimize(cp_model.LinearExpr.sum(objectives[0]))
    # Compile score bounds with the full domains; only search mode fixes the dormant deficits.
    if not diagnostic_proposal and not (_round_check or _ranked_check):
        for index in diagnostic_domains:
            model.proto.variables[index].domain.clear()
            model.proto.variables[index].domain.extend([0, 0])
    if not round_rules and (selected != focus or protected_conflicts) and not feasibility_only:
        # The chosen sessions' own staffing stays strict: a shortfall there is a requirements conflict.
        result['loosened_constraints'] = keep_no_worse(model, {'duty:' + sid for sid in selected & editable}, strict_constraints)
    invalid = model.validate()
    if invalid:
        return {**result, 'status': 'model_invalid', 'message': invalid}
    if _on_objectives is not None:
        control.check()
        _on_objectives(model, tier_list)
        return {**result, 'status': 'model_ready', 'optimality_proven': False}
    if _on_model is not None:
        control.check()
        _on_model(model)
        return {**result, 'status': 'model_ready', 'optimality_proven': False}
    placement_model = dict(model=model, choices=choices, pairings=pairings, overtime_choices=overtime_choices,
                           lead_vars=lead_vars, participants=participants, diagnostic_domains=diagnostic_domains)
    if _for_reconciliation:
        # Reconciliation uses these constraints and does its own validation and reporting.
        if _round_check:
            placement_model['comparison_excess'] = comparison_excess
            placement_model['round_scores'] = rounds
            placement_model['round_cell_counts'] = round_cell_counts
        if _ranked_check:
            placement_model.update(objective_tiers=[(name, terms) for name, terms, _ in tier_list],
                                   ranked_holds=ranked_holds, ranked_constants=ranked_constants,
                                   round_pools=round_pools,
                                   ranked_eligible=ranked_eligible, coverage_deficits=sorted(coverage_deficits))
        return placement_model
    from .score import run_protection, saved_draft, saved_rota_score, saved_round_source, selected_audience
    # Public scores use the saved rota's context; measure once and reuse the unchanged before score.
    before_data = canonical_order({**snapshot, **snapshot.get('score_context', {}), '_check_budget': control.check})
    context_changed = any(before_data.get(key) != data.get(key) for key in ('wishes', 'lead_balance', 'fairness_history'))
    # The current draft's quota/fairness audience excludes this run's selection until Apply records it.
    run_audience = selected_audience(before_data)
    before_validation = (protected_validation if keep_all and protected_validation is not None and not context_changed
                         and not run_audience else evaluate(saved_draft(before_data, applied=False) if run_audience
                                                            else before_data, explain_findings=False, _skip_rounds=True))
    scoring = snapshot.get('generation_defaults') or options.model_dump(mode='json')
    scoring_started = time.monotonic()
    before_score = saved_rota_score(before_data, before_validation, scoring, applied=False)
    # Two proposal scores remain, in addition to the validation/summary allowance measured above.
    control.reserve_seconds += 2 * validation_reserve(data, time.monotonic() - scoring_started) / 3
    if not feasibility_only:
        from packages.contracts.schemas import GenerationOptions
        from .solver_resume import SEMANTIC_PREPARATION_KEYS
        from .score import publication_baseline
        publication_stability = publication_baseline(before_data) is not None
        footer_options = GenerationOptions.model_validate(scoring)
        score_model, footer_components, footer_assigned = model, components, any_assignment
        # A new seat can reserve other duties on the saved rota even with identical settings.
        saved_places = place_shifts and any(trainee_place_ordinal(p['definition']['rule'])
            and trainee_place_placement(p, footer_options.allocation_order) == 'weighted' for p in order_rules)
        if (saved_places or context_changed or run_protection(data) or footer_options.scoring != options.scoring
                or footer_options.allocation_order != options.allocation_order
                or footer_options.balance_measure != options.balance_measure):
            # Footer settings/history can differ from the search objective; record them without changing its model.
            # Run selection and search freezes constrain the search only; the footer scores the saved draft.
            score_model = model.clone()
            score_model._check_budget = control.check
            begin_score_program(score_model, score_variable_start)
            footer_data = {key: value for key, value in saved_draft(data).items()
                           if not key.startswith('_') or key in SEMANTIC_PREPARATION_KEYS}
            footer_data.update(snapshot.get('score_context', {}))
            footer_data.update(generation_options=footer_options.model_dump(mode='json'),
                _score_options=footer_options.model_dump(mode='json'),
                _allocation_strengths=footer_options.scoring.strengths.model_dump(), _check_budget=control.check,
                _supervision_commitments=data['_supervision_commitments'])
            try:
                footer_components, _, footer_assigned = compile_components(
                    score_model, footer_data, footer_options, stability=publication_stability,
                    saved_source=saved_round_source(before_data, scoring))
            except (ScorePrecisionError, PairLimitBudgetExceeded):
                footer_components = None
        if run_audience and footer_components is not None:
            def proposal_changes():
                # An empty edit must keep every attendee. With those people fixed, translate
                # the original flags and links once to check times, segments and counted pairs.
                differences = []
                for shift in shifts:
                    sid = shift['id']
                    if sid not in editable:
                        continue
                    control.check()
                    old = {p['person_id']: p for p in shift['participants']}
                    if any((sid, pid) not in choices for pid in old):
                        return 1
                    differences.extend(1 - choices[sid, pid] if pid in old else choices[sid, pid]
                                       for pid in by_shift[sid])
                    counted = counted_shifts.get(sid)
                    if counted:
                        trainees, caps, _ = counted
                        if sum(pid in old for pid in trainees) > sum(cap for pid, cap in caps.items() if pid in old):
                            return 1
                    pairs, overtime, leads = {}, {}, {}
                    for pid, seat in old.items():
                        if protects_existing(data, shift, seat):
                            continue
                        key = (sid, pid)
                        for field, variables, flags in (('overtime', overtime_choices, overtime),
                                                        ('team_lead', lead_vars, leads)):
                            if key in variables:
                                flags[key] = bool(seat.get(field))
                                differences.append(1 - variables[key] if flags[key] else variables[key])
                        supervisor = seat.get('supervisor_person_id')
                        for other, pair in pairs_by_trainee.get(key, {}).items():
                            if other != supervisor:
                                differences.append(pair)
                            elif participants[key].get('supervisor_person_id') != supervisor:
                                # Without this explicit pair the translated booking loses its link.
                                pairs[key] = supervisor
                                differences.append(1 - pair)
                    _, added, removed = _translate_participants(data, shift, old, participants,
                                                               pairs, overtime, leads, counted)
                    if added or removed:
                        return 1
                return footer_math.temporary('positive', [sum(differences)])

            # Only the reporting program selects between the draft and the applied audience.
            # Record current + changed * (proposed - current) without adding search variables.
            footer_math = ScoreModel(score_model)
            changed = proposal_changes()

            def saved_value(proposed, current):
                return {**footer_math.temporary('mul', [changed, proposed - current]), 'offset': current}

            for name, (loss, present) in footer_components.items():
                current = before_score['components'][name]['value']
                current_loss = round((1 - current) * SCORE_SCALE) if current is not None else 0
                footer_components[name] = saved_value(loss, current_loss), saved_value(present, int(current is not None))
        if footer_components is not None:
            score_program = finish_score_program(score_model,
                {name: pair for name, pair in footer_components.items()
                 if name != 'stability' or publication_stability}, footer_assigned)
            if score_program is not None:
                score_program['has_sessions'] = any(s['id'] in focus for s in shifts)
                score_program['publication_stability'] = publication_stability
                if run_audience:
                    score_program['scoped_edits'] = True
    return {
        'result': result,
        'data': data,
        'selected': selected,
        'editable': editable,
        'tolerated': tolerated,
        'gap_before': gap_before,
        'live_coverage': live_coverage,
        'score_program': score_program,
        'by_shift': by_shift,
        'decisions': decisions,
        'counted_shifts': counted_shifts,
        'objectives': objectives,
        'objective_order': objective_order,
        'components': components,
        'score_variable_start': score_variable_start,
        'score_constraint_start': score_constraint_start,
        'score_constraint_end': score_constraint_end,
        'evidence': evidence,
        'shortages': shortages,
        'original_validation': original_validation,
        'protected_conflicts': protected_conflicts,
        'locked_staffing': locked_staffing,
        # A share-cap finding belongs to a person, not a session: None stands for its session.
        'rule_check_gaps': (retained_gap_sessions | ({None} if share_excess else set())) if rule_check else set(),
        'score_baseline': score_baseline,
        'before_data': before_data,
        'context_changed': context_changed,
        'before_score': before_score,
        'scoring': scoring,
        **placement_model,
        'diagnostic_objectives': diagnostic_objectives,
        'round_pools': list(round_pools.values()),
        # Plain data only: a prepared model is stored and restored when a run resumes.
        'order_inputs': {'later_links': later_links, 'recorded': ranked_recorded} if ranked_stages else None,
        'ranked_constants': ranked_constants,
        'ranked_eligible': [[tier, list(pool), people] for (tier, pool), people in sorted(
            ranked_eligible.items(), key=repr)],
        'coverage_deficits': sorted(coverage_deficits),
        'coverage_floor_rows': coverage_floor_rows,
        'repair_shortfalls': repair_shortfalls,
    }


def set_diagnostic_mode(prepared, enabled):
    """Switch only the permitted shortfalls; assignments and safety ceilings keep the same model."""
    for index, maximum in prepared['diagnostic_domains'].items():
        domain = prepared['model'].proto.variables[index].domain
        domain.clear()
        domain.extend([0, maximum if enabled else 0])
    order, objectives = prepared['objective_order'], prepared['objectives']
    diagnostic_objectives = prepared['diagnostic_objectives']
    if diagnostic_objectives:
        index = order.index('coverage') + 1
        end = index + len(diagnostic_objectives) if order[index] in diagnostic_objectives else index
        order[index:end] = list(diagnostic_objectives) if enabled else []
        objectives[index:end] = list(diagnostic_objectives.values()) if enabled else []
        previous, current = (OBJECTIVE_BOUNDARY, DIAGNOSTIC_BOUNDARY) if enabled else (DIAGNOSTIC_BOUNDARY, OBJECTIVE_BOUNDARY)
        prepared['result']['optimality_boundary'] = prepared['result']['optimality_boundary'].replace(previous, current)
    prepared['result']['diagnostic_proposal'] = enabled
    if enabled:
        prepared['result']['diagnostic_objective_order'] = list(order)
    else:
        prepared['result'].pop('diagnostic_objective_order', None)


def named_loads(shift, people, counted):
    """Name each trainee of a counted duty: a saved supervisor with room, then the least loaded."""
    trainees, caps, _ = counted
    selected = set(people)
    saved = {p['person_id']: p.get('supervisor_person_id') for p in shift['participants']}
    room = {pid: cap for pid, cap in sorted(caps.items()) if pid in selected}
    named, waiting, loads = {}, [], defaultdict(int)
    for pid in trainees:
        if pid not in selected:
            continue
        current = saved.get(pid)
        if room.get(current, 0) > 0:
            named[pid] = current
            room[current] -= 1
            loads[current] += 1
        else:
            waiting.append(pid)
    for pid in waiting:
        available = [sup for sup, remaining in room.items() if remaining > 0]
        supervisor = min(available, key=lambda sup: (loads[sup], -room[sup], sup))
        named[pid] = supervisor
        room[supervisor] -= 1
        loads[supervisor] += 1
    return named


def _translate_participants(data, shift, people, participants, pairs, overtime, leads, counted):
    """Materialize attendance and its assignment details for both checkpoint and final edits."""
    sid = shift['id']
    old = {p['person_id']: p for p in shift['participants']}
    named = named_loads(shift, people, counted) if counted else {}

    proposed, additions = [], []
    for pid in people:
        original = old.get(pid)
        if original is not None and protects_existing(data, shift, original):
            proposed.append(old.pop(pid))
            continue
        key = (sid, pid)
        participant = dict(participants[key])
        if key in overtime:
            participant['overtime'] = bool(overtime[key])
        if pair := named.get(pid) or pairs.get(key):
            participant['supervisor_person_id'] = pair
        if key in leads:
            participant['team_lead'] = bool(leads[key])
        same = original and all(original.get(k) == participant.get(k) for k in
            ('start', 'end', 'participation', 'overtime', 'supervisor_person_id')) and (
            bool(original.get('team_lead')) == bool(participant.get('team_lead')))
        same = same and (original.get('segments') or []) == (participant.get('segments') or [])
        if same:
            proposed.append(old.pop(pid))
        else:
            proposed.append(participant)
            additions.append(participant)
    return proposed, additions, old


def checkpoint_assignments(prepared, values):
    return [[sid, pid] for (sid, pid), variable in sorted(prepared['choices'].items())
            if sid in prepared['selected'] and values[variable.index]]


def checkpoint_candidate(snapshot, prepared, values, assignments):
    pairs = {(sid, pid): supervisor for (sid, pid, supervisor), variable in sorted(prepared['pairings'].items())
             if values[variable.index]}
    overtime, leads = ({key: values[variable.index] for key, variable in prepared[field].items()}
                       for field in ('overtime_choices', 'lead_vars'))
    people = defaultdict(list)
    for sid, pid in assignments:
        people[sid].append(pid)
    additions, removals = [], []
    for shift in prepared['data']['shifts']:
        sid = shift['id']
        if sid not in prepared['editable']:
            continue
        _, added, removed = _translate_participants(prepared['data'], shift, people[sid],
            prepared['participants'], pairs, overtime, leads, prepared['counted_shifts'].get(sid))
        additions.extend({'shift_id': sid, 'participant': participant} for participant in added)
        removals.extend({'shift_id': sid, 'assignment_id': participant['id'], 'person_id': pid}
                        for pid, participant in removed.items())
    return {'status': 'candidate_with_gaps', 'checkpointed': True,
            'input_fingerprint': snapshot['fingerprint'], 'algorithm_version': COMPILER_VERSION,
            'additions': additions, 'removals': removals,
            'checkpoint_assignments': assignments, **scope_receipt(snapshot)}


def domain_contains(domain, value):
    return type(value) is int and any(domain[i] <= value <= domain[i + 1] for i in range(0, len(domain), 2))


def valid_decision_prefix(model, hint, size, *, check=None):
    if not isinstance(hint, (list, tuple)) or len(hint) != size:
        return False
    for index, value in enumerate(hint):
        if check is not None and index % 1000 == 0:
            check()
        if not domain_contains(model.proto.variables[index].domain, value):
            return False
    return True


def _generate(snapshot, time_budget_seconds, workers, control, options, feasibility_only, diagnostic_proposal,
              deterministic=False, _on_model=None, _on_objectives=None, resume_state=None, checkpoint=None,
              _diagnostic_continuation=False, _candidate_evidence=None, recovering_checkpoint=False,
              _prepared_cache=None):
    from .solver_resume import (checkpoint_strict_conflict, in_memory_preparation_key, _checked_resume_key, prepared_state,
                                restore, decompress_state, has_active_personal_scope)
    def check_resume():
        # Stop must restore an incumbent for score completion; cancellation must avoid decoding it.
        if control.cancelled():
            raise Cancelled()
        control.poll()
        control.check_stop_grace()
    check_resume()
    # Frozen rules must be compatible before advice expansion or any checkpoint can be trusted.
    from .input_manifest import duty_authority_changes, live_safety_scope_inputs, quota_advice_inputs
    checked = {'policies': [], **snapshot, '_check_budget': check_resume if resume_state else control.check}
    issues = compatibility_issues(checked)

    def prepare():
        return _prepare(snapshot, time_budget_seconds, workers, control, options, feasibility_only,
                        diagnostic_proposal, deterministic, _on_model, _on_objectives, _diagnostic_continuation,
                        _candidate_evidence, issues)

    if issues:
        return prepare(), None
    advice = quota_advice_inputs(checked)
    prepared_key = (resume_state or {}).get('key')
    overlay = (resume_state or {}).get('checkpoint') or {}
    resume_state = decompress_state(resume_state, check=check_resume)
    check_resume()
    key = _checked_resume_key(snapshot, options, feasibility_only, diagnostic_proposal, advice=advice)
    check_resume()
    prepared = None
    restore_key = key
    personal_scope = bool(resume_state) and has_active_personal_scope(snapshot)
    # A separate personal checkpoint must supply its own identity. Flat states have only one key.
    checkpoint_key = overlay.get('key', None if personal_scope and overlay else prepared_key)
    if prepared_key == checkpoint_key and _on_model is None and _on_objectives is None:
        if prepared_key and prepared_key != key and (personal_scope or resume_state.get('model')):
            restore_key = _checked_resume_key(snapshot, options, feasibility_only, diagnostic_proposal,
                                              legacy=True, advice=advice)
        prepared = restore(resume_state, restore_key, check=check_resume)
        # An older key can still match after a live selector overlay disappears.
        if prepared is not None and live_safety_scope_inputs(prepared['data']) != live_safety_scope_inputs(snapshot):
            prepared = None
        # Recheck only the relevant part of older private inputs, including a reverted
        # type change or qualification that the saved precheck saw but its key omitted.
        if prepared is not None:
            saved = prepared['data']
            if any(saved.get(k) != snapshot.get(k) for k in ('_series_write_types', '_duty_capabilities', '_duty_categories', '_duty_programmes', '_duty_places')):
                prior = {**checked, '_series_write_types': saved.get('_series_write_types'),
                         '_duty_categories': saved.get('_duty_categories', snapshot.get('categories', {})),
                         '_duty_places': saved.get('_duty_places'),
                         '_duty_programmes': saved.get('_duty_programmes', snapshot.get('programmes', {})),
                         '_duty_capabilities': saved.get('_duty_capabilities', snapshot.get('capabilities', {}))}
                if quota_advice_inputs(prior) != advice or duty_authority_changes(prior) != duty_authority_changes(checked):
                    prepared = None
    # A rejected model invalidates its entire checkpoint, even when an old key omitted
    # the changed authority. A model-less checkpoint can still identify its placements.
    if personal_scope and prepared is None:
        matching_keys = prepared_key and prepared_key == checkpoint_key == restore_key
        if resume_state.get('model') or not matching_keys:
            resume_state = None
    check_resume()
    memory_key = None
    if (_prepared_cache is not None and prepared is None and checkpoint is None and feasibility_only
            and not diagnostic_proposal and not _diagnostic_continuation and _on_model is None and _on_objectives is None):
        memory_key = in_memory_preparation_key(snapshot, options, feasibility_only, diagnostic_proposal, key=key)
        if memory_key is None:
            _prepared_cache.clear()
        elif (kept := _prepared_cache.get(memory_key)) is not None:
            prepared = _reuse_preparation(kept, control, check_resume)
        else:
            # A different input, setting, compiler, solver or tenant never reuses an older preparation.
            _prepared_cache.clear()
    reused = prepared is not None
    if prepared is None:
        prepared = prepare()
        if 'status' in prepared:
            return prepared, None
        if memory_key is not None:
            _keep_preparation(_prepared_cache, memory_key, prepared, control)
        if checkpoint is not None:
            control.phase('checkpoint_preparation')
        state = prepared_state(key, prepared) if checkpoint is not None else {'key': key, 'hint': []}
        if resume_state and resume_state.get('checkpoint_assignments'):
            state['checkpoint_assignments'] = resume_state['checkpoint_assignments']
        state['search_elapsed_seconds'] = control.search_spent
        if checkpoint is not None:
            checkpoint(state)
            control.phase('preparation')
    else:
        state = dict(resume_state) if resume_state is not None else {'key': key, 'hint': []}
        issues = prepared['result'].get('precheck_issues', [])
        for findings, classification in ((prepared['result'].get('issues', []), 'protected'),
                (prepared['result'].get('outside_scope_issues', []), 'outside_scope'),
                (prepared['shortages'], 'unresolved')):
            issues = precheck_issues(findings, classification, previous=issues)
        control.context['precheck_issues'] = issues
    diagnostic_proposal = diagnostic_proposal or bool(state.get('diagnostic_proposal'))
    set_diagnostic_mode(prepared, diagnostic_proposal)
    control.context['diagnostic_proposal'] = diagnostic_proposal
    state['diagnostic_proposal'] = diagnostic_proposal
    # The durable copy is already stored; callbacks only need changing hints and the final validated result.
    state.pop('model', None)
    state.pop('prepared', None)
    resume_state = None
    check_resume()
    prepared['result'] = copy.deepcopy(prepared['result'])
    conflict = checkpoint_strict_conflict(state, key, snapshot['fingerprint'])
    if conflict is None:
        state.pop('strict_conflict', None)
    else:
        prepared['result']['conflict'] = conflict
        prepared['result']['diagnostics'] = [*prepared['shortages'], conflict]
    check_resume()
    prepared['result']['preparation_reused'] = reused
    prepared['result']['effective_options'] = options.model_dump(mode='json')
    prepared['result']['solver_workers'] = workers
    prepared['data']['generation_options'] = options.model_dump(mode='json')
    prepared['data']['_check_budget'] = control.check
    prepared['before_data']['_check_budget'] = control.check

    def saved_assignment_pairs():
        return {tuple(pair) for pair in (state.get('checkpoint_assignments') or ())
                if isinstance(pair, (list, tuple)) and len(pair) == 2
                and all(isinstance(value, str) for value in pair)}

    def saved_assignment_choices(pairs):
        # Fixed bookings can share a constant index. Leave those and all derived choices to the model.
        return {prepared['choices'][pair].index: int(pair in pairs)
                for pair in sorted(prepared['decisions']) if pair[0] in prepared['selected']}

    def hint_saved_assignments(pairs):
        if not pairs:
            return
        model = prepared['model']
        solution_hint = model.proto.solution_hint
        hints = dict(zip(solution_hint.vars, solution_hint.values))
        hints.update(saved_assignment_choices(pairs))
        model.clear_hints()
        solution_hint = model.proto.solution_hint
        solution_hint.vars.extend(hints.keys())
        solution_hint.values.extend(hints.values())

    hint = state.get('hint', [])
    has_solution = state.get('has_solution', bool(hint))
    saved_pairs = saved_assignment_pairs() if not has_solution else set()
    saved_staffing = saved_pairs if not (feasibility_only or diagnostic_proposal) else set()
    needs_repair = bool(saved_staffing) and (
        not saved_staffing.isdisjoint(prepared['decisions'])
        or bool(prepared['repair_shortfalls']) and not saved_staffing.isdisjoint(prepared['choices'])
    )
    # A lease retry first tries to complete the exact saved placement, even if a previous attempt rebuilt its model.
    checkpoint_fixations = (saved_assignment_choices(saved_pairs)
                            if saved_pairs and (recovering_checkpoint or not needs_repair) else None)
    if needs_repair:
        hint_saved_assignments(saved_staffing)

    last_checkpoint = last_values = saved_hint = None
    confirmed = state.get('confirmed')
    if confirmed is None and state.get('provisional') is False and state.get('result'):
        confirmed = {name: state.get(name) for name in ('hint', 'has_solution', 'provisional', 'checkpoint_assignments', 'result')}
    confirmed_values = None

    def flush_incumbent():
        nonlocal last_checkpoint, saved_hint
        current = (state.get('hint'), state.get('provisional'), confirmed)
        if last_values is not None and current != saved_hint:
            state['search_elapsed_seconds'] = control.timings()['search_seconds']
            state['result'] = checkpoint_candidate(snapshot, prepared, last_values, state['checkpoint_assignments'])
            if confirmed is not None:
                if 'result' not in confirmed:
                    confirmed['result'] = (state['result'] if not state['provisional'] else
                                           checkpoint_candidate(snapshot, prepared, confirmed_values,
                                                                confirmed['checkpoint_assignments']))
                if state['provisional']:
                    state['confirmed'] = confirmed
                else:
                    state.pop('confirmed', None)
            checkpoint(state)
            last_checkpoint = time.monotonic()
            saved_hint = current

    def keep_hint(values):
        nonlocal last_values, confirmed, confirmed_values
        # Score arithmetic is completed outside the search budget before a proposal is validated.
        hint = values[:prepared['score_variable_start']]
        previously_provisional = state.get('provisional') is not False
        provisional = control.checkpoint_provisional and (previously_provisional or state.get('hint') != hint)
        state['hint'] = hint
        state['has_solution'] = True
        state['provisional'] = provisional
        state['checkpoint_assignments'] = checkpoint_assignments(prepared, values)
        last_values = values
        if not provisional and (confirmed is None or confirmed['hint'] != hint):
            confirmed = {'hint': hint, 'has_solution': True, 'provisional': False,
                         'checkpoint_assignments': state['checkpoint_assignments']}
            confirmed_values = values
        if (last_checkpoint is None or (previously_provisional and not provisional)
                or time.monotonic() - last_checkpoint >= CHECKPOINT_INTERVAL_SECONDS):
            flush_incumbent()

    def discard_model():
        _discard_model(prepared)
        control.release_memory()

    if checkpoint is not None:
        control.checkpoint_solution = keep_hint
        control.flush_checkpoint_solution = flush_incumbent
    try:
        result = _search(snapshot, time_budget_seconds, workers, control, options, feasibility_only,
                         diagnostic_proposal, deterministic, hint=hint, has_solution=has_solution,
                         checkpoint_fixations=checkpoint_fixations,
                         hint_verified=state.get('provisional') is False,
                         confirmed_hint=(confirmed or {}).get('hint'),
                         saved_staffing=saved_staffing, discard_model=discard_model,
                         record_strict_attempts=(options.on_conflict == 'report' and not feasibility_only
                                                 and not diagnostic_proposal and not _diagnostic_continuation), **prepared)
    finally:
        if memory_key is not None and control.full_model_witness:
            # A found schedule is written into the prepared rota. Only an unsolved preparation is reused.
            _prepared_cache.clear()
    if result['status'] == 'requirements_conflict' and checkpoint is not None and not _diagnostic_continuation:
        # A stopped strict proof keeps its prepared model and explanation so
        # "Continue anyway" can switch to diagnostic mode without rebuilding.
        checkpoint({**state, 'strict_conflict': result.get('conflict'),
                    'search_elapsed_seconds': control.search_spent})
    if (result['status'] == 'requirements_conflict' and _diagnostic_continuation and not feasibility_only and not diagnostic_proposal
            and prepared['diagnostic_domains']):
        diagnostic_budget = max(0, time_budget_seconds - result.get('_deterministic_search_seconds', 0))
        set_diagnostic_mode(prepared, True)
        control.context['diagnostic_proposal'] = True
        prepared['result']['preparation_reused'] = True
        prepared['result']['diagnostic_continued'] = True
        if result.get('conflict'):
            prepared['result']['conflict'] = result['conflict']
            prepared['result']['diagnostics'] = result['diagnostics']
            state['strict_conflict'] = result['conflict']
        prepared['model'].clear_hints()
        state.update(diagnostic_proposal=True, hint=[], has_solution=False)
        state.pop('provisional', None)
        state.pop('result', None)
        state.pop('confirmed', None)
        control.full_model_witness = False
        confirmed = confirmed_values = None
        last_checkpoint = last_values = saved_hint = None
        hint_saved_assignments(saved_assignment_pairs())
        if checkpoint is not None:
            checkpoint(state)
        result = _search(snapshot, diagnostic_budget, workers, control, options, feasibility_only,
                         True, deterministic, hint=[], has_solution=False, discard_model=discard_model, **prepared)
    if checkpoint is not None and (control.stopped or result['status'] in {'translation_error', 'model_invalid'}):
        flush_incumbent()
    # These callbacks hold the prepared rota, which holds the control: let go of it now, not at the next collection.
    control.checkpoint_solution = control.flush_checkpoint_solution = None
    result.pop('_deterministic_search_seconds', None)
    return result, state if checkpoint is not None else None


def _keep_preparation(cache, key, prepared, control):
    """Keep one clean preparation: the search narrows, bounds and hints the live model in place."""
    cache.clear()
    cache[key] = {'prepared': dict(prepared), 'model': prepared['model'].clone(),
                  'result': copy.deepcopy(prepared['result']), 'reserve_seconds': control.reserve_seconds}


def _reuse_preparation(kept, control, check):
    """The kept preparation with its model restored in place, so every prepared variable still refers to it."""
    check()
    prepared = dict(kept['prepared'])
    model = prepared['model']
    model.proto.copy_from(kept['model'].proto)
    model.rebuild_constant_map()
    prepared['result'] = copy.deepcopy(kept['result'])
    control.reserve_seconds = kept['reserve_seconds']
    control.preparation_reused = True
    check()
    return prepared


def _search(snapshot, time_budget_seconds, workers, control, options, feasibility_only, diagnostic_proposal,
            deterministic, *, hint, has_solution, result, data, selected, editable, tolerated, gap_before, choices, pairings,
            overtime_choices, lead_vars, participants, by_shift, decisions, counted_shifts, objectives, objective_order,
            components, score_variable_start, score_constraint_start, score_constraint_end, evidence, shortages,
            original_validation, protected_conflicts, locked_staffing, rule_check_gaps, score_baseline, before_data, context_changed,
            before_score, scoring, model, live_coverage, diagnostic_domains, diagnostic_objectives,
            coverage_floor_rows, repair_shortfalls, round_pools, coverage_deficits, order_inputs=None, ranked_constants=None,
            ranked_eligible=(), record_strict_attempts=False, score_program=None,
            hint_verified=False, confirmed_hint=None, checkpoint_fixations=None, saved_staffing=(), discard_model=None):
    from .cp_sat_score import SCORE_SCALE
    from .ranked_turns import KEPT_LINKS, VOLUME_PREFIX, order_reserve, start_order, unnamed_links
    from .score import publication_baseline, saved_rota_score, selected_audience
    if not deterministic:
        # Install the bounded search budget before proposal validation can poll a stopped continuation.
        control.search_budget = time_budget_seconds
        control.poll()
    in_scope, issues_where, kept_finding = _proposal_checks(data, selected, tolerated, gap_before, editable=editable)
    shifts = [shift for shift in data['shifts'] if not inactive(shift)]
    from packages.contracts.schemas import AutoscheduleAnimationSettings
    animation = AutoscheduleAnimationSettings.model_validate(snapshot.get('autoschedule_animation', {}))
    # Published context stays in the constraint model, never in the draft's live preview.
    focus = set(snapshot['focus_ids'])
    control.live_solutions({pair: variable for pair, variable in choices.items() if pair[0] in focus},
        {(s['id'], p['person_id']) for s in shifts if s['id'] in focus for p in s['participants']},
        live_coverage, animation.max_updates_per_second)
    if ((publication_baseline(before_data) is not None) != ((score_program or {}).get('publication_stability') is True)
            or selected_audience(before_data) and (score_program or {}).get('scoped_edits') is not True):
        score_program = None
    control.score_program, control.score_options = (score_program
        if control.has_progress or control.target_score is not None else None), scoring
    from .fairness import goal_groups, goal_people
    fair_share_active = any(goal_people(data, p)['who'] for group in goal_groups(data) for p in group)
    started = control.started
    prepared = time.monotonic()
    if control.search_ended is not None:  # a run that goes on after explaining a conflict, which has its own time
        control.search_began += prepared - control.search_ended
        control.search_ended = None
    control.phase('search')
    # A stopped continuation may still finish checking the decisions already saved.
    control.context.update(prepared_sessions=len(shifts), total_sessions=len(shifts))
    control.stage('preparing', **({'best_score': None} if control.has_progress
        and not isinstance((score_program or {}).get('goal_cost_checks'), list) else {}))
    result['model_size'] = {'variables': len(model.proto.variables), 'constraints': len(model.proto.constraints)}
    # A feasibility search has one stage; only the required-cover repair orders more.
    names = ['feasibility'] if feasibility_only and len(objectives) == 1 else objective_order
    control.context.update(time_limit_seconds=time_budget_seconds if deterministic else control.search_budget, search_started_seconds=prepared - control.started,
                           objective_names=names)
    # The search clock: wall seconds, or (deterministic) the work CP-SAT reports, summed over the solves so far.
    spent = [0.0]
    clock = (lambda: spent[0]) if deterministic else time.monotonic
    def new_solver(deficits=False):
        solver = cp_model.CpSolver()
        solver.parameters.num_workers = workers
        if deterministic:
            solver.parameters.random_seed = 1
        # Keep default probing: OR-Tools 9.15 can falsely reject feasible fairness arithmetic at level 0.
        # Retain the other measured presolve limits.
        solver.parameters.symmetry_level = 0
        solver.parameters.max_presolve_iterations = 1
        solver.parameters.find_big_linear_overlap = False
        if deficits:
            # Coverage and rule breaches are deficits whose best is usually 0: the core-based worker reaches it
            # 5-10x sooner than the LP worker (it rarely proves a best above 0; the plateau stop ends those).
            solver.parameters.subsolvers.append('core')
        return solver

    def set_solve_budget(solver, budget):
        if deterministic:
            # Work units decide; the wall-clock limit only guards against a runaway.
            solver.parameters.max_deterministic_time = budget
            budget = 60 + 20 * budget
        solver.parameters.max_time_in_seconds = budget

    solver = new_solver()
    deadline = clock() + time_budget_seconds if deterministic else None
    remaining_search = (lambda: deadline - clock()) if deterministic else control.remaining
    values, outcome, status, incumbent = None, {}, cp_model.UNKNOWN, []
    managed_search = not (deterministic or feasibility_only)
    managed_strict_search = managed_search and not diagnostic_proposal
    if record_strict_attempts:
        control.phase_timings['strict_probe_attempts'] = []

    def available_search():
        if control.stopped:
            return 0
        return remaining_search()

    def search_extended(extension_after):
        control.check()
        open_search = control.search_open()
        if open_search and control.search_budget > extension_after:
            return True
        if control.close_search is None:
            return False
        control.close_search(extension_after if open_search else float('inf'), control.search_spent)
        control.check()
        return control.search_open() and control.search_budget > extension_after
    strict_constraint_count = len(model.proto.constraints)
    strict_rounds = not feasibility_only and any(name.startswith('weekly_round:') for name in objective_order)
    quantity_tier = names.index('weekly_staffing') if 'weekly_staffing' in names else None
    source_tiers = {t for t, name in enumerate(names)
                    if name in ('requested_cover_at_source', 'requested_work_at_source')}
    quantity_fixed = False
    ranked_start = next((t for t, name in enumerate(names) if name.startswith('ranked_')), None)
    volume_tiers = {t for t, name in enumerate(names) if name.startswith(VOLUME_PREFIX)}
    request_start = min(source_tiers, default=quantity_tier)
    ranked_fixed = False
    quickest = None  # the shortest search that proved its priority: what one stage of the order should take
    warning_keys = set()

    def solver_warning(tier, kind, message):
        key = (names[tier], tier, kind)
        if key in warning_keys:
            return
        warning_keys.add(key)
        result.setdefault('warnings', []).append(message)

    def block_later_tiers():
        nonlocal coverage_gate_blocked
        coverage_gate_blocked = True
        coverage_tier = next((index for index, name in enumerate(names) if name == 'coverage'), None)
        if coverage_tier is None:
            return
        skipped = []
        for blocked in range(coverage_tier + 1, len(names)):
            if blocked in outcome and outcome[blocked].get('search_status') != 'NOT_RUN':
                continue
            skipped.append(names[blocked])
            if ranked_start is not None and blocked >= ranked_start and not ranked_fixed and (
                    names[blocked].startswith('ranked_') or names[blocked] == KEPT_LINKS):
                outcome[blocked] = {'tier': blocked, 'name': names[blocked], 'value': None, 'proven_optimal': False,
                                    'stopped_without_improvement': False, 'search_status': 'NOT_RUN'}
                continue  # Its terms are added only once the places are held.
            flat = cp_model.FlatIntExpr(cp_model.LinearExpr.sum(objectives[blocked]))
            value = (flat.offset + sum(coefficient * incumbent[variable.index]
                                      for variable, coefficient in zip(flat.vars, flat.coeffs))
                     if incumbent else None)
            outcome[blocked] = {'tier': blocked, 'name': names[blocked],
                               'value': value, 'proven_optimal': False,
                               'stopped_without_improvement': False, 'search_status': 'NOT_RUN'}
        if skipped and not any(warning.startswith('Skipped later stages after')
                               for warning in result.get('warnings', ())):
            result.setdefault('warnings', []).append(
                f"Skipped later stages after {stage_label(names[coverage_tier])}: "
                f"{', '.join(skipped)} were not run because coverage was not proven.")

    def constrain_shortfalls(candidate_model):
        # The seed must carry actual coverage shortfalls even if the next search times out.
        # Fill credits share each target across tiers, and fill costs are bounds until optimized.
        # Leave both free so the fill objectives can choose the credits and minimize their costs.
        for index, gaps in repair_shortfalls.items():
            control.check()
            candidate_model.add_max_equality(candidate_model.get_int_var_from_proto_index(index), [0, *gaps])

    def complete_score(fixations, *, measure_shortfalls=False):
        """Evaluate derived score variables at fixed coverage decisions, keeping a valid full-model hint."""
        control.check()
        completed = model.clone()
        completed.clear_objective()
        completed.clear_hints()
        if measure_shortfalls:
            constrain_shortfalls(completed)
        for offset, (index, value) in enumerate(fixations):
            if offset % 1000 == 0:
                control.check()
            domain = completed.proto.variables[index].domain
            if not domain_contains(domain, value):
                return None, cp_model.INFEASIBLE
            if len(domain) != 2 or domain[0] != domain[1]:
                domain.clear()
                domain.extend([value, value])
        # control.solve enforces diagnostic_seconds across completions, separately from search minutes.
        budget = options.diagnostic_seconds
        evaluator = new_solver()
        evaluator.parameters.num_workers = 1
        set_solve_budget(evaluator, budget)
        # Completion has its own finite allowance; every accepted candidate still passes canonical validation.
        control.phase('validation')
        try:
            completion_status = control.solve(evaluator, completed, None)
        finally:
            control.phase('search')
        if deterministic:
            spent[0] += control.last_solve_deterministic_time
        if completion_status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            control.full_model_witness = True
        return evaluator, completion_status

    def keep_incumbent(solution=None):
        """Read the solution and hint all of it, so the next objective starts from a complete, valid schedule.
        A partial or stale hint (one that breaks the previous objective's bound) left each objective searching
        for any solution for minutes, so the plateau stop never started."""
        solution = solver.response_proto.solution if solution is None else solution
        found = [{key: solution[x.index] for key, x in sorted(variables.items())}
                 for variables in (choices, pairings, overtime_choices, lead_vars)]
        control.found_rota = True
        control.poll()  # Notice Stop between the long steps around a solve, without dropping the solution just found.
        incumbent[:] = solution
        model.clear_hints()
        hint = model.proto.solution_hint
        hint.vars.extend(range(len(incumbent)))
        hint.values.extend(incumbent)
        if control.checkpoint_solution is not None:
            control.checkpoint_solution(incumbent.copy())
        return found

    compiled_score_complete = True
    split_coverage = True
    if has_solution or (checkpoint_fixations is not None and not control.stopped):
        if has_solution and (not isinstance(hint, (list, tuple)) or len(hint) != score_variable_start):
            return {**result, 'status': 'translation_error', 'weighted_status': 'UNKNOWN',
                    'message': 'The saved solution no longer satisfies its prepared model.'}
        if available_search() <= 0:
            control.stage('scoring')
        evaluator, completion_status = complete_score(
            enumerate(hint) if has_solution else sorted(checkpoint_fixations.items()),
            measure_shortfalls=not has_solution and bool(saved_staffing))
        if completion_status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            solver = evaluator
            values, pairs, overtime_values, lead_values = keep_incumbent()
        elif (completion_status == cp_model.UNKNOWN and has_solution and available_search() <= 0 and
              (hint_verified or valid_decision_prefix(model, confirmed_hint, score_variable_start, check=control.check))):
            values, pairs, overtime_values, lead_values = keep_incumbent(hint if hint_verified else confirmed_hint)
            compiled_score_complete = False
        elif completion_status == cp_model.INFEASIBLE:
            if has_solution:
                return {**result, 'status': 'translation_error', 'weighted_status': 'UNKNOWN',
                        'message': 'The saved solution no longer satisfies its prepared model.'}
            # Rebuilt assignment pairs can still seed repair or broader search after their fixations are released.
        elif completion_status == cp_model.UNKNOWN and control.search_open():
            # Use the remaining search budget on the full model. A coverage-only solve would
            # need another completion after the bounded attempt to finish the saved assignments.
            split_coverage = False
        else:
            return {**result, 'status': 'model_invalid' if completion_status == cp_model.MODEL_INVALID else
                    'unknown_time_limit' if feasibility_only else 'needs_more_time', 'weighted_status': 'UNKNOWN',
                    'candidate_evidence': evidence}

    if (values is None and saved_staffing and not saved_staffing.isdisjoint(choices)
            and available_search() > 0 and not control.clock_stop_due()):
        repair = model.clone()
        repair.clear_objective()
        repair.clear_hints()
        constrain_shortfalls(repair)
        variables = repair.proto.variables
        saved_duties = {sid for sid, _ in saved_staffing}
        for shift in shifts:
            control.check()
            sid = shift['id']
            if sid not in saved_duties:
                continue
            for pid in by_shift[sid]:
                pair = sid, pid
                if pair in decisions and not trainee_intervals(data, shift, participants[pair]):
                    domain = variables[choices[pair].index].domain
                    assigned = int(pair in saved_staffing)
                    domain.clear()
                    domain.extend([assigned, assigned])
        # Keep a share of the existing allowance for unrestricted search even if repair times out.
        budget = min(options.diagnostic_seconds, available_search() / 2)
        if budget > 0:
            repair_solver = new_solver()
            set_solve_budget(repair_solver, budget)
            control.stage('finding')
            repair_status = control.solve(repair_solver, repair, 'repair')
            if deterministic:
                spent[0] += control.last_solve_deterministic_time
            if repair_status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                # The restricted solve gives a full-model incumbent, never a global objective proof.
                solver, status = repair_solver, cp_model.FEASIBLE
                control.full_model_witness = True
                if control.first_solution_seconds is None:
                    control.first_solution_seconds = time.monotonic() - control.started
                values, pairs, overtime_values, lead_values = keep_incumbent()
        del repair, variables

    # Two passes over the priorities. The first searches a shortlist of candidates per duty (a few times its places,
    # spread so everyone gets a similar number of chances, always with whoever is there now and enough people with
    # each required skill or lead permission): the other choices are fixed to "not assigned", so presolve drops them
    # and the search works on a model the size of the rota rather than of people x duties. The second pass lets
    # every candidate back in and improves each priority from that schedule, never making an earlier one worse.
    # Every rule is in the model in both passes; the shortlist only narrows who the first pass may choose.
    shortlist_started = time.monotonic()
    # A completed incumbent goes straight to the full model or, after Stop, to validation.
    width = options.shortlist_width if values is None and not control.stopped and not strict_rounds else 0
    if width:
        control.phase('preparation')
    shortlist_shifts = sorted(shifts, key=lambda s: (aware(s['start']), s['id'])) if width else ()
    chances, shortlisted = defaultdict(int), {*snapshot.get('_greedy_placements', ()), *snapshot.get('_repair_hint', ())}
    for shift in shortlist_shifts:
        control.check()
        sid = shift['id']
        people = [pid for pid in by_shift[sid] if (sid, pid) in decisions]
        if not people:
            continue
        definition, start, end = effective_type_definition(data, shift), aware(shift['start']), aware(shift['end'])
        lead = leadership.summary(data, shift) or {}
        places = max([1] + [max(r['minimum'], r['target'] or 0) for r in definition['requirements']]) + lead.get('minimum', 0)
        present = {p['person_id'] for p in shift['participants']}
        people.sort(key=lambda pid: (pid not in present, chances[pid], zlib.crc32(f'{sid}:{pid}'.encode())))
        chosen = people[:width * places + 2]
        needs = [(clause['minimum'], lambda pid, c=clause['capability_id']: c in capabilities_for(data, pid, shift, start, end))
                 for r in definition['requirements'] for clause in r['capabilities']]
        if lead.get('minimum'):
            needs.append((lead['minimum'], lambda pid: lead_qualified(data, pid, shift, lead, start, end)))
        for minimum, able in needs:
            short = width * minimum - sum(map(able, chosen))
            chosen += [pid for pid in people if pid not in chosen and able(pid)][:max(0, short)]
        for pid in chosen:
            chances[pid] += 1
            shortlisted.add((sid, pid))
    left_out = {}
    if width:
        for index, key in enumerate(sorted(decisions - shortlisted)):
            if index % 1000 == 0:
                control.check()
            left_out[choices[key].index] = choices[key].domain.flattened_intervals()
    shortlisted_at = time.monotonic()
    control.phase_timings['shortlist_preparation_seconds'] = (
        control.phase_timings.get('shortlist_preparation_seconds', 0) + (shortlisted_at - shortlist_started))
    control.phase('search')
    control.context['search_started_seconds'] = shortlisted_at - control.started

    def narrow(on):
        variables = model.proto.variables
        for offset, (index, domain) in enumerate(sorted(left_out.items())):
            if offset % 1000 == 0:
                control.check()
            target = variables[index].domain
            target.clear()
            target.extend([0, 0] if on else domain)

    def floor():
        """The objective's least possible value from the variables' full domains (0 for a sum of penalties)."""
        objective, variables = model.proto.objective, model.proto.variables
        low = int(objective.offset)
        for ref, coefficient in zip(objective.vars, objective.coeffs):
            index = ref if ref >= 0 else -ref - 1
            domain = left_out.get(index) or list(variables[index].domain)  # the proto field has no negative indexing
            lo, hi = (domain[0], domain[-1]) if ref >= 0 else (-domain[-1], -domain[0])
            low += min(coefficient * lo, coefficient * hi)
        return low

    def current():
        """The objective's value for the schedule in hand."""
        objective = model.proto.objective
        return int(objective.offset) + sum(c * (incumbent[r] if r >= 0 else -incumbent[-r - 1])
                                      for r, c in zip(objective.vars, objective.coeffs))

    def fix(flag, value):
        model.proto.variables[flag.index].domain.clear()
        model.proto.variables[flag.index].domain.extend([value, value])
        # Bound switches are bookkeeping, not assignment decisions. Keep the
        # complete incumbent hint consistent when a bound is added or retired.
        fix_hint(flag, value)

    def fix_hint(flag, value):
        if incumbent:
            hint = model.proto.solution_hint
            if flag.index == len(incumbent):
                incumbent.append(value)
                hint.vars.append(flag.index)
                hint.values.append(value)
            else:
                incumbent[flag.index] = value
                hint.values[flag.index] = value
    bounds = defaultdict(list)  # tier -> the switches of the bounds that keep it at its best so far

    def bound(tier, objective, value):
        """Keep this priority at `value` or better from now on (replacing its earlier bound)."""
        for flag in bounds.pop(tier, []):
            fix(flag, 0)
        flag = model.new_bool_var(f'priority_bound:{tier}')
        fix(flag, 1)
        model.add(objective <= value).only_enforce_if(flag)
        bounds[tier].append(flag)

    # A constant objective still needs a hard-feasibility solve before any
    # incumbent or optimality receipt exists (for example an empty locked rota).
    searched = [tier for tier, penalties in enumerate(objectives) if penalties or feasibility_only] or [0]
    if names[searched[0]].startswith('fill:'):
        searched.insert(0, 0)  # Establish a feasible incumbent before spending optional fill time.
    if control.stopped and values is not None:
        searched = []
    fill_budget = None
    fill_budget_total = control.search_budget
    fill_spent = 0
    first_round_share = options.first_round_fill_time_share
    coverage_gate_blocked = False
    fill_tiers_present = any(name.startswith('fill:') for name in names)
    if fill_tiers_present:
        fill_budget = available_search() * options.fill_tier_time_share

    def extend_fill_budget(allocated_budget):
        nonlocal fill_budget, pass_fill_start, fill_budget_total
        if fill_budget is not None and managed_search and allocated_budget > fill_budget_total:
            fill_extension = (allocated_budget - fill_budget_total) * options.fill_tier_time_share
            fill_budget += fill_extension
            if pass_fill_start is not None:
                pass_fill_start += fill_extension * (0.5 if shortlist else 1)
            fill_budget_total = allocated_budget

    for shortlist in [True, False] if left_out and values is None else [False]:
        if control.stopped or coverage_gate_blocked or not compiled_score_complete:
            break  # More search cannot replenish the time to complete a score.
        narrow(shortlist)
        if values is None:
            status = cp_model.UNKNOWN
        pending_tiers = deque(searched)
        exhausted = None
        pass_fill_start = None
        pass_fill_spent = 0
        while pending_tiers or exhausted is not None:
            control.check()
            control.cover_open = any(names[t] == 'coverage' and not outcome.get(t, {}).get('proven_optimal') for t in searched)
            if not control.search_open():
                break
            if exhausted is not None:
                first_deferred, extension_after = exhausted
                extension_after = max(extension_after, control.search_used())
                if not pending_tiers or control.search_budget > extension_after:
                    if not search_extended(extension_after):
                        break
                    exhausted = None
                    coverage_gate_blocked = False
                    pending_tiers = deque(t for t in searched if t >= first_deferred)
            tier = pending_tiers.popleft()
            coverage_tier = next((index for index, name in enumerate(names) if name == 'coverage'), None)
            if (values is not None and coverage_tier is not None and tier > coverage_tier and coverage_tier in searched
                    and not outcome.get(coverage_tier, {}).get('proven_optimal')):
                if shortlist:
                    break
                block_later_tiers()
                break
            if ranked_fixed and tier in volume_tiers:
                continue  # Its places are held; more search time goes to the order.
            fix_ranked = ranked_start is not None and tier >= ranked_start and not ranked_fixed
            if shortlist and fix_ranked:
                break  # Places are held only once every candidate was considered.
            if (tier == request_start or quantity_tier is not None and tier > quantity_tier and not quantity_fixed
                    or fix_ranked):
                # The volume stages need no proof: the order is proven for the places they settled, as it is in a check.
                if not all(outcome.get(t, {}).get('proven_optimal') for t in searched
                           if t < tier and t not in volume_tiers):
                    if managed_search and exhausted is not None:
                        pending_tiers.clear()
                        continue  # Wait for Add time at the earliest unfinished tier.
                    break
            if tier == request_start or fix_ranked:
                # Match independent validation. A tied seat-minute or quota
                # total cannot move a shortfall to another interval or person.
                if incumbent:
                    for index in sorted(set(coverage_deficits).union(diagnostic_domains)):
                        control.check()
                        model.add(model.get_int_var_from_proto_index(index) <= incumbent[index])
            if quantity_tier is not None and tier > quantity_tier and not quantity_fixed:
                # The source schedule is a witness of requested volume, never a
                # hard destination. Keep actual work in each pool, releasing the
                # temporary bounds before choosing first, second and later places.
                for pool in round_pools:
                    model.add(sum(pool) == sum(incumbent[x.index] for x in pool))
                for t in source_tiers:
                    for flag in bounds.pop(t, []):
                        fix(flag, 0)
                quantity_fixed = True
            if fix_ranked:
                # Hold every duty's places and links as the rota without the order has them, then release the stages
                # that settled them, so a tier or turn changes only who takes a place (ranked_turns._prove does the same).
                for t in volume_tiers:
                    for flag in bounds.pop(t, []):
                        fix(flag, 0)
                if unnamed := unnamed_links(order_inputs['recorded'], choices, pairings, incumbent):
                    evaluator, completion_status = complete_score(
                        (x.index, 1 if key in unnamed else incumbent[x.index])
                        for variables in (choices, pairings, overtime_choices, lead_vars)
                        for key, x in sorted(variables.items()))
                    if completion_status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                        solver = evaluator
                        values, pairs, overtime_values, lead_values = keep_incumbent()
                order_terms, added = start_order(
                    model, data, {shift['id']: shift for shift in shifts}, editable, choices, pairings, participants, by_shift,
                    counted_shifts, incumbent, control.check, **order_inputs)
                objectives = [order_terms.get(name, terms) for name, terms in zip(names, objectives)]
                for variable, value in added:
                    fix_hint(variable, value)
                ranked_fixed = True
            if outcome.get(tier, {}).get('proven_optimal'):
                if tier not in bounds:  # dropped while an earlier priority improved, which it survived unchanged
                    bound(tier, sum(objectives[tier]), outcome[tier]['value'])
                continue  # proven for every candidate already
            if not shortlist and values is not None:
                # Widening improves each priority in order as the priorities say: a later one may give way (its
                # bound is dropped and set again when its turn comes), an earlier one never does.
                for later in [t for t in bounds if t > tier]:
                    for flag in bounds.pop(later):
                        fix(flag, 0)
            objective = cp_model.FlatIntExpr(cp_model.LinearExpr.sum(objectives[tier]))
            model.minimize(objective)
            control.check()
            allocated_budget = control.search_budget
            extend_fill_budget(allocated_budget)
            is_fill = names[tier].startswith('fill:')
            if is_fill and values is not None and (options.fill_tier_time_share == 0
                    or fill_budget is not None and fill_budget - fill_spent <= 0):
                outcome[tier] = {'tier': tier, 'name': names[tier], 'value': round(current()),
                                 'proven_optimal': False, 'stopped_without_improvement': False,
                                 'search_status': 'NOT_RUN'}
                if not shortlist and managed_search and options.fill_tier_time_share:
                    exhausted = exhausted or (tier, allocated_budget)
                continue
            if values is not None:
                bound(tier, objective, current())
                control.check()
            if values is not None and current() <= floor():
                best = round(current())
                outcome[tier] = {'tier': tier, 'name': names[tier], 'value': best, 'proven_optimal': True,
                                 'stopped_without_improvement': False}
                bound(tier, objective, best)
                continue
            control.check()
            remaining = available_search()
            if exhausted is not None and control.search_budget > max(exhausted[1], control.search_used()):
                continue  # A control poll during setup found more time for an earlier tier.
            if remaining <= 0:
                if not control.search_open():
                    break
                control.mark_stop('time_limit')
                if shortlist or not managed_search:
                    break
                exhausted = exhausted or (tier, control.search_budget)
                pending_tiers.clear()
                continue
            allocated_budget = control.search_budget
            extend_fill_budget(allocated_budget)
            # Every priority left in this pass gets a fair share of the time, so the last ones are always reached;
            # time a priority does not need (a proven optimum, no better schedule for a while) goes to the rest.
            # Priorities before a ranked order share the time as if the order were not there; the stages that settle its
            # places leave it the time it needs.
            before_order = ranked_start is not None and tier < ranked_start
            open_tiers = [t for t in searched if not outcome.get(t, {}).get('proven_optimal')
                          and not (before_order and t >= ranked_start)]
            shared = remaining - (order_reserve(remaining, sum(t >= ranked_start for t in searched), quickest or 0)
                                  if tier in volume_tiers else 0)
            share = shared / (sum(1 for t in open_tiers if t >= tier) + (len(open_tiers) if shortlist else 0))
            # Coverage and rule breaches are deficits whose best is usually 0: the core-based worker reaches it
            # 5-10x sooner. The wall-clock shortlist pays one cold start; deterministic work budgets
            # and the full-candidate pass retain the core/portfolio fallback.
            deficit = names[tier] in {'coverage', 'desired_coverage', 'rules'}
            diagnostic_desired = diagnostic_proposal and names[tier] == 'desired_coverage'
            limit = (shared * (.5 if shortlist else 1)
                     if names[tier] in {'coverage', 'desired_coverage'} or values is None
                     # An unproven order is no result, so it never waits for the priorities that run again after it.
                     or names[tier].startswith('ranked_') else share)
            if names[tier] == 'desired_coverage' and fill_budget is not None:
                limit = min(limit, max(0, remaining - max(0, fill_budget - fill_spent)))
            if is_fill:
                if fill_budget is None:
                    fill_budget = remaining * options.fill_tier_time_share
                fill_remaining = max(0, fill_budget - fill_spent)
                fill_ahead = [names[t] for t in open_tiers if t >= tier and names[t].startswith('fill:')]
                fill_count = len(fill_ahead)
                open_fill = fill_count
                if shortlist:
                    open_fill += sum(names[t].startswith('fill:') for t in open_tiers)
                even_limit = min(limit, fill_remaining / open_fill)
                if first_round_share:
                    # Leave non-fill stages their share of the time still available in this pass.
                    fair_fill_allowance = share * fill_count
                    if pass_fill_start is None:
                        pass_fill_start = min(fair_fill_allowance, fill_budget * 0.5 if shortlist else fill_remaining)
                    pass_fill_remaining = max(0, pass_fill_start - pass_fill_spent)
                    pass_cap = min(pass_fill_remaining, fill_remaining, fair_fill_allowance)
                    first_ahead = sum(name.startswith(FIRST_TRAINEE_STAGE_PREFIX) for name in fill_ahead)
                    if names[tier].startswith(FIRST_TRAINEE_STAGE_PREFIX):
                        limit = min(pass_cap, max(even_limit, pass_cap / fill_count, pass_cap * first_round_share))
                    elif first_ahead:
                        # Anchor the reserve so earlier stages cannot erode the time set aside for first places.
                        reserve = min(pass_fill_remaining, pass_fill_start * (1 - (1 - first_round_share) ** first_ahead))
                        limit = min(even_limit, (pass_fill_remaining - reserve) / (fill_count - first_ahead))
                    else:
                        limit = min(even_limit, pass_cap)
                else:
                    limit = even_limit
                if limit <= 0 and values is not None:
                    outcome[tier] = {'tier': tier, 'name': names[tier], 'value': round(current()),
                                     'proven_optimal': False, 'stopped_without_improvement': False,
                                     'search_status': 'NOT_RUN'}
                    if not shortlist and managed_search and options.fill_tier_time_share:
                        exhausted = exhausted or (tier, allocated_budget)
                    continue  # The incumbent bound above preserves this tier while quality uses the reserve.
            # Reallocate extensions in tier order and preserve the configured fill share.
            extend_slice = exhausted is None and not is_fill and not (
                names[tier] == 'desired_coverage' and fill_budget is not None and options.fill_tier_time_share)
            strict_attempt = record_strict_attempts and values is None
            first_candidate_wall = managed_strict_search and values is None
            protected = remaining - limit
            until = clock() + limit
            attempted = False
            short_slice = False
            trials = ([True] if shortlist and not deterministic else [True, False]) if deficit and values is None else [deficit]
            while trials:
                core = trials.pop(0)
                trial_solver = new_solver(core)
                split_core = core and values is None and (not shortlist or deterministic)
                budget = max(0, limit / 2 if split_core else until - clock())
                # A diagnostic required-cover hint can leave all desired seats empty. Presolve the
                # desired search under the required-cover bound even when the hint is complete.
                trial_solver.parameters.cp_model_presolve = shortlist or values is None or diagnostic_desired
                control.context.update(tier=tier, candidates='shortlist' if shortlist else 'all')
                control.stage("finding" if values is None else "improving", tier=tier)
                # Give diagnostic desired cover its allocated slice so the inherited hint cannot trigger a plateau.
                control.stall_seconds = (None if feasibility_only or deterministic or names[tier] == 'coverage' or diagnostic_desired
                                         else options.stop_without_improvement_seconds or None)
                # Widen the provisional shortlist on its ordinary plateau. Spend the fairness extension
                # comparing every eligible candidate, not polishing an artificially restricted audience.
                control.fairness_plateau = fair_share_active and names[tier] == 'weighted' and not shortlist and not feasibility_only and not deterministic
                control.fairness_stall_seconds = options.fairness_plateau_seconds
                control.fairness_loss = components['fairness'][0] if control.fairness_plateau and 'fairness' in components else None
                search_model = model
                # The joint witness must already satisfy the full model when projection starts its Stop grace.
                if (split_coverage and components and names[tier] in {'coverage', 'desired_coverage'}
                        and '_group_witness_population' not in snapshot):
                    # Only total, derived score arithmetic is omitted; every hard constraint remains in this clone.
                    control.check()
                    search_model = model.clone()
                    for index in range(score_constraint_start, score_constraint_end):
                        if index % 1000 == 0:
                            control.check()
                        constraint = search_model.proto.constraints[index]
                        constraint.copy_from(type(constraint)())
                if first_candidate_wall:
                    # Recheck at admission so setup and operator extensions do not change the reserved remainder.
                    budget = available_search() - protected - (limit / 2 if split_core else 0)
                    if budget <= 0:
                        break
                set_solve_budget(trial_solver, budget)
                # Native initialization/termination can exceed its requested time limit. Once a full-model
                # incumbent exists, do not spend the final-check reserve on an improvement slice shorter than
                # the largest observed time to a first incumbent. This estimate includes initial search.
                if (values is not None and not deterministic
                        and min(budget, control.remaining(control.reserve_seconds)) < control.incumbent_latency_seconds):
                    if control.search_open():
                        control.mark_stop('time_limit')
                        short_slice = True
                    status = cp_model.UNKNOWN
                    break
                solver = trial_solver
                attempted = True
                solve_started = clock()
                if strict_attempt:
                    attempt_started = time.monotonic() if deterministic else control.search_spent
                control.checkpoint_provisional = search_model is not model
                control.extend_search_slice = extend_slice
                try:
                    status = control.solve(solver, search_model, tier)
                finally:
                    control.extend_search_slice = True
                    control.checkpoint_provisional = False
                if strict_attempt:
                    attempt_ended = time.monotonic() if deterministic else control.search_spent
                    control.phase_timings['strict_probe_attempts'] = [
                        *control.phase_timings['strict_probe_attempts'],
                        {'candidates': control.context['candidates'], 'core': core,
                         'seconds': attempt_ended - attempt_started, 'status': solver.status_name(status),
                         **({'stop_reason': control.last_search_stop_reason} if control.last_search_stop_reason else {})}]
                if deterministic:
                    spent[0] += control.last_solve_deterministic_time
                if names[tier] == 'coverage' and values is not None and status in (cp_model.UNKNOWN, cp_model.INFEASIBLE):
                    break
                if status == cp_model.OPTIMAL:
                    elapsed = max(0, clock() - solve_started)
                    quickest = elapsed if quickest is None else min(quickest, elapsed)
                if is_fill:
                    fill_elapsed = max(0, clock() - solve_started)
                    fill_spent += fill_elapsed
                    pass_fill_spent += fill_elapsed
                if status == cp_model.MODEL_INVALID:
                    return {**result, 'status': 'model_invalid', 'weighted_status': 'UNKNOWN', 'optimality_proven': False}
                if search_model is not model and status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                    solution = solver.response_proto.solution
                    evaluator, completion_status = complete_score(
                        (index, solution[index]) for index in range(score_variable_start))
                    if completion_status == cp_model.INFEASIBLE:
                        return {**result, 'status': 'translation_error', 'weighted_status': 'UNKNOWN', 'optimality_proven': False,
                                'message': 'A coverage candidate could not be evaluated by the compiled score.'}
                    if completion_status == cp_model.MODEL_INVALID:
                        return {**result, 'status': 'model_invalid', 'weighted_status': 'UNKNOWN', 'optimality_proven': False}
                    if completion_status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                        status = completion_status
                        if values is None:
                            # Every hard rule holds in the schedule just found; only its score is unfinished. The clock
                            # and Stop limit further improvement, never the final checks of a schedule that was found.
                            values, pairs, overtime_values, lead_values = keep_incumbent(
                                [solution[index] for index in range(score_variable_start)])
                            compiled_score_complete, status = False, cp_model.FEASIBLE
                    else:
                        solver = evaluator
                    del evaluator  # Do not retain a second solver reference across later trials.
                if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                    control.full_model_witness = True
                if status != cp_model.UNKNOWN or values is not None:
                    break
                if (managed_search and not shortlist and not trials and control.last_search_budget is not None
                        and search_extended(max(control.last_search_budget, control.search_spent + protected))):
                    # A bounded confirmation cannot use a later extension. Offer that time to unrestricted search.
                    until = clock() + available_search() - protected
                    trials.append(False)
            feasible = status in (cp_model.OPTIMAL, cp_model.FEASIBLE)
            if not feasible:
                if values is None:
                    break
                best = round(current())
                proven = names[tier] == 'coverage' and status != cp_model.INFEASIBLE and best <= floor()
                outcome[tier] = {'tier': tier, 'name': names[tier], 'value': best,
                                 'proven_optimal': proven, 'stopped_without_improvement': False,
                                 'search_status': solver.status_name(status) if attempted else 'NOT_RUN'}
                if status == cp_model.INFEASIBLE:
                    # The incumbent satisfies this tier's bound; infeasibility cannot be a proof.
                    outcome[tier]['solver_inconsistency'] = True
                    if names[tier] == 'weighted' and fair_share_active and not shortlist:
                        control.mark_stop('failed')
                    solver_warning(tier, 'infeasible_incumbent',
                        f'Solver inconsistency in {stage_label(names[tier])}: search reported INFEASIBLE despite a '
                        'feasible incumbent. The attempt kept the incumbent and provided no optimality proof.')
            elif not compiled_score_complete:
                # The kept coverage incumbent has a deficit value even without compiled score values.
                outcome = {t: row for t, row in outcome.items() if t < tier}
                outcome[tier] = {'tier': tier, 'name': names[tier], 'value': round(current()),
                                 'proven_optimal': False, 'stopped_without_improvement': control.stalled,
                                 'search_status': solver.status_name(status)}
                break
            else:
                values, pairs, overtime_values, lead_values = keep_incumbent()
                best = round(current())
                control.poll()
                for t, row in outcome.items():
                    if quantity_fixed and t in source_tiers:
                        continue  # This row describes the source witness, not the final desired coverage.
                    if ranked_fixed and t in volume_tiers:
                        continue  # This row settled the places, which are held instead.
                    now = solver.value(sum(objectives[t]))
                    if now != row['value']:
                        row.update(value=now, proven_optimal=False)
                # Coverage at its floor stays proven even when the operator stopped the search.
                proven = status == cp_model.OPTIMAL and not shortlist or best <= floor() and (
                    not control.stopped or names[tier] == 'coverage')
                outcome[tier] = {'tier': tier, 'name': names[tier], 'value': best, 'proven_optimal': proven,
                                 'stopped_without_improvement': control.stalled, 'search_status': solver.status_name(status)}
            if attempted and control.fairness_plateau:
                outcome[tier]['search'] = control.last_search
                if outcome[tier].get('solver_inconsistency'):
                    outcome[tier]['search'] = {**control.last_search, 'stop_reason': 'failed'}
            if feasibility_only and not pending_tiers:
                break
            remaining = available_search()
            stop_reason = control.last_search_stop_reason if attempted else None
            used_budget = allocated_budget
            if attempted and extend_slice and control.last_search_budget is not None:
                used_budget = max(used_budget, control.last_search_budget)
            inconsistent_exhaustion = status == cp_model.INFEASIBLE and managed_search and (
                control.search_spent >= used_budget)
            if inconsistent_exhaustion:
                control.mark_stop('time_limit')
            timed_out = short_slice or inconsistent_exhaustion or (
                status in (cp_model.UNKNOWN, cp_model.FEASIBLE)
                and (stop_reason in {'time_limit', 'slice_limit'} or stop_reason is None and remaining <= 0))
            if not shortlist and managed_search and timed_out and not proven:
                # Keep the earliest unfinished priority while later tiers use this allocation.
                exhausted = exhausted or (tier, used_budget)
            if names[tier] == 'coverage' and not proven and (not feasible or pending_tiers):
                if not shortlist or not feasible and not timed_out:
                    coverage_gate_blocked = True
                pending_tiers.clear()
            elif feasible or (status in (cp_model.UNKNOWN, cp_model.INFEASIBLE)
                             and compiled_score_complete and remaining > 0):
                bound(tier, objective, objective_bound(best, 0))
            else:
                pending_tiers.clear()
        if shortlist and values is None and status == cp_model.INFEASIBLE:
            # Only the full candidate model can establish a conflict, even if Stop prevents widening.
            status = cp_model.UNKNOWN
    if (values is None and status in (cp_model.UNKNOWN, cp_model.INFEASIBLE)
            and any(name == 'coverage' for name in names)):
        block_later_tiers()
        coverage_gate_blocked = False
    if coverage_gate_blocked:
        block_later_tiers()
    if feasibility_only and len(objectives) > 1 and values is not None:
        # The required-cover repair's trainee places: every stage has a receipt, and an unfinished one is no optimum.
        for tier in searched:
            if tier not in outcome:
                flat = cp_model.FlatIntExpr(cp_model.LinearExpr.sum(objectives[tier]))
                outcome[tier] = {'tier': tier, 'name': names[tier], 'proven_optimal': False,
                                 'stopped_without_improvement': False, 'search_status': 'NOT_RUN',
                                 'value': flat.offset + sum(coefficient * incumbent[variable.index]
                                                            for variable, coefficient in zip(flat.vars, flat.coeffs))}
        if not all(outcome[tier]['proven_optimal'] for tier in searched) and control.stop_reason == 'optimal':
            control.stop_reason = 'time_limit'
    if values is not None and compiled_score_complete:  # only complete score values can prove objective bounds
        for tier, penalties in enumerate(objectives):
            if (not penalties and not feasibility_only and outcome.get(tier, {}).get('search_status') != 'NOT_RUN'
                    and all(t in outcome for t in searched if t < tier)):
                outcome[tier] = {'tier': tier, 'name': names[tier], 'value': 0, 'proven_optimal': True}
    # Source tiers prove the amount of requested work before redistribution.
    # They are not bounds on, or measures of, the final selected destinations.
    tiers = [outcome[tier] for tier in sorted(outcome)]
    desired_row = next((row for row in tiers if row['name'] == 'desired_coverage'), None)
    if values is not None and desired_row and desired_row['value']:
        reason = ('This shortfall is proven unavoidable at the preceding priorities under the hard constraints.'
                  if desired_row['proven_optimal'] else
                  'Search stopped without further improvement; this shortfall was not proved unavoidable.'
                  if desired_row['stopped_without_improvement'] else
                  'Search ended without proving this shortfall unavoidable.')
        result.setdefault('warnings', []).append(
            f"Desired cover remains short by {desired_row['value']} seat-minutes. {reason}")
    result['_deterministic_search_seconds'] = spent[0] if deterministic else 0
    solved = time.monotonic()
    control.phase('validation')
    if control.search_began is not None:
        control.search_ended = solved
    control.context['checks_started_seconds'] = solved - control.started
    control.stall_seconds = None  # a conflict explanation runs to its own budget
    weighted_row = next((row for row in tiers if row['name'] == 'weighted'), None)
    result['weighted_status'] = ('UNKNOWN' if coverage_gate_blocked else
                                 'OPTIMAL' if weighted_row and weighted_row['proven_optimal']
                                 and all(row['proven_optimal'] for row in tiers) else
                                 'FEASIBLE' if values is not None else
                                 'INFEASIBLE' if status == cp_model.INFEASIBLE else 'UNKNOWN')
    if control.stopped and values is not None and result['weighted_status'] == 'UNKNOWN':
        result['solver_status'] = 'FEASIBLE'
    result.update(objectives=tiers, phase_timings={'preparation_seconds': prepared - started,
                  'search_seconds': solved - prepared}, candidate_evidence=evidence)
    if fair_share_active and not feasibility_only and values is not None:
        from .solver_diagnostics import fair_share_search_notice
        result['fair_share_search'], notice = fair_share_search_notice(
            weighted_row, options.fairness_plateau_seconds, result['weighted_status'])
        if notice:
            result.setdefault('warnings', []).append(notice)
    if values is None and status == cp_model.INFEASIBLE and not result.get('conflict'):
        control.phase('diagnostic')
        from .solver_diagnostics import explain_conflict
        # Restore the full candidate domains and exclude search-only objective fixations from the proof.
        narrow(False)
        strict_model = model.clone()
        for constraint in list(strict_model.proto.constraints)[strict_constraint_count:]:
            constraint.copy_from(type(constraint)())
        explanation = explain_conflict(strict_model, data, control, options.diagnostic_seconds)
        control.phase('validation')
        result.update(conflict=explanation, diagnostics=[*shortages, explanation], diagnostics_complete=False)
        result['phase_timings']['diagnostic_seconds'] = explanation['elapsed_seconds']
        if explanation['implementation_error']:
            return {**result, 'status': 'translation_error', 'message': explanation['message'], 'optimality_proven': False}
    if values is None:
        return {**result, 'status': 'requirements_conflict' if status == cp_model.INFEASIBLE else
                'model_invalid' if status == cp_model.MODEL_INVALID else 'unknown_time_limit' if feasibility_only else 'needs_more_time'}
    if control.flush_checkpoint_solution is not None:
        # The found places, small and still unchecked: a worker killed during the final check or the save after it resumes
        # from these, not from an earlier schedule. Taken before the rota below takes them on.
        control.flush_checkpoint_solution()
    chosen_pairs = {(s, person): supervisor for (s, person, supervisor), chosen in sorted(pairs.items()) if chosen}

    original_findings = None
    for shift in shifts:
        control.check()
        sid = shift['id']
        if sid not in editable:
            continue
        people = [pid for pid in by_shift[sid] if values[sid, pid]]
        proposed, additions, old = _translate_participants(data, shift, people, participants, chosen_pairs,
            overtime_values, lead_values, counted_shifts.get(sid))
        result['additions'].extend({'shift_id': sid, 'participant': p, **duty_labels(data, shift)} for p in additions)
        if old and original_findings is None:
            original_findings = defaultdict(list)
            for f in finding_observations(original_validation or evaluate({**snapshot, '_check_budget': control.check}, explain_findings=False, _skip_rounds=True)):
                if f['severity'] == 'error' and f.get('person_id'):
                    original_findings[f['person_id']].append(f)
        result['removals'].extend({'shift_id': sid, 'assignment_id': p['id'], 'person_id': pid,
            'start': p['start'], 'end': p['end'], 'reason': '; '.join(dict.fromkeys(
                f['message'] for f in original_findings[pid]
                if f.get('shift_id') == sid or f.get('start') and f.get('end') and overlaps(
                    aware(p['start']), aware(p['end']), aware(f['start']), aware(f['end'])))) or 'Rebalanced automatic proposal',
            **duty_labels(data, shift)} for pid, p in old.items())
        shift['participants'] = proposed
    control.stage("validating")
    _discard_build_tables(data)

    def incumbent_value(expression):
        if isinstance(expression, int):
            return expression
        flat = cp_model.FlatIntExpr(expression)
        return flat.offset + sum(coefficient * incumbent[variable.index]
                                 for variable, coefficient in zip(flat.vars, flat.coeffs))

    objective_count = len(objectives)
    compiled_component_values = {name: (round(1 - incumbent_value(loss) / SCORE_SCALE, 6) if incumbent_value(present) else None)
                                 for name, (loss, present) in components.items()
                                 } if compiled_score_complete and not feasibility_only else {}
    if discard_model is not None and not feasibility_only:  # a rule check may keep its model for the next one
        # The final check reads the rota and the found values, never the model, which is most of the memory by now.
        model = solver = search_model = trial_solver = evaluator = strict_model = objectives = penalties = None
        components = live_coverage = diagnostic_objectives = coverage_deficits = repair_shortfalls = round_pools = None
        # One variable, expression or objective left anywhere, a finished loop's last one included, keeps the whole
        # native model. `bounds` is emptied in place, because `bound` holds it too.
        bounds.clear()
        objective = flag = variable = pool = order_terms = added = None
        discard_model()
    scoped_cover_gaps = []

    def record_cover_gap(finding, _, key):
        scoped_cover_gaps.append({**finding, '_scoped_cover_key': key})

    round_proof = None
    if strict_rounds:
        last_round = max(t for t, name in enumerate(names) if name.startswith('weekly_round:'))
        rounds_proven = all(outcome.get(t, {}).get('proven_optimal') for t in range(last_round + 1))
        if not rounds_proven:
            return {**result, 'status': 'unknown_time_limit' if feasibility_only else 'needs_more_time',
                    'additions': [], 'removals': [], 'optimality_proven': False,
                    'message': 'Strict weekly trainee rounds remain unverified. More search time is needed.'}
        round_proof = {row['name']: -row['value'] for row in tiers if row['name'].startswith('weekly_round:')}
    ranked_proof = None
    if ranked_start is not None:
        last_ranked = max(t for t, name in enumerate(names) if name.startswith('ranked_'))
        if not all(outcome.get(t, {}).get('proven_optimal') for t in range(last_ranked + 1) if t not in volume_tiers):
            return {**result, 'status': 'needs_more_time', 'additions': [], 'removals': [], 'optimality_proven': False,
                    'message': 'Ranked fair turns remain unverified. More search time is needed.'}
        ranked_proof = {'values': {**(ranked_constants or {}), **{row['name']: row['value'] for row in tiers
                                                                  if row['name'].startswith('ranked_')}},
                        'eligible': {(tier, tuple(pool)): people for tier, pool, people in ranked_eligible}}
    launch = {**snapshot, 'generation_options': data['generation_options']}
    original = snapshot.get('_allocation_round_source') or launch
    validation = evaluate({**data, '_on_scoped_cover_gap': record_cover_gap, '_round_baseline': snapshot},
                          _round_proof=round_proof, _ranked_proof=ranked_proof, _skip_rounds=feasibility_only, allocation_round_source=original)
    control.check()
    result['phase_timings']['validation_seconds'] = time.monotonic() - solved
    workspace_id = (data.get('workspace') or {}).get('id')
    context_ids = {s['id'] for s in shifts if s['id'] not in editable and s.get('workspace_id') and workspace_id
                   and s['workspace_id'] != workspace_id}
    for finding in validation.get('findings', []):
        if finding.get('shift_id') in context_ids:
            finding['context'] = True
            month = aware(next(s for s in shifts if s['id'] == finding['shift_id'])['start']).astimezone(
                ZoneInfo(data['organisation']['timezone'])).strftime('%B')
            finding['message'] = f'{month} (context, fixed): {finding["message"]}'
    result['validation'] = validation
    if strict_rounds:
        from .weekly_rounds import blocking_breach
        if blocking_breach(validation):
            return {**result, 'status': 'invalid_inputs', 'additions': [], 'removals': [],
                    'optimality_proven': False, 'message': 'Resolve the mandatory safety findings before scheduling.'}
    coverage_row = next((row for row in tiers if row['name'] == 'coverage'), None)
    if coverage_row is not None:
        validator_deficit = _required_coverage_deficit({**validation, '_coverage_floor_rows': coverage_floor_rows,
                                                        '_scoped_cover_gaps': scoped_cover_gaps})
        if validator_deficit != coverage_row['value']:
            coverage_tier = next(index for index, row in enumerate(tiers) if row is coverage_row)
            coverage_row['solver_inconsistency'] = True
            coverage_row['proven_optimal'] = False
            solver_warning(coverage_tier, 'required_cover_mismatch',
                           f'Solver inconsistency in {stage_label(coverage_row["name"])}: validator required-cover '
                           f'deficit was {validator_deficit} seat-minutes, but the CP-SAT coverage stage reported '
                           f'{coverage_row["value"]}. The incumbent was kept; this stage has no optimality proof.')
    if strict_rounds and (coverage_row and coverage_row.get('solver_inconsistency')
                          or (validation.get('weekly_rounds') or {}).get('decision') not in ('proven', 'not_applicable')):
        return {**result, 'status': 'translation_error', 'additions': [], 'removals': [],
                'optimality_proven': False, 'message': 'The saved weekly allocation could not be verified.'}
    if ranked_proof is not None and (coverage_row and coverage_row.get('solver_inconsistency')
                                     or (validation.get('ranked_turns') or {}).get('reason') == 'changed_links'):
        return {**result, 'status': 'translation_error', 'additions': [], 'removals': [],
                'optimality_proven': False, 'message': 'The ranked fair turn order could not be verified.'}
    validation_observations = list(finding_observations(validation))
    if diagnostic_proposal:
        # A continuation is deliberately reviewable even when it breaks a
        # non-safety mandatory rule. Keep the canonical validation findings
        # (severity=error) and expose a compact, deduplicated break receipt.
        breaks = {}
        for finding in validation_observations:
            if finding.get('severity') != 'error' or kept_finding(finding):
                continue
            key = (finding.get('rule_id'), finding.get('shift_id'), finding.get('person_id'))
            breaks[key] = {'rule_id': finding.get('rule_id'), 'session_id': finding.get('shift_id'),
                           **({'person_id': finding['person_id']} if finding.get('person_id') else {})}
        result['breaks'] = list(breaks.values())

    locked_staffing_keys = {citation_finding_key(f) for f in locked_staffing}
    locked_supervision_keys = _locked_supervision_keys(locked_staffing)
    if rule_check_gaps and not (tiers and all(row['proven_optimal'] for row in tiers)):
        # A permitted change might still remove these, so they block the check instead of counting as fixed.
        locked_staffing_keys.update(citation_finding_key(f) for f in validation_observations
                                    if f['shift_id'] in rule_check_gaps and f['code'] in COVERAGE_CODES | {'BALANCE_GOAL'})
    fixed_breaches = [
        {key: finding.get(key) for key in ('code', 'rule_id', 'person_id', 'shift_id', 'start', 'end', 'message')}
        for finding in validation_observations
        if finding['severity'] == 'error' and (
            citation_finding_key(finding) in locked_supervision_keys
            or (feasibility_only and kept_finding(finding)
                and citation_finding_key(finding) not in locked_staffing_keys))
    ]
    if fixed_breaches:
        result['fixed_breaches'] = fixed_breaches
        result['fixed_breach_count'] = len(fixed_breaches)
        result['message'] = (f'Feasible except {len(fixed_breaches)} fixed breaches outside auto-schedule control.')
    if protected_conflicts:
        result['issues'] = issues_where(validation, lambda f: f['severity'] == 'error' and in_scope(f) and kept_finding(f),
                                        classification='protected')
    if feasibility_only:
        # A strict probe reports unchanged fixed workload breaches but must still reject a locked coverage gap.
        blocking_validation = [f for f in validation_observations
                               if f['severity'] == 'error' and f.get('shift_id') not in context_ids
                               and (citation_finding_key(f) in locked_staffing_keys or not kept_finding(f))]
    else:
        blocking_validation = [f for f in validation_observations
                               if f['severity'] == 'error' and f.get('shift_id') not in context_ids]
    validation_ok = validation['valid'] or not blocking_validation
    result['optimality_proven'] = (not diagnostic_proposal and not feasibility_only and not locked_staffing
                                   and compiled_score_complete and validation_ok and len(tiers) == objective_count and all(t['proven_optimal'] for t in tiers))
    if _proposal_has_unexpected_errors(data, validation_observations, kept_finding, locked_supervision_keys,
                                       diagnostic_proposal):
        return {**result, 'status': 'translation_error', 'additions': [], 'removals': [],
                'optimality_proven': False, 'message': 'Solver and validation disagree; no changes can be applied.'}
    if (baseline := snapshot.get('_repair_baseline')) is not None:
        # Count both proposals' trainee places from their recorded links, so the caller compares like with like.
        place_rules = allocation_order_rules(data['policies'])
        focus_shifts = {s['id']: s for s in shifts if s['id'] in focus}
        before = {**data, 'shifts': [{**s, 'participants': baseline[s['id']]} if s['id'] in baseline else s
                                     for s in data['shifts']]}
        result['ranked_trainee_places'], result['ranked_trainee_places_improved'] = ranked_place_comparison(
            repair_place_counts(data, focus_shifts, place_rules, options, editable),
            repair_place_counts(before, {sid: s for s in before['shifts'] if (sid := s['id']) in focus_shifts},
                                place_rules, options, editable))
    control.validated_result = {**result,
        **({'warnings': result['warnings'].copy()} if 'warnings' in result else {}),
        'status': 'candidate_with_gaps' if diagnostic_proposal or not validation_ok else 'candidate_feasible',
        'first_solution_seconds': control.first_solution_seconds}
    if not feasibility_only:
        from .solver_diagnostics import explain_unmet_requirements
        result['allocation_diagnostics'] = explain_unmet_requirements(data, validation, tiers)
        control.validated_result['allocation_diagnostics'] = result['allocation_diagnostics']
        if result['allocation_diagnostics']:
            result.setdefault('warnings', []).extend(dict.fromkeys(row['message'] for row in result['allocation_diagnostics']))
            control.validated_result['warnings'] = result['warnings'].copy()
    if not feasibility_only:
        from .score import schedule_score
        result['objective_components'] = schedule_score(data, validation, options.model_dump(mode='json'),
            baseline=score_baseline, allocation_round_source=launch)['components']
        control.validated_result['objective_components'] = result['objective_components']
        result['compiled_component_values'] = compiled_component_values

    control.check()
    from .wish_reasons import declined_wishes
    result['declined_wishes'] = declined_wishes(data, validation, evidence, preferences_applied=not feasibility_only)
    control.validated_result['declined_wishes'] = result['declined_wishes']
    control.check()
    if not any(f['severity'] == 'error' and f['code'] not in _PERMITTED_DIAGNOSTIC_DEFICITS and not kept_finding(f)
               and citation_finding_key(f) not in locked_supervision_keys
               for f in validation_observations):
        control.phase('summary')
        control.stage('summarizing')
        from .solver_summary import summarise
        result['summary'] = summarise(data, validation, evidence, editable, diagnostics=result.get('diagnostics', []))
        result['summary'].update(replacement_summary(data, result['removals']))
        result['summary']['score_before'] = before_score
        if selected_audience(before_data) and not (result['additions'] or result['removals']):
            # Apply refuses an empty proposal, so the saved rota stays the current draft and its own audience.
            saved = {**before_score}
        else:
            after_data = {**before_data, 'shifts': data['shifts']}
            after_validation = evaluate(after_data, explain_findings=False, _skip_rounds=True) if context_changed else validation
            saved = saved_rota_score(after_data, after_validation, scoring)
        result['score_completed'] = compiled_score_complete
        result['summary']['score_saved'] = saved
        result['summary']['score'] = saved  # Compatibility alias for existing clients and stored-result readers.
        before_score = result['summary']['score_before']
        result['summary']['score_delta'] = (round(saved['uncapped_score'] - before_score['uncapped_score'], 1)
                                           if saved['uncapped_score'] is not None and before_score['uncapped_score'] is not None else None)
        existing = [p for s in before_data['shifts'] if s['id'] in before_data['focus_ids'] and not inactive(s)
                    for p in s['participants']]
        removed = {r['assignment_id'] for r in result['removals']}
        result['summary']['existing_assignments'] = len(existing)
        result['summary']['changes_kept'] = sum(p['id'] not in removed for p in existing)
    if fixed_breaches and result.get('summary'):
        result['summary']['fixed_breaches'] = fixed_breaches
        result['summary']['fixed_breach_count'] = len(fixed_breaches)
        result['summary']['message'] = result['message']
    ready_score = {} if compiled_score_complete else {'best_score': None}
    ready_validation = {'shared_validation_passed': validation_ok}
    result = {**result, 'status': 'candidate_feasible' if validation_ok else 'candidate_with_gaps',
              'first_solution_seconds': control.first_solution_seconds,
              'elapsed_seconds': time.monotonic() - control.started}
    if diagnostic_proposal or (locked_staffing and not validation_ok):
        result.update(status='candidate_with_gaps', optimality_proven=False,
                      message=(DIAGNOSTIC_PROPOSAL_MESSAGE if diagnostic_proposal else
                               'Locked sessions still have open places. The editable sessions have been scheduled; no locked assignments were changed.'))
    else:
        ready_validation['selected_scope_validation_passed'] = not any(
            f['severity'] == 'error' and in_scope(f) for f in validation_observations)
    control.validated_result = result
    if result.get('score_completed') and control.has_progress:
        from .score import progress_score
        if (live_score := progress_score(result['summary']['score_saved'])) is not None:
            control.publish_score(control.improvements_found, live_score, final=True)
    control.stage('ready', **ready_validation, **ready_score)
    return result
