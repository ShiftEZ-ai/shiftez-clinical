"""Configured fill stages over existing staffing and quota opportunities."""
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from math import gcd
from typing import NamedTuple
from zoneinfo import ZoneInfo

from .conditions import counting_key, trainee_place_placement
from .time import aware

from packages.contracts.schemas import GENERATION_STAGE_LABELS


FIRST_TRAINEE_STAGE_PREFIX = 'fill:trainee_places:'
STAGE_ORDER = ('mandatory_cover', 'mandatory_quota', 'desired')
STAGE_LABELS = {stage: GENERATION_STAGE_LABELS[stage].lower() for stage in STAGE_ORDER}


def stage_label(name):
    """Return the user-facing name for a fill or objective stage."""
    parts = name.split(':', 2)
    stage = parts[1] if parts[0] == 'fill' and len(parts) > 1 else name
    if stage == 'fixed' and len(parts) == 3:
        stage = parts[2]
    if stage == 'coverage':
        stage = STAGE_ORDER[0]
    elif stage == 'diagnostic_minima':
        stage = STAGE_ORDER[1]
    elif stage == 'diagnostic_minimum_depth':
        return 'minimum quota shortfall'
    elif stage == 'desired_coverage':
        stage = STAGE_ORDER[2]
    return STAGE_LABELS.get(stage, stage.replace('_', ' '))


def stage_progress(before, after, strict_first=True):
    """Allow progress in the first open stage, or a later stage without regression."""
    first = next((index for index, value in enumerate(before) if value), None)
    if first is None:
        return False
    if strict_first:
        return after[first] < before[first] and all(
            candidate <= current for current, candidate in zip(before[:first], after[:first]))
    target = next((index for index in range(first, len(before)) if after[index] < before[index]), None)
    return target is not None and all(candidate <= current for current, candidate in zip(before[:target], after[:target]))


def allocation_order_rules(policies):
    return [p for p in policies if (rule := p['definition']['rule'])['kind'] == 'allocation_preference'
            and rule.get('session_priority')]


def allocation_tier(data, shift, person_id, supervisor_id=None, *, rules=None):
    """A matching place contributes its position once. The first matching place wins."""
    from .generation import allocation_policy_matches, allocation_supervisor_present, has_supervisor_preference, preferred_supervisors
    ranks = []
    present = None
    for policy in allocation_order_rules(data['policies']) if rules is None else rules:
        if not allocation_policy_matches(data, policy, shift, person_id):
            continue
        rule = policy['definition']['rule']
        if has_supervisor_preference(rule):
            if present is None:
                a, b = aware(shift['start']), aware(shift['end'])
                present = {p['person_id'] for p in shift['participants']
                           if (not supervisor_id or p['person_id'] == supervisor_id)
                           and allocation_supervisor_present(data, shift, p, a, b)}
            if not preferred_supervisors(data, rule, shift, person_id, present):
                continue
        ranks.append(rule['session_priority'])
    return max(ranks, default=0)


def trainee_place_ordinal(rule):
    """Canonical ordinal trainee place, reading legacy first_trainee_places as place 1."""
    ordinal = rule.get('trainee_place')
    return ordinal if ordinal is not None else (1 if rule.get('first_trainee_places') else None)


def trainee_place_policies(data, shift, person_id, supervisor_ids, rules):
    """Resolve the highest matching rank separately for each ordinal place."""
    from .generation import allocation_policy_matches, has_supervisor_preference, preferred_supervisors

    ordinary_rank = None
    places = {}
    for policy in rules:
        rule = policy['definition']['rule']
        value = rule['session_priority']
        if not allocation_policy_matches(data, policy, shift, person_id):
            continue
        if has_supervisor_preference(rule) and not preferred_supervisors(data, rule, shift, person_id, supervisor_ids):
            continue
        ordinal = trainee_place_ordinal(rule)
        if ordinal is None:
            ordinary_rank = value if ordinary_rank is None else max(value, ordinary_rank)
            continue
        previous = places.get(ordinal)
        if previous is None or value > previous['definition']['rule']['session_priority'] or (
                value == previous['definition']['rule']['session_priority']
                and trainee_place_placement(policy, 'weighted') == 'tier'
                and trainee_place_placement(previous, 'weighted') == 'weighted'):
            places[ordinal] = policy
    if ordinary_rank is not None and 1 in places and places[1]['definition']['rule']['session_priority'] < ordinary_rank:
        del places[1]
    return places


