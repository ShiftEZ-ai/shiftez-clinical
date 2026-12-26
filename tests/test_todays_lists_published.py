"""A rota made on older lists is published: it answers with the lists its mandatory limits were checked on (#4592).

Today's lists let go of a limit after the draft was made, so the draft is clean and goes out. Whoever reads the
published rota afterwards must hear the same: nothing. The lists are kept with the publication, as they were then.
"""
import copy
from datetime import date
import json

import pytest

from apps.api import models as m
from apps.api.db import transaction
from packages.domain.validation import evaluate, finding_observations
from .test_todays_lists import add_entry, room, rule_for, step, stored_blank
from .test_todays_lists_history import SEASON, SHARE, draft, named

both = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
# Tags on people are not here: a draft always read their members of today, and a published rota reads them in its own way.
GROUPS = {'place tag': ('locations', 'location_ids'), 'duty type tag': ('assignment_types', 'assignment_type_ids'), 'programme tag': ('programmes', 'programme_ids')}
LISTS = ('rank', 'skill', 'programme', 'cohort', 'rotation type', 'clinic tag', 'area', 'date set', *GROUPS)
KIND = {'rank': 'categories', 'skill': 'capabilities', 'programme': 'programmes', 'cohort': 'cohorts', 'rotation type': 'rotation_types'}
DAYS = ('2026-10-05', '2026-10-06', '2026-10-09')
LIMITS = {
    'duties': {'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, 'hours': {'kind': 'max_hours', 'hours': 5, 'window': 'week'},
    'days in a row': {'kind': 'max_consecutive_days', 'maximum': 1}, 'quota': {**SEASON, 'comparison': 'maximum', 'amount': 1},
    'share': SHARE}


def list_entry(h, about):
    """The scope that names a new entry covering every duty, and the edits that take it away and bring it back."""
    if about == 'date set':
        def value(last):
            return {'name': 'Synthetic season', 'entries': [{'name': 'Synthetic days', 'first_day': '2026-09-01', 'last_day': last}]}
        row = h.configure('date_sets', value('2026-10-31'))['record']

        def dated(last):
            now = catalogue(h, 'date_sets', row['id'])
            h.configure('date_sets', value(last), now['id'], now['revision'])
        return {'conditions': named('date_set_ids', row['id'])}, lambda: dated('2026-09-02'), lambda: dated('2026-10-31')
    if about in GROUPS:
        kind, field = GROUPS[about]
        member = {'locations': lambda: h.seed['locations'][0], 'assignment_types': lambda: h.seed['type'],
                  'programmes': lambda: add_entry(h, 'programme')['conditions']['conditions'][0]['values'][0]}[kind]()
        tag = h.configure('tags', {'name': f'group-{kind}'[:24], 'labels': [kind]})['record']['id']

        def held(change):
            now = catalogue(h, 'tags', tag)
            h.command('admin', 'tag.members', {change: [{'kind': kind, 'id': member}], 'reason': 'Synthetic'}, tag, now['revision'])
        held('add')
        return {'conditions': named(field, tag)}, lambda: held('remove'), lambda: held('add')
    scope = add_entry(h, 'area around the room' if about == 'area' else about)
    [ident] = scope['conditions']['conditions'][0]['values']
    if about == 'area':
        def place(parent):
            now = room(h)
            fields = ('name', 'location_type_id', 'calendar_id', 'capacity', 'short_code', 'starts_on', 'ends_on')
            h.configure('locations', {**{key: now[key] for key in fields if key in now}, 'parent_id': parent}, now['id'], now['revision'])
        return scope, lambda: place(None), lambda: place(ident)
    if about == 'clinic tag':
        def members(change):
            now = catalogue(h, 'tags', ident)
            h.command('admin', 'tag.members', {change: [{'kind': 'services', 'id': h.seed['services'][0]}], 'reason': 'Synthetic'}, ident, now['revision'])
        return scope, lambda: members('remove'), lambda: members('add')

    def ends(day):
        from packages.contracts.schemas import CATALOGUE_SCHEMAS
        now = catalogue(h, KIND[about], ident)
        h.configure(KIND[about], {**{key: now[key] for key in CATALOGUE_SCHEMAS[KIND[about]].model_fields if key in now}, 'ends_on': day},
                    ident, now['revision'])
    return scope, lambda: ends('2026-10-02'), lambda: ends('2027-01-01')


def catalogue(h, kind, ident):
    return next(row for row in h.get('admin', f'/api/catalogues?include={kind}')[kind] if row['id'] == ident)


def errors(check, rules):
    return sorted((row['code'], row['rule_id']) for row in finding_observations(check) if row['severity'] == 'error' and row.get('rule_id') in rules)


def publish(h, made):
    assert [step(h, made, 'submit'), step(h, made, 'approve', 'approver'), step(h, made, 'publish')] == ['accepted'] * 3
    return h.detail(made)['workspace']


def publication(h, made):
    with transaction(h.app.state.engine) as db:
        row = db.query(m.Publication).filter_by(workspace_id=made['id']).one()
        return row.id, copy.deepcopy(row.snapshot)


def read_everywhere(h, made, rules):
    """What each reader of a published rota says about these rules."""
    from apps.api.snapshots import domain_snapshot
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, made['id'])
        again, operational = (evaluate(domain_snapshot(db, row, operational=flag)) for flag in (False, True))
    report = h.client('coordinator').get(f"/api/workspaces/{made['id']}/quotas?format=json")
    quotas = report.json()['rows'] if report.status_code == 200 else []
    coverage = h.get('coordinator', f'/api/publications/{publication(h, made)[0]}/coverage')['evaluation']
    return {'stored check': errors(made['validation'], rules), 'check again': errors(again, rules), 'operational check': errors(operational, rules),
            'coverage page': errors(coverage, rules), **musts(h, made, rules),
            'quotas page': sorted({row['policy_id'] for row in quotas if row['policy_id'] in rules and row['status'].startswith('above')})}


