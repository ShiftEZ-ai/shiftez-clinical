"""A mandatory limit needs a number: "no number" is an exception beside a number, and refused as all a rule says."""
from datetime import date, timedelta

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import independence, rule_numbers
from apps.api.services.duty_relative import department_notices
from packages.contracts.rule_catalogue import CATALOGUE_REGISTRIES
from packages.contracts.schemas import NO_NUMBER, NO_NUMBER_FIX, NO_NUMBER_RETURN
from packages.domain.rule_numbers import lines_limit_nothing, missing_from, notice
from .test_bulk import preview
from .test_home import identity
from .test_rule_catalogue_api import approve, entry, line, person, propose
from .test_rule_changes_before_publishing import approved, told
from .test_rule_family_consolidation import conflicts, consolidate, policy_row

REFUSED = f'{NO_NUMBER} {NO_NUMBER_FIX}'
WEEK = {'max_duties': {'window': 'week'}}
# The seven rules this was first seen with: entry, number, a value, settings of the line.
SEEN = {'workload_limit': ('max', 5, WEEK), 'days_in_a_row': ('max', 6, {}), 'weekends_in_a_row': ('max', 2, {}),
        'people_per_session': ('min', 1, {}), 'team_leads': ('min', 1, {}), 'supervision': ('max', 2, {}),
        'duties_per_week': ('max', 5, {})}
NUMBER = {'max': {'value': 2, 'level': 'mandatory'}}
NONE = {'max': {'value': None, 'level': 'mandatory'}}
RULE = 'weekends_in_a_row'


def number(key, value):
    return {key: {'value': value, 'level': 'mandatory'}}


def version(catalogue_id):
    return 1 if catalogue_id == 'duties_per_week' else 2


def offer(h, lines, current=None, status=200, catalogue_id=RULE, **more):
    reply = propose(h, catalogue_id, lines, status, current and current['revision'], policy_id=current and current['id'],
                    catalogue_version=version(catalogue_id), **more)
    return reply['record'] if status == 200 else reply['error']


def refused(error):
    assert (error['code'], error['message']) == ('RULE_NUMBER_MISSING', REFUSED)


@pytest.fixture
def before(monkeypatch):
    """Run a step as it ran before this check existed."""
    def run(step, *args, **more):
        with monkeypatch.context() as patch:
            patch.setattr(rule_numbers, '_refuse', lambda *args: None)
            return step(*args, **more)
    return run


@pytest.fixture
def stored(h, before):
    """A rule in force without a number."""
    return before(lambda: approve(h, offer(h, [line(numbers=NONE)])))


def in_force(h, catalogue_id=RULE):
    return entry(h, catalogue_id)['rule']


def today(h):
    return date.fromisoformat(h.get('coordinator', '/api/rules/catalogue?version=2')['day'])


# Which numbers are limits ------

LIMITS = [(v, ident, key) for v, entries in CATALOGUE_REGISTRIES.items() for ident, e in entries.items() for key in e['numbers']]
NEEDS_NONE = {'days_off_together', 'weekend_shape', 'shift_order', 'not_after', 'rest_after_series', 'together_apart', 'protected_time',
              'keep_off', 'allocation_order', 'preferences', 'overtime_offers', 'fair_share', 'duty_alternation', 'absence_closure'}


@pytest.mark.parametrize('v,ident,key', LIMITS)
def test_the_catalogue_says_which_numbers_are_limits(v, ident, key):
    """Red when a new entry with a mandatory number is added and does not take part."""
    def rule(value, level='mandatory', **more):
        return {'kind': 'catalogue', 'id': ident, 'catalogue_version': v, 'on': True, 'settings': {}, **more,
                'lines': [{'id': 'a', 'numbers': {key: {'value': value, 'level': level}}}]}
    advisory = key in ('target', 'apply') or (ident, key) == ('days_in_a_row', 'min')
    limit = ident not in NEEDS_NONE and not advisory
    assert (missing_from(rule(None)) == '') == limit
    assert missing_from(rule(3)) is None and missing_from(rule(None, on=False)) is None
    assert lines_limit_nothing(rule(None), '2026-10-05') == limit
    if limit:
        other = {'id': 'b', 'numbers': {key: {'value': 3, 'level': 'mandatory'}}}
        assert missing_from({**rule(None), 'lines': [*rule(None)['lines'], other]}) is None
        ending = {**rule(None), 'lines': [*rule(None)['lines'], {**other, 'ends_on': '2026-11-01'}]}
        assert missing_from(ending) == '2026-11-01'
        assert [lines_limit_nothing(ending, day) for day in ('2026-10-31', '2026-11-01')] == [False, True]


# Every way into force ------

@pytest.mark.parametrize('ident', SEEN)
def test_a_rule_with_none_as_its_only_number_is_refused_and_an_exception_is_not(h, ident):
    key, value, settings = SEEN[ident]
    only = line(numbers=number(key, None), settings=settings)
    refused(offer(h, [only], catalogue_id=ident, status=422))
    lines = [line(numbers=number(key, value), settings=settings), line(numbers=number(key, None), settings=settings, who=person(h.seed['people'][0]))]
    if ident == 'team_leads':
        lines[1] = line(numbers=number(key, None), where={'conditions': [{'field': 'assignment_type_ids', 'values': [h.seed['type']]}]})
    row = approve(h, offer(h, lines, catalogue_id=ident))
    assert row['definition']['rule']['lines'][1]['numbers'][key] == {'value': None, 'level': 'mandatory'}
    assert h.get('coordinator', '/api/rules/catalogue?version=2')['rule_notices'] == []
    refused(offer(h, lines[1:], row, 422, ident))