def trainee_place_credit(ranked, model=None, *, ordinal=1):
    """Credit a ranked supervisor load exactly when it reaches the selected place."""
    if model is None:
        return int(sum(1 for pair in ranked if pair) >= ordinal)
    credit = model.new_bool_var('first_trainee_place')
    load = sum(ranked)
    model.add(load >= ordinal).only_enforce_if(credit)
    model.add(load < ordinal).only_enforce_if(credit.Not())
    return credit


def recorded_trainee_pairs(data, shift):
    from .participation import presence_intervals
    from .validation import effective_type_definition, qualified, qualified_supervisor, supervision_commitments, trainee_intervals

    if '_supervision_commitments' not in data:
        data = {**data, '_supervision_commitments': supervision_commitments(data)}
    definition = effective_type_definition(data, shift)
    present = {p['person_id']: p for p in shift['participants']}
    for pid, trainee in present.items():
        supervisor = trainee.get('supervisor_person_id')
        if supervisor not in present or pid == supervisor:
            continue
        intervals = trainee_intervals(data, shift, trainee)
        staff = present[supervisor]
        staff_presence = presence_intervals(staff)
        if intervals and all(any(lo <= a and b <= hi for lo, hi in staff_presence)
                             and qualified(data, pid, shift, definition, a, b)
                             and qualified_supervisor(data, shift, staff, a, b, definition=definition)
                             for a, b in intervals):
            yield pid, supervisor


def trainee_place_source(policy):
    return policy['id'], (policy.get('template_line') or {}).get('id'), counting_key(policy)


def allocation_week(data, shift):
    org = data['organisation']
    day = aware(shift['start']).astimezone(ZoneInfo(org['timezone'])).date()
    return day - timedelta(days=(day.weekday() - org['week_start']) % 7)


def counts_distinct_trainees(policy):
    return policy['definition']['rule'].get('count') == 'distinct_trainees'


def trainee_place_rows(data, shifts, pairings, rules, model=None, *, reached=None):
    if not any(trainee_place_ordinal(p['definition']['rule']) for p in rules):
        return []
    check = data.get('_check_budget', lambda: None)
    sources = defaultdict(dict)
    for (sid, pid, supervisor), pair in pairings.items():
        check()
        for ordinal, policy in trainee_place_policies(data, shifts[sid], pid, {supervisor}, rules).items():
            key = (policy['definition']['rule']['session_priority'], ordinal), sid, supervisor
            source = trainee_place_source(policy)
            sources[key].setdefault(source, (policy, []))[1].append((pid, pair))
    rows = []
    reach_groups = defaultdict(dict)
    def _source_key(item):
        policy = item[0]
        rule_id, line_id, bucket = trainee_place_source(policy)
        return (trainee_place_placement(policy, 'weighted') != 'tier',
                counts_distinct_trainees(policy), rule_id, line_id or '', bucket)

    for (priority, sid, supervisor), cell in sources.items():
        check()
        _, ordinal = priority
        source_rows = sorted(cell.values(), key=_source_key)
        distinct_competition = len(source_rows) > 1 and any(counts_distinct_trainees(p) for p, _ in source_rows)
        previous = None
        for policy, members in source_rows:
            if len(members) < ordinal:
                continue
            filled = trainee_place_credit([pair for _, pair in members], model, ordinal=ordinal)
            if counts_distinct_trainees(policy):
                available = filled
                if previous is not None and model is None:
                    available = filled and not previous
                elif previous is not None:
                    available = model.new_bool_var('trainee_reach_cell')
                    model.add_bool_and([filled, previous.Not()]).only_enforce_if(available)
                    model.add_bool_or([filled.Not(), previous]).only_enforce_if(available.Not())
                week = allocation_week(data, shifts[sid])
                group = trainee_place_source(policy), week
                reach_groups[group][len(rows)] = (available, members)
            if distinct_competition:
                if previous is None:
                    previous = filled
                elif model is None:
                    previous = int(previous or filled)
                else:
                    earlier = model.new_bool_var('earlier_trainee_place')
                    model.add_max_equality(earlier, [previous, filled])
                    previous = earlier
            rows.append((priority, sid, supervisor, policy, filled))
    for (source, week), group in reach_groups.items():
        counts = distinct_trainee_credits(group, check, model, reached, source, week)
        for index in group:
            rows[index] = (*rows[index][:4], counts.get(index, 0))
    return rows