def musts(h, made, rules):
    """The rules that the Fix list and the summary name in what must be fixed. A cause carries its rules inside, not on top."""
    lists = {'fix list': h.get('coordinator', f"/api/workspaces/{made['id']}/fix-list")['causes'],
             'summary': h.get('coordinator', f"/api/workspaces/{made['id']}/summary")['fix_list']['causes']}
    return {name: sorted(rule for rule in rules if any(cause['level'] == 'must' and rule in json.dumps(cause) for cause in causes))
            for name, causes in lists.items()}


NOTHING = dict.fromkeys(('stored check', 'check again', 'operational check', 'coverage page', 'fix list', 'summary', 'quotas page'), [])


@pytest.mark.parametrize('made_on', ['older lists', "today's lists"])
@pytest.mark.parametrize('about,limits', [*((about, 'every limit') for about in LISTS),
                                          *((about, 'a blank strength') for about in ('rank', 'clinic tag', 'date set'))])
def test_a_published_rota_answers_with_the_lists_it_was_checked_on(h, about, limits, made_on):
    scope, leave, join = list_entry(h, about)
    everything = named('assignment_type_ids', h.seed['type'])
    rules = ({stored_blank(h, scope)['id']} if limits == 'a blank strength' else
             {rule_for(h, {**rule, 'within': everything} if rule is SHARE else rule, scope)['id'] for rule in LIMITS.values()})
    if made_on == 'older lists':
        made = draft(h, 'Synthetic rota', DAYS)
        assert {rule for _, rule in errors(h.lifecycle(made, 'validate')['validation'], rules)} == rules
        assert musts(h, made, rules) == {'fix list': sorted(rules), 'summary': sorted(rules)}  # these two readers do see a breach
        leave()
    else:
        leave()
        made = draft(h, 'Synthetic rota', DAYS)
    made = publish(h, made)
    assert read_everywhere(h, made, rules) == NOTHING
    ident, snapshot = publication(h, made)
    assert ('checked_lists' in snapshot['fairness_qualification']) == (made_on == 'older lists')
    # A follow-up change is a draft of its own: it reads today's lists and keeps nothing of the earlier publication.
    change = h.workspace('Synthetic change', '2026-10-04', '2026-10-18', base=ident)
    assert not errors(h.lifecycle(h.detail(change)['workspace'], 'validate')['validation'], rules)
    # The entry comes back after the publication: that is for later rotas.
    join()
    after = read_everywhere(h, made, rules)
    if about == 'area':  # a published rota follows its booked rooms into other areas, whenever its draft was made (#4843)
        assert {name for name, found in after.items() if found} == NOTHING.keys() - {'stored check'}, after
    else:
        assert {**after, 'operational check': [], 'coverage page': []} == NOTHING  # these two read today's ranks and skills
    assert publication(h, made)[1] == snapshot


