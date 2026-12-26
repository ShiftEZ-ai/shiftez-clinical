"""The rules and exceptions a publication was checked with (#4324): written with it, read by every reader of it.

A published rota keeps the rules it was checked with. Its draft's captured rules are not enough: a rule can be added,
changed or removed after the draft was made. So the publish saves the set its check used, and `_snapshot_context`
(apps/api/snapshots.py) gives a published rota that set. Nothing else reads or writes the table.

The row never changes, so it holds no name and no free text: a person's details are removed on their own row, and a
rule's name is read from today's rule. What is kept is a fixed list (KEPT). A field missing from it stays out, and
tests/test_publication_rules.py fails until the new field is on KEPT or LEFT_OUT."""
import hashlib
import json
import logging
import re

from sqlalchemy import select

from . import models as m
from .serialization import json_value

log = logging.getLogger('rota.api')
FORMAT = 1
UNLISTED = {'name': 'Rule no longer listed', 'owner': '', 'source': ''}
_UUID = re.compile(r'[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}')

# Fields of a rule's own row, the marks the check puts on a copy (workspace_baselines.live_safety_inputs), the numbers
# of a catalogue rule's line and the names of the settings groups. The rest are fields of PolicyDefinition and below.
ROW = frozenset({'id', 'revision', 'department_id', 'kind', 'status', 'active', 'starts_on', 'ends_on', 'created_at',
                 'created_by', 'approved_by', 'seq', 'definition'})
MARKS = frozenset({'_source_policy_id', '_current_safety_scope', '_skip_safety_scope', '_live_mandatory_recheck', '_live_zero'})
NUMBERS = frozenset({'apply', 'max', 'min', 'priority', 'session_priority', 'target'})
KINDS = frozenset({
    'absence_closure', 'allocation_overtime', 'allocation_preference', 'balance_goal', 'block_quota', 'days_off_run',
    'duty_alternation', 'forbidden_transition', 'handover_overlap', 'max_consecutive_days', 'max_consecutive_duty_days',
    'max_consecutive_weekends', 'max_duties', 'max_hours', 'maximum_participants', 'min_rest', 'minimum_cover',
    'rest_after_duty_run', 'restriction', 'run_length', 'shift_succession', 'spread_evenly', 'staffing_combinations',
    'supervision_continuity', 'supervision_limit', 'team_lead_requirement', 'together_apart', 'travel_buffer',
    'weekend_shape'})
DEFINITION = frozenset('''
    aggregation aim allow_closure alternation_unit amount anchor_on apply_max_deficit assignment_type_id
    assignment_type_ids auto_close balance_between_people balance_by balance_target_mode balance_target_share
    balance_weight balance_window balance_window_days block_when_mandatory_cover_affected calendar_entry_id
    capability_ids catalogue_id catalogue_version category_id category_ids chain_rotations combinations companion_count
    comparison conditions continuity count count_scope credit_conditions credit_minimum_others days destination_line_id
    distribution distribution_period effective_on end_time ends_on exception_allowed exclude_fixed_schedule
    exclude_from_workload_targets field first_trainee_places from_days_before from_location_id from_start from_type_id
    from_type_ids group_by groups history_length history_unit holder hours id include_overtime kind lead_hash lead_only
    lead_priority leave_buffer_days legacy_lead_conversion level line_id line_index line_number lines listed_only
    location_id match maximum maximum_amount maximum_gap measure merged_ids metric minimum minimum_pairings minutes mode
    n number_key numbers on op optimize_greedy order_scope overflow_category_ids overflow_maximum overrides overtime
    overtime_extension_days overtime_only overtime_pins overtime_priority pairing participation partners per_person
    period period_days period_months person_amounts person_id person_ids policy_id precedence_partition primitive_kind
    priority priority_groups programme_id prorate_department_days prorate_partial_windows proration_basis
    proration_bounds proration_weekdays protected_side reference_days repeat replaces_id required_policy_ids rest_days
    revision rotation_type_id rounding rule run_days same_supervisor schema_version scope seeded_line_ids
    selection_order selection_period sequence_starts_on series_length service_id service_ids session_priority settings
    severity shape share_adjustment share_bound share_by slot source_bindings source_default source_history_id
    source_manifest_hash source_order sources start_time starts_on strength strict_weekly_group supervisor_conditions
    supervisor_ids supervisor_relationship tags target_amount target_share target_strength tiers to_location_id to_start
    to_type_id to_type_ids token tolerance_percent tolerance_units trainee_category_ids trainee_place turn_period
    type_id type_order type_revision unit value values volunteer_required weekdays weekend_days weekend_start weight
    when_conditions when_person_ids where who window window_alignment window_anchor_on window_days within within_days
    workload_mode workspace_id'''.split())