def distinct_trainee_credits(group, check, model=None, reached=None, source=None, week=None):
    """Credit each distinct trainee through one filled place, with a maximum matching for the chosen rota."""
    if model is None:
        from .validation import distinct_matches
        matched = distinct_matches({cell: [pid for pid, pair in members if pair] for cell, (available, members) in group.items()
                                    if available}, check)
        if reached is not None:
            reached.update((source, week, pid) for pid in matched)
        return dict.fromkeys(matched.values(), 1)

    claims_by_trainee, claims_by_cell = defaultdict(list), {}
    trainee_cover, cell_cover = {}, []
    for cell, (available, members) in group.items():
        covers_cell = model.new_bool_var('trainee_reach_cover_cell')
        cell_cover.append(covers_cell)
        claims = []
        for pid, pair in members:
            check()
            if pid not in trainee_cover:
                trainee_cover[pid] = model.new_bool_var('trainee_reach_cover_trainee')
            claim = model.new_bool_var('trainee_reach_claim')
            model.add(claim <= pair)
            model.add(covers_cell + trainee_cover[pid] >= available + pair - 1)
            claims.append(claim)
            claims_by_trainee[pid].append(claim)
        claims_by_cell[cell] = sum(claims)
        model.add(claims_by_cell[cell] <= available)
    for claims in claims_by_trainee.values():
        model.add_at_most_one(claims)
    # An equally sized vertex cover certifies the count even after the search stops early.
    model.add(sum(claims_by_cell.values()) == sum(cell_cover) + sum(trainee_cover.values()))
    return claims_by_cell


def first_trainee_place_objectives(rows, allocation_order, model, editable):
    by_cell = defaultdict(list)
    for rank, sid, supervisor, policy, credit in rows:
        if (sid in editable or counts_distinct_trainees(policy)) and trainee_place_placement(policy, allocation_order) == 'tier':
            by_cell[rank, sid, supervisor].append(credit)
    credits = defaultdict(list)
    for (rank, _, _), terms in by_cell.items():
        if len(terms) == 1:
            credits[rank].append(terms[0])
        else:
            any_credit = model.new_bool_var('ranked_trainee_place')
            model.add_max_equality(any_credit, terms)
            credits[rank].append(any_credit)
    tiers = []
    for priority in sorted(credits, key=lambda row: (-row[0], row[1])):
        rank, ordinal = priority
        name = f'{FIRST_TRAINEE_STAGE_PREFIX}{rank}' + (f':{ordinal}' if ordinal > 1 else '')
        tiers.append((name, [-sum(credits[priority])], 0))
    return tiers


def trainee_place_pairs(data, shifts, pairings=None, editable=()):
    from .validation import supervision_commitments

    if '_supervision_commitments' not in data:
        data = {**data, '_supervision_commitments': supervision_commitments(data)}
    pairs = {} if pairings is None else dict(pairings)
    for sid, shift in shifts.items():
        if sid not in editable:
            pairs.update({(sid, pid, supervisor): 1 for pid, supervisor in recorded_trainee_pairs(data, shift)})
    return pairs