@pytest.mark.parametrize('change', ['none', 'removed', 'left_out', 'ended', 'no_line', 'switched_on'])
def test_a_change_that_takes_the_last_number_away_is_refused(h, change):
    first, exception = line(numbers=NUMBER), line(numbers=NONE, who=person(h.seed['people'][0]))
    row = approve(h, offer(h, [first, exception], on=change != 'switched_on'))
    if change == 'switched_on':  # a rule switched off may keep lines without a number, until it is switched on
        row = approve(h, offer(h, [exception], row, on=False))
    lines = {'none': [{**first, 'numbers': NONE}, exception], 'removed': [exception],
             'left_out': [{**first, 'numbers': {'max': {'level': 'mandatory'}}}, exception],
             'ended': [{**first, 'ends_on': today(h).isoformat()}, exception], 'no_line': [], 'switched_on': [exception]}[change]
    refused(offer(h, lines, row, 422, on=True))
    # Still possible: a number that ends later, and switching the rule off.
    later = {**first, 'ends_on': (today(h) + timedelta(days=30)).isoformat()}
    waiting = offer(h, [later, exception], row)
    h.command('approver', 'policy.decline', {'reason': 'Not needed'}, waiting['id'], waiting['revision'])
    offer(h, [exception], row, on=False)


def test_a_limit_with_past_dates_has_a_number_and_ending_the_last_one_takes_it_away(h):
    """A season that is over is no limit without a number: it can be written. Ending the only line in force is refused."""
    past, only = {'starts_on': '2026-09-01', 'ends_on': '2026-10-01'}, line(numbers=NUMBER)
    fact = h.command('coordinator', 'person.workload.propose', personal(h, NUMBER, **past))['fact']
    h.command('approver', 'person.workload.activate', {'reason': 'Review'}, fact['id'], fact['revision'])
    waiting = offer(h, [line(numbers=NUMBER, **past)])
    assert 'no_number' not in str(entry_v2(h)['proposed']['check']['warnings'])
    over = approve(h, waiting)
    row = approve(h, offer(h, [only], over))
    refused(offer(h, [{**only, 'ends_on': today(h).isoformat()}], row, 422))


def test_a_new_rule_may_start_without_a_line_and_says_so_before_it_is_approved(h):
    waiting = offer(h, [])
    assert {'kind': 'no_number', 'message': NO_NUMBER} in entry_v2(h)['proposed']['check']['warnings']
    row = approve(h, waiting)
    [said] = h.get('coordinator', '/api/rules/catalogue?version=2')['rule_notices']
    assert (said['rule_id'], said['effect'], said['message'], said['correction']) == (row['id'], 'no_number', NO_NUMBER, NO_NUMBER_FIX)
    row = approve(h, offer(h, [line(numbers=NUMBER)], row))
    assert h.get('coordinator', '/api/rules/catalogue?version=2')['rule_notices'] == []


def entry_v2(h, ident=RULE):
    return next(e for e in h.get('coordinator', '/api/rules/catalogue?version=2')['entries'] if e['id'] == ident)


@pytest.mark.parametrize('kind', ['policy.activate', 'policy.activate_many'])
def test_a_proposal_made_before_the_update_is_refused_at_the_approval(h, before, kind):
    """It can be declined, withdrawn, and proposed again with a number."""
    waiting = before(offer, h, [line(numbers=NONE)])
    assert {'kind': 'no_number', 'message': NO_NUMBER} in entry_v2(h)['proposed']['check']['warnings']
    if kind == 'policy.activate':
        reply = h.command('approver', kind, {'reason': 'Review'}, waiting['id'], waiting['revision'], status=422)
    else:
        reply = h.command('approver', kind, {'reason': 'Review', 'items': [{'policy_id': waiting['id'], 'expected_revision': waiting['revision']}]}, status=422)
    refused(reply['error'])
    assert in_force(h) is None
    role = 'approver' if kind == 'policy.activate' else 'coordinator'  # declined by another person, or withdrawn
    declined = h.command(role, 'policy.decline', {'reason': 'No number'}, waiting['id'], waiting['revision'])['record']
    refused(h.command('approver', 'policy.restore_proposal', {'reason': 'Undo'}, declined['id'], declined['revision'], status=422)['error'])
    assert approve(h, offer(h, [line(numbers=NUMBER)]))['status'] == 'active'


def test_beside_an_older_rule_each_refusal_says_its_own_reason(h, before):
    """#4260 lets a waiting version 2 rule start beside an older rule, and refuses a new one: one reason at a time."""
    waiting = before(offer, h, [line(numbers=number('min', None))], catalogue_id='duty_spacing')
    healthy = offer(h, [line(numbers=NUMBER)])
    h.policy({'kind': 'max_duties', 'maximum': 9, 'window': 'week'})
    refused(h.command('approver', 'policy.activate', {'reason': 'Review'}, waiting['id'], waiting['revision'], status=422)['error'])
    assert approve(h, healthy)['status'] == 'active'
    # A new one is told about the older rule first, with a number or without; its own missing number comes after that.
    for value in (None, 6):
        error = offer(h, [line(numbers=number('max', value))], catalogue_id='days_in_a_row', status=409)
        assert error['code'] == 'DEPARTMENT_CONVERSION_REQUIRED' and NO_NUMBER not in error['message']


