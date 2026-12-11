"""Exact matching of distinct people to the groups in one staffing preference."""

from collections import defaultdict

from .conditions import scope_matches_throughout


CODE = 'STAFFING_COMBINATION_TARGET'


def membership_classes(data, groups, shift, start, end, eligible):
    scopes = [{'conditions': group} for group in groups]
    classes = defaultdict(list)
    for pid, choice in eligible.items():
        signature = sum(1 << i for i, scope in enumerate(scopes)
                        if scope_matches_throughout(data, scope, pid, shift, start, end))
        if signature:
            classes[signature].append(choice)
    return classes


def union_requirements(counts):
    for subset in range(1, 1 << len(counts)):
        demand = sum(count for i, count in enumerate(counts) if subset & (1 << i))
        if demand:
            yield subset, demand


def rank_and_shortfall(alternatives, classes):
    counts = {mask: sum(choices) for mask, choices in classes.items()}
    unions = {subset: sum(total for mask, total in counts.items() if mask & subset)
              for subset in range(1, 1 << len(alternatives[0]))}
    shortfall = 0
    for rank, alternative in enumerate(alternatives):
        # Each subset of groups needs its combined demand in people matching any of them; a person counts once per union.
        missing = max(demand - unions[subset] for subset, demand in union_requirements(alternative))
        if missing <= 0:
            return rank, shortfall
        shortfall = missing
    return len(alternatives), shortfall