def trainee_place_opportunities(data, shifts, rules, lines, choices=None, participants=None, *, candidate_people=None):
    """Supervisor-duty cells with an eligible trainee for the resolved line."""
    from .candidate_evidence import candidate_eligible
    from .generation import allocation_policy_matches
    from .generation_scope import population_allows
    from .participation import presence_intervals
    from .validation import (effective_type_definition, participation_for, qualified_supervisor,
                             session_matches, supervision_commitments, trainee_intervals)

    if not lines:
        return
    if '_supervision_commitments' not in data:
        data = {**data, '_supervision_commitments': supervision_commitments(data)}
    if participants is None:
        participants = {(sid, p['person_id']): p for sid, shift in shifts.items() for p in shift['participants']}
    if choices is None:
        choices = dict.fromkeys(participants, 1)
    if candidate_people is None:
        candidate_people = data['people'].keys()
    check = data.get('_check_budget', lambda: None)
    by_duty = defaultdict(list)
    for sid, pid in choices:
        if sid in shifts:
            by_duty[sid].append(pid)
    for sid, people in by_duty.items():
        check()
        shift = shifts[sid]
        definition = effective_type_definition(data, shift)
        supervision = definition.get('supervision')
        if not supervision:
            continue
        scoped = [line for line in lines if session_matches(data, line['definition']['scope'], shift)]
        if not scoped:
            continue
        line_ids = {id(line) for line in scoped}
        roster = {p['person_id']: p for p in shift['participants']}
        spans = {}
        a, b = aware(shift['start']), aware(shift['end'])
        candidates = roster if shift['locked'] else sorted(roster.keys() | candidate_people)
        for pid in candidates:
            check()
            if not any(allocation_policy_matches(data, line, shift, pid) for line in scoped):
                continue
            trainee = roster.get(pid) or {
                'person_id': pid, 'start': shift['start'], 'end': shift['end'],
                'participation': participation_for(data, pid, shift, a, b),
            }
            intervals = trainee_intervals(data, shift, trainee)
            if intervals and (pid in roster or population_allows(data, shift, pid) and candidate_eligible(data, pid, shift)):
                spans[pid] = intervals
        for supervisor in people:
            staff = participants[sid, supervisor]
            presence = presence_intervals(staff)
            matches = {}
            for pid, intervals in spans.items():
                check()
                if pid == supervisor or not all(any(lo <= a and b <= hi for lo, hi in presence)
                        and qualified_supervisor(data, shift, staff, a, b, definition=definition) for a, b in intervals):
                    continue
                for policy in trainee_place_policies(data, shift, pid, {supervisor}, rules).values():
                    if id(policy) in line_ids:
                        matches.setdefault(trainee_place_source(policy), (policy, []))[1].append(pid)
            capacity = supervision.get('trainees_per_supervisor')
            for policy, members in matches.values():
                ordinal = trainee_place_ordinal(policy['definition']['rule'])
                if len(members) >= ordinal and (capacity is None or capacity >= ordinal):
                    yield policy, sid, supervisor, choices[sid, supervisor], members


def weighted_trainee_place_rows(data, shifts, rules, rows, allocation_order, choices=None, participants=None):
    if not shifts:
        return []
    weighted = [policy for policy in rules if trainee_place_ordinal(policy['definition']['rule'])
                and trainee_place_placement(policy, allocation_order) == 'weighted']
    credits = defaultdict(list)
    for _, _, _, policy, credit in rows:
        credits[trainee_place_source(policy)].append(credit)
    counts = defaultdict(list)
    for policy, _, _, choice, _ in trainee_place_opportunities(data, shifts, rules, weighted, choices, participants):
        counts[trainee_place_source(policy)].append(choice)
    return [(policy, sum(counts[key]), sum(credits[key]))
            for policy in weighted for key in (trainee_place_source(policy),)]