def test_a_restore_that_brings_one_back_is_refused(h, stored):
    gone = h.command('approver', 'policy.retire', {'reason': 'It limits nothing'}, stored['id'], stored['revision'])['record']
    refused(h.client('approver').get(f"/api/policies/{gone['id']}/restoration").json()['error'])
    refused(h.command('approver', 'policy.restore', {'reason': 'Undo'}, gone['id'], gone['revision'], status=422)['error'])


def activate_in_bulk(h, waiting):
    reply = h.command('approver', 'bulk.apply', {'item_kind': 'policy.activate', 'reason': 'Independent review',
        'items': [{'target_id': waiting['id'], 'expected_revision': waiting['revision'], 'payload': {'reason': 'Independent review'}}]})
    return in_force(h, waiting['definition']['rule']['id']), reply['undo']


@pytest.mark.parametrize('empty', [False, True])
def test_the_version_before_does_not_come_back_without_a_number(h, before, empty):
    old = before(lambda: approve(h, offer(h, [] if empty else [line(numbers=NONE)])))
    new, undo = activate_in_bulk(h, offer(h, [line(numbers=NUMBER)], old))
    assert NO_NUMBER_RETURN in str(h.command('approver', **undo, status=422))
    assert in_force(h)['id'] == new['id']
    # A retire goes through. Its confirmation says before that nothing comes back, and why.
    plan = h.get('approver', f"/api/policies/{new['id']}/retirement")
    assert plan == {'brings_back': [], 'stays_retired': NO_NUMBER_RETURN}
    revision = new['revision']
    named = h.command('approver', 'policy.retire', {'reason': 'Not needed', 'brings_back': [{'id': old['id'], 'revision': old['revision'] + 1}]},
                      new['id'], revision, status=422)
    assert named['error']['message'] == NO_NUMBER_RETURN
    done = h.command('approver', 'policy.retire', {'reason': 'Not needed', 'brings_back': []}, new['id'], revision)
    assert done['restored_ids'] == [] and in_force(h) is None


def test_an_undo_to_a_version_with_a_number_still_works(h):
    old = approve(h, offer(h, [line(numbers=NUMBER)]))
    new = offer(h, [line(numbers={'max': {'value': 1, 'level': 'mandatory'}})], old)
    _, undo = activate_in_bulk(h, new)
    h.command('approver', **undo)
    assert in_force(h)['id'] == old['id']


def test_a_rule_whose_time_has_passed_is_over_not_without_a_number(h):
    """Its retirement can be undone, and nothing is said about it."""
    day = today(h)
    row = approve(h, offer(h, [line(numbers=NUMBER, ends_on=(day + timedelta(days=1)).isoformat())]))
    with transaction(h.app.state.engine, write=True) as db:
        kept = db.get(m.Policy, row['id'])
        rule = kept.definition['rule']
        kept.definition = {**kept.definition, 'rule': {**rule, 'lines': [{**rule['lines'][0], 'ends_on': day.isoformat()}]}}
    assert h.get('coordinator', '/api/rules/catalogue?version=2')['rule_notices'] == []
    gone = h.command('approver', 'policy.retire', {'reason': 'It has ended'}, row['id'], row['revision'])['record']
    assert h.command('approver', 'policy.restore', {'reason': 'Undo'}, gone['id'], gone['revision'])['record']['status'] == 'active'


# Bulk changes and personal limits ------

def bulk(h, body, status=200):
    return h.command('coordinator', 'bulk.apply', {'item_kind': 'rule.propose', 'reason': 'Change the numbers', **body}, status=status)


def test_a_bulk_change_cannot_take_the_last_number_away(h):
    first, exception = line(numbers=NUMBER), line(numbers=NUMBER, who=person(h.seed['people'][0]))
    row = approve(h, offer(h, [first, exception]))

    def none(*ids):
        body = {'item_kind': 'rule.propose', 'reason': 'Change the numbers', 'selection': {'collection': 'policy_lines', 'include_ids': list(ids)},
                'changes': [{'field': 'numbers', 'how': 'set', 'value': {'max': {'value': None}}}]}
        return body, preview(h, 'coordinator', body)
    _, checked = none(first['id'], exception['id'])
    assert REFUSED in str(checked['items'][0]) and checked['counts']['waiting'] == 0
    body, checked = none(exception['id'])  # an exception beside a number
    reply = h.command('coordinator', 'bulk.apply', body, expected_fingerprint=checked['source_fingerprint'])
    assert reply['items'][0]['result'] == 'waiting'


def test_lines_added_in_bulk_need_a_number_somewhere(h):
    empty = approve(h, offer(h, []))
    body = {'items': [{'target_id': empty['id'], 'expected_revision': empty['revision'], 'payload': {'add_lines': [line(numbers=NONE)]}}]}
    assert REFUSED in str(bulk(h, body, 422))


def personal(h, numbers, **more):
    return {'kind': 'workload', 'catalogue_id': 'workload_limit', 'catalogue_version': 2, 'person_id': h.seed['people'][0],
            'reason': 'Personal limit', 'line': line(numbers=numbers, settings=WEEK, **more)}


