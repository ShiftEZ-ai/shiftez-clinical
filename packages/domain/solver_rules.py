"""Solver definition checks shared by proposal saving and generation.

These checks establish compatibility, not feasibility of a particular rota.
The public field catalogue comes from the existing canonical schemas.
"""
from fractions import Fraction
import json

from pydantic import TypeAdapter, ValidationError
from packages.contracts.schemas import (ALWAYS_MANDATORY_KINDS, GENERATION_SCOPE_CAPABILITY, ID,
                                        SCHEDULING_FACT_CATALOGUES, GenerationOptions, PolicyDefinition)
from .duty_runs import CODES as DUTY_RUN_CODES
from .rule_serialization import stored_definition

# Bump when translation semantics change; receipts and proposals bind this version.
# 33: bind weighted scoring, scoped fairness and whole-run search budgets to proposals.
# 35: bind shared working-day quota amounts to generated proposals.
# 36: preserve mandatory quota minima and exclude conflicted supervision from proposals.
# 38: retain supported probing to avoid false infeasibility in weighted fairness models.
# 41: keep relative fair share within staffing demand.
# 42: keep weighted service-mode balance within staffing demand.
# 43: scope staffing exemptions to duties that can meet the demand.
# 44: retain both bounds of contradictory team lead ranges in frozen inputs.
# 45: also bind current department safety scopes during generation.
# 46: compile duty rank and supervision constraints using current rank validity.
# 48: check proposed safety rules on the same selector basis as activation.
# 49: bind prospective safety selectors to the receipt before their rules activate.
# 50: combine baseline safety with mandatory supervision spread on selected attendance and named pairs.
# 51: bind distinct scoped cover, time for safe subsets, and lead priority objectives.
# 53: bind cover citations, saved lead floors and diagnostic lead qualification to prepared results.
# 54: reserve fixed fill credits and keep tiered trainee places neutral to cover surplus.
# 56: score advisory staffing combinations within a session.
# 57: select eligible spread peers and optimise strict weekly trainee rounds.
# 58: optimise weekly turns before desired cover and separate hard feasibility.
# 59: share booked and requested work only, without treating limits as demand.
# 62: bind repair evidence to the mandatory handover checks.
# 63: keep sessions that request staffing within that request in every run, not only with fair share goals.
# 64: keep handover duties uncapped and lift staffing limits only where a fixed balance target counts.
# 65: bind each overtime line to its approved limits and dated offered-hour shares.
# 66: compile advisory spread_evenly, supervision spread tie-breaker, and recurring supervision_continuity.
# 67: count workload-eligible closed shifts in solver quotas/goals/score, compile mandatory share caps, and tie-break weekly supervision spread.
# 68: allow locked share-cap breaches without blocking unrelated open sessions, and include workload-counted closed shifts in pair_limit opportunities.
# 69: rule checks treat only immovable seats as kept work and prove any open place or share-cap excess they leave unavoidable.
# 73: count prior turns from fairness_history in DutyAlternation (#4211); 71 and 72 are reserved for #4134 and #4204.
# 74: settle each duty's places and links before ranked fair turns choose who fills them, closed sessions counting as work included.
# 75: the same model and schedules; a worker of an earlier build must not take up a run whose evidence rows were stored ahead (#4257).
# 90: read rule hours and quota periods at a clock change (#4561); main counts from 90, the release branch from 77.
# 91: a strength taken from above is kept for the hours it was asked for (#4802); the release branch has its own number.
# 92: only an unsupervised duty's own reason waives its missing supervisor (#4719).
# 93: only sessions that take place count for a shared team lead, over midnight too (#4837).
# 93: a rest or next-day limit holds between two rotas (#4798); the release branch has its own number.
# 93: a person's own quota line with dates takes the broader line away on those dates only (#4887).
# 93: hours published in other rotas count once against a limit for a period (#5016).
# 94: a blank strength is taken for each choice of "Count: Each", from the days that choice counts (#4933).
# 94: a minimum for some weekdays or dates shrinks by the share of its own days that another line took over (#4754).
# 94: with "Count: Each", what holds when a night starts is kept apart from what holds for all of it (#5085).
# 95: work a rest limit does not concern no longer hides the duty it names (#4906).
# 95: a kept duty with a typed reason is left out of the limit the reason covers, as in the check (#4934).
# 95: a neighbouring rota's breach raises a limit only where this rota's kept work already shares it (#4903).
# 96: a duty keeps its times on the wall when the clocks change, for its length, staffing and equipment (#4621, #4981).
# 96: a line that names people by a tag is built like one that names them one by one (#4788).
# 96: a booking kept during leave with a typed reason is cover (#4838).
# 96: a night over the week's end counts its hours in each week under that week's strength (#4751).
# 96: mandatory limits and the pairings of supervision continuity are built on today's lists in an open draft (#4592).
COMPILER_VERSION = 'cp-sat-96'
PLANNING_LIMITS = {'max_sessions': 1500, 'max_people': 500, 'max_period_days': 31}