def test_a_limit_that_todays_lists_put_on_somebody_still_holds_after_publishing(h):
    """The mirror: the draft did not know the person as one of the rank, today's list does, and one duty is allowed."""
    scope, leave, join = list_entry(h, 'rank')
    quota = rule_for(h, LIMITS['quota'], scope)['id']
    rules = {rule_for(h, LIMITS['duties'], scope)['id']}
    leave()
    made = draft(h, 'Synthetic rota', DAYS[:1])
    refused = draft(h, 'Synthetic refused', DAYS)
    join()
    assert 'MAX_DUTIES' in step(h, refused, 'submit')
    made = publish(h, made)
    report = h.client('coordinator').get(f"/api/workspaces/{made['id']}/quotas?format=json").json()
    assert [(row['person_id'], row['actual'], row['amount']) for row in report['rows'] if row['policy_id'] == quota] == [(h.seed['people'][0], 1, 1)]
    data = h.snapshot(made)
    first = data['shifts'][0]
    for day in ('06', '07'):  # what a later replacement on the published rota would add
        extra = copy.deepcopy(first)
        extra.update(id=f'{first["id"][:-2]}{day}', start=f'2026-10-{day}T08:00:00+02:00', end=f'2026-10-{day}T12:00:00+02:00')
        extra['participants'] = [{**row, 'id': f'{row["id"][:-2]}{day}', 'start': extra['start'], 'end': extra['end']} for row in extra['participants']]
        data['shifts'].append(extra)
        data['focus_ids'].append(extra['id'])
    data.pop('fingerprint', None)
    assert errors(evaluate(dict(data)), rules)


def every_row_that_names(h, text):
    """The tables whose rows contain this text, in any column."""
    from sqlalchemy import Text, cast, or_, select
    with transaction(h.app.state.engine) as db:
        return {table.name for table in m.Base.metadata.sorted_tables
                if db.execute(select(1).select_from(table).where(or_(*(cast(column, Text).contains(text) for column in table.columns))).limit(1)).first()}


@both
def test_the_kept_lists_stay_private_and_with_their_publication(h):
    scope, leave, _ = list_entry(h, 'rank')
    [rank] = scope['conditions']['conditions'][0]['values']
    rule_for(h, LIMITS['duties'], scope)
    made = draft(h, 'Synthetic rota', DAYS)
    leave()
    made = publish(h, made)
    ident, snapshot = publication(h, made)
    kept = snapshot['fairness_qualification']['checked_lists']
    assert kept['lists'].keys() == {'categories'} and rank in kept['moved']['categories']
    # Dates, places in the tree and members by id: no person's row, no name of a person.
    names = {row['display_name'] for row in h.get('admin', '/api/catalogues?include=people')['people']}
    assert not [name for name in names if name in str(kept)]
    change = h.workspace('Synthetic change', '2026-10-04', '2026-10-18', base=ident)
    # Nothing else in the database holds them: no event, audit row, job, stored answer, or the follow-up change.
    assert every_row_that_names(h, 'checked_lists') == {'publications'}
    asked = 0
    for route in h.app.routes:
        path = getattr(route, 'path', '')
        if 'GET' not in (getattr(route, 'methods', None) or ()) or not path.startswith('/api/'):
            continue
        path = path.replace('{publication_id}', ident).replace('{workspace_id}', made['id'])
        if '{' in path or path.startswith('/api/events'):  # a stream; its rows are read above
            continue
        for role in ('admin', 'coordinator', 'approver', 'auditor', 'staff'):
            reply = h.client(role).get(path)
            asked += reply.status_code == 200
            assert 'checked_lists' not in reply.text, (role, path)
    assert asked > 100
    change = publish(h, h.detail(change)['workspace'])
    assert 'checked_lists' not in publication(h, change)[1]['fairness_qualification']


# Where a stored publication and its check name people beside the duties: the rows and reports it has always had.
NAMING = {'snapshot/fairness_qualification/' + rows for rows in ('memberships', 'grants', 'eligibilities', 'rotations', 'programme_memberships', 'cover')} | {
    'snapshot/quota_report/rows', 'validation/quota_report/rows', 'validation/goals/people', 'validation/goals/pairs',
    'validation/fix_list_context/people', 'validation/fix_list_context/sources'}