def trainee_place_report(data, shifts, add):
    rules = allocation_order_rules(data['policies'])
    place_rules = [policy for policy in rules if trainee_place_ordinal(policy['definition']['rule'])]
    if not place_rules:
        return []
    options = data.get('generation_options') or data.get('generation_defaults') or {}
    allocation_order = options.get('allocation_order', 'weighted')
    pairs = trainee_place_pairs(data, shifts)
    reached = set()
    rows = trainee_place_rows(data, shifts, pairs, rules, reached=reached)
    credits = {(sid, supervisor, trainee_place_source(policy)): filled for _, sid, supervisor, policy, filled in rows}
    counts = Counter()
    for _, _, _, policy, filled in rows:
        counts[trainee_place_source(policy)] += filled
    roster = {p['person_id'] for shift in shifts.values() for p in shift['participants']} & data['people'].keys()
    for policy, sid, supervisor, _, members in trainee_place_opportunities(
            data, shifts, rules, place_rules, candidate_people=roster):
        source = trainee_place_source(policy)
        if credits.get((sid, supervisor, source)):
            continue
        shift = shifts[sid]
        rule = policy['definition']['rule']
        ordinal = trainee_place_ordinal(rule)
        distinct = counts_distinct_trainees(policy)
        week = allocation_week(data, shift) if distinct else None
        if any((sid, pid, supervisor) not in pairs and (not distinct or (source, week, pid) not in reached)
               for pid in members):
            add('OPEN_TRAINEE_PLACE', f'Consider ranked trainees for open supervision place {ordinal}.', sid,
                severity='warning', rule=policy, extra={'rank': rule['session_priority'], 'trainee_place': ordinal})
    return [{'rule_id': source[0], 'line_id': source[1], 'rank': policy['definition']['rule']['session_priority'],
             'trainee_place': trainee_place_ordinal(policy['definition']['rule']),
             'filled': counts[source], 'placement': trainee_place_placement(policy, allocation_order)}
            for policy in place_rules if (source := trainee_place_source(policy))]


class OrderedPlaces(NamedTuple):
    shift_id: str
    start: datetime
    end: datetime
    policy: dict
    eligible: frozenset[str]
    headcount: int
    pools: tuple[tuple[frozenset[str], int], ...]
    required: int

    def cover_allowance(self, fixed=frozenset()):
        """Kept people use headcount and only the cover pools they can serve."""
        # A shared candidate can be busy elsewhere, so later safety seats retain independent allowances.
        pool_need = sum(max(0, size - len(pool & fixed)) for pool, size in self.pools)
        return min(len(self.eligible) - len(fixed), max(self.headcount - len(fixed), pool_need))


def _order_cover(data, shift, definition, a, b, coverage_rules):
    """Eligible people and the mandatory cover pools that can claim the same places."""
    from .time import overlaps
    from .validation import capabilities_for, coverage_eligible, staffing_credit

    eligible = frozenset(pid for pid in data['people'] if coverage_eligible(data, shift, definition, pid, a, b))
    headcount, maximum, pools = 0, len(eligible), []
    start, end = aware(shift['start']), aware(shift['end'])
    for requirement in definition.get('requirements', ()):
        lo = start + timedelta(minutes=requirement.get('from_minute', 0))
        hi = end if requirement.get('to_minute') is None else start + timedelta(minutes=requirement['to_minute'])
        if not overlaps(a, b, lo, hi):
            continue
        headcount = max(headcount, requirement['minimum'])
        if requirement.get('maximum') is not None:
            maximum = min(maximum, requirement['maximum'])
        clauses = [(frozenset(pid for pid in eligible if clause['capability_id'] in
                              capabilities_for(data, pid, shift, max(a, lo), min(b, hi))), clause['minimum'])
                   for clause in requirement.get('capabilities') or ()]
        if clauses and requirement.get('distinct_capability_seats'):
            pools.append((frozenset().union(*(pool for pool, _ in clauses)), sum(size for _, size in clauses)))
        else:
            pools.extend(clauses)
    for policy, lo, hi in coverage_rules:
        if not overlaps(a, b, lo, hi):
            continue
        lo, hi = max(a, lo), min(b, hi)
        possible = {pid: 1 for pid in data['people'] if coverage_eligible(data, shift, definition, pid, lo, hi)}
        pools.append((frozenset(staffing_credit(data, policy, shift, lo, hi, possible)),
                      policy['definition']['rule']['minimum']))
    return eligible, headcount, maximum, pools


def _member_pools(pools, eligible):
    required_by_pool = {}
    for pool, size in pools:
        covered = eligible.intersection(pool)
        if covered:
            required_by_pool[covered] = max(required_by_pool.get(covered, 0), min(size, len(covered)))
    return tuple(required_by_pool.items())


