"""Exact calendar-week bands for comparable supervisors."""

from collections import defaultdict

from .solver_provenance import policy_name
from .supervision_levelling import spread_gap


def _literal_key(literal):
    return literal if isinstance(literal, int) else (literal.index,)


def _signatures(model, opportunities, check):
    columns = {}
    supervisors = set()
    for member, holders in opportunities:
        check()
        if not holders:
            continue
        key = frozenset((pid, profile, _literal_key(present)) for pid, (profile, present) in holders.items())
        columns.setdefault(key, (holders, {}))[1][_literal_key(member)] = member
        supervisors.update(holders)

    packed = {pid: [] for pid in sorted(supervisors)}
    fixed = defaultdict(list)
    terms = defaultdict(list)
    peer_sets = set()
    width = 1

    def flush():
        if width == 1:
            return
        for pid, signature in packed.items():
            value = sum(terms.get(pid, ()))
            if not isinstance(value, int):
                key = model.new_int_var(0, width - 1, 'weekly_spread_key')
                model.add(key == value)
                value = key
            signature.append(value)
        terms.clear()

    for position, (holders, members) in enumerate(columns.values()):
        check()
        profiles = defaultdict(list)
        for pid, (profile, _) in holders.items():
            profiles[profile].append(pid)
        peer_sets.update(frozenset(peers) for peers in profiles.values() if len(peers) > 1)
        if 1 in members and all(isinstance(present, int) for _, present in holders.values()):
            for pid, (profile, present) in holders.items():
                if present:
                    fixed[pid].append((position, profile))
            continue
        if 1 in members:
            active = 1
        elif len(members) == 1:
            active = next(iter(members.values()))
        else:
            active = model.new_bool_var('weekly_spread_trainee_present')
            model.add_max_equality(active, list(members.values()))
        codes = {profile: digit for digit, profile in enumerate(sorted(profiles), 1)}
        radix = len(profiles) + 1
        # CP-SAT also limits the sum of domain magnitudes across the whole model.
        if width * radix > 1 << 24:
            flush()
            width = 1
        for pid, (profile, present) in sorted(holders.items()):
            if isinstance(active, int):
                both = present
            elif isinstance(present, int):
                both = active * present
            else:
                both = model.new_bool_var('weekly_spread_both_present')
                model.add_min_equality(both, [active, present])
            terms[pid].append(width * codes[profile] * both)
        width *= radix
    flush()

    fixed_groups = {(): 0}
    fixed_group = {pid: fixed_groups.setdefault(tuple(fixed[pid]), len(fixed_groups)) for pid in packed}
    return packed, fixed_group, peer_sets


def _pairs(supervisors, peer_sets):
    # Union eligible peers per supervisor before enumerating pairs.
    indices = {pid: i for i, pid in enumerate(supervisors)}
    masks = [0] * len(supervisors)
    for peers in peer_sets:
        peer_indices = [indices[pid] for pid in peers]
        mask = sum(1 << i for i in peer_indices)
        for i in peer_indices:
            masks[i] |= mask
    for i, left in enumerate(supervisors):
        remaining = masks[i] >> (i + 1)
        while remaining:
            bit = remaining & -remaining
            yield left, supervisors[i + bit.bit_length()]
            remaining ^= bit


def _load(model, terms):
    total = sum(terms)
    if isinstance(total, int):
        return total, total
    maximum = sum(term if isinstance(term, int) else term.domain.max() for term in terms)
    load = model.new_int_var(0, maximum, 'weekly_spread_load')
    model.add(load == total)
    return load, maximum


def add_weekly_spread(model, data, policy, sessions, opportunities, loads, start, end, check):
    """Equal active opportunity signatures require the configured weekly load gap."""
    packed, fixed_group, peer_sets = _signatures(model, opportunities, check)
    gap = spread_gap(policy)
    sessions = sorted(sessions)
    totals = {}

    def load(pid):
        if pid not in totals:
            totals[pid] = _load(model, loads.get(pid, {}).values())
        return totals[pid]

    if all(isinstance(key, int) for signature in packed.values() for key in signature):
        groups = defaultdict(list)
        for pid, signature in packed.items():
            if fixed_group[pid] or any(signature):
                groups[fixed_group[pid], tuple(signature)].append(pid)
        for peers in groups.values():
            if len(peers) < 2:
                continue
            check()
            terms = [load(pid) for pid in peers]
            maximum = max(upper for _, upper in terms)
            if maximum <= gap:
                continue
            floor = model.new_int_var(0, maximum, 'weekly_spread_floor')
            name = policy_name(policy, data=data, person_ids=peers, session_ids=sessions, start=start, end=end)
            for total, _ in terms:
                model.add_linear_constraint(total - floor, 0, gap).with_name(name)
        return

    # ponytail: about S²/2 equalities per policy-week bucket; fine to S ≈ 300; sort signatures if a bucket exceeds it.
    for left, right in _pairs(list(packed), peer_sets):
        check()
        if fixed_group[left] != fixed_group[right]:
            continue
        keys = list(zip(packed[left], packed[right]))
        if any(isinstance(a, int) and isinstance(b, int) and a != b for a, b in keys):
            continue
        lhs, lhs_max = load(left)
        rhs, rhs_max = load(right)
        difference = lhs - rhs
        if max(lhs_max, rhs_max) <= gap or isinstance(difference, int) and abs(difference) <= gap:
            continue
        equalities = []
        for a, b in keys:
            if a is b or isinstance(a, int) and isinstance(b, int):
                continue
            equal = model.new_bool_var('weekly_spread_key_equal')
            model.add(a == b).only_enforce_if(equal)
            model.add(a != b).only_enforce_if(equal.Not())
            equalities.append(equal)
        if isinstance(difference, int):
            band = model.add_bool_or([equal.Not() for equal in equalities])
        else:
            band = model.add_linear_constraint(difference, -gap, gap)
            band.only_enforce_if(equalities)
        band.with_name(policy_name(
            policy, data=data, person_ids=[left, right], session_ids=sessions, start=start, end=end))