def naming(value, idents, at=()):
    """The places in a stored value that hold one of these ids, three steps deep."""
    if isinstance(value, dict):
        for key, child in value.items():
            if key in idents:
                yield '/'.join(at[:3])
            yield from naming(child, idents, (*at, key))
    elif isinstance(value, list):
        for child in value:
            yield from naming(child, idents, at)
    elif isinstance(value, str) and any(ident in value for ident in idents):
        yield '/'.join(at[:3])


@both
@pytest.mark.parametrize('made_on', ['older lists', "today's lists"])
@pytest.mark.parametrize('moves', ['clinic tag', 'area', 'skill', 'rank', 'pool'])
def test_the_kept_lists_hold_entries_and_no_people(h, moves, made_on):
    """A limit for a tag of people names them as the draft held them, whenever it was made."""
    from .test_duty_type_reads_today import rota, setting
    on_the_rota, elsewhere = h.seed['people'][:2]
    group = h.configure('tags', {'name': 'synthetic-group', 'labels': ['people']})['record']
    h.command('admin', 'tag.members', {'add': [{'kind': 'people', 'id': person} for person in (on_the_rota, elsewhere)], 'reason': 'Synthetic'},
              group['id'], group['revision'])
    quota = rule_for(h, {**SEASON, 'comparison': 'maximum', 'amount': 9}, {'conditions': named('person_ids', group['id'])})['id']
    if moves == 'pool':
        duty, away, back = setting(h, 'resources.resource_pool_id')
        away()
        make, move = (lambda: rota(h, 'Synthetic rota', duty)), back
    else:
        scope, move, _ = list_entry(h, moves)
        rule_for(h, LIMITS['duties'], scope)
        make = lambda: draft(h, 'Synthetic rota', DAYS)
    made = make() if made_on == 'older lists' else None
    move()
    made = publish(h, made or make())
    snapshot = publication(h, made)[1]
    assert ('checked_lists' in snapshot['fairness_qualification']) == (made_on == 'older lists')
    with transaction(h.app.state.engine) as db:
        row = db.query(m.Publication).filter_by(workspace_id=made['id']).one()
        stored = json.loads(json.dumps({'snapshot': row.snapshot, 'validation': row.validation}, default=str))
        others = {ident for ident, in db.query(m.Person.id)} - {p['person_id'] for shift in snapshot['shifts'] for p in shift['participants']}
    assert elsewhere in others and set(naming(stored, others)) <= NAMING
    rows = h.client('coordinator').get(f"/api/workspaces/{made['id']}/quotas?format=json").json()['rows']
    assert {row['person_id'] for row in rows if row['policy_id'] == quota} == {on_the_rota, elsewhere}


@both
def test_a_list_that_changes_between_approval_and_publishing_is_checked_first(h):
    """The kept lists are the ones the publish check read; a change in between stops the publishing."""
    scope, leave, join = list_entry(h, 'rank')
    rules = {rule_for(h, LIMITS['duties'], scope)['id']}
    made = draft(h, 'Synthetic rota', DAYS)
    leave()
    assert [step(h, made, 'submit'), step(h, made, 'approve', 'approver')] == ['accepted'] * 2
    join()
    assert 'MAX_DUTIES' in step(h, made, 'publish')
    leave()
    made = publish(h, made) if step(h, made, 'reopen') == 'accepted' else None
    [rank] = scope['conditions']['conditions'][0]['values']
    kept = publication(h, made)[1]['fairness_qualification']['checked_lists']
    assert kept['lists']['categories'][rank]['ends_on'] == '2026-10-02' and read_everywhere(h, made, rules) == NOTHING


def test_an_older_build_ignores_the_kept_lists_and_changes_nothing(h, monkeypatch):
    from apps.api import publication_rules
    scope, leave, _ = list_entry(h, 'rank')
    rules = {rule_for(h, LIMITS['duties'], scope)['id']}
    made = draft(h, 'Synthetic rota', DAYS)
    leave()
    made = publish(h, made)
    before = publication(h, made)
    with monkeypatch.context() as older:
        older.setattr(publication_rules, 'bind_checked_lists', lambda *args, **more: None)
        older.setattr(publication_rules, 'SUPPORTED', 'an older build')  # it names what it can read in every answer it keeps
        there = read_everywhere(h, made, rules)
        assert there['check again'] and there['fix list']
    assert publication(h, made) == before
    assert read_everywhere(h, made, rules) == NOTHING


