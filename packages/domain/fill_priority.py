"""Configured fill stages over existing staffing and quota opportunities."""
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from itertools import product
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
    if stage in GENERATION_STAGE_LABELS:
        return GENERATION_STAGE_LABELS[stage].lower()
    return stage.replace('_', ' ')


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
            and rule.get('session_priority') and not rule.get('strict_weekly_group')]


def allocation_tier(data, shift, person_id, supervisor_id=None, *, rules=None):
    """A matching place contributes its position once. The first matching place wins."""
    return _ranked_orders(data, shift, person_id, supervisor_id, rules)[0]


def _ranked_orders(data, shift, person_id, supervisor_id, rules):
    from .generation import allocation_policy_matches, allocation_supervisor_present, has_supervisor_preference, preferred_supervisors
    present = None
    highest, winners = None, []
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
        rank = rule['session_priority']
        if highest is None or rank > highest:
            highest, winners = rank, [policy]
        elif rank == highest:
            winners.append(policy)
    return highest or 0, winners


def trainee_place_ordinal(rule):
    """Canonical ordinal trainee place, reading legacy first_trainee_places as place 1."""
    ordinal = rule.get('trainee_place')
    return ordinal if ordinal is not None else (1 if rule.get('first_trainee_places') else None)


def trainee_place_policies(data, shift, person_id, supervisor_ids, rules, *, ties=None):
    """Resolve the highest matching rank separately for each ordinal place.

    The scorer keeps the first of equally ranked lines. Assessment passes
    `ties` to collect lines whose ownership only that order decides.
    """
    from .generation import allocation_policy_matches, has_supervisor_preference, preferred_supervisors

    ordinary_rank = None
    places, tied = {}, defaultdict(list)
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
            tied[ordinal] = [policy]
        elif (value == previous['definition']['rule']['session_priority']
              and trainee_place_placement(policy, 'weighted') == trainee_place_placement(previous, 'weighted')):
            tied[ordinal].append(policy)
    if ordinary_rank is not None and 1 in places and places[1]['definition']['rule']['session_priority'] < ordinary_rank:
        del places[1]
    if ties is not None:
        for ordinal in places:
            if len(lines := {trainee_place_source(p)[:2] for p in tied[ordinal]}) > 1:
                ties.update(lines)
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


def round_metric(policy):
    if counts_distinct_trainees(policy):
        return 'distinct_trainees'
    return 'trainee_places' if trainee_place_ordinal(policy['definition']['rule']) else 'allocation_places'


def trainee_place_rows(data, shifts, pairings, rules, model=None, *, reached=None, unreliable=None):
    if not any(trainee_place_ordinal(p['definition']['rule']) for p in rules):
        return []
    check = data.get('_check_budget', lambda: None)
    sources = defaultdict(dict)
    for (sid, pid, supervisor), pair in pairings.items():
        check()
        for ordinal, policy in trainee_place_policies(data, shifts[sid], pid, {supervisor}, rules, ties=unreliable).items():
            key = (policy['definition']['rule']['session_priority'], ordinal), sid, supervisor
            source = trainee_place_source(policy)
            sources[key].setdefault(source, (policy, []))[1].append((pid, pair))
    rows = []
    reach_groups = defaultdict(dict)
    def _source_priority(policy):
        return trainee_place_placement(policy, 'weighted') != 'tier', counts_distinct_trainees(policy)

    def _source_key(item):
        policy = item[0]
        rule_id, line_id, bucket = trainee_place_source(policy)
        return _source_priority(policy), rule_id, line_id or '', bucket

    for (priority, sid, supervisor), cell in sources.items():
        check()
        _, ordinal = priority
        source_rows = sorted(cell.values(), key=_source_key)
        distinct_competition = len(source_rows) > 1 and any(counts_distinct_trainees(p) for p, _ in source_rows)
        previous = None
        owner = None
        for policy, members in source_rows:
            if len(members) < ordinal:
                continue
            filled = trainee_place_credit([pair for _, pair in members], model, ordinal=ordinal)
            # Assessment cannot use the scorer's stable ID order to award
            # the sole distinct credit to one of two equivalent lines.
            if unreliable is not None and filled:
                if owner is None:
                    owner = policy
                elif counts_distinct_trainees(owner) and _source_priority(owner) == _source_priority(policy):
                    unreliable.update(trainee_place_source(p)[:2] for p in (owner, policy))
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


