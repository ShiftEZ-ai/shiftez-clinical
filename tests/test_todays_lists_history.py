"""A list changes after a rota was published: a draft made before says what a new draft says, for the published days too.

Limits count published days with today's lists. Only the history of share caps keeps the places of its publication.
"""
from functools import partial

import pytest

from apps.worker.main import process_one
from packages.contracts.schemas import SupervisionContinuity
from packages.domain.cp_sat import generate
from .test_template_scheduler_audit import use_cp_sat
from .test_todays_lists import add_entry, room, rule_for, step

PUBLISHED = ('2026-09-08', '2026-09-15', '2026-10-02', '2026-10-03')
DRAFT = ('2026-10-04', '2026-10-05', '2026-10-09', '2026-10-10')
SEASON = {'kind': 'block_quota', 'starts_on': '2026-09-06', 'ends_on': '2026-10-18', 'metric': 'duties'}
SHARE = {'kind': 'balance_goal', 'metric': 'duties', 'distribution': 'share', 'share_bound': 'maximum', 'target_share': .3,
         'period': 'rolling', 'period_days': 60, 'aim': 'equal_share'}
# Every reader that lays published days beside a draft. Each finds something as long as the entry covers all days.
READERS = {
    'duties over the edge of the rota': {'kind': 'max_duties', 'maximum': 3, 'window': 'rolling', 'window_days': 28},
    'hours over the edge of the rota': {'kind': 'max_hours', 'hours': 8, 'window': 'rolling', 'window_days': 14},
    'days in a row': {'kind': 'max_consecutive_days', 'maximum': 3},
    'weekends in a row': {'kind': 'max_consecutive_weekends', 'maximum': 1, 'weekend_start': 4, 'weekend_days': 2},
    'rest': {'kind': 'min_rest', 'hours': 21},
    'quota maximum': {**SEASON, 'comparison': 'maximum', 'amount': 5},
    'quota minimum': {**SEASON, 'comparison': 'minimum', 'amount': 30},
    'share within the entry': SHARE,
    'share of the people or sessions of the entry': SHARE}


def named(field, value):
    return {'match': 'all', 'conditions': [{'field': field, 'op': 'any', 'values': [value]}]}


def rota(h, name, days, *, start, end, people=None):
    made = h.workspace(name, start, end)
    for day in days:
        made = h.shift(made, f'{day}T08:00:00+02:00', f'{day}T12:00:00+02:00', people=people or [h.seed['people'][0]])['workspace']
    return made


def published(h):
    h.publish(rota(h, 'Earlier', PUBLISHED, start='2026-09-06', end='2026-10-04'))


def draft(h, name, days=DRAFT, **more):
    return rota(h, name, days, start='2026-10-04', end='2026-10-18', **more)


def entry(h, about):
    """An entry that covers every day, the conditions that name it, and the edits that take it away and bring it back."""
    if about in ('area', 'clinic tag'):
        scope = add_entry(h, 'area around the room' if about == 'area' else about)
        [line] = scope['conditions']['conditions']

        def member(change):
            now = next(row for row in h.get('admin', '/api/catalogues?include=tags')['tags'] if row['id'] == line['values'][0])
            h.command('admin', 'tag.members', {change: [{'kind': 'services', 'id': h.seed['services'][0]}], 'reason': 'Synthetic'}, now['id'], now['revision'])

        def place(parent):
            now = room(h)
            fields = ('name', 'location_type_id', 'calendar_id', 'capacity', 'short_code', 'starts_on', 'ends_on')
            h.configure('locations', {**{key: now[key] for key in fields if key in now}, 'parent_id': parent}, now['id'], now['revision'])
        change = member if about == 'clinic tag' else place
        return scope['conditions'], *(partial(change, value) for value in (('remove', 'add') if about == 'clinic tag' else (None, line['values'][0])))
    kind, field, value = {
        'date set': ('date_sets', 'date_set_ids', lambda first, last: {'name': 'Synthetic season', 'entries': [
            {'name': 'Synthetic days', 'first_day': first, 'last_day': last}]}),
        'rank': ('categories', 'category_ids', lambda first, last: {'name': 'Synthetic rank', 'starts_on': first, 'ends_on': last})}[about]
    whole, part = value('2026-09-01', '2026-10-31'), value('2026-09-01', '2026-09-10')
    row = h.configure(kind, whole)['record']
    if about == 'rank':
        h.command('coordinator', 'membership.create', {'person_id': h.seed['people'][0], 'category_id': row['id'], 'starts_on': '2020-01-01'})

    def dated(new):
        now = next(item for item in h.get('admin', f'/api/catalogues?include={kind}')[kind] if item['id'] == row['id'])
        h.configure(kind, new, now['id'], now['revision'])
    return named(field, row['id']), partial(dated, part), partial(dated, whole)