@pytest.mark.parametrize('engine', ['cp_sat', 'legacy'])
@pytest.mark.parametrize('room_', ['left the area', 'entered the area'])
def test_the_next_rota_counts_a_share_with_the_places_the_earlier_one_was_checked_on(h, room_, engine):
    """The room moved before the rota went out, so its duties count where it was then, whenever their draft was made."""
    from functools import partial
    from apps.worker.main import process_one
    from packages.domain.cp_sat import generate
    from .test_template_scheduler_audit import use_cp_sat
    if engine == 'cp_sat':
        use_cp_sat(h)
    scope, leave, join = list_entry(h, 'area')
    person, *others = h.seed['people']
    rule = rule_for(h, {**SHARE, 'within': scope['conditions']}, {})['id']
    if room_ == 'entered the area':
        leave()
    made = draft(h, 'Synthetic rota', DAYS)
    if room_ == 'left the area':
        leave()
        publish(h, made)
    else:
        h.command('approver', 'policy.retire', {'reason': 'The rota goes out before the cap'}, rule, catalogue(h, 'policies', rule)['revision'])
        join()
        publish(h, made)
        rule = rule_for(h, {**SHARE, 'within': scope['conditions']}, {})['id']
    duty = ('2026-10-19T08:00:00+02:00', '2026-10-19T12:00:00+02:00')
    by_hand = h.shift(h.workspace('Synthetic next rota', '2026-10-18', '2026-11-01'), *duty, people=[person])['workspace']
    assert bool(errors(h.lifecycle(by_hand, 'validate')['validation'], {rule})) == (room_ == 'entered the area')
    for other in others:
        h.command('coordinator', 'availability.record', {'person_id': other, 'kind': 'recorded_leave', 'private_reason': 'Synthetic leave',
                                                         'start': '2026-10-18T00:00:00+02:00', 'end': '2026-11-01T00:00:00+02:00'})
    planned = h.shift(h.workspace('Synthetic planned', '2026-10-18', '2026-11-01'), *duty, people=[])['workspace']
    planned = h.detail(planned)['workspace']
    job = h.command('coordinator', 'job.create', {'workspace_id': planned['id'], 'kind': 'generation',
                    'generation_options': {'mode': 'fill_gaps'}}, revision=planned['revision'])['job']
    options = {'scheduler': partial(generate, time_budget_seconds=5)} if engine == 'cp_sat' else {}
    assert process_one(h.app.state.engine, settings=h.settings, **options)
    job = h.get('coordinator', '/api/jobs/' + job['id'])['job']
    assert bool((job.get('result') or {}).get('additions')) == (room_ == 'left the area'), job.get('error_code')


def test_undoing_a_new_entry_is_not_stopped_by_a_list_that_a_publication_kept(h):
    from apps.api.services.catalogue import _publication_reference_strings
    _, leave, _ = list_entry(h, 'rank')
    made = draft(h, 'Synthetic rota', DAYS)
    unused = h.configure('categories', {'name': 'Synthetic unused rank', 'starts_on': '2020-01-01'})['record']['id']
    leave()
    snapshot = publication(h, publish(h, made))[1]
    assert unused in str(snapshot['fairness_qualification']['checked_lists'])
    assert unused not in _publication_reference_strings(snapshot)


def test_no_file_made_from_the_publication_holds_the_kept_lists(h):
    """A rank nobody has, with a name of its own, is in the kept lists and nowhere else in the publication."""
    from io import BytesIO
    from zipfile import ZipFile, is_zipfile
    from packages.contracts.schemas import SCHEDULE_EXPORT_PATH
    from .test_schedule_export import published_source
    _, leave, _ = list_entry(h, 'rank')
    marked = h.configure('categories', {'name': 'Synthetic marked rank 7Q', 'short_code': '7Q', 'starts_on': '2020-01-01'})['record']
    made = draft(h, 'Synthetic rota', DAYS)
    leave()
    ident, snapshot = publication(h, publish(h, made))
    signs = ('marked rank 7Q', marked['id'], 'checked_lists')
    assert all(sign in str(snapshot['fairness_qualification']) for sign in signs)
    source = published_source(h, ident)
    asked = [('POST', SCHEDULE_EXPORT_PATH, {'source': source, 'format': 'csv', 'grouping': grouping, 'include_findings': True}) for grouping in ('day', 'person')]
    asked.append(('POST', SCHEDULE_EXPORT_PATH, {'source': source, 'format': 'xlsx', 'include_findings': True}))
    asked += [('GET', f'/api/reports/{ident}?format={kind}', None) for kind in ('json', 'csv', 'quotas', 'assignments', 'ics', 'print')]
    files = 0
    for method, path, body in asked:
        for role in ('coordinator', 'approver', 'staff'):
            reply = h.client(role).request(method, path, json=body)
            parts = [reply.content]
            if is_zipfile(BytesIO(reply.content)):
                with ZipFile(BytesIO(reply.content)) as book:
                    parts = [book.read(name) for name in book.namelist()]
            files += reply.status_code == 200
            for sign in signs:
                assert not any(sign.encode() in part for part in parts), (role, path, sign)
    assert files >= 12, files