def session_span_days(shifts):
    """Days covered by the sessions being scheduled (a long rota is scheduled a month at a time)."""
    from datetime import datetime
    if not shifts:
        return 0
    first = min(datetime.fromisoformat(str(s['start'])) for s in shifts)
    last = max(datetime.fromisoformat(str(s['end'])) for s in shifts)
    return (last - first).total_seconds() / 86400
SUPPORTED_RULES = frozenset({
    'team_lead_requirement', 'handover_overlap', 'restriction', 'min_rest', 'minimum_cover', 'maximum_participants',
    'supervision_limit', 'spread_evenly', 'supervision_continuity', 'absence_closure', 'max_hours', 'max_duties', 'block_quota',
    'forbidden_transition', 'max_consecutive_days', 'travel_buffer', *DUTY_RUN_CODES,
    'max_consecutive_weekends', 'allocation_overtime', 'allocation_preference', 'balance_goal',
    'run_length', 'days_off_run', 'weekend_shape', 'shift_succession', 'together_apart', 'duty_alternation',
    'staffing_combinations',
    'catalogue',  # its lines are the kinds above (packages/domain/rule_lines.py), each checked here
})


def definition_issues(definition, *, historical=False, expanded=False, stored_quota=False, defer_goals=False):
    """Return only field/code/message keys; compatibility adds rule identity before 422 and capped storage."""
    raw = definition if isinstance(definition, PolicyDefinition) and not historical else stored_definition(definition)
    rule = raw.rule if isinstance(raw, PolicyDefinition) else raw.get('rule') if isinstance(raw, dict) else None
    kind = rule.get('kind') if isinstance(rule, dict) else getattr(rule, 'kind', None)
    if isinstance(kind, str) and kind not in SUPPORTED_RULES:
        return [{'field': 'definition.rule.kind', 'code': 'UNSUPPORTED_SOLVER_RULE',
                 'message': 'Automatic scheduling does not support this rule.'}]
    try:
        if historical:
            from .rule_lines import _valid
            raw = _valid(json.dumps(raw, sort_keys=True, default=str), stored_goal=False,
                         resolved_catalogue_line=expanded)
        else:
            raw = PolicyDefinition.model_validate(raw, context={'historical': False, 'stored_quota': stored_quota}).model_dump(mode='json')
    except ValidationError as error:
        return [{'field': '.'.join(['definition', *map(str, e['loc'])]),
                 'code': 'INVALID_RULE_DEFINITION', 'message': e['msg']}
                for e in error.errors(include_input=False, include_url=False)]
    if raw['rule']['kind'] == 'catalogue':
        if defer_goals and raw['rule']['id'] == 'fair_share':
            # A converted goal may keep every amount on its bound personal facts.
            # Its carrier must pass the schema here and the assembled goal below.
            return []
        from .rule_lines import expand, issues
        found = issues(raw)
        if found:
            return found
        # Each copy was built through the old schemas: only the solver's precision is left to check.
        return [{**issue, 'field': f"definition.rule.lines.{c['template_line']['line']}" + issue['field'].removeprefix('definition')}
                for c in expand({'id': '', 'definition': {**raw, 'rule': {**raw['rule'], 'on': True}}}, outrank=False)
                for issue in _precision(c['definition']['rule'])]
    return _precision(raw['rule'])


def _precision(rule):
    fields = {}
    if rule['kind'] == 'allocation_preference':
        fields = {'balance_weight': 10_000, 'balance_target_share': 10_000}
    elif rule['kind'] == 'block_quota':
        fields = {'amount': 1_000_000_000}
    elif rule['kind'] == 'balance_goal':
        fields = {'weight': 10_000, 'target_share': 10_000}
    return [{'field': 'definition.rule.' + field, 'code': 'UNSUPPORTED_SOLVER_PRECISION',
             'message': 'Use a simpler fraction for this value.'}
            for field, maximum in fields.items()
            if Fraction(str(rule[field])).denominator > maximum]