def test_a_personal_limit_without_a_number_needs_a_department_rule_with_one(h, before):
    refused(h.command('coordinator', 'person.workload.propose', personal(h, NONE), status=422)['error'])
    # One proposed before the update: refused at the approval, and when its decline is undone.
    fact = before(lambda: h.command('coordinator', 'person.workload.propose', personal(h, NONE))['fact'])
    refused(h.command('approver', 'person.workload.activate', {'reason': 'Review'}, fact['id'], fact['revision'], status=422)['error'])
    fact = h.command('approver', 'person.workload.decline', {'reason': 'No number'}, fact['id'], fact['revision'])['fact']
    refused(h.command('approver', 'person.workload.restore_proposal', {'reason': 'Undo'}, fact['id'], fact['revision'], status=422)['error'])

    rule = approve(h, offer(h, [line(numbers={'max': {'value': 5, 'level': 'mandatory'}}, settings=WEEK)], catalogue_id='workload_limit'))
    fact = h.command('coordinator', 'person.workload.propose', personal(h, NONE))['fact']
    fact = h.command('approver', 'person.workload.activate', {'reason': 'Review'}, fact['id'], fact['revision'])['fact']
    path = f"/api/people/{h.seed['people'][0]}/scheduling-facts"
    assert h.get('coordinator', path)['rule_notices'] == [] == h.get('coordinator', '/api/rules/catalogue?version=2')['rule_notices']
    # The department rule can still be retired; what is left alone says so, and its own retirement cannot be undone.
    h.command('approver', 'policy.retire', {'reason': 'Not needed'}, rule['id'], rule['revision'])
    for read in (path, '/api/rules/catalogue?version=2'):
        [said] = h.get('coordinator', read)['rule_notices']
        assert (said['rule_id'], said['source_kind'], said['person_id'], said['effect']) == (fact['id'], 'fact', h.seed['people'][0], 'no_number')
    assert 'rule_notices' not in h.get('staff', path)
    fact = h.command('approver', 'person.workload.retire', {'reason': 'It limits nothing'}, fact['id'], fact['revision'])['fact']
    refused(h.command('approver', 'person.workload.undo', {'reason': 'Undo'}, fact['id'], fact['revision'], status=422)['error'])


def test_a_personal_change_is_not_undone_to_one_without_a_number(h, before):
    def decide(fact):
        return h.command('approver', 'person.workload.activate', {'reason': 'Review'}, fact['id'], fact['revision'])['fact']
    body = personal(h, NONE)
    old = before(lambda: decide(h.command('coordinator', 'person.workload.propose', body)['fact']))
    new = decide(h.command('coordinator', 'person.workload.propose', {**body, 'line': {**body['line'], 'numbers': NUMBER},
                                                                      'replaces_id': old['id'], 'expected_revision': old['revision']})['fact'])
    refused(h.command('approver', 'person.workload.undo', {'reason': 'Undo'}, new['id'], new['revision'], status=422)['error'])


# One already stored ------

@pytest.mark.parametrize('ident', SEEN)
def test_a_stored_one_is_named_and_can_be_put_right_or_retired(h, before, ident):
    key, value, settings = SEEN[ident]
    row = before(lambda: approve(h, offer(h, [line(numbers=number(key, None), settings=settings)], catalogue_id=ident)))
    page = f'/api/rules/catalogue?version={version(ident)}'
    [said] = h.get('coordinator', page)['rule_notices']
    assert (said['rule_id'], said['name'], said['effect'], said['mandatory']) == (row['id'], row['name'], 'no_number', True)
    assert h.get('coordinator', f'/api/rules/catalogue/{ident}/detail?version={version(ident)}')['rule_notices'] == [said]
    fixed = approve(h, offer(h, [line(numbers=number(key, value), settings=settings)], row, catalogue_id=ident))
    assert h.get('coordinator', page)['rule_notices'] == []
    assert fixed['definition']['rule']['lines'][0]['numbers'][key]['value'] == value


def test_a_stored_one_can_be_retired_and_other_rules_change_as_before(h, stored):
    other = approve(h, offer(h, [line(numbers={'max': {'value': 6, 'level': 'mandatory'}})], catalogue_id='days_in_a_row'))
    approve(h, offer(h, [line(numbers={'max': {'value': 5, 'level': 'mandatory'}})], other, catalogue_id='days_in_a_row'))
    h.command('approver', 'policy.retire', {'reason': 'It limits nothing'}, stored['id'], stored['revision'])
    assert h.get('coordinator', '/api/rules/catalogue?version=2')['rule_notices'] == []


def test_only_readers_of_the_rules_are_told_and_it_counts_once_beside_the_date_notices(h, stored):
    identity(h, 'programme', ['programme_lead'])
    with transaction(h.app.state.engine, write=True) as db:  # the same rule also has a date relative to the duty
        kept = db.get(m.Policy, stored['id'])
        rule = kept.definition['rule']
        dated = {'match': 'all', 'conditions': [{'field': 'date', 'op': 'before', 'value': {'kind': 'relative', 'token': 'duty_week'}}]}
        kept.definition = {**kept.definition, 'rule': {**rule, 'lines': [{**rule['lines'][0], 'where': dated}]}}
    for role in ('coordinator', 'approver', 'auditor', 'programme', 'staff', 'credentialer'):
        home = h.get(role, '/api/home')
        said = [row for row in home['attention'] if row['key'] == 'rule_problems']
        if role in ('staff', 'credentialer'):
            assert said == [] and stored['id'] not in str(home) and stored['name'] not in str(home), role
        else:
            assert [(row['count'], [n['effect'] for n in row['sample']]) for row in said] == [(1, ['no_number'])], role
    h.get('staff', '/api/rules/catalogue', status=403)
    h.get('staff', '/api/workspaces', status=403)


STATES = {'draft': 'validate', 'submitted': 'submit', 'approved': 'approve', 'published': 'publish'}


