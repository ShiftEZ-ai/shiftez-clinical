"""Read-only comparison of current and proposed rules on immutable snapshots."""

from .candidate_evidence import focused_candidate_people
from .time import aware, now as clock_now
import copy
import json
import time
from collections import defaultdict
from bisect import bisect_left
from math import isfinite

from packages.contracts.schemas import RuleCheckComparison
from .cp_sat import generate
from .solver_rules import COMPILER_VERSION
from .validation import evaluate, finding_observations
from .finding_identity import finding_index, finding_key, finding_substance, recited_findings
from .generation import citation_finding_key
from .input_manifest import digest


_SUPERVISION_COUNTERPART = {'SUPERVISOR_CAPACITY': 'SUPERVISOR_SCOPED_CAPACITY',
                           'SUPERVISOR_SCOPED_CAPACITY': 'SUPERVISOR_CAPACITY'}
_PROBLEM_DECORATIONS = frozenset({
    'message', 'key', 'accepted', 'checked_at', 'elapsed_seconds', 'input_fingerprint',
    'boundary', 'candidates', 'available_person_ids', 'capability_name', 'requirement_name', 'name',
    'cause', 'fix_hints', 'proration', 'display', 'causes', 'timing', 'people', 'sessions',
})


def _supervision_key(finding):
    """An exact observed cap, independent of whether the duty type or a rule supplied it."""
    if (finding.get('code') not in _SUPERVISION_COUNTERPART or finding.get('severity') != 'error'
            or finding.get('proven') is False or finding.get('implementation_error')
            or not all(isinstance(finding.get(key), str) and finding[key]
                       for key in ('shift_id', 'person_id', 'start', 'end', 'supervision_population'))
            or bool(finding.get('rule_id')) != (finding['code'] == 'SUPERVISOR_SCOPED_CAPACITY')):
        return None
    semantic = finding_substance(finding)
    detail = semantic.get('detail') or {}
    maximum, scheduled = detail.get('maximum'), detail.get('scheduled')
    extra = detail.get('permitted_extra', 0)
    cap = detail.get('permitted_maximum', maximum)
    if (any(type(value) is not int for value in (maximum, scheduled, extra, cap))
            or maximum < 0 or extra < 0 or cap != maximum + extra or scheduled <= cap
            or detail.get('supervisor_person_id', semantic['person_id']) != semantic['person_id']):
        return None
    try:
        start, end = aware(semantic['start']), aware(semantic['end'])
    except ValueError:
        return None
    if start >= end:
        return None
    # Retain scope evidence such as a counting bucket. Strength and overflow breakdown are source metadata.
    for field in ('rule_severity', 'rule_strength', 'permitted_maximum', 'permitted_extra', 'supervisor_person_id'):
        detail.pop(field, None)
    if detail.get('slot') == 'max':
        detail.pop('slot')
    detail['maximum'] = cap
    return digest({**semantic, 'code': 'SUPERVISOR_CAPACITY', 'start': start.isoformat(), 'end': end.isoformat()})


def matching_supervision_sources(before, after):
    """Map unmatched outcome keys to exact evidence from the other cap source."""
    wanted = {key: (_SUPERVISION_COUNTERPART[row['code']], binding) for key, row in after.items()
              if key not in before and (binding := _supervision_key(row)) is not None}
    if not wanted:
        return {}
    sources = {}
    for row in before.values():
        if (binding := _supervision_key(row)) is not None:
            sources.setdefault((row['code'], binding), row)
    return {key: sources[binding] for key, binding in wanted.items() if binding in sources}


def _problem(row):
    """Keep semantic evidence, excluding presentation, timing and candidate drill-downs."""
    if isinstance(row, dict):
        semantic = {k: _problem(v) for k, v in row.items() if k not in _PROBLEM_DECORATIONS}
        if row.get('code') == 'CONFLICTING_REQUIREMENTS':
            semantic['requirements'] = sorted(semantic.get('requirements', []),
                                              key=lambda v: json.dumps(v, sort_keys=True))
        return semantic
    if isinstance(row, list):
        return [_problem(v) for v in row]
    return row


