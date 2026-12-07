"""Allocation preference items shared by the schedule score and its symbolic objective."""
from .recurrence import inactive
from collections import defaultdict
from fractions import Fraction
from functools import cache
from itertools import groupby
from math import lcm

from . import leadership
from .conditions import eligible_supervisors
from .generation import (allocation_policy_matches, allocation_overtime_allowed, allocation_supervisor_present,
                         has_supervisor_preference, lead_preference_rules, lead_priority_weight, preference_window,
                         preferred_supervisors, assignment_fixed, can_promote_usual_assignee, least_used_lead_goals,
                         least_used_lead_groups)
from .generation_scope import protects_existing
from .time import aware
from .validation import (attached_to, coverage_boundary_inputs, named_people, policy_applies, session_matches,
                         supervision_commitments)

from .score_normalization import SCORE_SCALE as SCALE


class _Numbers:
    def maximum(self, values, bound=SCALE):
        return max(list(values) or [0])

    def minimum(self, values, bound=SCALE):
        return min(values)

    def any(self, values):
        return int(any(values))

    def positive(self, value):
        return int(value > 0)

    def ratio(self, numerator, denominator, bound=SCALE):
        return min(bound, SCALE * numerator // max(1, denominator))

    def var(self, expression):
        return expression


def least_used_lead_items(data, goals, *, choices=None, participants=None, leads=None, math=None, strengths=None,
                          objectives=None):
    """Evaluate or compile the same windowed turn counts and present-group minimum."""
    from .fairness import goal_applies
    from packages.contracts.schemas import StrengthMultipliers

    if not goals:
        return
    q = math or _Numbers()
    strengths = strengths or StrengthMultipliers().model_dump()
    check = data.get('_check_budget', lambda: None)
    data = dict(data)
    if '_leadership_cache' not in data:
        leadership.prepare(data)
    ordered_leads = any(p['definition']['rule'].get('selection_order') for p in data['_leadership_policies'])
    boundary_inputs = coverage_boundary_inputs(data) if ordered_leads else None
    focus = set(data['focus_ids'])
    shifts = {s['id']: s for s in data['shifts'] if s['id'] in focus and not inactive(s)}
    if leads is None:
        participants = {(sid, p['person_id']): p for sid, shift in shifts.items() for p in shift['participants']}
        choices = dict.fromkeys(participants, 1)
        leads = {key: int(p.get('team_lead', False)) for key, p in participants.items()}
        counted = dict.fromkeys(leadership.lead_turn_pairs(data, shifts.values()), 1)
    else:
        from .cp_sat_goals import _shared_lead_terms
        counted = _shared_lead_terms(q.model, data, shifts, leads, math=q)
    by_duty = defaultdict(list)
    for (sid, pid), flag in leads.items():
        if sid in shifts:
            by_duty[sid].append((pid, flag))
    rules = lead_preference_rules(data)
    bound = len(shifts) + max((int(row.get('value', 0)) for _, history in goals for row in history.values()), default=0)
    totals = defaultdict(int)
    ordered = sorted(shifts.values(), key=lambda s: (aware(s['start']), s['id']))

    @cache
    def higher_group_present(sid, higher):
        return q.any(choices[sid, pid] for pid in sorted(higher))

    for _, simultaneous in groupby(ordered, key=lambda s: aware(s['start'])):
        pending = defaultdict(list)
        for shift in simultaneous:
            check()
            sid = shift['id']
            candidates = {}
            for pid, flag in by_duty[sid]:
                check()
                p = participants[sid, pid]
                a, b = aware(p['start']), aware(p['end'])
                term = counted.get((sid, pid), 0)
                if not isinstance(term, int) or term:
                    for policy, _ in goals:
                        if goal_applies(data, policy, pid, shift, a, b):
                            pending[id(policy), pid].append(term)
                if (isinstance(flag, int) and not flag and (shift['locked'] or
                        (assignment_fixed(shift, p) or protects_existing(data, shift, p))
                        and not can_promote_usual_assignee(data, shift, p))):
                    continue
                if leadership.fills_lead_place(data, shift, p):
                    candidates[pid] = p
            eligible_presence = {pid: choices[sid, pid] for pid in candidates}
            if ordered_leads and candidates:
                duty = {**shift, 'participants': [participants[sid, pid] for pid, _ in by_duty[sid]]}
                blockers = leadership.lead_candidate_blockers(data, duty, candidates, boundary_inputs=boundary_inputs)
                eligible_presence = {}
                for pid, higher in blockers.items():
                    choice = choices[sid, pid]
                    if higher:
                        # Solving can leave every higher-group attendee off the duty.
                        choice = q.minimum([choice, 1 - higher_group_present(sid, higher)], 1)
                    if not isinstance(choice, int) or choice:
                        eligible_presence[pid] = choice
                candidates = {pid: candidates[pid] for pid in eligible_presence}
            priorities, groups = least_used_lead_groups(
                data, shift, candidates, goals, rules, strengths, lambda policy, pid: totals[id(policy), pid])
            optimize = objectives is not None and sid in objectives[2]
            preferred = {}
            if groups and len(set(priorities.values())) > 1:
                credits = {pid: int(priority * strengths['medium']) for pid, priority in priorities.items()}
                maximum = max(credits.values())
                best = q.maximum([credit * eligible_presence[pid] for pid, credit in credits.items()], maximum)
                for pid, credit in credits.items():
                    flag = leads[sid, pid]
                    if isinstance(flag, int) and not flag:
                        continue
                    miss = q.maximum([0, best - credit], maximum)
                    preferred[pid] = 1 - q.positive(miss)
                    if optimize:
                        objectives[0].append(q.minimum([miss, maximum * flag], maximum))
            for policy, counts in groups:
                if len(counts) < 2:
                    continue
                # Absent candidates receive a sentinel above every possible present count.
                minimum = q.minimum([q.var(count + (bound + 1) * (1 - eligible_presence[pid]))
                                     for pid, count in counts.items()], 2 * bound + 1)
                comparable = q.positive(sum(eligible_presence[pid] for pid in counts) - 1)
                for pid, count in counts.items():
                    flag = leads[sid, pid]
                    if isinstance(flag, int) and not flag:
                        continue
                    active = q.minimum([flag, comparable, preferred.get(pid, 1)], 1)
                    gap = q.minimum([q.maximum([0, q.var(count - minimum)], bound), bound * active], bound)
                    if optimize and not isinstance(gap, int):
                        objectives[1].append(gap)
                    yield policy, shift, pid, count, minimum, gap, active
        for key, terms in pending.items():
            totals[key] = q.var(totals[key] + sum(terms))


def allocation_score_items(data, choices=None, participants=None, pairings=None, overtime_choices=None, *, leads=None,
                           math=None, strengths=None, lead_objectives=None):
    """Return {person_id, policy, label, weight, loss ticks, active}; no choices evaluates the observed rota."""
    from packages.contracts.schemas import StrengthMultipliers
    check = data.get('_check_budget', lambda: None)
    q = math or _Numbers()
    strengths = strengths or StrengthMultipliers().model_dump()
    data = {**data, '_allocation_match_cache': data.get('_allocation_match_cache', {})}
    policies = [
        p for p in data['policies'] if (rule := p['definition']['rule'])['kind'] == 'allocation_preference'
        and (not (rule.get('session_priority') or rule.get('lead_priority')) or rule.get('priority') or rule.get('overtime_priority')
             or rule.get('balance_by', 'none') != 'none')
    ]
    lead_preferences = lead_preference_rules(data)
    overtime_rules = [p for p in data['policies'] if p['definition']['rule']['kind'] == 'allocation_overtime']
    attached_people = {row['person_id'] for row in data.get('mentorships', [])}
    historical_lead_goals = least_used_lead_goals(data)
    if not policies and not lead_preferences and not overtime_rules and not attached_people and not historical_lead_goals:
        return []
    shifts = {s['id']: s for s in data['shifts'] if not inactive(s)}
    focus = set(data['focus_ids'])
    focused_shifts = [(sid, shift) for sid, shift in shifts.items() if sid in focus]
    actual = {(s['id'], p['person_id']): p for s in shifts.values() for p in s['participants']}
    choices = dict.fromkeys(actual, 1) if choices is None else choices
    participants = actual if participants is None else participants
    pairings, overtime_choices = pairings or {}, overtime_choices or {}
    people = sorted(set(data['people']) | {pid for _, pid in actual})
    assigned_sessions = defaultdict(set)
    if math is None:
        for sid, pid in choices:
            check()
            if sid in focus and choices[sid, pid]:
                assigned_sessions[pid].add(sid)
    paired = defaultdict(dict)
    for (sid, pid, supervisor), pair in pairings.items():
        check()
        paired[sid, pid][supervisor] = pair
    supervisors = {}
    needs_supervisors = any(has_supervisor_preference(p['definition']['rule'])
                            or p['definition']['rule'].get('balance_by') in {'supervisor', 'supervisor_group'} for p in policies)

    def participant(sid, pid):
        shift = shifts[sid]
        return participants.get((sid, pid), actual.get((sid, pid), {
            'person_id': pid, 'start': shift['start'], 'end': shift['end'], 'overtime': False, 'participation': 'staff'}))

    if needs_supervisors:
        # Exposure denominators include unselected opportunities; named pairs may reference an absent supervisor.
        all_supervisors = any(p['definition']['rule'].get('balance_by') in {'supervisor', 'supervisor_group'} for p in policies)
        by_session = defaultdict(set)
        if not all_supervisors:
            for sid, pid in choices:
                check()
                by_session[sid].add(pid)
            for sid, _, supervisor in pairings:
                check()
                by_session[sid].add(supervisor)
            for source in (actual, participants):
                for (sid, _), person in source.items():
                    check()
                    if person.get('supervisor_person_id'):
                        by_session[sid].add(person['supervisor_person_id'])
        known_people = set(people)
        if '_supervision_commitments' not in data:
            data = {**data, '_supervision_commitments': supervision_commitments(data)}
        for sid, shift in shifts.items():
            check()
            a, b = aware(shift['start']), aware(shift['end'])
            candidates = people if all_supervisors else sorted(by_session[sid] & known_people)
            supervisors[sid] = {pid for pid in candidates if allocation_supervisor_present(
                data, shift, participant(sid, pid), a, b)}

    def supervisor_terms(sid, pid):
        if paired[sid, pid]:
            return paired[sid, pid]
        named = participant(sid, pid).get('supervisor_person_id')
        return {named: choices.get((sid, pid), 0)} if named else {}

    def applies(policy, sid, pid):
        return allocation_policy_matches(data, policy, shifts[sid], pid)

    def active_preference(policy, sid, pid):
        choice = choices.get((sid, pid), 0)
        rule = policy['definition']['rule']
        if not has_supervisor_preference(rule):
            return choice
        options = supervisor_terms(sid, pid)
        possible = supervisors[sid]
        eligible = preferred_supervisors(data, rule, shifts[sid], pid, possible)
        preferred = q.any(choices.get((sid, supervisor), 0) for supervisor in eligible)
        if options:
            # Optional pair variables may all be zero; only a selected pair overrides co-presence.
            fallback = q.minimum([1 - q.any(options.values()), preferred], 1)
            preferred = q.any([q.any(options.get(supervisor, 0) for supervisor in eligible), fallback])
        return q.minimum([choice, preferred], 1)

    items = []

    def add(pid, policy, label, weight, loss, active):
        items.append({'person_id': pid, 'policy': policy, 'label': label, 'weight': weight, 'loss': loss, 'active': active})

    positive = defaultdict(list)
    ceilings = defaultdict(Fraction)
    for policy in policies:
        check()
        rule = policy['definition']['rule']
        weight = strengths[policy['definition'].get('strength', 'medium')]
        base = rule.get('priority', 0)
        extra = rule.get('overtime_priority', 0)
        multiplier = Fraction(weight, strengths['medium'])
        positive_priority = max(0, base, base + extra)
        positive_coefficients = multiplier * max(0, base), multiplier * max(0, base + extra)
        ceiling = multiplier * positive_priority
        named = named_people(policy['definition']['scope'])
        policy_people = people if named is None else sorted(set(people) & named)
        if not policy_people:
            continue
        matching_shifts = {}
        for sid, shift in focused_shifts:
            check()
            if session_matches(data, policy['definition']['scope'], shift):
                matching_shifts[sid] = shift
        for pid in policy_people:
            check()
            matched, against, windows = [], [], set()
            considered = (matching_shifts if math is not None or positive_priority or rule.get('balance_by', 'none') != 'none'
                          else {sid: matching_shifts[sid] for sid in sorted(assigned_sessions[pid]) if sid in matching_shifts})
            for sid, shift in considered.items():
                check()
                if not applies(policy, sid, pid):
                    continue
                choice = choices.get((sid, pid), 0)
                active = active_preference(policy, sid, pid)
                overtime = overtime_choices.get((sid, pid))
                overtime = q.minimum([active, overtime], 1) if overtime is not None else active if participant(sid, pid).get('overtime') else 0
                matched.append(active)
                against.append(int(base < 0) * (active - overtime) + int(base + extra < 0) * overtime)
                if positive_priority:
                    if math is not None or active:
                        positive[sid, pid].append((positive_coefficients[0], active - overtime))
                        positive[sid, pid].append((positive_coefficients[1], overtime))
                    ceilings[sid, pid] += ceiling
                if rule.get('balance_by', 'none') != 'none':
                    windows.add(preference_window(data, policy, shift))
            if matched:
                add(pid, policy, 'allocation preference', weight, q.ratio(sum(against), sum(matched)), q.any(matched))
            for lo, hi in sorted(windows):
                check()
                groups, modes, mode_count = defaultdict(list), [], []
                for sid, shift in shifts.items():
                    check()
                    a, b = aware(shift['start']), aware(shift['end'])
                    if not lo <= a < hi or not policy_applies(data, policy, pid, shift, a, b):
                        continue
                    choice = choices.get((sid, pid), 0)
                    basis = rule['balance_by']
                    if basis in {'supervisor', 'supervisor_group'}:
                        available = (eligible_supervisors(data, rule, shift, supervisors[sid])
                                     if basis == 'supervisor_group' else supervisors[sid])
                        terms = supervisor_terms(sid, pid)
                        for supervisor in sorted(available):
                            groups[supervisor if basis == 'supervisor' else None].append(terms.get(supervisor, 0))
                    elif basis == 'service_mode':
                        known = {data['services'][s].get('mode') for s in shift['service_ids']}
                        if known and known <= {'physical', 'virtual'}:
                            fraction = Fraction(int(rule.get('balance_target_mode', 'virtual') in known), len(known))
                            target = Fraction(str(rule.get('balance_target_share', 0.5))).limit_denominator(SCALE)
                            modes.append((fraction - target, choice))
                            mode_count.append(choice)
                    else:
                        groups[None].append(choice)
                exposure, maximum = [], 0
                for xs in groups.values():
                    count = sum(xs)
                    for k, slope in ((1, 1), (2, 1), (3, 2)):
                        if len(xs) > k:
                            exposure.append(slope * q.maximum([0, count - k], len(xs)))
                            maximum += slope * (len(xs) - k)
                balance_weight = weight * Fraction(str(rule.get('balance_weight', 1)))
                if maximum:
                    add(pid, policy, 'allocation exposure', balance_weight, q.ratio(sum(exposure), maximum), q.any(x for xs in groups.values() for x in xs))
                if modes:
                    unit = lcm(*(coefficient.denominator for coefficient, _ in modes))
                    deviation = sum(int(coefficient * unit) * x for coefficient, x in modes)
                    absolute = q.maximum([deviation, -deviation], len(modes) * unit)
                    add(pid, policy, 'service mode share', balance_weight, q.ratio(absolute, unit * sum(mode_count)), q.any(mode_count))

    if ceilings:
        # One fixed opportunity ceiling preserves priority differences between sessions.
        best = max(ceilings.values())
        positive_people = {pid for _, pid in positive}
        for pid in people if math is not None else sorted(assigned_sessions):
            check()
            sessions = sorted(focus & set(shifts) if math is not None else assigned_sessions[pid])
            if pid not in positive_people:
                assigned = [choices.get((sid, pid), 0) for sid in sessions]
                if assigned:
                    active = q.any(assigned)
                    add(pid, None, 'missed positive allocation priority', strengths['medium'], SCALE * active, active)
                continue
            losses, assigned = [], []
            for sid in sessions:
                check()
                coefficients = positive.get((sid, pid), [])
                unit = lcm(best.denominator, *(coefficient.denominator for coefficient, _ in coefficients))
                choice = choices.get((sid, pid), 0)
                achieved = sum(int(coefficient * unit) * active for coefficient, active in coefficients)
                losses.append(q.ratio(int(best * unit) * choice - achieved, int(best * unit)))
                assigned.append(choice)
            if assigned:
                loss = q.ratio(sum(losses), SCALE * sum(assigned))
                add(pid, None, 'missed positive allocation priority', strengths['medium'], loss, q.any(assigned))
    if lead_preferences:
        if '_leadership_cache' not in data:
            leadership.prepare(data)
        credits = defaultdict(Fraction)
        qualified = {}
        for policy in lead_preferences:
            named = named_people(policy['definition']['scope'])
            subjects = people if named is None else sorted(set(people) & named)
            weight = lead_priority_weight(policy, strengths)
            for sid, shift in focused_shifts:
                check()
                if session_matches(data, policy['definition']['scope'], shift):
                    for pid in subjects:
                        check()
                        if applies(policy, sid, pid):
                            key = sid, pid
                            if key not in qualified:
                                qualified[key] = leadership.fills_lead_place(data, shift, participant(sid, pid))
                            if qualified[key]:
                                credits[key] += weight
        if credits:
            lead_ceilings = defaultdict(Fraction)
            for (sid, _), credit in credits.items():
                lead_ceilings[sid] = max(lead_ceilings[sid], credit)
            lead_duties = {sid: {sid} for sid in lead_ceilings}
            # A different duty in the same group can supply the same required leader.
            for sid, ceiling in list(lead_ceilings.items()):
                check()
                for group in leadership.concurrent_groups(data, shifts[sid]):
                    for duty, _ in group['duties']:
                        other = duty['id']
                        if other in focus and other in shifts:
                            lead_ceilings[other] = max(lead_ceilings[other], ceiling)
                            lead_duties[sid].add(other)
            unit = lcm(*(value.denominator for value in credits.values()))
            best_ceiling = max(lead_ceilings.values())
            credit_limit = int(best_ceiling * unit)
            lead_flags = ({key: int(p.get('team_lead', False)) for key, p in actual.items()}
                          if leads is None else leads)
            selected, missed, available = defaultdict(list), defaultdict(list), defaultdict(list)
            leaders_by_duty, earned_by_duty = defaultdict(list), defaultdict(list)
            for (sid, pid), flag in lead_flags.items():
                check()
                if sid in lead_ceilings and (not isinstance(flag, int) or flag):
                    ceiling = int(lead_ceilings[sid] * unit)
                    earned = int(credits.get((sid, pid), 0) * unit) * flag
                    leaders_by_duty[sid].append(flag)
                    earned_by_duty[sid].append(earned)
                    selected[pid].append(flag)
                    missed[pid].append(ceiling * flag - earned)
                    available[pid].append(ceiling * flag)
            duty_led = {sid: q.any(flags) for sid, flags in leaders_by_duty.items()}
            duty_credit = {sid: q.maximum(earned, credit_limit) for sid, earned in earned_by_duty.items()}
            target_led = {sid: q.any(duty_led.get(duty, 0) for duty in sorted(duties))
                          for sid, duties in lead_duties.items()}
            target_credit = {sid: q.maximum([duty_credit.get(duty, 0) for duty in sorted(duties)], credit_limit)
                             for sid, duties in lead_duties.items()}
            # A leader already at full preference loss cannot express a missed opportunity on their own.
            for (sid, pid), credit in credits.items():
                check()
                choice = choices.get((sid, pid), 0)
                if isinstance(choice, int) and not choice:
                    continue
                own_credit = int(credit * unit)
                shortfall = q.maximum([0, own_credit - target_credit[sid]], own_credit)
                miss = q.minimum([shortfall, own_credit * choice, own_credit * target_led[sid]], own_credit)
                active = q.positive(miss)
                if not isinstance(active, int) or active:
                    selected[pid].append(active)
                    missed[pid].append(miss)
                    available[pid].append(int(lead_ceilings[sid] * unit) * active)
            weight = best_ceiling * strengths['medium']
            for pid, flags in selected.items():
                add(pid, None, 'lead priority', weight, q.ratio(sum(missed[pid]), sum(available[pid])), q.any(flags))
    for policy, _, pid, _, _, gap, active in least_used_lead_items(
            data, historical_lead_goals, choices=choices, participants=participants, leads=leads,
            math=math, strengths=strengths, objectives=lead_objectives):
        weight = strengths[policy['definition'].get('strength', 'medium')]
        add(pid, policy, 'lead with fewer turns', weight, SCALE * q.positive(gap), active)
    for pid in sorted(attached_people & set(people)):
        check()
        for level, strength in (('required', 'medium'), ('preferred', 'low')):
            matched, missed = [], []
            for sid, shift in focused_shifts:
                check()
                mentors = {mentor for mentor, attachment in attached_to(
                    data, pid, shift, aware(shift['start']), aware(shift['end'])).items() if attachment == level}
                if not mentors:
                    continue
                choice = choices.get((sid, pid), 0)
                paired_with = q.any(supervisor_terms(sid, pid).get(mentor, 0) for mentor in mentors)
                matched.append(choice)
                missed.append(choice - paired_with)
            if matched:
                add(pid, None, f'{level} consultant attachment', strengths[strength], q.ratio(sum(missed), sum(matched)), q.any(matched))
    if overtime_rules:
        options = data.get('_score_options') or data.get('generation_options') or {}
        weight = strengths['medium'] * options.get('overtime_penalty', 1)
        if weight:
            named = [named_people(p['definition']['scope']) for p in overtime_rules]
            overtime_people = people if any(ids is None for ids in named) else sorted(set(people) & set().union(*named))
            for pid in overtime_people:
                check()
                matched, extra = [], []
                for sid, shift in focused_shifts:
                    check()
                    if not allocation_overtime_allowed(data, shift, pid):
                        continue
                    choice = choices.get((sid, pid), 0)
                    matched.append(choice)
                    extra.append(overtime_choices.get((sid, pid), choice if participant(sid, pid).get('overtime') else 0))
                if matched:
                    add(pid, None, 'overtime allocation', weight, q.ratio(sum(extra), sum(matched)), q.any(matched))
    return items