def test_no_rota_loses_its_verdict_in_any_state(h, stored, monkeypatch):
    """The same check, counts and score with the notice and without it, and every step goes through."""
    rota = h.shift(h.workspace())['workspace']
    paths = [f"/api/workspaces/{rota['id']}", f"/api/workspaces/{rota['id']}/fix-list", f"/api/workspaces/{rota['id']}/fix-list?view=lean"]

    def verdict():
        detail, *lists = (h.get('coordinator', path) for path in paths)
        said = [reply.pop('rule_notices') for reply in lists]
        for reply in lists:
            for key in ('as_of', 'checked_at', 'worker_liveness'):
                reply.pop(key, None)
        return detail['workspace']['validation'], detail['workspace']['status'], lists, said
    for state, action in STATES.items():
        rota = h.lifecycle(rota, action, 'approver' if action == 'approve' else 'coordinator')['workspace']
        *checked, said = verdict()
        with monkeypatch.context() as patch:
            patch.setattr(rule_numbers, 'described', lambda *args: [])
            *unnamed, silent = verdict()
        assert checked == unnamed and silent == [[], []], state
        assert checked[1] == state and checked[0]['valid'] is True and checked[0]['error_count'] == 0
        assert not [f for f in checked[0]['findings'] if f['rule_id'] == stored['id']]
        assert [[(n['rule_id'], n['effect']) for n in notices] for notices in said] == [[(stored['id'], 'no_number')]] * 2, state
        [listed] = [row for row in h.get('coordinator', '/api/workspaces')['workspaces'] if row['id'] == rota['id']]
        assert [n['effect'] for n in listed['rule_notices']] == ['no_number'], state


def test_a_rota_is_judged_from_its_first_day(h, before):
    """A number that starts later is still to come; one that ended before the rota leaves it without."""
    exception = line(numbers=NONE, who=person(h.seed['people'][0]))
    approve(h, offer(h, [line(numbers=NUMBER, starts_on='2026-11-01', ends_on='2026-12-01'), exception]))
    inside, after = h.workspace(), h.workspace(start='2026-12-06', end='2026-12-13')
    assert h.get('coordinator', f"/api/workspaces/{inside['id']}/fix-list")['rule_notices'] == []
    [said] = h.get('coordinator', f"/api/workspaces/{after['id']}/fix-list")['rule_notices']
    assert (said['effect'], said['starts_on'], said['ends_on']) == ('no_number', '2026-12-01', None)


@pytest.mark.parametrize('path,module,name', [
    ('/api/workspaces', 'workspace_reads', 'workspace-list-6'), ('/api/workspaces/{rota}/fix-list', 'conditional_reads', 'workspace-fix-list-6'),
    ('/api/workspaces/{rota}/summary', 'workspace_reads', 'workspace-summary-v7')])
def test_a_reply_a_page_kept_from_before_the_update_is_read_again(h, stored, monkeypatch, path, module, name):
    from apps.api.services import conditional_reads, workspace_reads
    owner = {'workspace_reads': workspace_reads, 'conditional_reads': conditional_reads}[module]
    path, client, tagged = path.format(rota=h.shift(h.workspace())['workspace']['id']), h.client('coordinator'), owner.revision_etag
    number_ = int(name[-1])
    with monkeypatch.context() as patch:
        patch.setattr(owner, 'revision_etag', lambda kind, *values: tagged(kind.replace(name, f'{name[:-1]}{number_ - 1}'), *values))
        kept = client.get(path).headers['ETag']
    assert client.get(path).headers['ETag'] != kept
    reply = client.get(path, headers={'If-None-Match': kept})
    assert reply.status_code == 200 and 'no_number' in reply.text


def test_the_rules_list_stored_before_the_update_is_built_again(h, stored, monkeypatch):
    """No rule changes with the release: the stored list, and the tag an open page holds, must not hide the warning."""
    from apps.api.services import rule_catalogue
    path, client, stamp = '/api/rules/catalogue?version=2', h.client('coordinator'), rule_catalogue._catalogue_stamp
    with monkeypatch.context() as patch:
        patch.setattr(rule_catalogue, '_catalogue_stamp', lambda *args: ('rules-in-force-v12', *stamp(*args)[1:]))
        patch.setattr(rule_numbers, 'described', lambda *args: [])
        old = client.get(path)
        assert old.json()['rule_notices'] == []
    rule_catalogue._catalogue_cache.clear()  # another process after the release: only the database still holds the old list
    reply = client.get(path, headers={'If-None-Match': old.headers['ETag']})
    assert reply.status_code == 200 and [n['effect'] for n in reply.json()['rule_notices']] == ['no_number']


def test_the_rules_a_draft_was_planned_with_say_it_too(h, stored):
    draft = h.workspace()
    [said] = h.get('coordinator', f"/api/rules/catalogue?version=2&workspace_id={draft['id']}")['rule_notices']
    assert (said['rule_id'], said['effect']) == (stored['id'], 'no_number')


def test_describing_a_rule_never_changes_it():
    from copy import deepcopy
    row = {'id': 'r', 'name': 'Rule', 'status': 'active', 'active': True, 'starts_on': '2026-01-01', 'ends_on': None, 'definition': {
        'rule': {'kind': 'catalogue', 'id': RULE, 'catalogue_version': 2, 'on': True, 'settings': {}, 'lines': [{'id': 'a', 'numbers': NONE}]}}}
    kept = deepcopy(row)
    assert notice(row)['effect'] == 'no_number' and row == kept
    assert notice({**row, 'active': False}) is None