def _comparison_parts(row, *, aggregate_coverage=False, citation_sensitive=False):
    semantic = _problem(row)
    # Same-source comparisons still allow a load improvement within the same constraint.
    semantic.pop('supervision_population', None)
    detail = semantic.get('detail') or {}
    detail.pop('derived_findings', None)
    aggregate = (aggregate_coverage and semantic.get('code') == 'SCOPED_COVERAGE_GAP'
                 and not detail.get('affected_shift_ids'))
    measures = []
    missing_measure = False

    def add_measure(values, required, available, direction):
        nonlocal missing_measure
        limit, actual = values[required], values[available]
        if (limit is None or actual is None or type(limit) is float and not isfinite(limit)
                or type(actual) is float and not isfinite(actual)):
            missing_measure = True
            return False
        # Structured evidence such as per-supervisor counts stays in the finding key.
        if type(limit) not in (int, float) or type(actual) not in (int, float):
            return False
        measures.append((direction * limit, direction * actual))
        del values[required], values[available]
        return True

    from .quotas import quota_deviation_direction
    code = semantic.get('code')
    direction = quota_deviation_direction(semantic)
    if direction is not None and {'amount', 'actual'} <= detail.keys():
        if add_measure(detail, 'amount', 'actual', direction):
            detail.pop('difference', None)
    if code == 'BALANCE_GOAL' and detail.get('status') in {'below', 'above'}:
        from .fairness import parse_quota_goal_id
        below = detail['status'] == 'below'
        quota = bool(detail.get('quota_bounds')) or parse_quota_goal_id(detail.get('goal_id')) is not None
        bound = 'expected' if quota else 'low' if below else 'high'
        if {bound, 'actual'} <= detail.keys() and add_measure(detail, bound, 'actual', 1 if below else -1):
            for field in ('planned', 'expected', 'low', 'high'):
                detail.pop(field, None)
            if not quota:
                # The attainable band can move as other people's counts change. Compare distance to that band.
                limit, actual = measures[0]
                measures[0] = (0, min(0, actual - limit))
                detail.pop('prior', None)
    for values in (semantic, detail):
        for required, available, direction in (('required', 'available', 1), ('required', 'available_upper_bound', 1),
                                              ('required_hours', 'actual_hours', 1), ('maximum', 'scheduled', -1),
                                              ('maximum', 'actual', -1), ('capacity', 'scheduled_sessions', -1),
                                              ('trainees', 'qualified_supervisors', 1)):
            if required in values and available in values:
                add_measure(values, required, available, direction)
                break
    if code == 'BALANCE_PAIR' and 'partners' in detail:
        partners = detail.pop('partners')
        deficits = {}
        for partner in partners:
            if not add_measure(dict(partner), 'expected', 'actual', 1):
                missing_measure = True
                break
            limit, actual = measures.pop()
            deficits[partner['partner_id']] = max(0, limit - actual)
        measures = deficits
    if aggregate and not missing_measure:
        # A scoped generation may move an already-authorised unfilled place to a
        # different session. Compare that bounded deficit as one rule budget;
        # required/available measures still reject a larger or deeper shortfall.
        semantic.pop('shift_id', None)
        semantic.pop('start', None)
        semantic.pop('end', None)
    if 'detail' in semantic:
        semantic['detail'] = detail or None
    interval = None
    if (measures and not aggregate and not missing_measure and semantic.get('code') in {
            'COVERAGE_GAP', 'SCOPED_COVERAGE_GAP', 'CAPABILITY_GAP', 'DISTINCT_PERSON_GAP', 'LEAD_GAP',
            'MAXIMUM_PARTICIPANTS', 'SCOPED_PARTICIPANT_LIMIT', 'SUPERVISION_GAP', 'SUPERVISOR_CAPACITY',
            'SUPERVISOR_SCOPED_CAPACITY'} and semantic.get('start') and semantic.get('end')):
        start, end = aware(semantic['start']), aware(semantic['end'])
        if start < end:
            interval = start, end
            semantic.pop('start')
            semantic.pop('end')
    key = citation_finding_key(semantic) if citation_sensitive else json.dumps(semantic, sort_keys=True)
    return key, measures, interval, missing_measure


def _no_worse(measures, old):
    if isinstance(measures, dict) or isinstance(old, dict):
        # A cleared partner can disappear from the grouped warning while another becomes worse.
        return isinstance(measures, dict) and isinstance(old, dict) and all(
            deficit <= old.get(partner, 0) for partner, deficit in measures.items())
    return len(old) == len(measures) and all(
        required <= old_required and actual >= old_actual
        for (required, actual), (old_required, old_actual) in zip(measures, old))