def _joint_order_cover(pools, cap, check):
    """Fewest people meeting the pool minima, up to the duty's capacity."""
    lower = min(cap, max((size for _, size in pools), default=0))
    best = min(cap, sum(size for _, size in pools))
    if lower == best:
        return best
    # A pool that contains a stricter pool adds no demand.
    pools = tuple((pool, size) for pool, size in pools
                  if not any(other < pool and need >= size for other, need in pools))
    best = min(best, sum(size for _, size in pools))
    if lower == best:
        return best
    by_person = defaultdict(list)
    for index, (pool, _) in enumerate(pools):
        for pid in pool:
            by_person[pid].append(index)
    shared = Counter(tuple(indices) for indices in by_person.values() if len(indices) > 1)
    # The sum of remaining pool needs is an upper bound; a shared person can lower several at once.
    states = {tuple(size for _, size in pools): 0}
    for indices, count in sorted(shared.items()):
        for needs, used in tuple(states.items()):
            check()
            if used + max(needs) >= best:
                continue
            remaining = list(needs)
            for picked in range(1, count + 1):
                if sum(remaining[index] > 0 for index in indices) < 2:
                    break
                for index in indices:
                    remaining[index] = max(0, remaining[index] - 1)
                total = used + picked
                best = min(best, total + sum(remaining))
                if best == lower:
                    return best
                residual = tuple(remaining)
                if total + max(residual) < best and total < states.get(residual, best):
                    states[residual] = total
    return best


def mandatory_order_groups(data, shifts, focus):
    """Requested places by rule, local week, location and descending rank."""
    from .conditions import counting_views
    from .generation import allocation_policy_matches
    from .validation import (effective_type_definition, person_active_for_interval, scope_intervals, session_matches,
                             session_scope, within_dates)

    policies = [p for p in allocation_order_rules(data['policies']) if p['definition']['severity'] == 'mandatory']
    if not policies:
        return ()
    check = data.get('_check_budget', lambda: None)
    minimum_cover = counting_views(data, [p for p in data['policies']
        if p['definition']['severity'] == 'mandatory' and p['definition']['rule']['kind'] == 'minimum_cover'])
    def bucket(shift):
        return allocation_week(data, shift), shift['location_id']

    active_buckets = {bucket(s) for s in shifts if s['id'] in focus}
    groups = defaultdict(lambda: defaultdict(list))
    joint_needs = {}
    for shift in sorted(shifts, key=lambda s: (s['start'], s['id'])):
        check()
        where = bucket(shift)
        if where not in active_buckets:
            continue
        start, end = aware(shift['start']), aware(shift['end'])
        definition = effective_type_definition(data, shift)
        matching = [p for p in policies if session_matches(data, p['definition']['scope'], shift)]
        if not matching:
            continue
        coverage_rules = [
            (policy, lo, hi) for policy in minimum_cover
            if policy['department_id'] == data['types'][shift['assignment_type_id']]['department_id']
            and within_dates(policy, start, end, data['organisation']['timezone'])
            for lo, hi in scope_intervals(data, session_scope(policy['definition']['scope']), None, start, end)]
        places = {(lo, hi): 0 for _, lo, hi in coverage_rules}
        for requirement in definition.get('requirements', ()):
            a = start + timedelta(minutes=requirement.get('from_minute', 0))
            b = end if requirement.get('to_minute') is None else start + timedelta(minutes=requirement['to_minute'])
            if a < b:
                places[a, b] = max(places.get((a, b), 0), requirement['minimum'], requirement.get('target') or 0)
        if not places:
            continue
        winners = {}
        active_people = [pid for pid in sorted(data['people']) if person_active_for_interval(data, pid, start, end)]
        for policy in matching:
            rank = policy['definition']['rule']['session_priority']
            for pid in active_people:
                check()
                key = policy['id'], pid
                earlier = winners.get(key)
                if (earlier is None or rank > earlier[0]) and allocation_policy_matches(data, policy, shift, pid):
                    winners[key] = rank, policy
        people = defaultdict(set)
        sources = {}
        for (rule_id, pid), (rank, policy) in winners.items():
            people[rule_id, rank].add(pid)
            sources[rule_id, rank] = policy
        if not people:
            continue
        cover = {(a, b): _order_cover(data, shift, definition, a, b, coverage_rules)
                 for a, b in places}
        for (rule_id, rank), members in people.items():
            for (a, b), target in sorted(places.items()):
                check()
                eligible, headcount, maximum, pools = cover[a, b]
                eligible = eligible & members
                pools = _member_pools(pools, eligible)
                if target or (eligible and headcount) or pools:
                    cap = min(maximum, len(eligible))
                    required = min(cap, max(target, headcount))
                    if required < min(cap, sum(size for _, size in pools)):
                        key = frozenset(pools), cap
                        if key not in joint_needs:
                            joint_needs[key] = _joint_order_cover(pools, cap, check)
                        required = max(required, joint_needs[key])
                    groups[rule_id, where][rank].append(OrderedPlaces(
                        shift['id'], a, b, sources[rule_id, rank], eligible, headcount, pools, required))
    return [tuple(group[rank] for rank in sorted(group, reverse=True)) for group in groups.values()
            if len(group) > 1 and any(row.shift_id in focus for rows in group.values() for row in rows)]