def said(h, made, rules):
    """What each reader finds, with its numbers."""
    rows = h.lifecycle(h.detail(made)['workspace'], 'validate')['validation']['findings']
    return {name: sorted(str((row['code'], row['person_id'], row['severity'], row['start'], row['end'], sorted(
        (key, value) for key, value in row['detail'].items() if isinstance(value, (int, float))))) for row in rows if row['rule_id'] == ident)
            for name, ident in rules.items()}


@pytest.mark.parametrize('change', ['leaves', 'joins'])
@pytest.mark.parametrize('about', ['area', 'clinic tag', 'date set', 'rank'])
def test_every_reader_counts_published_days_as_a_new_draft_does(h, about, change):
    tree, leave, join = entry(h, about)
    everything = named('assignment_type_ids', h.seed['type'])
    inside = everything if about == 'rank' else tree
    if change == 'joins':
        leave()
    published(h)
    rules = {name: rule_for(h, {**rule, 'within': inside if name == 'share within the entry' else everything} if rule is SHARE else rule,
                            {} if name == 'share within the entry' else {'conditions': tree})['id'] for name, rule in READERS.items()}
    old = draft(h, 'Old')
    before = said(h, old, rules)
    (leave if change == 'leaves' else join)()
    after, new = said(h, old, rules), draft(h, 'New')
    fresh = said(h, new, rules)
    # Rest is a safety kind: it also keeps what the draft's own lists ask for.
    assert set(fresh['rest']) <= set(after['rest']) and {**after, 'rest': ()} == {**fresh, 'rest': ()}
    assert after != before and all((before if change == 'leaves' else after).values()), (before, after)
    assert (step(h, old, 'submit') == 'accepted') == (step(h, new, 'submit') == 'accepted')


def test_a_share_cap_keeps_the_places_its_history_was_published_with(h):
    """The room leaves the area. The published duties were inside it and stay there; the draft's own are outside."""
    tree, leave, _ = entry(h, 'area')
    published(h)
    rule = rule_for(h, {**SHARE, 'within': tree}, {})['id']
    old = draft(h, 'Old')
    leave()
    for made in (old, draft(h, 'New')):
        rows = h.lifecycle(h.detail(made)['workspace'], 'validate')['validation']['findings']
        [found] = [row['detail'] for row in rows if row['rule_id'] == rule]
        assert (found['prior'], found['planned'], found['actual']) == (4, 0, 4)
        assert 'BALANCE_GOAL' in step(h, made, 'submit')


def test_history_without_recorded_places_reads_todays():
    """An early publication did not store its places; a new draft reads today's for it, so an old one does too."""
    from packages.domain.conditions import published_places, safety_scope_inputs
    data = {'locations': {'room': 'captured'}, '_current_safety_scope_inputs': {'locations': {'room': 'today'}}}
    seen = [safety_scope_inputs({**data, **published_places(data, places)}, {'_current_safety_scope': True})['locations']
            for places in (None, {'room': 'published'})]
    assert seen == [{'room': 'today'}, {'room': 'published'}]