KEPT = ROW | MARKS | NUMBERS | KINDS | DEFINITION
# Names and free text, each read from its present row instead. An entry of a date set is kept by its place (entry_refs).
LEFT_OUT = frozenset({'name', 'owner', 'source', 'reason', 'note', 'entry_names', 'approval_transition'})
EXCEPTION = ('id', 'revision', 'department_id', 'policy_id', 'policy_revision', 'person_id', 'starts_on', 'ends_on',
             'status', 'approved_by')


def _entries(publication):
    """The entry names of the publication's own date sets, in one order: a kept rule names an entry by its place here."""
    def names(date_sets):
        return {entry['name'] for row in (date_sets or {}).values() for entry in row.get('entries') or () if entry.get('name')}
    own = names(publication.snapshot.get('date_sets'))
    # Entries only the check knew come last: an earlier release, which does not read them, keeps every other place.
    return sorted(own) + sorted(names((checked_lists(publication.snapshot) or {}).get('date_sets')) - own)


def moved_lists(lists, drafts, department_id):
    """What the publication keeps of the lists its mandatory limits were checked on: those of its own department (or of
    no department) that moved since the draft. `drafts`: the draft's rows by kind, for an entry that is gone today."""
    from packages.domain.input_manifest import FIELDS
    from .workspace_baselines import sized_by_working_days
    kept, moved = {}, {}
    for kind, idents in (lists[1] if lists else {}).items():
        if kind == 'working_days':
            continue
        rows, before = lists[0][kind], drafts.get(kind) or {}

        def own(ident):
            row = rows.get(ident) or before.get(ident) or {}
            return 'department_id' in row and row['department_id'] in (None, department_id)
        if not (mine := {ident for ident in idents if own(ident)}):
            continue
        # What a check reads of a row, and its name for the finding. No people are kept with it.
        kept[kind] = {ident: {key: json_value(row[key]) for key in ('name', *FIELDS[kind]) if key in row}
                      for ident, row in rows.items() if own(ident)}
        if kind == 'tags':
            for row in kept[kind].values():
                row['members'] = {of: idents for of, idents in (row.get('members') or {}).items() if of != 'people'}
            # An older rule names a tag by its name.
            mine |= {view[ident]['name'].lower() for view in lists[2] for ident in mine & view.keys()}
        moved[kind] = sorted(mine)
    # The working days that sized a quota of this rota in a part of its period; an earlier release ignores them.
    days = lists and lists[1].get('working_days')
    if days and any(sized_by_working_days(policy, days['moved']) for policy in drafts['policies']):
        for calendars in ('department_calendar', 'clinic_calendars'):
            days = {**days, calendars: {ident: row for ident, row in days[calendars].items() if row['department_id'] in (None, department_id)}}
    else:
        days = None
    return {'lists': kept, 'moved': moved, **({'working_days': json_value(days)} if days else {})} if moved or days else None


def checked_lists(snapshot):
    """Today's lists as they were at the publish check, by kind; None where none had moved, or before they were kept."""
    kept = (snapshot.get('fairness_qualification') or {}).get('checked_lists')
    return kept['lists'] if kept else None


