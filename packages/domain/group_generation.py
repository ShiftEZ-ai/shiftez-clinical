"""Joint CP-SAT completion evidence, projected to one authorized group's actual changes."""
from copy import deepcopy
from .proposal_reconciliation import overlay, comparison
from .validation import evaluate
from .generation_scope import population_allows, scope_receipt, selected_session_ids
from .rota_summary import generation_fix_lists
from .input_manifest import digest
from .score import schedule_score
from .solver_summary import summarise
from .generation_outcome import GENERATION_RUN_ERROR_RESULTS, generation_outcome, score_value, solver_status


def witness_progress(report):
    if report is None:
        return None
    def update(value):
        # A joint incumbent is not the actual-only proposal; publish stages without fictional roster/score changes.
        projected = {key: child for key, child in value.items() if key not in
            {'events', 'solution', 'best_score', 'shared_validation_passed', 'selected_scope_validation_passed'}}
        if projected.get('stage') == 'ready':
            projected['stage'] = 'validating'
        report({**projected, 'proof_scope': 'coupled_completion'})
    return update


def completion_receipt(snapshot):
    return {'lookahead': 'coupled', 'proof_scope': 'coupled_completion', 'completion': {
        'status': 'UNKNOWN',
        'required_group_ids': sorted({group['group_id'] for group in snapshot.get('planning_group_versions', [])
                                      if group['group_id'] != snapshot['planning_group_id']}),
        'input_fingerprint': snapshot['fingerprint'], 'witness_hash': None}}


def generate(snapshot, solve, *, control=None):
    joint = deepcopy(snapshot)
    joint.pop('lookahead', None)
    joint['_group_witness_population'] = joint.pop('planning_population')
    joint['generation_session_ids'] = list(snapshot['focus_ids'])
    # All existing outsider work is fixed. Other populations may receive witness additions only.
    scope = joint.pop('generation_scope')
    joint['_group_keep_existing'] = scope['protection'] == 'keep_existing'
    if joint['_group_keep_existing']:
        for shift in joint['shifts']:
            for person in shift['participants']:
                person['_witness_fixed'] = True
    result, witnessed = solve(joint)
    check = control.check if control is not None else lambda: None
    diagnostic = bool(result.get('diagnostic_proposal') or snapshot.get('diagnostic_proposal'))
    status = result['status']
    strict = generation_outcome(result)['strict_status']
    witness = (status in {'candidate_feasible', 'candidate_with_gaps'} and witnessed is not None
               and result.get('input_fingerprint') == snapshot['fingerprint']
               and all(witnessed.get(key) == result.get(key)
                       for key in ('input_fingerprint', 'status', 'additions', 'removals', 'validation')))
    feasible = (witness and not diagnostic and status == 'candidate_feasible'
                and (result.get('validation') or {}).get('valid') is True)
    meta = {**scope_receipt(snapshot), **completion_receipt(snapshot), 'optimality_proven': False}
    completion = meta['completion']
    if feasible:
        completion['status'] = 'OPTIMAL' if result.get('optimality_proven') else 'FEASIBLE'
    elif strict == 'INFEASIBLE' and status not in GENERATION_RUN_ERROR_RESULTS:
        completion['status'] = 'INFEASIBLE'

    def without_proposal(status):
        facts = {key: result[key] for key in ('algorithm_version', 'solver_version', 'input_fingerprint',
                 'message', 'issues', 'conflict', 'diagnostics', 'diagnostics_complete') if key in result}
        literal = (solver_status(result) if status == result['status'] and
                   status not in {'needs_more_time', 'unknown_time_limit'} else 'UNKNOWN')
        return {**facts, **meta, 'status': status, 'diagnostic_proposal': diagnostic,
                'additions': [], 'removals': [], 'score_completed': False, 'solver_status': literal}

    if not (feasible or witness and diagnostic):
        return without_proposal('needs_more_time' if status in {'candidate_feasible', 'candidate_with_gaps'} else status)
    check()
    completion['witness_hash'] = digest({key: result[key] for key in ('additions', 'removals')})
    shifts = {s['id']: s for s in snapshot['shifts']}
    additions = [a for a in result.get('additions', []) if a['shift_id'] in shifts and
        population_allows(snapshot, shifts[a['shift_id']], a['participant']['person_id'], a['participant'])]
    removals = [r for r in result.get('removals', []) if r['shift_id'] in shifts and
        population_allows(snapshot, shifts[r['shift_id']], r['person_id'])]
    # A trainee cannot be saved with a supervisor that exists only in the witness.
    removed = {(r['shift_id'], r['person_id']) for r in removals}
    real = {(s['id'], p['person_id']) for s in snapshot['shifts'] for p in s['participants']} - removed
    real.update((a['shift_id'], a['participant']['person_id']) for a in additions)
    own_decisions = len(additions)
    additions = [a for a in additions if not a['participant'].get('supervisor_person_id') or
                 (a['shift_id'], a['participant']['supervisor_person_id']) in real]
    if len(additions) != own_decisions:
        completion.update(status='INFEASIBLE' if strict == 'INFEASIBLE' else 'UNKNOWN', witness_hash=None)
        return without_proposal('needs_more_time')
    proposed = {**result, 'additions': additions, 'removals': removals}
    actual = overlay(snapshot, proposed, list(range(len(additions))), list(range(len(removals))))
    actual['_check_budget'] = check
    checked = evaluate(actual, allocation_round_source=snapshot)
    before = evaluate({**snapshot, '_check_budget': check, '_skip_rounds': True})
    if not comparison(before, checked)['no_new_problems']:
        completion.update(status='INFEASIBLE' if strict == 'INFEASIBLE' else 'UNKNOWN', witness_hash=None)
        return without_proposal('needs_more_time')
    proposed.update(validation=checked, status='candidate_feasible' if checked['valid'] and not diagnostic else
                    'candidate_with_gaps')
    check()
    if control is not None:
        control.validated_result = {**proposed, **meta, 'summary': {}, 'score_completed': False}
    summary = summarise(actual, checked, [], set(selected_session_ids(snapshot)))
    scoring = snapshot.get('generation_defaults', snapshot.get('generation_options'))
    score_before = schedule_score({**snapshot, **snapshot.get('score_context', {}), '_check_budget': check}, before, scoring)
    score_saved = schedule_score({**actual, **snapshot.get('score_context', {}), 'shifts': actual['shifts']}, checked, scoring)
    check()
    summary.update(score_before=score_before, score_saved=score_saved, score=score_saved)
    proposed['summary'] = summary
    proposed.update(generation_fix_lists({**snapshot, '_check_budget': check}, proposed,
        stopped=lambda: bool(control and (control.search_control() or {}).get('stop'))))
    final = {**proposed, **meta}
    final['solver_status'] = solver_status(final)
    final['score'] = score_value(final)
    return {**final, 'generation_outcome': generation_outcome(final)}