def capability_catalogue():
    schema = PolicyDefinition.model_json_schema()
    mapping = schema['properties']['rule']['discriminator']['mapping']
    return {'compiler_version': COMPILER_VERSION,
            'rule_kinds': sorted(SUPPORTED_RULES.intersection(mapping)),
            'always_mandatory_kinds': sorted(ALWAYS_MANDATORY_KINDS),
            'definition_schema': schema,
            'generation_defaults': GenerationOptions().model_dump(mode='json'),
            'precision_denominator_limits': {
                'allocation_preference.balance_weight': 10_000,
                'allocation_preference.balance_target_share': 10_000,
                'balance_goal.weight': 10_000,
                'balance_goal.target_share': 10_000,
                'block_quota.amount': 1_000_000_000},
            'boundary': 'Compatible definitions do not establish rota feasibility.'}


_FACT_ID = TypeAdapter(ID)


def _fact_problem(fact):
    """Binding reads the catalogue, line and provenance before it emits a policy."""
    from packages.contracts.rule_catalogue import CATALOGUE_MAPPING, catalogue_entry
    from packages.contracts.schemas import CatalogueRule, RuleSourceReference
    from .rule_lines import fact_catalogue_version

    body = fact.get('data', fact)
    if not isinstance(body, dict):
        return 'data', 'The scheduling fact needs a data object.'
    line = body.get('line')
    if not isinstance(line, dict):
        return 'data.line', 'The scheduling fact needs a rule line.'
    ident = body.get('catalogue_id')
    if not isinstance(ident, str):
        return 'data.catalogue_id', 'The scheduling fact needs a catalogue entry.'
    version = fact_catalogue_version(body)
    if type(version) is not int:
        return 'data.catalogue_version', 'The scheduling fact needs a catalogue version.'
    if not catalogue_entry(ident, version):
        return 'data.catalogue_id', 'The scheduling fact references an unknown catalogue entry.'
    kind = fact.get('kind')
    catalogue = CATALOGUE_MAPPING.get(ident) if version == 1 and kind == 'workload' else ident
    if (not isinstance(kind, str) or body.get('kind', kind) != kind
            or catalogue not in SCHEDULING_FACT_CATALOGUES.get(kind, ())):
        return 'kind', 'The scheduling fact kind does not match its catalogue source.'
    # The outer subject is what fact_policy actually applies. Calendar and event
    # protection can instead identify their audience independently of one person.
    person = fact.get('person_id')
    if body.get('person_id', person) != person:
        return 'person_id', 'The scheduling fact needs one consistent person.'
    if kind != 'protected_time' or person is not None:
        try:
            _FACT_ID.validate_python(person)
        except ValidationError:
            return 'person_id', 'The scheduling fact needs a valid person.'
    elif not (fact.get('calendar_entry_id') or line.get('calendar_entry_id')
              or fact.get('event_occurrence_id') and body.get('interval') and line.get('who')):
        return 'calendar_entry_id', 'Protected time needs a person or calendar entry.'
    if not isinstance(line.get('source_bindings', {}), dict):
        return 'data.line.source_bindings', 'The rule line needs a source binding map.'
    if fact['kind'] == 'protected_time' and body.get('interval') and not fact.get('event_occurrence_id'):
        return 'event_occurrence_id', 'The protected interval needs an occurrence.'
    if ident == 'fair_share' or body.get('goal_ref') is not None:
        try:
            goal = RuleSourceReference.model_validate(body.get('goal_ref'))
            if goal.slot not in (None, 'target'):
                return 'data.goal_ref', 'The personal amount must reference the target number.'
        except ValidationError:
            return 'data.goal_ref', 'The scheduling fact needs a valid source goal.'
    try:
        checked = CatalogueRule.model_validate({'kind': 'catalogue', 'id': ident, 'catalogue_version': version,
                                                'lines': [stored_definition(line)]}, context={'historical': True})
    except ValidationError as error:
        issue = error.errors(include_input=False, include_url=False)[0]
        loc = issue['loc']
        suffix = loc[2:] if loc[:2] == ('lines', 0) else ()
        return '.'.join(('data.line', *map(str, suffix))), issue['msg']
    numbers = checked.lines[0].numbers
    if kind == 'protected_time' and set(numbers) != {'apply'} or kind == 'workload' and 'apply' in numbers:
        return 'kind', 'The scheduling fact kind does not match its rule line.'
    if kind == 'overtime_offer' and any(n.level == 'mandatory' for n in numbers.values()):
        return 'data.line.numbers', 'Overtime offers must be advisory.'