def test_a_follow_up_published_by_an_older_build_and_the_earlier_publication_each_answer_as_they_should(h, monkeypatch):
    """Back to v0.1.4, a follow-up change made and published there, and forward again."""
    from apps.api import publication_rules, workspace_baselines
    from packages.domain import supervision_continuity
    from .test_blank_strength_stored import numbered
    scope, leave, join = list_entry(h, 'rank')
    rules = {rule_for(h, LIMITS['duties'], scope)['id']}
    made = draft(h, 'Synthetic rota', DAYS)
    leave()
    made = publish(h, made)
    ident, snapshot = publication(h, made)
    with numbered(monkeypatch, 'manual-core-77', 'cp-sat-77', 'bounded-greedy-55') as older:
        older.setattr(workspace_baselines, 'bind_todays_lists', lambda data, lists: None)
        older.setattr(supervision_continuity, '_trainee_ranks', lambda data, policy: data)
        older.setattr(publication_rules, 'moved_lists', lambda *args: None)
        older.setattr(publication_rules, 'bind_checked_lists', lambda *args, **more: None)
        change = h.workspace('Synthetic follow-up', '2026-10-04', '2026-10-18', base=ident)
        change = publish(h, h.detail(change)['workspace'])
        there = read_everywhere(h, change, rules)
    later, kept = publication(h, change)
    assert 'checked_lists' not in kept['fairness_qualification']
    # The earlier publication still has its lists; the later one was made on today's and needs none.
    assert publication(h, made) == (ident, snapshot)
    assert read_everywhere(h, change, rules) == there == NOTHING
    assert read_everywhere(h, h.detail(made)['workspace'], rules) == NOTHING
    # A third one on this build, from the older build's publication, is checked on today's lists as ever.
    third = h.workspace('Synthetic third', '2026-10-04', '2026-10-18', base=later)
    join()
    third = h.shift(h.detail(third)['workspace'], '2026-10-07T08:00:00+02:00', '2026-10-07T12:00:00+02:00')['workspace']
    assert 'MAX_DUTIES' in step(h, third, 'submit')  # one duty more: an unchanged follow-up is never stopped by what is already out
    leave()
    third = publish(h, third)
    assert publication(h, third)[1]['fairness_qualification'].get('checked_lists') is None
    assert read_everywhere(h, third, rules) == NOTHING


def taken_over(h, ident, way):
    """The first person takes one duty more from the second on the published rota: by a swap, or as a replacement."""
    from datetime import timedelta
    from .governance_support import identity
    person, other = h.seed['people'][:2]
    duty = next(row for row in h.get('coordinator', f'/api/publications/{ident}')['snapshot']['shifts'] if row['participants'][0]['person_id'] == other)
    seat = duty['participants'][0]['id']

    def said(reply):
        if 'error' not in reply:
            return 'accepted'
        found = (reply['error'].get('details') or {}).get('findings', [])  # a swap's refusal gives its reasons without a severity
        return sorted({row['code'] for row in found if row.get('severity', 'error') == 'error'}) or reply['error']['code']
    if way == 'replacement':
        reply = h.command('coordinator', 'publication.change', {'kind': 'replace', 'shift_id': duty['id'], 'assignment_id': seat, 'person_id': person,
                                                                'reason': 'Synthetic'}, ident, status=(200, 409, 422))
        if 'error' in reply:
            return said(reply)
        pending = h.get('coordinator', f'/api/publications/{ident}/pending-changes')['workspace']
        return said(h.command('coordinator', 'publication.changes.submit', {'reason': 'Synthetic'}, ident, pending['revision'], status=(200, 409, 422)))
    identity(h, 'staff_two', ['staff'], other)
    offer = h.command('staff_two', 'swap.offer', {'publication_id': ident, 'assignment_id': seat, 'recipient_person_id': person, 'kind': 'give',
                                                  'reason': 'Synthetic', 'expires_at': (m.now() + timedelta(days=1)).isoformat()}, status=(200, 409, 422))
    if 'error' in offer:
        return said(offer)
    return said(h.command('staff', 'swap.accept', {'reason': 'Synthetic'}, offer['swap']['id'], offer['swap']['revision'], status=(200, 409, 422)))


