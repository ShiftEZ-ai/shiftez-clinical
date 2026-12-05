"""Final proposal truth is separate from search phases and diagnostic model proofs."""


GENERATION_RUN_ERROR_RESULTS = frozenset({'invalid_inputs', 'model_invalid', 'translation_error', 'implementation_error'})
SOLVER_STATUSES = frozenset({'OPTIMAL', 'FEASIBLE', 'INFEASIBLE', 'UNKNOWN'})
DIAGNOSTIC_PROPOSAL_MESSAGE = 'Incomplete diagnostic proposal. Review it; it is not a feasible operational rota.'
SCORE_OPTIMISATION_UNFINISHED = 'complete; score optimisation unfinished'


def unvalidated_checkpoint(result):
    if not result or not result.get('checkpointed'):
        return False
    validation = result.get('validation')
    return not isinstance(validation, dict) or type(validation.get('valid')) is not bool


def coupled_witness(result, fingerprint=None):
    completion = result.get('completion') or {}
    witness = completion.get('witness_hash')
    return (result.get('proof_scope') == 'coupled_completion'
            and (fingerprint is None or completion.get('input_fingerprint') == fingerprint)
            and isinstance(witness, str) and len(witness) == 64
            and (completion.get('status') in {'OPTIMAL', 'FEASIBLE'} or result.get('diagnostic_proposal') is True))


def solver_status(result):
    """Return the literal solver status retained on every generation result."""
    explicit = result.get('solver_status')
    if explicit in SOLVER_STATUSES:
        return explicit
    weighted = result.get('weighted_status')
    if weighted in SOLVER_STATUSES:
        return weighted
    if result.get('status') == 'requirements_conflict':
        return 'INFEASIBLE'
    outcome = result.get('generation_outcome') or {}
    return outcome.get('status') if outcome.get('status') in SOLVER_STATUSES else 'UNKNOWN'


def score_value(result):
    """Return the compact score only when available and final."""
    if result.get('score_completed') is False:
        return None
    summary = result.get('summary') or {}
    saved = summary.get('score_saved') or summary.get('score')
    if not isinstance(saved, dict):
        return None
    value = saved.get('score')
    # A candidate with mandatory findings has no publishable score, but its
    # uncapped score is still useful in the run receipt once it placed work.
    if value is None and (summary.get('filled_places') or 0) > 0:
        value = saved.get('uncapped_score')
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def generation_outcome(result):
    status = result.get('status')
    validation = result.get('validation') or {}
    retained = result.get('generation_outcome') or {}
    strict = (result.get('conflict') or {}).get('strict_status', retained.get('strict_status'))
    if status == 'requirements_conflict':
        strict = 'INFEASIBLE'
    candidate = 'none'
    if (result.get('lookahead') == 'coupled' or result.get('proof_scope') == 'coupled_completion') and not coupled_witness(result):
        pass
    elif result.get('checkpointed') and not unvalidated_checkpoint(result):
        candidate = 'with_gaps'
    elif status in {'candidate_feasible', 'candidate_with_gaps', 'unknown_time_limit', 'needs_more_time'}:
        candidate = ('with_gaps' if result.get('diagnostic_proposal') and
                     (validation.get('valid') is not None or validation.get('error_count')) else
                     'valid' if validation.get('valid') is True and not validation.get('error_count')
                     else 'with_gaps' if validation.get('valid') is False or validation.get('error_count') else 'none')
    optimal = candidate == 'valid' and result.get('optimality_proven', retained.get('optimality_proven')) is True
    return {'status': ('OPTIMAL' if optimal else 'FEASIBLE') if candidate == 'valid' else
                     'INFEASIBLE' if strict == 'INFEASIBLE' else 'UNKNOWN',
            'candidate': candidate, 'strict_status': strict, 'optimality_proven': optimal}


def safety_count_conflict(data, findings):
    """An empty numeric range is a proof of infeasibility before searching."""
    from .time import now

    causes = []
    for finding in findings:
        detail, message = finding['detail'], finding['message']
        session_ids = detail['affected_shift_ids']
        requirements = [{'kind': 'policy', 'name': 'Team leads', 'rule_kind': 'team_lead_requirement',
                         'rule_id': bound['policy_id'], 'revision': bound.get('revision'),
                         'line_id': bound['line_id'], 'line': bound['line_index'], 'slot': bound['slot'],
                         'comparison': comparison, 'amount': bound['value'],
                         'safety': True, 'person_ids': [], 'session_ids': session_ids}
                        for pair in detail['bounds'] for comparison, bound in pair.items()]
        pair = detail['bounds'][0]
        causes.append({'key': finding['rule_id'], 'message': message, 'requirements': requirements,
                       'session_ids': session_ids,
                       'evidence': {'required_places': pair['minimum']['value'],
                                    'maximum_possible': pair['maximum']['value'], 'complete': True,
                                    'basis': 'confirmed_capacity_upper_bound', 'person_ids': [],
                                    'session_ids': session_ids, 'message': message},
                       'decisions': [{'kind': 'open_rule', 'rule_id': target['policy_id'],
                                      'line_id': target['line_id'], 'line': target['line_index'],
                                      'slot': target['slot'], 'requires_approval': False,
                                      'person_ids': [], 'session_ids': session_ids}
                                     for target in detail['rule_lines']]})
    affected = {sid for cause in causes for sid in cause['session_ids']}
    explanation = {'code': 'CONFLICTING_REQUIREMENTS', 'strict_status': 'INFEASIBLE',
                   'explanation_status': 'INFEASIBLE', 'solver_status': 'INFEASIBLE',
                   'implementation_error': False, 'proven': True, 'basis': 'capacity_relaxation',
                   'proof_kind': 'sufficient_set_with_background', 'minimal': False, 'exhaustive': False,
                   'input_fingerprint': data['fingerprint'], 'checked_at': now().isoformat(), 'elapsed_seconds': 0,
                   'timing': {'budget_seconds': 0, 'elapsed_seconds': 0, 'stop_reason': 'completed'},
                   'requirements': [r for cause in causes for r in cause['requirements']], 'people': [],
                   'sessions': [{'id': s['id'], 'name': s['type_snapshot']['name'], 'start': s['start'], 'end': s['end']}
                                for s in data['shifts'] if s['id'] in affected],
                   'causes': causes, 'message': findings[0]['message'],
                   'boundary': 'Resolving the conflicting counts may still leave other findings.'}
    result = {'status': 'requirements_conflict', 'solver_status': 'INFEASIBLE', 'weighted_status': 'INFEASIBLE',
              'input_fingerprint': data['fingerprint'], 'issues': findings, 'message': explanation['message'],
              'conflict': explanation, 'diagnostics': [explanation], 'additions': [], 'removals': []}
    return {**result, 'generation_outcome': generation_outcome(result)}