@pytest.mark.parametrize('share,filled', [(.6, False), (.7, True)])
@pytest.mark.parametrize('engine', ['cp_sat', 'legacy'])
def test_both_schedulers_count_a_share_with_the_places_of_the_publication(h, engine, share, filled):
    """Published: three duties inside the area, two elsewhere. The room leaves the area; one more inside makes 4 of 6."""
    if engine == 'cp_sat':
        use_cp_sat(h)
    tree, leave, _ = entry(h, 'area')
    fields = ('location_type_id', 'calendar_id', 'capacity', 'starts_on', 'ends_on')
    inner = h.configure('locations', {**{key: value for key, value in room(h).items() if key in fields}, 'name': 'Synthetic inner room',
                                      'parent_id': tree['conditions'][0]['values'][0]})['record']
    h.seed['locations'].append(inner['id'])
    person, *others = h.seed['people']
    made = h.workspace('Earlier', '2026-09-06', '2026-10-04')
    for day, place in (('08', 0), ('09', 0), ('15', 0), ('16', 1), ('22', 1)):
        made = h.shift(made, f'2026-09-{day}T08:00:00+02:00', f'2026-09-{day}T12:00:00+02:00', people=[person], location=place)['workspace']
    h.publish(made)
    rule_for(h, {**SHARE, 'target_share': share, 'within': tree}, {})
    for other in others:
        h.command('coordinator', 'availability.record', {'person_id': other, 'kind': 'recorded_leave', 'private_reason': 'Synthetic leave',
                                                         'start': '2026-10-04T00:00:00+02:00', 'end': '2026-10-18T00:00:00+02:00'})
    made = h.shift(h.workspace('Old', '2026-10-04', '2026-10-18'), '2026-10-09T08:00:00+02:00', '2026-10-09T12:00:00+02:00', people=[], location=2)['workspace']
    leave()
    made = h.detail(made)['workspace']
    job = h.command('coordinator', 'job.create', {'workspace_id': made['id'], 'kind': 'generation',
                    'generation_options': {'mode': 'fill_gaps'}}, revision=made['revision'])['job']
    options = {'scheduler': partial(generate, time_budget_seconds=5)} if engine == 'cp_sat' else {}
    assert process_one(h.app.state.engine, settings=h.settings, **options)
    job = h.get('coordinator', '/api/jobs/' + job['id'])['job']
    assert job['status'] == 'succeeded' and bool(job['result'].get('additions')) == filled, job.get('error_code')


@pytest.fixture
def pairings(h):
    """Three duties in three windows of a rotation; the trainee is one only by rank, and that rank may end."""
    from .test_supervision_continuity import _continuity_data, _uid

    def build(ends_on, *, before=None, severity='mandatory', draft=True, paired=('2027-01-10', '2027-02-10', '2027-03-10'), **more):
        data, first, _, trainee, rule = _continuity_data(
            h, rotations=[{'rotation_type_id': _uid('rot-type', 'continuing'), 'starts_on': '2027-01-01', 'ends_on': '2027-04-01'}],
            shift_days=['2027-01-10', '2027-02-10', '2027-03-10'], severity=severity, pre_pairs=dict.fromkeys(paired, _uid('sup', 1)), **more)
        for shift in data['shifts']:
            for row in shift['participants']:
                if row['person_id'] == trainee:
                    row['participation'] = 'staff'
        data['policies'][0]['definition']['scope'] = {'person_id': trainee}
        rank, other = h.seed['trainee_category'], _uid('other rank')  # the other rank keeps them in the department
        data['categories'][other] = {**data['categories'][rank], 'id': other, 'name': 'Synthetic other rank'}
        data['memberships'] += [{**row, 'id': _uid('other', row['id']), 'category_id': other}
                                for row in data['memberships'] if row['person_id'] == trainee]
        made, today = ({**data['categories'], rank: {**data['categories'][rank], 'ends_on': end}} for end in (before, ends_on))
        # An old draft keeps the ranks it was made with and holds today's beside them; a new one has today's twice.
        data.update({'_duty_categories': today, 'categories': made if draft else today})
        return data, rule
    return build


def missed(data, rule):
    from packages.domain.validation import evaluate
    return [row['detail'] for row in evaluate(data)['findings'] if row['rule_id'] == rule]