@pytest.mark.parametrize('size,shape', [('micro', 'clinic'), ('s', 'multi-site')])
def test_every_rule_of_a_healthy_department_has_its_number(size, shape):
    from scripts.golden_department import load_department
    rules = [row['payload'] for row in load_department(size, shape=shape)['commands'] if row['kind'] == 'rule.propose']
    assert rules and not [rule['catalogue_id'] for rule in rules
                          if notice({'id': 'r', 'definition': {'rule': {'kind': 'catalogue', 'id': rule['catalogue_id'], **rule}}})]


@pytest.mark.parametrize('damage', [
    {'id': 'unknown'}, {'lines': None}, {'lines': ['x']}, {'lines': [{'id': 'a', 'numbers': {'max': None}}]},
    {'lines': [{'id': 'a', 'numbers': NONE, 'settings': 'x'}]}, {'id': None}])
def test_a_damaged_rule_does_not_stop_the_pages_that_name_the_others(h, before, damage):
    """It has a notice of its own (tests/test_rule_damage.py), and Home and the rota list read as they did."""
    rows = before(lambda: [approve(h, offer(h, [line(numbers=number(SEEN[ident][0], None))], catalogue_id=ident))
                           for ident in (RULE, 'days_in_a_row')])
    h.workspace()
    with transaction(h.app.state.engine, write=True) as db:
        broken = db.get(m.Policy, rows[0]['id'])
        broken.definition = {**broken.definition, 'rule': {**broken.definition['rule'], **damage}}
    with transaction(h.app.state.engine) as db:
        found = department_notices(db, h.seed['department_id'], independence.today(db, h.seed['department_id']))
    # Also of one whose missing number can still be read, the damage is said and nothing else (tests/test_one_notice_per_fault.py).
    assert sorted((said['rule_id'], said['effect']) for said in found) == sorted([(rows[1]['id'], 'no_number'), (rows[0]['id'], 'unreadable' if damage == {'id': 'unknown'} else 'damaged')])


# From the review ------

NATIVE = {'spread_evenly': ('max', 1), 'supervision_continuity': ('min', 2)}


@pytest.mark.parametrize('ident', NATIVE)
def test_a_mandatory_rule_whose_catalogue_default_is_advice_keeps_its_number_too(h, ident):
    row = approve(h, offer(h, [line(numbers=number(*NATIVE[ident]))], catalogue_id=ident))
    refused(offer(h, [], row, 422, ident))


@pytest.mark.parametrize('before_', ['advisory', 'switched_off'])
def test_taking_away_a_number_that_held_nobody_is_allowed(h, before_):
    level = 'medium' if before_ == 'advisory' else 'mandatory'
    row = approve(h, offer(h, [line(numbers={'max': {'value': 2, 'level': level}})], on=before_ != 'switched_off'))
    assert approve(h, offer(h, [], row, on=True))['definition']['rule']['lines'] == []


@pytest.mark.parametrize('broader', ['off', 'inactive', 'one_rota', 'over', 'damaged'])
def test_a_personal_exception_needs_a_department_rule_that_binds(h, before, broader):
    """One switched off, over, of a single rota, or that cannot be read is no rule to be an exception to."""
    if broader == 'one_rota':
        h.policy({'kind': 'max_duties', 'maximum': 4, 'window': 'week'}, workspace_id=h.workspace()['id'])
    else:
        row = approve(h, offer(h, [line(numbers=number('max', 5), settings=WEEK)], catalogue_id='workload_limit', on=broader != 'off'))
        with transaction(h.app.state.engine, write=True) as db:
            kept = db.get(m.Policy, row['id'])
            if broader == 'inactive':
                kept.active = False
            elif broader == 'over':
                kept.starts_on, kept.ends_on = date(2020, 1, 1), date(2020, 2, 1)
            elif broader == 'damaged':
                kept.definition = {**kept.definition, 'rule': None}
    if broader != 'damaged':  # what else a damaged rule stops is not decided here
        refused(h.command('coordinator', 'person.workload.propose', personal(h, NONE), status=422)['error'])
    with transaction(h.app.state.engine, write=True) as db:
        fact = m.SchedulingFact(department_id=h.seed['department_id'], kind='workload', person_id=h.seed['people'][0], status='active', on=True,
                                proposed_by=h.seed['identities']['coordinator'], reason='Stored before',
                                data={'catalogue_id': 'workload_limit', 'catalogue_version': 2, 'line': {**personal(h, NONE)['line']}})
        db.add(fact)
        db.flush()
        said = department_notices(db, h.seed['department_id'], independence.today(db, h.seed['department_id']))
        broken = [(row['id'], 'damaged')] if broader == 'damaged' else []
        assert sorted((n['rule_id'], n['effect']) for n in said) == sorted([(fact.id, 'no_number'), *broken])


def test_a_rule_that_is_over_is_explained_on_its_own_page(h, before):
    """An older rota names it, and Open rule leads there."""
    row = before(lambda: approve(h, offer(h, [line(numbers=NONE)])))
    with transaction(h.app.state.engine, write=True) as db:
        kept = db.get(m.Policy, row['id'])
        kept.starts_on, kept.ends_on = date(2026, 9, 1), date(2026, 10, 1)
    assert h.get('coordinator', '/api/rules/catalogue?version=2')['rule_notices'] == []
    [said] = h.get('coordinator', f'/api/rules/catalogue/{RULE}/detail?version=2')['rule_notices']
    assert (said['rule_id'], said['effect'], said['ends_on']) == (row['id'], 'no_number', '2026-10-01')