class FillPriority:
    def __init__(self, model, tiers, assignments=None, *, include_unranked=False, tiered_trainees=None):
        self.model = model
        self.costs = defaultdict(list)
        self.tiers = tiers
        self.assignments = {} if assignments is None else assignments
        self.tiered_trainees = tiered_trainees
        self.enabled = any(self.tiers.values())
        # Zero must keep its position ahead of every explicitly deferred place.
        self.include_unranked = include_unranked or min(tiers.values(), default=0) < 0

    def target(self, terms, amount, active=1, *, stage='desired'):
        """Each term is (integer quantity, choice, [(assignment key, contributing choice)])."""
        if not self.enabled or amount <= 0 or isinstance(active, int) and not active:
            return
        terms = [(quantity, chosen, sources) for quantity, chosen, sources in terms if quantity > 0]
        if not any(self.include_unranked or self.tiers[key] for _, _, sources in terms for key, _ in sources):
            return

        def fixed_presence(choice):
            return choice == 1 if isinstance(choice, int) else choice.domain.min() == 1

        unit = gcd(amount, *(quantity for quantity, _, _ in terms))
        amount //= unit
        terms = [(quantity // unit, chosen, sources) for quantity, chosen, sources in terms]
        model = self.model
        credited = defaultdict(list)
        all_credits = []
        fixed_credits, fixed_supply, fixed_available = [], [], []
        has_variable_fixed = False
        movable_supply = []
        movable_upper = 0

        def present(choices):
            if len(choices) == 1:
                return choices[0]
            flag = model.new_bool_var('fill_stage_present')
            model.add_max_equality(flag, choices)
            return flag

        for quantity, chosen, sources in terms:
            by_tier = defaultdict(list)
            tiered_sources = []
            plain_sources = []
            for key, source in sources:
                tier = self.tiers[key]
                fixed = fixed_presence(self.assignments.get(key, source))
                if fixed or tier or self.include_unranked:
                    by_tier[tier, fixed].append(source)
                if not fixed and self.tiered_trainees is not None and (flag := self.tiered_trainees(key)) is not None:
                    tiered_sources.append(flag)
                else:
                    plain_sources.append(source)
            credits = []
            fixed_sources = []
            for (tier, fixed), eligible in sorted(by_tier.items()):
                supplied = present(eligible)
                credit = model.new_int_var(0, min(quantity, amount), 'fill_stage_credit')
                model.add(credit <= quantity * supplied)
                if tier or self.include_unranked:
                    credited[tier].append(credit)
                if fixed:
                    fixed_sources.append(supplied)
                    fixed_credits.append(credit)
                credits.append(credit)
            fixed_chosen = 0
            if fixed_sources:
                supplied = present(fixed_sources)
                fixed_available.append(quantity * supplied)
                if supplied is not chosen and not fixed_presence(supplied):
                    fixed_chosen = model.new_bool_var('fill_stage_fixed_present')
                    model.add_min_equality(fixed_chosen, [supplied, chosen])
                    has_variable_fixed = True
                else:
                    fixed_chosen = chosen
                    if fixed_chosen is not supplied:
                        has_variable_fixed = True
                fixed_supply.append(quantity * fixed_chosen)
            effective_chosen = chosen
            if tiered_sources and not fixed_presence(fixed_chosen):
                # A tiered trainee place added above cover neither buys rank credit nor blocks later trainee rounds.
                extra = model.new_bool_var('fill_stage_trainee_extra')
                model.add(extra <= chosen)
                model.add(extra <= present(tiered_sources))
                if plain_sources:
                    model.add(extra + present(plain_sources) <= 1)
                effective_chosen = chosen - extra
            if credits:
                model.add(sum(credits) <= quantity * effective_chosen)
                all_credits.extend(credits)
            if fixed_chosen is not chosen:
                movable_supply.append(quantity * (effective_chosen - fixed_chosen))
                movable_upper += quantity
        capacity = amount * active
        # A shared credit budget lets the ordered objectives decide how to divide credit among tiers.
        model.add(sum(all_credits) <= capacity)
        achievable_fixed = None
        if fixed_credits:
            # Only excess fixed supply can go uncredited while there is room in the target.
            max_fixed = sum(quantity for quantity, _, _ in terms)
            fixed_excess = model.new_int_var(0, max_fixed, 'fixed_fill_excess')
            model.add_max_equality(fixed_excess, [0, sum(fixed_supply) - capacity])
            reserved = sum(fixed_supply) - fixed_excess
            model.add(sum(fixed_credits) >= reserved)
            if has_variable_fixed:
                avail_excess = model.new_int_var(0, max_fixed, 'fixed_avail_excess')
                model.add_max_equality(avail_excess, [0, sum(fixed_available) - capacity])
                achievable_fixed = sum(fixed_available) - avail_excess
                credited['fixed'] = fixed_credits
            open_capacity = capacity - reserved
        else:
            open_capacity = capacity

        upper = max(0, movable_upper - amount) if not fixed_credits else movable_upper
        if upper == 0:
            excess = 0
        elif not fixed_credits:
            excess = model.new_int_var(0, upper, 'fill_stage_excess')
            model.add_max_equality(excess, [0, sum(movable_supply) - amount])
            if not isinstance(active, int):
                gated = model.new_int_var(0, upper, 'active_fill_excess')
                model.add_min_equality(gated, [excess, upper * active])
                excess = gated
        else:
            raw_excess = model.new_int_var(0, upper, 'fill_stage_excess')
            model.add_max_equality(raw_excess, [0, sum(movable_supply) - open_capacity])
            has_open = model.new_bool_var('fill_open_capacity')
            model.add(open_capacity >= 1).only_enforce_if(has_open)
            model.add(open_capacity == 0).only_enforce_if(has_open.Not())
            excess = model.new_int_var(0, upper, 'active_fill_excess')
            model.add_min_equality(excess, [raw_excess, upper * has_open])

        for tier, credits in credited.items():
            if tier == 'fixed':
                # shortcut: existing 1/1000 preference units; raise scored precision if smaller differences matter.
                cost = model.new_int_var(0, 1000, 'fill_stage_fixed')
                model.add(cost * amount >= 1000 * (achievable_fixed - sum(credits)))
            else:
                # A surplus unit gains at most one credit and incurs one excess: adding unnecessary work earns nothing.
                bound = amount + upper
                # shortcut: existing 1/1000 preference units; raise scored precision if smaller differences matter.
                cost = model.new_int_var(0, -(-1000 * bound // amount), 'fill_stage_cost')
                model.add(cost * amount >= 1000 * (capacity - sum(credits) + excess))
            self.costs[stage, tier].append(cost)

    def fixed_objectives(self, stage=None):
        stages = STAGE_ORDER if stage is None else (stage,)
        return [(f'fill:fixed:{group}', self.costs[group, 'fixed'], 0)
                for group in stages if (group, 'fixed') in self.costs]

    def objectives(self, stage=None):
        stages = STAGE_ORDER if stage is None else (stage,)
        ranks = sorted({tier for group, tier in self.costs if group in stages and isinstance(tier, int)}, reverse=True)
        return [(f'fill:{group}:{rank}', self.costs[group, rank], 0)
                for group in stages for rank in ranks if (group, rank) in self.costs]