@pytest.mark.parametrize('before,today,holds', [
    pytest.param(None, None, True, id='the rank stands'), pytest.param(None, '2027-03-01', False, id='the rank ended before the third duty'),
    pytest.param(None, '2020-02-01', False, id='the rank ended long ago'), pytest.param('2020-02-01', None, True, id='the rank was given after the draft')])
def test_continuity_has_only_a_minimum_and_counts_the_pairings_of_todays_trainees(pairings, before, today, holds):
    assert {name for name in SupervisionContinuity.model_fields if name.startswith(('min', 'max'))} == {'minimum_pairings'}
    old, new = (missed(*pairings(today, before=before, draft=draft)) for draft in (True, False))
    assert old == new and (not old) == holds


@pytest.mark.parametrize('wide,bound', [('mandatory', True), ('high', False)])
def test_continuity_with_a_blank_strength_reads_the_strength_it_comes_out_with(pairings, wide, bound):
    """The trainee's own line leaves its strength blank and takes the department line's: a must counts today's trainees."""
    def rule(data):
        [policy] = data['policies']
        settings = {key: value for key, value in policy['definition']['rule'].items() if key not in ('kind', 'minimum_pairings')}
        lines = [{'id': f'00000000-0000-4000-8000-00000000000{n}', 'numbers': {'min': {'value': 1, 'level': level}}, **who}
                 for n, (level, who) in enumerate([(wide, {}), (None, {'who': named('person_ids', policy['definition']['scope']['person_id'])})])]
        policy['definition'] = {'severity': 'mandatory', 'strength': 'medium', 'scope': {}, 'rule': {
            'kind': 'catalogue', 'id': 'supervision_continuity', 'catalogue_version': 2, 'settings': {'supervision_continuity': settings}, 'lines': lines}}
        return data
    found = {}
    for draft in (True, False):
        data, ident = pairings('2027-02-01', draft=draft)
        found[draft] = [(row['rule_severity'], row['missing_windows']) for row in missed(rule(data), ident)]
    assert found[False], found
    assert (found[True] == found[False]) == bound, found


def solved(data):
    return generate(data, 10, workers=1, deterministic=True)


MARCH = {'paired': ('2027-01-10', '2027-02-10'), 'workspace_start': '2027-03-01', 'focus_from': '2027-03-01'}


@pytest.mark.parametrize('before,today,feasible', [(None, None, True), (None, '2027-02-01', False), ('2027-02-01', None, True)])
def test_auto_schedule_counts_earlier_pairings_of_todays_trainees(pairings, before, today, feasible):
    """January and February are done, March is open. February counts only if the person is a trainee then by today's ranks."""
    for draft in (True, False):
        data, _ = pairings(today, before=before, draft=draft, **MARCH)
        assert (solved(data)['status'] == 'candidate_feasible') == feasible, draft


def test_what_auto_schedule_pairs_counts_in_an_old_and_a_new_draft(pairings):
    """The rank ends in March. The draft still knows it, so its new duty says "trainee" in so many words, which counts anywhere."""
    from .scheduler_departments import apply
    data, rule = pairings('2027-03-01', **MARCH)
    result = solved(data)
    assert result['status'] == 'candidate_feasible'
    made = apply(data, result)
    assert not missed(made, rule) and not missed({**made, 'categories': made['_duty_categories']}, rule)


def test_advice_on_continuity_keeps_the_ranks_of_the_draft(pairings):
    assert not missed(*pairings('2027-03-01', severity='advisory'))


def test_a_trainee_by_either_list_still_needs_a_supervisor(pairings):
    """The safety side is as strict as before: the rank ended today, the draft still knows it, and nobody supervises."""
    from packages.domain.validation import evaluate
    data, _ = pairings('2020-02-01')
    for shift in data['shifts']:
        for row in shift['participants']:
            row.pop('supervisor_person_id', None)
    assert 'SUPERVISION_PAIRING' in {row['code'] for row in evaluate(data)['findings']}