def compare_findings(baseline, proposed, *, severities=('error',), aggregate_coverage=False,
                     protect_intervals=True):
    """Compare observed problems; matching evidence never proves full feasibility."""
    required = {'findings', 'diagnostics', 'candidate_evidence'}
    complete = all(check.get('status') in {'candidate_feasible', 'requirements_conflict'}
                   and required <= check.keys() for check in (baseline, proposed))
    observations, boundaries = [], defaultdict(set)
    indexes = [{k: f for k, f in finding_index(check).items() if f.get('severity') in severities}
               for check in (baseline, proposed)]
    for check, indexed in zip((baseline, proposed), indexes):
        rows = []
        findings = ([f for f in finding_observations(check) if f.get('severity') in severities]
                    if protect_intervals else indexed.values())
        for finding, is_finding in [*((f, True) for f in findings),
                                    *((d, False) for d in check.get('diagnostics', []))]:
            substance = finding_substance(finding) if is_finding else finding
            key, measures, interval, missing_measure = _comparison_parts(substance, aggregate_coverage=aggregate_coverage)
            if missing_measure:
                complete = False
                # Keep incomplete evidence visible without matching any baseline observation.
                key = object()
                if is_finding:
                    indexed.pop(finding_key(finding), None)
            elif is_finding and protect_intervals and (interval or aggregate_coverage):
                # Normalize measures/windows, but keep every fixed-rule constraint and its multiplicity.
                constraint, _, _, _ = _comparison_parts(finding, aggregate_coverage=aggregate_coverage,
                                                        citation_sensitive=True)
                key = (key, constraint)
            rows.append((finding, key, measures, interval, is_finding))
            if interval:
                boundaries[key].update(interval)
        observations.append(rows)
    boundaries = {key: sorted(values) for key, values in boundaries.items()}
    alternate_sources = matching_supervision_sources(*indexes)
    recited_sources = {}
    before = defaultdict(list)
    new, unchanged = [], 0
    for rows, previous in zip(observations, (True, False)):
        for finding, key, measures, interval, is_finding in rows:
            if finding.get('proven') is False or finding.get('implementation_error'):
                complete = False
            windows = [(None, None)]
            if interval:
                # Assignment changes can split or merge the same constraint's observed intervals.
                points = boundaries[key]
                start, end = (bisect_left(points, at) for at in interval)
                windows = zip(points[start:end], points[start + 1:end + 1])
            changes = []
            for window in windows:
                matches = before[key, window]
                if previous:
                    matches.append(measures)
                    continue
                if len(matches) > 1 and len(measures) == 1 and (finding.get('detail') or {}).get('quota_bound'):
                    # Equivalent counting scopes share the attendance measure; use the nearest sufficient bound.
                    matches.sort()
                match = next((i for i, old in enumerate(matches) if _no_worse(measures, old)), None)
                if match is not None:
                    matches.pop(match)
                else:
                    changes.append('worse' if matches else 'new')
            if previous:
                continue
            if not changes:
                unchanged += 1
            elif (alternate_sources and is_finding and finding.get('code') in _SUPERVISION_COUNTERPART
                    and (identity := finding_key(finding)) in alternate_sources):
                unchanged += 1
                recited_sources[identity] = alternate_sources[identity]
            else:
                new.append({**{k: v for k, v in finding.items() if k != 'candidates'},
                            'change': 'new' if 'new' in changes else 'worse'})
    pools = []
    identities = []
    for check in (baseline, proposed):
        counts = defaultdict(int)
        rows = check.get('candidate_evidence', [])
        ids = {(row['shift_id'], row['person_id']) for row in rows}
        complete = complete and len(ids) == len(rows)
        identities.append(ids)
        for row in rows:
            counts[row['shift_id']] += int(row['eligible_and_available'])
        pools.append(counts)
    complete = complete and identities[0] == identities[1]
    for shift_id, available in pools[0].items():
        if pools[1].get(shift_id, 0) < available:
            new.append({'code': 'FEWER_ELIGIBLE_CANDIDATES', 'severity': 'error', 'shift_id': shift_id,
                        'available_before': available, 'available_after': pools[1].get(shift_id, 0),
                        'change': 'worse', 'message': 'Fewer eligible and available people can work this session.'})
    return RuleCheckComparison(new_or_worse_findings=new, unchanged_existing_count=unchanged,
                               comparison_complete=complete, no_new_problems=complete and not new,
                               recited=[*recited_findings(*indexes),
                                        *recited_findings(recited_sources, indexes[1])]).model_dump()