@pytest.mark.parametrize('todays_lists', ['let go', 'bind'])
@pytest.mark.parametrize('way', ['swap', 'replacement'])
@pytest.mark.parametrize('about,made_on', [*((about, 'older lists') for about in ('rank', 'date set', 'area')), ('rank', "today's lists")])
def test_a_swap_or_replacement_on_the_published_rota_reads_todays_lists(h, about, made_on, way, todays_lists):
    """Three duties and one more, at most three a week: accepted where today's lists let go, refused for that limit where they bind."""
    scope, leave, join = list_entry(h, about)
    rule_for(h, {'kind': 'max_duties', 'maximum': 3, 'window': 'week'}, scope)

    def rota():
        made = draft(h, 'Synthetic rota', ('2026-10-05', '2026-10-06', '2026-10-08'))
        return h.shift(made, '2026-10-09T13:00:00+02:00', '2026-10-09T17:00:00+02:00', people=[h.seed['people'][1]])['workspace']
    made = rota() if made_on == 'older lists' else None
    leave()
    ident = publication(h, publish(h, made or rota()))[0]
    if todays_lists == 'bind':
        join()
    assert taken_over(h, ident, way) == ('accepted' if todays_lists == 'let go' else ['MAX_DUTIES'])


@pytest.mark.parametrize('made_on', ['older lists', "today's lists"])
def test_print_score_and_the_impact_of_a_rule_say_nothing_of_a_limit_that_was_let_go(h, made_on):
    scope, leave, _ = list_entry(h, 'date set')
    rules = {rule_for(h, LIMITS['duties'], scope)['id']}
    made = draft(h, 'Synthetic rota', DAYS) if made_on == 'older lists' else None
    leave()
    made = publish(h, made or draft(h, 'Synthetic rota', DAYS))
    ident = publication(h, made)[0]
    for layout in ('day', 'week', 'month'):
        page = h.client('coordinator').get(f'/api/reports/{ident}?format=print&layout={layout}&on=2026-10-05')
        assert page.status_code == 200 and 'Synthetic limit' not in page.text
    review = h.get('coordinator', f"/api/workspaces/{made['id']}/score-review")
    assert review['score']['publishable'] and not review['score']['blocking_count']
    assert not [row for row in review['lines'] if row['rule_id'] in rules]
    # What a new rule would do is only asked of rotas still being planned.
    proposal = h.command('coordinator', 'policy.create', {
        'name': 'Synthetic proposal', 'owner': 'Test policy owner', 'source': 'Constructed fixture', 'starts_on': '2020-01-01',
        'definition': {'rule': LIMITS['days in a row'], 'scope': scope, 'severity': 'mandatory'}})['record']
    assert h.get('approver', f"/api/policies/{proposal['id']}/impact")['impact'] == []


def test_a_neighbouring_rota_counts_a_published_duty_in_the_old_and_the_new_area(h):
    """Known limit: only ever too strict. The room left the area; the area's places stay taken by the published duty."""
    scope, leave, _ = list_entry(h, 'area')
    [area] = scope['conditions']['conditions'][0]['values']
    made = draft(h, 'Synthetic rota', DAYS)
    leave()
    publish(h, made)
    duties = {row['id'] for row in h.detail(made)['shifts']}
    beside = h.shift(h.workspace('Synthetic beside', '2026-10-18', '2026-11-01'), '2026-10-18T08:00:00+02:00', '2026-10-18T12:00:00+02:00',
                     people=[h.seed['people'][1]])['workspace']
    held = h.snapshot(beside)['place_capacity']['duties']
    assert duties & held.keys() and all(area in held[ident]['resources'] for ident in duties & held.keys())