def bind_checked_lists(result, kept, *, operational, booked=((), ()), live=None):
    """Give a rota that was published the lists its mandatory limits were checked on, as `live_safety_inputs` gave the
    draft. `kept`: its publication's `checked_lists`.

    The rota then answers like one whose draft was made just before it was published. Such a rota reads the rows of its
    `booked` rooms and clinics, its pools and the clinics' calendars from `live`, so these are not taken from what was kept."""
    from packages.domain.validation import ancestor_ids
    from .workspace_baselines import _ISSUED_QUALIFICATION_DEFINITIONS, bind_todays_lists
    if not kept:
        return
    lists, moved = kept['lists'], kept['moved']
    # An operational check reads present ranks and skills for every rota.
    lists = json_value({kind: rows for kind, rows in lists.items() if not (operational and kind in _ISSUED_QUALIFICATION_DEFINITIONS)})
    moved = {kind: set(idents) for kind, idents in moved.items() if kind in lists}
    # Another department's entries are not kept: they are read as the draft held them.
    department = result['workspace']['department_id']
    lists = {kind: {**{ident: row for ident, row in (result.get(kind) or {}).items() if row.get('department_id', department) != department}, **rows}
             for kind, rows in lists.items()}
    rooms, clinics = ({ident: result[kind][ident] for ident in idents if ident in (result.get(kind) or {})}
                      for kind, idents in zip(('locations', 'services'), booked, strict=True))
    if 'locations' in lists:
        places = lists['locations'] = {**lists['locations'], **rooms}
        around = {ident: ancestor_ids({'locations': places}, ident) for ident in rooms}
        # A duty type reads the places around a room too; one that moved itself is already read as it is today.
        if moved_on := {ident: {'kind': rooms[ident].get('location_type_id'), 'areas': areas} for ident, areas in around.items()
                        if areas != ancestor_ids(result, ident)}:
            result['_duty_places'] = {'rooms': moved_on, 'pools': {}}
    if 'working_days' in kept:
        days, calendars = json_value(kept['working_days']), (live or {}).get('operating_calendars') or {}
        days['clinics'].update({ident: row.get('calendar_id') for ident, row in clinics.items() if ident in days['clinics']})
        days['clinic_calendars'] = {ident: calendars[ident] for ident in set(days['clinics'].values()) - set(days['department_calendar'])
                                    if ident in calendars}
        moved['working_days'] = days
    if 'tags' in lists:
        # The people of a tag are read as the draft held them (#4819).
        held = {ident: (row.get('members') or {}).get('people') for ident, row in (result.get('tags') or {}).items()}
        lists['tags'] = {ident: {**row, 'members': {**(row.get('members') or {}), 'people': held[ident]}} if held.get(ident) else row
                         for ident, row in lists['tags'].items()}
        lists['_safety_person_tags'] = {ident: {'tags': row.get('tags') or []} for ident, row in result['people'].items()}
    bind_todays_lists(result, (lists, moved, (result.get('tags') or {}, lists.get('tags') or {})))
    if lists and any(row.get('_current_safety_scope') for row in result['policies']):
        result.setdefault('_current_safety_scope_inputs', lists)
    result.update({duty: lists[kind] for duty, kind in (
        ('_duty_categories', 'categories'), ('_duty_capabilities', 'capabilities'), ('_duty_programmes', 'programmes')) if kind in lists})


def _clean(value, places, unknown):
    if isinstance(value, dict):
        kept = {}
        for key, item in value.items():
            if key == 'entry_names':
                # An entry this rota's date sets do not have matches no day, now as then.
                kept['entry_refs'] = [places.get(name, -1) for name in item]
            elif key in KEPT or _UUID.fullmatch(str(key)):
                kept[key] = _clean(item, places, unknown)
            elif key not in LEFT_OUT:
                unknown.add(str(key))
        return kept
    if isinstance(value, (list, tuple)):
        return [_clean(item, places, unknown) for item in value]
    return value


def _restored(value, entries, unknown):
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if key == 'entry_refs':
                result['entry_names'] = [entries[place] if type(place) is int and 0 <= place < len(entries) else '' for place in item]
            else:
                if key not in KEPT and not _UUID.fullmatch(str(key)):
                    unknown.add(str(key))
                result[key] = _restored(item, entries, unknown)
        return result
    if isinstance(value, list):
        return [_restored(item, entries, unknown) for item in value]
    return value


def checked_sources(result, *, captured):
    """What `keep` saves, taken from a snapshot before its rules are resolved. Shares the snapshot's rows."""
    from packages.domain.rule_lines import seeded_policies
    return {'policies': seeded_policies(result['policies'], result.get('policy_seed_lines') or []),
            'exceptions': result['exceptions'], 'source_bindings': result.get('source_bindings') or [],
            'captured': captured}


def keep(db, publication, sources):
    """Save the rules the publish check used, in the publish transaction."""
    unknown = set()
    places = {name: place for place, name in enumerate(_entries(publication))}
    rules = {'policies': _clean(json_value(sources['policies']), places, unknown),
             'exceptions': [{key: row.get(key) for key in EXCEPTION} for row in json_value(sources['exceptions'])],
             'bindings': sorted([row['source_policy_id'], row['source_revision']] for row in sources['source_bindings']),
             'captured': bool(sources['captured'])}
    if unknown:
        # A rule read without one of its fields could be weaker: the row says so, and its readers with it (`_read`).
        rules['incomplete'] = sorted(unknown)
        log.warning('publication_rules_unknown_fields', extra={'fields': sorted(unknown)})
    db.add(m.PublicationRules(publication_id=publication.id, department_id=publication.department_id,
                              format=FORMAT, rules=rules))


def _rule(value, entries, unknown):
    """One kept rule, or None when this release cannot check it: a later release's kind, entry or setting, or damage."""
    from packages.domain.solver_rules import definition_issues
    try:
        rule = _restored(value, entries, unknown)
        definition = rule['definition']
        if (not all(isinstance(rule[key], str) for key in ('id', 'department_id', 'status')) or type(rule['revision']) is not int
                or not isinstance(definition['rule']['kind'], str)):
            raise TypeError('A field has another shape')
        if rule['status'] == 'active' and any(issue['code'] in ('UNSUPPORTED_SOLVER_RULE', 'INVALID_RULE_DEFINITION')
                                              for issue in definition_issues(definition, historical=True, defer_goals=True)):
            raise ValueError('This release does not know the rule')
        return rule
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