def test_a_waiting_rule_without_a_line_is_not_said_to_be_blocked(h, before):
    offer(h, [])
    before(offer, h, [line(numbers=number('max', None))], catalogue_id='days_in_a_row')
    [said] = h.get('coordinator', '/api/rules/catalogue?version=2')['rule_notices']
    assert (said['catalogue_id'], said['status']) == ('days_in_a_row', 'proposed')
    assert said['message'].endswith('cannot be approved like this.')


def test_a_home_stored_before_the_update_is_built_again(h, stored, monkeypatch):
    from apps.api.services import home
    h.workspace()  # Home is kept in the database beside a rota

    def problems():
        return [n['effect'] for row in h.get('coordinator', '/api/home')['attention'] if row['key'] == 'rule_problems' for n in row['sample']]
    with monkeypatch.context() as old:
        old.setattr(home, '_HOME_PROJECTION_VERSION', 22)
        old.setattr(rule_numbers, 'described', lambda *args: [])
        assert problems() == []
    home._HOME_CACHE.clear()
    assert problems() == ['no_number']


def test_the_notices_cost_two_reads_however_many_kinds_there_are(h, stored):
    from sqlalchemy import event
    read = []

    def seen(connection, cursor, statement, *more):
        read.append(statement)
    for expected in (3, 2):  # the seeded lines are read only when a rule may lack its number
        with transaction(h.app.state.engine) as db:
            event.listen(h.app.state.engine, 'before_cursor_execute', seen)
            read.clear()
            department_notices(db, h.seed['department_id'], date(2026, 10, 5))
            count = len(read)
            event.remove(h.app.state.engine, 'before_cursor_execute', seen)
        assert count == expected, read
        if expected == 3:
            h.command('approver', 'policy.retire', {'reason': 'It limits nothing'}, stored['id'], stored['revision'])


# Combining the rules of one family (#4358) ------

CAP = 'duties_per_week'


@pytest.fixture
def rota_only(h):
    """A stricter weekly cap of one rota: a second source of the same rule family."""
    rota = h.workspace('Synthetic rota', '2026-10-04', '2026-10-11')
    return h.policy({'kind': 'max_duties', 'maximum': 3, 'window': 'week'}, workspace_id=rota['id'])


def combined(h, lines=None, status=200):
    fields = {} if lines is None else {'lines': lines}
    reply = consolidate(h, CAP, conflicts(h, CAP), status, **fields)
    return reply['record'] if status == 200 else reply['error']


@pytest.mark.parametrize('lines', ['no_limit', 'none_left'])
def test_a_combined_rule_without_a_number_is_refused_at_proposal_and_approval(h, before, rota_only, lines):
    approve(h, offer(h, [line(numbers=number('max', 5))], catalogue_id=CAP))
    given = [line(numbers=NONE)] if lines == 'no_limit' else []
    refused(combined(h, given, 422))
    waiting = before(combined, h, given)
    refused(h.command('approver', 'policy.activate', {'reason': 'Review'}, waiting['id'], waiting['revision'], status=422)['error'])
    assert policy_row(h, rota_only['id'])['status'] == 'active'


def test_a_combined_safety_rule_without_a_number_hears_that_reason_first(h):
    """Not that it weakens a safety rule, which is true as well."""
    entry_id = 'rest_between_duties'
    rota = h.workspace('Synthetic rota', '2026-10-04', '2026-10-11')
    h.policy({'kind': 'min_rest', 'hours': 11}, workspace_id=rota['id'])
    approve(h, propose(h, entry_id, [line(numbers=number('min', 8))])['record'])
    refused(consolidate(h, entry_id, conflicts(h, entry_id), 422, lines=[line(numbers=number('min', None))])['error'])


@pytest.mark.parametrize('lines', ['everyone', 'one_person', 'no_line'])
def test_a_rule_without_a_number_is_combined_away_and_does_not_come_back(h, before, rota_only, lines):
    """Combining is a way out of it. Retiring the combined rule brings back what limits somebody, and says so before."""
    given = {'everyone': [line(numbers=NONE)], 'one_person': [line(numbers=NONE, who=person(h.seed['people'][0]))], 'no_line': []}[lines]
    old = before(lambda: approve(h, offer(h, given, catalogue_id=CAP)))
    everyone = h.policy({'kind': 'max_duties', 'maximum': 6, 'window': 'week'})  # an older rule of the department
    found = conflicts(h, CAP)
    assert found['resolution']['supported'], found['resolution']
    row = approve(h, combined(h))
    numbers = [item['numbers']['max']['value'] for item in row['definition']['rule']['lines']]
    assert sorted(set(numbers)) == [3, 6]
    assert {policy_row(h, ident)['status'] for ident in (old['id'], everyone['id'], rota_only['id'])} == {'retired'}
    assert h.get('coordinator', '/api/rules/catalogue')['rule_notices'] == []
    plan = h.get('approver', f"/api/policies/{row['id']}/retirement")
    assert ({item['id'] for item in plan['brings_back']}, plan['stays_retired']) == ({everyone['id'], rota_only['id']}, NO_NUMBER_RETURN)
    done = h.command('approver', 'policy.retire', {'reason': 'Back to separate rules', 'brings_back': [
        {'id': item['id'], 'revision': item['revision']} for item in plan['brings_back']]}, row['id'], row['revision'])
    assert set(done['restored_ids']) == {everyone['id'], rota_only['id']}
    assert policy_row(h, old['id'])['status'] == 'retired'