def unchanged_input_issues(checks):
    """An unrelated rule may be reviewed without certifying an already invalid rota."""
    baseline, proposed = (checks.get(key, {}) for key in ('baseline', 'proposed'))
    if not (baseline.get('status') == proposed.get('status') == 'invalid_inputs'
            and baseline.get('issues') and proposed.get('issues')):
        return False
    return sorted(json.dumps(i, sort_keys=True) for i in baseline['issues']) == sorted(
        json.dumps(i, sort_keys=True) for i in proposed['issues'])


INFEASIBLE_BASELINE_REPAIR = 'infeasible_baseline_repair'


def repair_evidence_required(checks):
    baseline, proposed = (checks.get(phase, {}).get('status') for phase in ('baseline', 'proposed'))
    # Two timeouts follow the ordinary incomplete-comparison rules.
    return ((baseline == 'requirements_conflict' and proposed != 'requirements_conflict')
            or (baseline == 'unknown_time_limit' and proposed not in {'unknown_time_limit', 'requirements_conflict'}))


def _repair_baseline(check):
    # An unresolved explanation does not undo the separate strict-model proof. Keep it in the
    # receipt, but compare substantive observations rather than the attempt to name the cause.
    return {**check, 'diagnostics': [d for d in check.get('diagnostics', []) if not (
        d.get('code') == 'CONFLICT_EXPLANATION_UNRESOLVED' and d.get('strict_status') == 'INFEASIBLE'
        and d.get('proven') is False and not d.get('implementation_error'))]}


def _repair_evidence(snapshot, baseline, proposed, comparison):
    from .conditions import active_rules
    from .rule_lines import weakens_safety_rules

    validation = proposed.get('validation') or {}
    if (baseline.get('status') != 'requirements_conflict' or baseline.get('solver_status') != 'INFEASIBLE'
            or proposed.get('status') != 'candidate_feasible' or proposed.get('solver_status') not in {'FEASIBLE', 'OPTIMAL'}
            or not comparison['no_new_problems'] or validation.get('valid') is not True
            or validation.get('error_count') != 0 or not isinstance(validation.get('findings'), list)
            or ('quota_report' in validation and (validation['quota_report'] or {}).get('complete') is not True)
            or proposed.get('conflict') or proposed.get('diagnostics') or proposed.get('fixed_breaches')
            or any('fact_id' in binding for binding in snapshot['bindings'])
            or snapshot['baseline'].get('scheduling_facts') != snapshot['proposed'].get('scheduling_facts')):
        return None
    # The saved-rota comparison has already checked diagnostics and candidate pools.
    saved, candidate = ({'status': check['status'], 'findings': findings, 'diagnostics': [], 'candidate_evidence': []}
                        for check, findings in ((baseline, baseline['findings']), (proposed, validation['findings'])))
    if (any(f.get('severity') == 'error' for f in finding_observations(validation)) or not compare_findings(
            saved, candidate, severities=('error', 'warning'), protect_intervals=False)['no_new_problems']):
        return None
    before, after = (active_rules(snapshot[phase]) for phase in ('baseline', 'proposed'))
    groups = []
    for rules in (before, after):
        by_id = defaultdict(list)
        for rule in rules:
            by_id[rule['id']].append(rule)
        groups.append(by_id)
    changed = [rule for ident, rules in groups[0].items() if rules != groups[1].get(ident) for rule in rules]
    if changed and weakens_safety_rules(changed, after):
        return None
    return {'kind': INFEASIBLE_BASELINE_REPAIR, 'baseline_solver_status': baseline['solver_status'],
            'proposed_solver_status': proposed['solver_status'], 'safety': 'preserved'}