def compatibility_issues(data):
    from packages.contracts.schemas import has_quota_policy
    from .conditions import active_rules
    from .rule_lines import RuleBindingError, bound_policies, check_policy_envelope

    def issues(policy, defer_goals):
        data.get('_check_budget', lambda: None)()
        if not isinstance(policy.get('definition'), dict):
            return [{'field': 'definition', 'code': 'INVALID_RULE_DEFINITION', 'source_kind': 'policy',
                     'message': 'The active policy needs a definition.'}]
        carrier = policy.get('_v2_validation_definition')
        definition = carrier if carrier is not None else policy['definition']
        found = definition_issues(definition, historical=True, defer_goals=defer_goals)
        if found:
            return found
        projected = (policy.get('_zero_max_projection') or policy.get('_live_zero_line_ids'))
        if carrier is None and not policy.get('_v2_base_variants') and not (
                projected and has_quota_policy(definition['rule'])):
            return []
        try:
            # Validate the actual emitted sides after checking the whole source or v2 carrier.
            return [issue for copy in active_rules([policy], overrides=False)
                    for issue in definition_issues({**copy['definition'], 'listed_only': False,
                                                    'scope': definition.get('scope', {})}, historical=True, expanded=True)]
        except ValidationError as error:
            return [{'field': '.'.join(['definition', *map(str, e['loc'])]),
                     'code': 'INVALID_RULE_DEFINITION', 'message': e['msg']}
                    for e in error.errors(include_input=False, include_url=False)]
        except (KeyError, IndexError, TypeError, AttributeError, ValueError):
            return [{'field': '_v2_source_lines', 'code': 'INVALID_RULE_DEFINITION', 'source_kind': 'policy',
                     'message': 'Invalid resolved source lines.'}]

    def check(policies, *, defer_goals=False):
        return [{**issue, **identity(policy)}
                for policy in policies
                if policy['status'] == 'active' and policy.get('active', True)
                for issue in issues(policy, defer_goals)]

    def identity(source):
        ident, revision = source.get('id'), source.get('revision')
        return {'rule_id': ident if isinstance(ident, str) and ident else None,
                'rule_revision': revision if type(revision) is int and revision > 0 else None}

    def source_issue(source, field, message, kind='fact'):
        return {'field': field, 'code': 'INVALID_RULE_DEFINITION', 'message': message,
                'source_kind': kind, **identity(source)}

    policies = data['policies']
    try:
        for policy in policies:
            check_policy_envelope(policy)
    except RuleBindingError as error:
        return [source_issue(error.source, error.field, str(error), error.kind)]
    defer_goals = bool(data.get('source_bindings') and not data.get('_catalogue_v2_materialized'))
    found = check(policies, defer_goals=defer_goals)
    # Native and source-bound facts both inspect the line before a policy exists to validate.
    for fact in data.get('scheduling_facts') or ():
        data.get('_check_budget', lambda: None)()
        if not isinstance(fact, dict):
            return [source_issue({}, 'fact', 'The scheduling fact needs a record.')]
        if fact.get('status', 'active') != 'active' or not fact.get('on', True):
            continue
        if problem := _fact_problem(fact):
            found.append(source_issue(fact, *problem))
    if found:
        return found
    # Proof inputs have raw destinations; API snapshots already contain these source partitions.
    original = {p['id']: p.get('definition') for p in policies if not (defer_goals and p.get('kind') == 'catalogue')}
    try:
        bound = bound_policies(policies, data, for_solver=True)
    except RuleBindingError as error:
        return [source_issue(error.source, error.field, str(error), error.kind)]
    return check(policy for policy in bound if policy['definition'] != original.get(policy['id']))


def generation_manifest():
    return {'algorithm': COMPILER_VERSION, 'engine': 'cp_sat', **PLANNING_LIMITS,
            'generation_scope': GENERATION_SCOPE_CAPABILITY,
            'default_options': GenerationOptions().model_dump(mode='json'),
            'supported_rule_kinds': sorted(SUPPORTED_RULES),
            'supported_type_schema_versions': [1], 'preserves_locked_assignments': True,
            'auto_publish': False, 'optimality_claim': 'Only when proven for all configured objectives',
            'search_time_unit': 'minutes', 'modes': ['rebalance', 'fill_gaps']}