def test_an_ended_number_beside_no_limit_does_not_stop_the_combining(h):
    """The number of a line that is over limits nobody any more; what is left has none."""
    h.policy({'kind': 'max_duties', 'maximum': 6, 'window': 'week'})
    h.policy({'kind': 'max_duties', 'maximum': 3, 'window': 'week'}, workspace_id=h.workspace('Synthetic rota', '2026-10-04', '2026-10-11')['id'])
    kept = line(numbers=number('max', 5), starts_on='2026-09-01', ends_on='2026-11-01')
    row = approve(h, offer(h, [kept, line(numbers=NONE, starts_on='2026-11-01')], catalogue_id=CAP))
    assert not conflicts(h, CAP)['resolution']['supported']  # its number still counts this month
    with transaction(h.app.state.engine, write=True) as db:
        old = db.get(m.Policy, row['id'])
        ended, open_ = old.definition['rule']['lines']
        old.definition = {**old.definition, 'rule': {**old.definition['rule'], 'lines': [
            {**ended, 'ends_on': '2026-10-01'}, {**open_, 'starts_on': '2026-10-01'}]}}
    found = conflicts(h, CAP)
    assert found['resolution']['supported'], found['resolution']


# One person's part of a converted rule ------

def part(h, source, who, numbers, on=True):
    """A converted personal limit in force, as a conversion stores it."""
    pin = {'policy_id': source, 'revision': 1, 'number_key': 'max', 'primitive_kind': 'max_duties', 'precedence_partition': 'workload'}
    with transaction(h.app.state.engine, write=True) as db:
        fact = m.SchedulingFact(department_id=h.seed['department_id'], kind='workload', person_id=who, status='active', on=on,
                                proposed_by=h.seed['identities']['coordinator'], reason='Converted',
                                data={'catalogue_id': 'workload_limit', 'catalogue_version': 2,
                                      'line': line(numbers=numbers, settings=WEEK, source_bindings={'max': pin})})
        db.add(fact)
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
        db.flush()
        return fact.id


@pytest.mark.parametrize('other', ['on', 'off'])
def test_a_part_without_a_number_is_an_exception_only_beside_a_part_that_is_on(h, other):
    """The person's page and the Rules pages say the same, and the page names nobody else's part."""
    source = h.policy({'kind': 'max_duties', 'maximum': 5, 'window': 'week'})
    h.command('approver', 'policy.retire', {'reason': 'Converted'}, source['id'], source['revision'])
    first, second = h.seed['people'][:2]
    mine = part(h, source['id'], first, NONE)
    part(h, source['id'], second, NUMBER, on=other == 'on')
    expected = [] if other == 'on' else [mine]
    for path in (f'/api/people/{first}/scheduling-facts', '/api/rules/catalogue?version=2'):
        assert [said['rule_id'] for said in h.get('coordinator', path)['rule_notices']] == expected, path
    assert h.get('coordinator', f'/api/people/{second}/scheduling-facts')['rule_notices'] == []


def test_no_duties_for_somebody_is_no_number_to_be_an_exception_to(h, before):
    none = line(numbers={'apply': {'value': None, 'level': 'mandatory'}}, who=person(h.seed['people'][1]))
    row = approve(h, offer(h, [none], catalogue_id='workload_limit'))
    refused(h.command('coordinator', 'person.workload.propose', personal(h, NONE), status=422)['error'])
    fact = before(lambda: h.command('coordinator', 'person.workload.propose', personal(h, NONE))['fact'])
    before(lambda: h.command('approver', 'person.workload.activate', {'reason': 'Review'}, fact['id'], fact['revision']))
    read = '/api/rules/catalogue?version=2'
    assert [said['rule_id'] for said in h.get('coordinator', read)['rule_notices']] == [fact['id']]
    approve(h, offer(h, [none, line(numbers=number('max', 5), settings=WEEK)], row, catalogue_id='workload_limit'))
    assert h.get('coordinator', read)['rule_notices'] == []


# Beside the rule changes named before a rota is published (#4352) ------

def test_a_stored_one_is_no_rule_change_and_a_lost_exception_is(h, stored):
    """The notice says that it limits nothing. The other list is about changes: this rule did not change, and the check knew it."""
    everyone, exception = (line(numbers={'max': {'value': value, 'level': 'medium'}}, **more)
                           for value, more in ((6, {}), (3, {'who': person(h.seed['people'][0])})))
    rule = approve(h, offer(h, [everyone, exception], catalogue_id='days_in_a_row'))
    rota = approved(h)
    path = f"/api/workspaces/{rota['id']}/fix-list"
    assert told(h, rota) == {'state': 'same', 'changed': [], 'not_checked': []}
    assert [n['rule_id'] for n in h.get('coordinator', path)['rule_notices']] == [stored['id']]
    # One person's limit goes: a change of a rule in force, named like any other, and no rule without a number.
    lost = {**exception, 'numbers': {'max': {'value': None, 'level': 'medium'}}}
    new = approve(h, offer(h, [everyone, lost], rule, catalogue_id='days_in_a_row'))
    found = told(h, rota)
    assert (found['state'], [(row['id'], row['change']) for row in found['changed']], found['not_checked']) == ('changed', [(new['id'], 'changed')], [])
    assert [n['rule_id'] for n in h.get('coordinator', path)['rule_notices']] == [stored['id']]