def trainee_place_opportunities(data, shifts, rules, lines, choices=None, participants=None, *, candidate_people=None,
                                ties=None):
    """Supervisor-duty cells with an eligible trainee for the resolved line."""
    from .candidate_evidence import candidate_eligible
    from .generation import allocation_policy_matches, assignment_fixed
    from .generation_scope import population_allows
    from .participation import presence_intervals
    from .validation import (attached_to, can_supervise_rank, coverage_eligible, effective_type_definition, participation_for, qualified_supervisor,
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
    published = bool((data.get('workspace') or {}).get('base_publication_id'))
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
        spans, required = {}, {}
        a, b = aware(shift['start']), aware(shift['end'])
        # Like the solver, offer no new trainee on a locked or published duty.
        candidates = roster if shift['locked'] or published else sorted(roster.keys() | candidate_people)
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
                required[pid] = {q for q, strength in attached_to(data, pid, shift, a, b).items()
                                 if strength == 'required' and q in roster}
                if shift['locked'] or pid in roster and assignment_fixed(shift, trainee):
                    required[pid].add(trainee.get('supervisor_person_id'))
        for supervisor in people:
            staff = participants[sid, supervisor]
            presence = presence_intervals(staff)
            matches = {}
            for pid, intervals in spans.items():
                check()
                if pid == supervisor or required[pid] - {supervisor} or not all(
                        any(lo <= a and b <= hi for lo, hi in presence)
                        and coverage_eligible(data, shift, definition, supervisor, a, b)
                        and coverage_eligible(data, shift, definition, pid, a, b)
                        and qualified_supervisor(data, shift, staff, a, b, definition=definition)
                        and can_supervise_rank(data, shift, supervisor, pid, a, b) for a, b in intervals):
                    continue
                for policy in trainee_place_policies(data, shift, pid, {supervisor}, rules, ties=ties).values():
                    if id(policy) in line_ids:
                        matches.setdefault(trainee_place_source(policy), (policy, []))[1].append(pid)
            capacity = supervision.get('trainees_per_supervisor')
            for policy, members in matches.values():
                ordinal = trainee_place_ordinal(policy['definition']['rule'])
                if len(members) >= ordinal and (capacity is None or capacity >= ordinal):
                    yield policy, sid, supervisor, choices[sid, supervisor], members


def weighted_trainee_place_rows(data, shifts, rules, rows, allocation_order, choices=None, participants=None, *,
                                ties=None):
    if not shifts:
        return []
    weighted = [policy for policy in rules if trainee_place_ordinal(policy['definition']['rule'])
                and trainee_place_placement(policy, allocation_order) == 'weighted']
    credits = defaultdict(list)
    for _, _, _, policy, credit in rows:
        credits[trainee_place_source(policy)].append(credit)
    counts = defaultdict(list)
    for policy, _, _, choice, _ in trainee_place_opportunities(data, shifts, rules, weighted, choices, participants,
                                                               ties=ties):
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


def _order_cover(data, shift, definition, a, b, coverage_rules, *, distinct=None):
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
            if distinct is None:
                # Mandatory order allowances use a headcount bound. Ranked credits need each incidence.
                pools.append((frozenset().union(*(pool for pool, _ in clauses)), sum(size for _, size in clauses)))
            else:
                distinct.append(clauses)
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


def allocation_round_measurements(data, shifts, presence, coverage, staffing, cover_peers, *, original=None):
    """Keep one worst measured round per approved line, never the full pairing graph."""
    from .generation_scope import selected_session_ids

    worst = {}

    def measure(policy, week, location, available, filled):
        source = policy['_apply_quality']
        key = source['policy_id'], source['policy_revision'], source['line_id']
        deficit = max(0, available - filled)
        if key in worst and worst[key]['worst_deficit'] >= deficit:
            row = worst[key]['worst_row']
            # Identical worst counts at several locations have no unique
            # location label. The limits themselves remain per location.
            if (worst[key]['worst_deficit'] == deficit and row['week_start'] == week.isoformat()
                    and row['available'] == available and row['location_id'] != location):
                row['location_id'] = None
            return
        rule = policy['definition']['rule']
        worst[key] = {**source, 'metric': round_metric(policy), 'worst_deficit': deficit,
                      'worst_row': {'week_start': week.isoformat(), 'location_id': location,
                                    'rank': rule['session_priority'], 'trainee_place': trainee_place_ordinal(rule),
                                    'available': available, 'filled': filled, 'count_bucket': policy.get('count_bucket')}}

    rules = allocation_order_rules(data['policies'])
    limited = [p for p in rules if p.get('_apply_quality')]
    if not limited:
        return []
    if original is not None:
        # The launch audience belongs only to round measurement. Never overlay frozen safety facts.
        data = {**data, **{key: original[key] for key in ('generation_scope', 'planning_population',
                                                          'generation_session_ids') if key in original}}
    selected = shifts.keys() & selected_session_ids(data)
    if any(trainee_place_ordinal(p['definition']['rule']) for p in limited):
        weeks = defaultdict(dict)
        unreliable = set()
        for sid, shift in shifts.items():
            # Keep the full snapshot for supervision commitments and qualifications.
            if sid in selected:
                weeks[allocation_week(data, shift)][sid] = shift
        for week, duties in weeks.items():
            pairs = trainee_place_pairs(data, duties)
            rows = trainee_place_rows(data, duties, pairs, rules, unreliable=unreliable)
            # Use the scorer's eligible denominator even if the run prioritized the line as a tier.
            for policy, available, filled in weighted_trainee_place_rows(data, duties, rules, rows, 'weighted',
                                                                         ties=unreliable):
                if policy.get('_apply_quality') and available:
                    measure(policy, week, None, available, filled)
        # A reliable week cannot stand in for a missing week of the same line.
        for key in list(worst):
            if (key[0], key[2]) in unreliable:
                del worst[key]
    if any(not trainee_place_ordinal(p['definition']['rule']) for p in limited):
        from .generation import kept_order_assignments
        kept = kept_order_assignments(original if original is not None else data)
        # Locked duties can supply kept cover but cannot offer new assignments.
        editable = {sid for sid in selected if not shifts[sid]['locked']
                    and not data['workspace'].get('base_publication_id')}
        _order_rounds(data, shifts, rules, presence, measure, coverage, staffing, cover_peers, kept, editable)
    return list(worst.values())


def _round_members(data, shift, rules):
    """Resolve winners once per duty. A rank without a limit still competes for the same seats."""
    from .generation_scope import population_allows
    from .validation import person_active_for_interval, session_matches

    matching = [p for p in rules if session_matches(data, p['definition']['scope'], shift)]
    roster = {p['person_id']: p for p in shift['participants']}
    start, end = aware(shift['start']), aware(shift['end'])
    members = {}
    check = data.get('_check_budget', lambda: None)
    for pid in data['people']:
        check()
        if not person_active_for_interval(data, pid, start, end):
            continue
        participant = roster.get(pid)
        if participant is None and not population_allows(data, shift, pid):
            continue
        rank, winners = _ranked_orders(data, shift, pid, None, matching)
        limited = [p for p in winners if p.get('_apply_quality') and not trainee_place_ordinal(p['definition']['rule'])]
        members[pid] = rank, limited
    return members


# Count matching edges and residual demand/capacity cells across one evaluation.
ROUND_CREDIT_WORK = 1_000_000


class _Demand(NamedTuple):
    anchor: tuple[str, ...]
    pool: set
    present: set
    amount: int
    distinct: int | None = None


def _connected_demands(demands):
    """Concurrent demands compete for both duty capacity and each person's time."""
    parents = list(range(len(demands)))

    def root(i):
        while parents[i] != i:
            parents[i] = parents[parents[i]]
            i = parents[i]
        return i

    duties, people = {}, {}
    for i, demand in enumerate(demands):
        for sid, pid in demand.pool:
            for index, key in ((duties, sid), (people, pid)):
                parents[root(index.setdefault(key, i))] = root(i)
    components = defaultdict(list)
    for i, demand in enumerate(demands):
        if demand.pool:
            components[root(i)].append(demand)
    return components.values()


def _seat_options(indices, demands):
    """One assignment may meet several minima, but only one clause in each distinct group."""
    groups = defaultdict(list)
    shared = []
    for index in indices:
        group = demands[index].distinct
        if group is None:
            shared.append(index)
        else:
            groups[group].append(index)
    for seats in product(*groups.values()):
        yield (*shared, *seats)


def _distinct_credits(demands, incidence, members, capacity, reserved, spend, check):
    """Ranked bipartite matching for one distinct requirement with no competing pool."""
    from .validation import distinct_matches

    clauses = [i for i, row in enumerate(demands) if row.distinct is not None]
    if not clauses or len({demands[i].distinct for i in clauses}) != 1:
        return None
    anchor = demands[clauses[0]].anchor
    if len(anchor) != 1 or any(demands[i].anchor != anchor for i in clauses):
        return None
    sid, = anchor
    if any(key[0] != sid for key in incidence) or sum(demands[i].amount for i in clauses) > len(incidence):
        return None
    # Named pair credit can differ between supervisors. The joint search retains those edges.
    if any(len({key in demands[i].present for i in indices}) > 1 for key, indices in incidence.items()):
        return None
    # Each repeated seat expands into a separate matching edge.
    if not spend(sum(demands[i].amount - 1 for indices in incidence.values()
                     for i in indices if demands[i].distinct is not None)):
        return None
    # Invert the validator's matching: later candidates may move earlier people to
    # another compatible seat, but cannot displace them from the chosen roster.
    order = sorted(incidence, key=lambda k: (k not in reserved, -members[sid][k[1]][0],
                                             k not in demands[incidence[k][0]].present))
    seats = {key: [(i, n) for i in incidence[key] if demands[i].distinct is not None
                   for n in range(demands[i].amount)] for key in order}
    matches = distinct_matches(seats, check)
    chosen = set(matches.values())
    if (len(chosen - reserved) > capacity[sid] or any(
            len(chosen & row.pool) < row.amount for row in demands if row.distinct is None)):
        return None
    return [(anchor, key, key not in demands[i].present) for (i, _), key in matches.items()]


class _CreditRange(NamedTuple):
    """Counts over equally good covers for one line, window and attendance state."""
    total: int
    least: Counter
    most: Counter
    local_least: Counter
    local_most: Counter


def _credit(credits, sources, window, anchor, missing, locations):
    if not sources:
        return credits
    result = credits.copy()
    key = sources, window, missing
    unit = Counter({anchor: 1})
    local = Counter({locations[anchor]: 1})
    if key not in result:
        result[key] = _CreditRange(1, unit, unit, local, local)
    elif (row := result[key]) is not None:
        result[key] = _CreditRange(row.total + 1, row.least + unit, row.most + unit,
                                   row.local_least + local, row.local_most + local)
    return result


def _tied_credits(left, right):
    """Keep only proven totals. None marks an unreliable line, never a zero."""
    result = {}
    for key in left.keys() | right.keys():
        a, b = left.get(key), right.get(key)
        result[key] = (None if a is None or b is None or a.total != b.total else
                       _CreditRange(a.total, a.least & b.least, a.most | b.most,
                                    a.local_least & b.local_least, a.local_most | b.local_most))
    return result


def _best_cover(previous, proposal):
    if previous is None or proposal[0] < previous[0]:
        return proposal
    if previous[0] < proposal[0]:
        return previous
    return previous[0], _tied_credits(previous[1], proposal[1])


def _matching_costs(demands, incidence, people, total, places, windows):
    """Independent headcounts can use flow if each duty supplies only one demand.

    Costs rank covers exactly as the joint search does, so both matchers
    agree on which covers tie.
    """
    duty_rows = {}
    for (sid, _), indices in incidence.items():
        if len(indices) != 1 or duty_rows.setdefault(sid, indices) != indices:
            return None
    # For a fixed maximum flow, one extra higher rank outweighs every
    # lower rank. One missing assignment must then outweigh all place
    # preferences combined. The last rank is implicit in the flow size.
    base = min(total, len(people)) + 1
    priorities = {(movable, rank) for choices in people.values() for movable, rank, _, _ in choices}
    # With equally many assignments, the joint search's sorted tie tuples
    # compare as counts of each tie value, smallest value first. A reward
    # of base ** (span - 1 - n) per assignment orders them identically,
    # since fewer than base assignments never add up to the next power.
    ties = sorted({(movable, rank, key not in demands[i].present, places[demands[i].anchor], windows[key[0]])
                   for choices in people.values() for movable, rank, key, (i,) in choices})
    span = len(ties)
    attendance = base ** span
    top = attendance * base ** (len(priorities) - 1) if len(priorities) > 1 else 0
    # OR-Tools scales signed 64-bit arc costs by node count plus one and
    # rejects costs well below that limit. Leave a margin, then let
    # `_FlowCostRange` hand any rejected graph to the joint search.
    bound = (top + 2 * attendance) * base + 1
    if 4 * bound * (3 + len(people) + len(demands) + len(duty_rows)) >= 2 ** 63:
        return None
    weights = {priority: attendance * base ** (weight - 1) if weight > 1 else 0
               for weight, priority in enumerate(sorted(priorities, reverse=True), 1)}
    return {tie: tie[2] * attendance - weights[tie[:2]] + base ** (span - 1) - base ** (span - 1 - n)
            for n, tie in enumerate(ties)}


class _FlowCostRange(Exception):
    """The flow solver rejected the exact tie costs. The joint search decides instead."""


def _concurrent_credits(demands, people, capacity, costs, places, windows, locations, sources, spend, check):
    """Measure the range of each credit over all optimal flows.

    A one-unit preference on a subset of arcs breaks only exact ties.
    Even changing every assignment cannot outweigh one primary cost unit.
    """
    from ortools.graph.python.min_cost_flow import SimpleMinCostFlow

    source, sink = 0, 1
    duties, arcs = {}, []
    groups = defaultdict(lambda: defaultdict(set))
    seats = Counter()
    scale = min(len(people), sum(row.amount for row in demands)) + 1
    for i, demand in enumerate(demands, 2):
        seats[demand.anchor] += demand.amount
        arcs.append((i, sink, demand.amount, 0))
    for node, choices in enumerate(people.values(), 2 + len(demands)):
        check()
        arcs.append((source, node, 1, 0))
        for movable, rank, key, (i,) in choices:
            sid, _ = key
            dest = i + 2
            if movable:
                if sid not in duties:
                    duties[sid] = 2 + len(demands) + len(people) + len(duties)
                    arcs.append((duties[sid], dest, capacity[sid], 0))
                dest = duties[sid]
            anchor = demands[i].anchor
            window = places[anchor]
            missing = key not in demands[i].present
            if sources[key]:
                groups[sources[key], window, missing][anchor].add(len(arcs))
            arcs.append((node, dest, 1, costs[movable, rank, missing, window, windows[sid]] * scale))

    def bounds(marked):
        if not spend(2 * len(arcs)):
            return None
        counts = []
        for direction in (1, -1):
            flow = SimpleMinCostFlow()
            for i, (tail, head, limit, cost) in enumerate(arcs):
                flow.add_arc_with_capacity_and_unit_cost(tail, head, limit, cost + (direction if i in marked else 0))
            flow.set_node_supply(source, len(people))
            flow.set_node_supply(sink, -len(people))
            status = flow.solve_max_flow_with_min_cost()
            if status == flow.BAD_COST_RANGE:
                raise _FlowCostRange
            if status != flow.OPTIMAL:
                return None
            check()
            counts.append(sum(flow.flow(i) for i in marked))
        return counts

    result = {}
    for key, anchors in groups.items():
        limits = bounds(set().union(*anchors.values()))
        if limits is None:
            return None
        low, high = limits
        if low != high:
            result[key] = None
        elif low:
            least, most = Counter(), Counter()
            local_least, local_most = Counter(), Counter()
            by_location = defaultdict(list)
            forced = low == sum(seats[anchor] for anchor in anchors)
            for anchor, marked in anchors.items():
                by_location[locations[anchor]].append(anchor)
                if forced:
                    interval = seats[anchor], seats[anchor]
                else:
                    interval = limits if len(anchors) == 1 else bounds(marked)
                if interval is None:
                    return None
                least[anchor], most[anchor] = interval
            # Two interchangeable duties can still have a fixed combined
            # count. Bound that sum directly before sharing across locations.
            for location, group in by_location.items():
                if len(by_location) == 1:
                    interval = limits
                elif len(group) == 1 or all(least[a] == most[a] for a in group):
                    interval = sum(least[a] for a in group), sum(most[a] for a in group)
                else:
                    interval = bounds(set().union(*(anchors[a] for a in group)))
                    if interval is None:
                        return None
                local_least[location], local_most[location] = interval
            result[key] = _CreditRange(low, least, most, local_least, local_most)
    return result


def _joint_credits(demands, members, capacity, reserved, windows, locations, spend, check):
    """Keep the best cover and all tied attributions for each residual state."""
    places = {row.anchor: min(windows[sid] for sid in row.anchor) for row in demands}
    demands = sorted(demands, key=lambda row: places[row.anchor])
    incidence = defaultdict(list)
    for index, row in enumerate(demands):
        for key in row.pool:
            if key in reserved or capacity[key[0]]:
                incidence[key].append(index)
    if not spend(sum(map(len, incidence.values()))):
        return None
    need = tuple(row.amount for row in demands)
    total = sum(need)
    constrained = {sid: i for i, sid in enumerate({sid for sid, _ in incidence if capacity[sid] < total})}
    room = tuple(capacity[sid] for sid in constrained)
    people = defaultdict(list)
    sources, tiers = {}, defaultdict(set)
    for key, indices in incidence.items():
        sid, pid = key
        rank, policies = members[sid][pid]
        movable = key not in reserved
        people[pid].append((movable, -rank, key, indices))
        sources[key] = frozenset(trainee_place_source(policy) for policy in policies)
        tiers[movable, rank, key in demands[indices[0]].present].add(sources[key])

    # A greedy tie can only choose an arbitrary person if the choice
    # cannot change the line receiving credit.
    interchangeable = all(len(lines) == 1 for lines in tiers.values())
    if interchangeable and len(demands) == 1 and (not constrained or len(people) == len(incidence)):
        row, = demands
        choices = [(movable, rank, key not in row.present, windows[key[0]], key)
                   for rows in people.values() for movable, rank, key, _ in rows]
        taken, used, result = set(), Counter(), {}
        for movable, _, missing, _, key in sorted(choices, key=lambda choice: choice[:-1]):
            if len(taken) == row.amount:
                break
            sid, pid = key
            if pid not in taken and (not movable or used[sid] < capacity[sid]):
                taken.add(pid)
                used[sid] += movable
                result = _credit(result, sources[key], places[row.anchor], row.anchor, missing, locations)
        return result

    if interchangeable and all(row.distinct is not None or incidence.keys() <= row.pool for row in demands):
        matched = _distinct_credits(demands, incidence, members, capacity, reserved, spend, check)
        if matched is not None:
            result = {}
            for anchor, key, missing in matched:
                result = _credit(result, sources[key], places[anchor], anchor, missing, locations)
            return result

    # No cover can use more people than seats. Trim interchangeable
    # candidates before both matchers, including all repeated flow solves.
    classes = defaultdict(list)
    for pid, choices in people.items():
        signature = frozenset((movable, rank, key[0], sources[key], tuple(indices),
                               tuple(i for i in indices if key in demands[i].present))
                              for movable, rank, key, indices in choices)
        classes[signature].append(pid)
    people = {pid: people[pid] for group in classes.values() for pid in group[:total]}
    costs = _matching_costs(demands, incidence, people, total, places, windows)
    if costs is not None:
        try:
            return _concurrent_credits(demands, people, capacity, costs, places, windows, locations, sources, spend, check)
        except _FlowCostRange:
            pass

    states = {(need, room): (((), 0, 0, ()), {})}

    def candidate_order(pid):
        return sorted((movable, rank, windows[key[0]], -len(indices),
                       tuple(sorted((places[demands[i].anchor], demands[i].amount, key not in demands[i].present)
                                    for i in indices)))
                      for movable, rank, key, indices in people[pid])

    for pid in sorted(people, key=candidate_order):
        before = tuple(states.items())
        for movable, rank, key, indices in people[pid]:
            slot = constrained.get(key[0]) if movable else None
            for seats in _seat_options(indices, demands):
                if not spend(len(before) * (len(need) + len(room))):
                    return None
                for (needs, free), ((priorities, gaps, count, ties), credits) in before:
                    if slot is not None and not free[slot]:
                        continue
                    served = [i for i in seats if needs[i]]
                    if not served:
                        continue
                    remaining = list(needs)
                    for i in served:
                        remaining[i] -= 1
                    left = list(free)
                    if slot is not None:
                        left[slot] -= 1
                    state = tuple(remaining), tuple(left)
                    missing = any(key not in demands[i].present for i in served)
                    # Credit the duty's own place when it also meets a shared minimum.
                    anchor = next((demands[i].anchor for i in served if demands[i].anchor == (key[0],)),
                                  demands[served[0]].anchor)
                    tie = movable, rank, missing, places[anchor], windows[key[0]]
                    # Count priority per unit served, but attendance once per assignment.
                    priority = tuple(sorted(priorities + ((movable, rank),) * len(served)))
                    score = priority, gaps + missing, count + 1, tuple(sorted((*ties, tie)))
                    proposal = score, _credit(credits, sources[key], places[anchor], anchor, missing, locations)
                    states[state] = _best_cover(states.get(state), proposal)
    best = None
    for (needs, _), (score, credits) in states.items():
        best = _best_cover(best, ((sum(needs), score), credits))
    return best[1]


def _attributions(row, locations):
    """Keep guaranteed duty counts, then local counts, then the shared remainder."""
    fixed = Counter()
    for anchor, count in row.least.items():
        if count:
            fixed[locations[anchor]] += count
            yield frozenset([anchor]), count
    tied = defaultdict(set)
    for anchor in row.most - row.least:
        tied[locations[anchor]].add(anchor)
    for location, count in (row.local_least - fixed).items():
        yield frozenset(tied[location]), count
    if shared := row.total - sum(row.local_least.values()):
        yield frozenset(a for loc in row.local_most - row.local_least for a in tied[loc]), shared


def _round_credits(demands, members, limits, reserved, busy, windows, shifts, spend, check, unreliable):
    sources, available, filled = {}, Counter(), Counter()
    locations = {}
    capacity = Counter(limits)
    for sid, _ in reserved:
        capacity[sid] = max(0, capacity[sid] - 1)
    # Keep zero rows for ranks whose only candidates are already committed.
    for demand in demands:
        sites = {shifts[sid]['location_id'] for sid in demand.anchor}
        locations[demand.anchor] = sites.pop() if len(sites) == 1 else None
        for sid, pid in demand.pool:
            for policy in members[sid][pid][1]:
                source = trainee_place_source(policy)
                sources[source] = policy
                if limits[sid] or (sid, pid) in reserved:
                    available.setdefault((frozenset([demand.anchor]), source), 0)
    feasible = [row._replace(pool={key for key in row.pool if not busy[key[1]] or key in reserved})
                for row in demands]
    for group in _connected_demands(feasible):
        if not any(members[sid][pid][1] for demand in group for sid, pid in demand.pool):
            continue
        credits = _joint_credits(group, members, capacity, reserved, windows, locations, spend, check)
        if credits is None:
            return None
        for (lines, _, missing), row in credits.items():
            if row is None or len(lines) != 1:
                unreliable.update(source[:2] for source in lines)
                continue
            source, = lines
            for options, number in _attributions(row, locations):
                available[options, source] += number
                if not missing:
                    filled[options, source] += number
    return [(options, sources[source], count, filled[options, source])
            for (options, source), count in available.items()]


def _round_intervals(data, shifts, coverage, presence, pooled, kept):
    """Sweep all concurrent duties and reserve kept time, including off-cover breaks."""
    from .recurrence import inactive
    from .validation import coverage_boundaries, coverage_boundary_inputs

    starts, ends = defaultdict(list), defaultdict(list)
    for row in coverage:
        if row['shift_id'] in shifts:
            duty = shifts[row['shift_id']]
            starts[aware(row['start'])].append(duty)
            ends[aware(row['end'])].append(duty)
    booked, released = defaultdict(list), defaultdict(list)
    cuts = set(starts) | set(ends)
    inputs = coverage_boundary_inputs(data) if pooled else None
    for duty in data['shifts']:
        if inactive(duty):
            continue
        if pooled and duty['id'] not in shifts:
            cuts.update(coverage_boundaries(data, duty, duty['start'], duty['end'], presence=presence, inputs=inputs))
        for participant in duty['participants']:
            pid = participant['person_id']
            if (duty['id'], pid) in kept:
                booked[aware(participant['start'])].append(pid)
                released[aware(participant['end'])].append(pid)
    cuts.update(booked)
    cuts.update(released)
    active, busy = {}, Counter()
    bounds = sorted(cuts)
    for a, b in zip(bounds, bounds[1:]):
        busy.subtract(released[a])
        busy.update(booked[a])
        for duty in ends[a]:
            active.pop(duty['id'], None)
        active.update((duty['id'], duty) for duty in starts[a])
        if active:
            yield (a, b), list(active.values()), busy


def _companion_demands(data, policy, shift, a, b, eligible, present, group):
    from .validation import companion_credits, effective_type_definition, is_trainee, staffing_credit

    supervision = effective_type_definition(data, shift).get('supervision')
    if not supervision:
        return
    sid = shift['id']
    credits = companion_credits(data, policy, shift, a, b, present.values(), supervision)
    if not credits:
        return
    possible = staffing_credit(data, policy, shift, a, b, {
        pid: 1 for pid in eligible if is_trainee(data, supervision,
            present.get(pid, {'person_id': pid, 'participation': 'staff'}), a, b)})
    for supervisor, paired in credits.items():
        yield _Demand((sid,), {(sid, pid) for pid in possible if pid != supervisor},
                      {(sid, pid) for pid in paired}, policy['definition']['rule']['minimum'], group)


def _pooled_places(peers, selected):
    """A place follows a maximal selected duty, never a chain of overlapping duties.

    Equal windows share one scope. Nested peers and unselected context can
    supply relief but do not create places of their own.
    """
    windows = defaultdict(list)
    for peer in peers:
        if peer['id'] in selected:
            windows[aware(peer['start']), aware(peer['end'])].append(peer['id'])
    anchors = []
    latest = None
    # Longest first on equal starts so a relief slice never hides its parent.
    for start, end in sorted(windows, key=lambda span: (span[0], span[0] - span[1])):
        if latest is None or end > latest:
            anchors.append(tuple(sorted(windows[start, end])))
            latest = end
    return anchors


def _order_rounds(data, shifts, rules, presence, measure, coverage, staffing, cover_peers, kept, selected):
    """Use validation's exact intervals, including relief and changes on pooled peers."""
    from .validation import (duty_requirements, effective_type_definition, rule_coverage_people,
                             staffing_applies, staffing_counts, staffing_credit)

    check = data.get('_check_budget', lambda: None)
    minimum_cover = [p for p in staffing if p['definition']['rule']['kind'] == 'minimum_cover']
    pooled = any(p['definition']['rule'].get('aggregation') == 'service_group' for p in minimum_cover)

    members, sessions, windows = {}, {}, {}
    peak_need, peak_gap = Counter(), Counter()
    unreliable = set()
    # An incomplete matching or joint search must never issue a pass.
    work = ROUND_CREDIT_WORK

    def spend(units):
        nonlocal work
        check()
        work -= units
        return work >= 0

    for (a, b), duties, busy in _round_intervals(data, shifts, coverage, presence, pooled, kept):
        demands, limits, candidates, reserved = [], {}, {}, set()
        seen_pools = set()

        def seats(shift):
            sid = shift['id']
            if sid not in candidates:
                if sid not in members:
                    members[sid] = _round_members(data, shift, rules)
                    windows[sid] = aware(shift['start']), aware(shift['end'])
                definition = effective_type_definition(data, shift)
                distinct = []
                eligible, minimum, limits[sid], pools = _order_cover(data, shift, definition, a, b, (), distinct=distinct)
                eligible = eligible.intersection(members[sid])
                present = {p['person_id']: p for p in rule_coverage_people(
                    data, shift, a, b, presence=presence, definition=definition)}
                reserved.update((sid, pid) for pid in present if (sid, pid) in kept)
                applicable = duty_requirements(definition, *windows[sid], a, b)
                target = max([minimum, *(r.get('target') or 0 for r in applicable)])
                candidates[sid] = eligible, present, target, pools, distinct
            return candidates[sid]

        for shift in sorted(duties, key=lambda s: (aware(s['start']), aware(s['end']))):
            check()
            sid = shift['id']
            if sid not in selected:
                continue
            eligible, present, target, pools, distinct = seats(shift)
            for index, clauses in enumerate([*distinct, [*pools, (eligible, target)]]):
                group = len(demands) if index < len(distinct) else None
                for pool, size in clauses:
                    if size:
                        demands.append(_Demand((sid,), {(sid, pid) for pid in pool & eligible},
                                               {(sid, pid) for pid in pool & present.keys()}, size, group))
            for policy_index, policy in enumerate(minimum_cover):
                if not staffing_applies(data, policy, shift, a, b):
                    continue
                rule = policy['definition']['rule']
                if rule.get('companion_count') == 'supervisor':
                    demands.extend(_companion_demands(data, policy, shift, a, b, eligible, present, len(demands)))
                    continue
                peers = [shift]
                anchors = [(sid,)]
                if rule.get('aggregation') == 'service_group':
                    if policy_index in seen_pools:
                        continue
                    seen_pools.add(policy_index)
                    peers = cover_peers(policy, a, b)
                    anchors = _pooled_places(peers, selected)
                    if not anchors:
                        return
                observations = staffing_counts(data, policy, shift, a, b, peers=peers, presence=presence, include_credit=False)
                if not observations:
                    continue
                owners = {duty: anchor for anchor in anchors for duty in anchor}
                possible, supplied = defaultdict(set), defaultdict(set)
                for peer in peers:
                    candidates_here, present_here, *_ = seats(peer)
                    if peer['id'] not in selected:
                        candidates_here = candidates_here & present_here.keys()
                    for people, credits in ((candidates_here, possible), (present_here, supplied)):
                        counted = staffing_credit(data, policy, peer, a, b, dict.fromkeys(people, 1))
                        credits[owners.get(peer['id'])].update((peer['id'], pid) for pid in counted)
                # Relief may serve either overlapping place, never both.
                group = len(demands) if len(anchors) > 1 else None
                for anchor in anchors:
                    demands.append(_Demand(anchor, possible[anchor] | possible[None], supplied[anchor] | supplied[None],
                                           observations[0]['required'], group))

        credits = _round_credits(demands, members, limits, reserved, busy, windows, shifts, spend, check, unreliable)
        if credits is None:
            # No partial totals: the receipt reports missing measurement for ordinary order lines.
            return
        possible_need, possible_gap = Counter(), Counter()
        for options, policy, required, filled in credits:
            # Equal starts have one local week. A tied cross-location place
            # belongs to the shared scope, never to an arbitrary peer.
            weeks = {allocation_week(data, shifts[sid]) for anchor in options for sid in anchor}
            locations = {shifts[sid]['location_id'] for anchor in options for sid in anchor}
            if len(weeks) != 1 or None in locations:
                return
            where = weeks.pop(), locations.pop() if len(locations) == 1 else None
            source = trainee_place_source(policy)
            key = source, options
            _, _, need, gap = sessions.get(key, (None, None, 0, 0))
            sessions[key] = policy, where, max(need, required), max(gap, required - filled)
            for anchor in options:
                possible_need[source, anchor] += required
                possible_gap[source, anchor] += required - filled
        for key, amount in possible_need.items():
            peak_need[key] = max(peak_need[key], amount)
            peak_gap[key] = max(peak_gap[key], possible_gap[key])

    # A temporary tie can continue a duty. If each possible attribution
    # already fits that duty's proven peaks, it adds no place or gap.
    # Otherwise, summing peaks from different intervals is safe only
    # when the overlapping credits could occur together.
    counted_need, counted_gap = Counter(), Counter()
    totals = {}
    for (source, options), (policy, where, need, gap) in sessions.items():
        if len(options) > 1 and all(
                sessions[source, frozenset([anchor])][2:] == (peak_need[source, anchor], peak_gap[source, anchor])
                for anchor in options):
            continue
        for anchor in options:
            key = source, anchor
            counted_need[key] += need
            counted_gap[key] += gap
            if counted_need[key] > peak_need[key] or counted_gap[key] > peak_gap[key]:
                unreliable.add(source[:2])
        _, available, filled = totals.get((source, where), (None, 0, 0))
        totals[source, where] = policy, available + need, filled + need - gap
    for (source, (week, location)), (policy, available, filled) in sorted(
            totals.items(), key=lambda item: (item[0][1][0], item[0][1][1] is not None, -item[1][1])):
        if source[:2] not in unreliable:
            measure(policy, week, location, available, filled)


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