def _read(db, publication, source_bindings=()):
    """(the readable parts of this publication's row, whether that is all of it). A part that is missing or damaged is
    left out, never guessed: its reader falls back, and says that some rules are not known (`_rules_note`)."""
    row = db.get(m.PublicationRules, publication.id)
    if row is None or row.format != FORMAT or not isinstance(row.rules, dict):
        return {}, False
    parts, unknown, whole = {}, set(), not row.rules.get('incomplete')
    if isinstance(stored := row.rules.get('policies'), list):
        entries = _entries(publication)
        rules = [_rule(value, entries, unknown) for value in stored]
        parts['policies'] = [rule for rule in rules if rule is not None]
        # A check can use two revisions of one rule, or one revision on two bases (MARKS), but never the same one twice.
        versions = {(rule['id'], rule['revision'], *(str(rule.get(mark)) for mark in sorted(MARKS))) for rule in parts['policies']}
        whole &= not unknown and len(versions) == len(rules)
    if isinstance(stored := row.rules.get('exceptions'), list):
        parts['exceptions'] = [dict(value) for value in stored if isinstance(value, dict) and set(EXCEPTION) <= value.keys()]
        whole &= len({str(value['id']) for value in parts['exceptions']}) == len(stored)
    if isinstance(stored := row.rules.get('bindings'), list):
        pairs = [tuple(pair) for pair in stored if isinstance(pair, list) and [*map(type, pair)] == [str, int]]
        parts['source_bindings'] = _bindings(db, pairs, source_bindings, publication)
        whole &= len(parts['source_bindings']) == len(stored) == len(set(pairs))
    if isinstance(row.rules.get('captured'), bool):
        parts['captured'] = row.rules['captured']
    whole &= parts.keys() == {'policies', 'exceptions', 'source_bindings', 'captured'}
    if not whole:
        log.warning('publication_rules_not_all_known', extra={'publication_id': publication.id, 'fields': sorted(unknown)})
    return parts, whole


def checked_rules(db, publication, source_bindings):
    """The rules this publication was checked with, as snapshot inputs, and `captured`. Only what its row can say: empty
    without a row (issued before the table existed, or by an earlier release during an update). `source_bindings`:
    those in force when it was published. `_rules_note` when that is not all of it: `evaluate` copies it into every new
    check of the rota, and an answer that lists its rules takes it from the snapshot."""
    from packages.contracts.schemas import PUBLISHED_RULES_UNKNOWN
    parts, whole = _read(db, publication, source_bindings)
    if not whole:
        parts['_rules_note'] = PUBLISHED_RULES_UNKNOWN
    if policies := parts.get('policies'):
        P, sources = m.Policy, {p.get('_source_policy_id') or p['id'] for p in policies}
        words = {ident: {'name': name, 'owner': owner, 'source': source} for ident, name, owner, source in db.execute(
            select(P.id, P.name, P.owner, P.source).where(P.department_id.in_({p['department_id'] for p in policies})))
            if ident in sources}
        if missing := sources - words.keys():
            log.warning('publication_rules_unlisted', extra={'publication_id': publication.id, 'rules': len(missing)})
        parts['policies'] = [{**p, **words.get(p.get('_source_policy_id') or p['id'], UNLISTED)} for p in policies]
    if 'policies' in parts:
        # The defaults a rule had are already lines of the kept rule.
        parts['policy_seed_lines'] = []
    return parts


def _bindings(db, wanted, issued, publication):
    """The kept bindings that still exist: immutable rows, found by the rule and revision each one freezes."""
    known = {(row['source_policy_id'], row['source_revision']): row for row in issued}
    if missing := {pair for pair in wanted if pair not in known}:
        B = m.RuleSourceBinding
        for row in db.scalars(select(B).where(B.source_policy_id.in_({ident for ident, _ in missing}),
                                              B.created_at <= publication.created_at).order_by(B.created_at, B.id)):
            if (row.source_policy_id, row.source_revision) in missing:
                known[row.source_policy_id, row.source_revision] = row.data
    return [known[pair] for pair in wanted if pair in known]


def _supported():
    """What this release can read of a row. Another release may answer differently, so a kept answer names it."""
    from packages.contracts.rule_catalogue import CATALOGUE_REGISTRIES
    known = [FORMAT, 'checked_lists', 'places', 'working_days', sorted(KEPT), sorted((version, sorted(entries)) for version, entries in CATALOGUE_REGISTRIES.items())]
    return hashlib.sha256(json.dumps(known).encode()).hexdigest()[:16]


SUPPORTED = _supported()