def check(snapshot, *, progress=None, cancelled=None):
    started = time.monotonic()
    results = {}
    compare_problems = not snapshot['bindings'] or any('fact_id' not in row for row in snapshot['bindings'])
    targets = {binding['policy_id'] for binding in snapshot['bindings']}
    line_check = any(p.get('definition', {}).get('rule', {}).get('kind') == 'catalogue' and
        (not targets or p['id'] in targets) for p in snapshot['proposed'].get('policies', []))
    evaluations_complete = True
    evaluations = {}
    for phase in ('baseline', 'proposed'):
        data = copy.deepcopy(snapshot[phase])
        if data['workspace']['status'] == 'published':
            for shift in data['shifts']:
                shift['locked'] = True
        def report(update):
            if progress:
                progress({**update, 'check_phase': phase})
        attempts = []
        second_pass = snapshot.get('second_pass_seconds')
        # The longer attempt reuses this phase's preparation; nothing outlives the phase.
        reuse = {'_prepared_cache': {}} if second_pass is not None and second_pass > snapshot['check_seconds'] else {}
        try:
            for seconds in (snapshot['check_seconds'], second_pass):
                if seconds is None or attempts and seconds <= snapshot['check_seconds']:
                    break
                began = time.monotonic()
                result = generate(data, seconds, workers=1,
                                  progress=report, cancelled=cancelled, feasibility_only=True, **reuse)
                timings = result.get('phase_timings') or {}
                attempts.append({'limit_seconds': seconds, 'status': result['status'],
                                 'solver_status': result.get('solver_status'), 'elapsed_seconds': time.monotonic() - began,
                                 'preparation_seconds': timings.get('preparation_seconds', 0),
                                 'search_seconds': timings.get('search_seconds', 0),
                                 'preparation_reused': bool(result.get('preparation_reused'))})
                if result['status'] != 'unknown_time_limit':
                    break
        finally:
            reuse.get('_prepared_cache', {}).clear()
        if len(attempts) > 1:
            # The phase took every attempt's preparation and search, not only the last attempt's.
            result['phase_timings'] = {**(result.get('phase_timings') or {}),
                                       **{name: sum(a[name] for a in attempts)
                                          for name in ('preparation_seconds', 'search_seconds')}}
        result['search_attempts'] = attempts
        # Check receipts cannot be applied as assignment proposals.
        result.pop('additions', None)
        result.pop('removals', None)
        results[phase] = result
        if result['status'] == 'cancelled':
            return {'status': 'cancelled', 'checks': results}
        if result['status'] == 'candidate_feasible':
            result.setdefault('diagnostics', [])
        if compare_problems and (result['status'] in {'candidate_feasible', 'requirements_conflict'} or
                                line_check and result['status'] == 'unknown_time_limit') and 'shifts' in data:
            evaluation = evaluate(data)
            evaluations[phase] = evaluation
            result['findings'] = evaluation['findings']
            evaluations_complete = evaluations_complete and (evaluation.get('quota_report') or {}).get('complete', True)
        else:
            evaluations_complete = False
    baseline, proposed = (results[p]['status'] for p in ('baseline', 'proposed'))
    comparison = RuleCheckComparison(new_or_worse_findings=[], unchanged_existing_count=0,
                                    comparison_complete=False, no_new_problems=False).model_dump()
    saved_assignments_compared = False
    repair = None
    if compare_problems:
        repair_required = repair_evidence_required(results)
        baseline_check = results['baseline']
        if repair_required and baseline_check.get('solver_status') == 'INFEASIBLE':
            baseline_check = _repair_baseline(baseline_check)
        comparison = compare_findings(baseline_check, results['proposed'], protect_intervals=False,
                                      severities=('error', 'warning') if repair_required else ('error',))
        saved_assignments_compared = 'findings' in results['baseline'] and 'findings' in results['proposed']
        for phase, result in results.items():
            data = snapshot[phase]
            expected = {(shift['id'], pid) for shift in data.get('shifts', [])
                        for pid in focused_candidate_people(data, shift)}
            actual = {(row['shift_id'], row['person_id']) for row in result.get('candidate_evidence', [])}
            context = data.get('quota_context')
            if (expected != actual or result['status'] == 'requirements_conflict' and not result.get('diagnostics')
                    or context is not None and (context.get('complete') is not True or context.get('limit_exceeded'))):
                comparison.update(comparison_complete=False, no_new_problems=False)
        # Fair share history and the alternate safety selector view are derived from each rule set.
        # Compare the actual inputs, including both location ancestries and the underlying input stamps.
        non_rules = lambda data: {k: v for k, v in data.items() if k not in {
            'policies', 'scheduling_facts', 'quota_context', 'fingerprint', 'input_manifest', 'fairness_history',
            '_current_safety_scope_inputs'}}
        baseline_inputs, proposed_inputs = (snapshot[phase] for phase in ('baseline', 'proposed'))
        scope_key = '_current_safety_scope_inputs'
        scope_changed = (scope_key in baseline_inputs and scope_key in proposed_inputs
                         and baseline_inputs[scope_key] != proposed_inputs[scope_key])
        if not evaluations_complete or scope_changed or non_rules(baseline_inputs) != non_rules(proposed_inputs):
            comparison.update(comparison_complete=False, no_new_problems=False)
        if repair_required:
            repair = _repair_evidence(snapshot, baseline_check, results['proposed'], comparison)
            if repair is None:
                comparison.update(comparison_complete=False, no_new_problems=False)
    elif ({baseline, proposed} <= {'candidate_feasible', 'requirements_conflict', 'unknown_time_limit'}
          and (baseline != 'candidate_feasible' or proposed != 'candidate_feasible')
          and all('shifts' in snapshot[phase] for phase in ('baseline', 'proposed'))):
        # Fact approval still needs the mandatory findings on the saved assignments when search
        # cannot establish feasibility. Solver diagnostics and candidate pools are separate evidence.
        for phase, result in results.items():
            data = copy.deepcopy(snapshot[phase])
            if (data.get('workspace') or {}).get('status') == 'published':
                for shift in data['shifts']:
                    shift['locked'] = True
            result['findings'] = evaluate(data)['findings']
        comparison = compare_findings({'findings': results['baseline']['findings']},
                                      {'findings': results['proposed']['findings']},
                                      protect_intervals=False)
        saved_assignments_compared = True
    feasible = proposed == 'candidate_feasible'
    conflict = proposed == 'requirements_conflict'
    protected_conflicts = []
    if conflict and snapshot['proposed']['workspace']['status'] == 'published':
        before = {p['id']: p for p in snapshot['baseline']['policies']}
        changed = {p['id'] for p in snapshot['proposed']['policies']
                   if p['id'] not in before or p['definition'] != before[p['id']]['definition']
                   or p['status'] != before[p['id']]['status']}
        if changed:
            # Published duties cannot move. The shared validator gives exact
            # rule-specific intervals where a proposed limit conflicts with them.
            findings = results['proposed'].get('findings')
            if findings is None:
                findings = evaluate(snapshot['proposed'])['findings']
            protected_conflicts = [f for f in findings
                                   if f['severity'] == 'error' and f['rule_id'] in changed]
    outcome = ('feasible' if feasible else 'requirements_conflict' if conflict else
               'implementation_error' if proposed in {'model_invalid', 'translation_error'} else
               'configuration_needs_attention' if proposed in {'invalid_inputs', 'unsupported_rules', 'unsupported_size'} else
               'inconclusive')
    effect = {'status': 'unresolved'}
    if len(evaluations) == 2:
        from .rule_effects import observed_effect
        effect = observed_effect(evaluations['baseline'], evaluations['proposed'])
    return {'status': outcome,
        'effect': effect,
        **comparison,
        'saved_assignments_compared': saved_assignments_compared,
        **({'repair_evidence': repair} if repair else {}),
        'checks': results, 'bindings': snapshot['bindings'],
        'input_fingerprint': snapshot['fingerprint'], 'compiler_version': COMPILER_VERSION,
        'checked_at': clock_now().isoformat(),
        'elapsed_seconds': time.monotonic() - started,
        'search_seconds_per_check': snapshot['check_seconds'],
        'newly_introduced_contradiction': baseline == 'candidate_feasible' and conflict,
        'pre_existing_conflict': baseline == 'requirements_conflict',
        'pre_existing_input_issues': unchanged_input_issues(results),
        'conflict_resolved': baseline == 'requirements_conflict' and feasible,
        'full_feasibility_established': feasible,
        'protected_assignment_conflicts': protected_conflicts,
        'boundary': 'Results apply only to these inputs. An inconclusive check is not proof of feasibility or impossibility.'}