@pytest.mark.parametrize('own_list', ['stays as it is', 'changes too'])
def test_a_publication_keeps_the_lists_it_needs(h, own_list):
    """Lists that no rule of the rota needs change between the draft and Publish; none of them is kept."""
    from .governance_support import other_department_person
    person = other_department_person(h)
    names = ('Synthetic elsewhere group', 'Synthetic elsewhere days', 'Synthetic elsewhere rank')
    with transaction(h.app.state.engine, write=True) as db:
        department = db.query(m.Membership).filter_by(person_id=person).one().department_id
        tag, dates = m.Tag(department_id=department, name=names[0], labels=['people']), m.DateSet(department_id=department, name=names[1], entries=[])
        db.add_all([tag, dates])
        db.flush()
        tag_id, dates_id = tag.id, dates.id
        rank = db.query(m.Category).filter_by(department_id=department).one()
        rank_id = rank.id
    scope, leave, _ = list_entry(h, 'rank')
    rules = {rule_for(h, LIMITS['duties'], scope)['id']}
    if own_list == 'stays as it is':
        leave()
    made = draft(h, 'Synthetic rota', DAYS)
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.TagMember(department_id=department, tag_id=tag_id, kind='people', member_id=person))
        db.get(m.DateSet, dates_id).entries = [{'name': 'Synthetic elsewhere day', 'first_day': '2026-10-05', 'last_day': '2026-10-09'}]
        db.get(m.Category, rank_id).ends_on = date(2026, 10, 2)
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    if own_list == 'changes too':
        leave()
    made = publish(h, made)
    with transaction(h.app.state.engine) as db:
        row = db.query(m.Publication).filter_by(workspace_id=made['id']).one()
        kept = row.snapshot['fairness_qualification'].get('checked_lists')
        stored = json.dumps([row.snapshot, row.validation, db.get(m.Workspace, made['id']).validation], default=str)
    others = (*names, 'Synthetic elsewhere day', tag_id, dates_id)
    assert not [text for text in others if text in stored] and not [text for text in (*others, rank_id, person) if text in json.dumps(kept)]
    assert (kept and set(kept['lists'])) == ({'categories'} if own_list == 'changes too' else None)
    assert read_everywhere(h, made, rules) == NOTHING


def test_which_rows_a_publication_keeps():
    """No list belongs to the whole organisation today. One that did would be kept, and count when it is read back."""
    from apps.api.publication_rules import bind_checked_lists, moved_lists
    row = lambda ident, department, **more: {'id': ident, 'department_id': department, 'name': ident, 'ends_on': None, 'active': True, **more}
    before = {'categories': {'ours': row('ours', 'us'), 'all': row('all', None), 'theirs': row('theirs', 'them'), 'gone': row('gone', 'us')},
              'tags': {'tag': row('tag', 'them', members={}), 'old': {'id': 'old', 'name': 'unknown owner', 'members': {}}}}
    today = {'categories': {'ours': row('ours', 'us', ends_on='2026-10-01'), 'all': row('all', None, ends_on='2026-10-01'),
                            'theirs': row('theirs', 'them', ends_on='2026-10-01')},
             'tags': {'tag': row('tag', 'them', members={'people': ['somebody']})}}
    changes = {'categories': {'ours', 'all', 'theirs', 'gone'}, 'tags': {'tag', 'old', 'unknown owner'}}
    kept = moved_lists((today, changes, (before['tags'], today['tags'])), before, 'us')
    assert kept['moved'] == {'categories': ['all', 'gone', 'ours']} and set(kept['lists']['categories']) == {'all', 'ours'}
    assert moved_lists((today, {'categories': {'theirs'}}, (before['tags'], today['tags'])), before, 'us') is None
    assert moved_lists(None, before, 'us') is None
    limit = {'id': 'rule', 'status': 'active', 'active': True, 'definition': {'severity': 'mandatory', 'rule': {'kind': 'max_duties', 'maximum': 1, 'window': 'week'},
             'scope': {'conditions': {'match': 'all', 'conditions': [{'field': 'category_ids', 'op': 'any', 'values': ['all']}]}}}}
    result = {'workspace': {'department_id': 'us'}, 'policies': [limit], 'people': {}, **before}
    bind_checked_lists(result, kept, operational=False)
    assert result['policies'][0]['_todays_lists'] is True
    read = result['_current_safety_scope_inputs']['categories']
    assert read['all']['ends_on'] == '2026-10-01' and read['theirs'] == before['categories']['theirs'] and 'gone' not in read
