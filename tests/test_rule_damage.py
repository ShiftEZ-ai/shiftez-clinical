"""A stored rule that does not match the contract has a notice, in one sentence that is true of every damage; nothing else changes."""
from copy import deepcopy
from datetime import date
from itertools import product
import uuid

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services.duty_relative import department_rows
from apps.api.services.rule_catalogue import with_blocks
from apps.api.services.scoring_defaults import additions
from packages.contracts import schemas
from packages.contracts.rule_catalogue import RULE_CATALOGUE, RULE_CATALOGUE_V2
from packages.domain import rule_damage
from packages.domain.conditions import active_rules
from packages.domain.rule_damage import damaged, notices
from packages.domain.rule_lines import issues
from packages.domain.solver_rules import definition_issues


def uid(number):
    return str(uuid.UUID(int=number))


PEOPLE = {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [uid(7)]}]}
MOON = {'match': 'all', 'conditions': [{'field': 'moon', 'op': 'any', 'values': ['1']}]}


def stored(kind, severity='mandatory', **settings):
    """An older single rule as the app stores it, with every default written out."""
    return schemas.PolicyDefinition.model_validate({'severity': severity, 'rule': {'kind': kind, **settings}}).model_dump(mode='json')


def line(ident=1, *, key='min', value=20, level='mandatory', **more):
    return {'id': uid(ident), 'numbers': {key: {'value': value, 'level': level}}, **more}


def catalogue(ident, *lines, version=1, **settings):
    return {'scope': {}, 'severity': 'mandatory', 'rule': {'kind': 'catalogue', 'id': ident, 'catalogue_version': version, 'on': True,
                                                          'lines': list(lines), **({'settings': settings} if settings else {})}}


def goal(settings, ident=1, *, key='apply', value=None, level='medium', **more):
    return line(ident, key=key, value=value, level=level, settings={'balance_goal': settings} if settings else {}, **more)


def but(body, *path, **changes):
    """The body, with these fields of its part at `path` changed, or left out where the value is `...`."""
    body = part = deepcopy(body)
    for key in path:
        part = part[key]
    for key, value in changes.items():
        part.update({key: value}) if value is not ... else part.pop(key)
    return body


REST, HOURS, LISTED = stored('min_rest', hours=20), stored('max_hours', hours=20), catalogue('rest_between_duties', line())
CAP = goal({'metric': 'duties', 'distribution': 'share', 'share_bound': 'maximum', 'within': PEOPLE}, key='target', value=0.9, level='mandatory')
ONE, NUMBER = ('rule', 'lines', 0), ('rule', 'lines', 0, 'numbers', 'min')
DAMAGE = {
    'empty': None, 'a list': [1], 'no rule': but(REST, rule=...), 'rule is null': but(REST, rule=None), 'unknown kind': but(REST, 'rule', kind='moon'),
    'no number': but(REST, 'rule', hours=...), 'number is null': but(REST, 'rule', hours=None), 'hours as text': but(REST, 'rule', hours='20'), 'word for hours': but(REST, 'rule', hours='many'),
    'cover as text': but(stored('minimum_cover', minimum=9), 'rule', minimum='9'), 'days as text': but(stored('max_consecutive_days', maximum=1), 'rule', maximum='1'),
    'duties as text': but(stored('max_duties', maximum=5), 'rule', maximum='5'), 'zero': but(REST, 'rule', hours=0), 'negative': but(REST, 'rule', hours=-5),
    'overtime as text': but(HOURS, 'rule', include_overtime='false'), 'unknown field of the rule': but(REST, 'rule', moon=1), 'unknown field': but(REST, moon=1),
    'unknown severity': but(REST, severity='strict'), 'severity is null': but(REST, severity=None), 'scope is null': but(REST, scope=None),
    'unknown field of the scope': but(REST, 'scope', moon=['x']), 'people of the scope are a word': but(REST, 'scope', person_ids='x'),
    'weekdays of the scope as text': but(REST, 'scope', weekdays=['0', '1']), 'forbidden weekdays as text': but(stored('restriction', weekdays=[5]), 'rule', weekdays=['0']),
    'conditions of the scope are a word': but(REST, 'scope', conditions='bad'), 'condition that is a date': but(REST, 'scope', conditions={'date': 'not-a-date'}),
    'impossible time': but(REST, 'scope', start_time='99:99'), 'capacity without its number': but(stored('supervision_limit', mode='capacity', maximum=1), 'rule', maximum=None),
    'counting block without its end': but(stored('block_quota', metric='duties', comparison='maximum', amount=5, starts_on='2026-10-01', ends_on='2026-11-01'), 'rule', ends_on=None),
    'combinations on their own': {**REST, 'rule': {'kind': 'staffing_combinations', 'groups': [PEOPLE], 'combinations': [[1]]}},
    'advice to spread without a scope': but(stored('spread_evenly', 'advisory'), scope=None),
    'line is null': but(LISTED, 'rule', lines=[None]), 'a null line beside a good one': catalogue('duty_spacing', None, line(2, value=11), version=2),
    'lines are null': but(LISTED, 'rule', lines=None), 'lines are a word': but(LISTED, 'rule', lines='many'), 'switched off with a null line': but(LISTED, 'rule', on=False, lines=[None]),
    'switch as text': but(LISTED, 'rule', on='false'), 'switch is null': but(LISTED, 'rule', on=None), 'unknown rule of the catalogue': but(LISTED, 'rule', id='moon'),
    'listed number as text': but(LISTED, *NUMBER, value='20'), 'word for a listed number': but(LISTED, *NUMBER, value='many'), 'negative listed number': but(LISTED, *NUMBER, value=-5),
    'unknown level': but(LISTED, *NUMBER, level='strict'), 'unknown listed number': but(LISTED, *ONE, 'numbers', moon={'value': 5, 'level': 'mandatory'}),
    'unknown field of a line': but(LISTED, *ONE, moon=1), 'unknown condition': but(LISTED, *ONE, who=MOON), 'line begins on no date': but(LISTED, *ONE, starts_on='not-a-date'),
    'line ends on an impossible date': but(LISTED, *ONE, ends_on='2026-02-30'), 'weekdays of a line as text': but(LISTED, *ONE, weekdays=['0', '1']),
    'weekdays of a second line as text': catalogue('rest_between_duties', line(), line(2, weekdays=['0', '1'])),
    'weight of an older rule as text': but(stored('balance_goal', 'advisory', metric='duties'), 'rule', weight='5'),
    'weight of a line is a word': catalogue('fair_share', goal({'metric': 'duties', 'weight': 'heavy'}), version=2),
    'weight is a word': catalogue('fair_share', goal({'metric': 'duties'}), version=2, balance_goal={'weight': 'heavy'}),
    'negative weight beside incomplete advice': catalogue('fair_share', goal({}), goal({'metric': 'duties'}, 2), version=2, balance_goal={'weight': -5}),
    'unknown field of an offer': catalogue('overtime_offers', line(key='apply', value=None, level='medium', bogus=1)),
}
# Of these this version does not know the kind, the entry of the catalogue, or a field or its value: a newer version may have written them.
KIND, ENTRY, FIELD = 'It is not applied.', 'A rota beside it cannot be checked.', 'It may not apply as written.'
UNKNOWN = {'unknown kind': KIND, 'unknown rule of the catalogue': ENTRY, **dict.fromkeys((
    'unknown field of the rule', 'unknown field', 'unknown field of the scope', 'condition that is a date', 'unknown listed number', 'unknown field of a line',
    'unknown condition', 'unknown field of an offer', 'unknown severity', 'unknown level'), FIELD)}
CANNOT_READ = 'This version cannot read this rule. '
DATES = [{'starts_on': start, 'ends_on': end} for start, end in (('2026-10-01', None), ('2026-10-01', '2027-10-01'), ('2028-10-01', None), ('2028-10-01', '2029-10-01'))]
NOTED = {'_source_identity': uid(50)}
TIERS = {'balance_goal': {'metric': 'duties', 'aim': 'tiered_turns', 'tiers': [PEOPLE]}}
HIDDEN = {  # behind a note of the app's own, or where only the contract's own parts look
    'turned dates behind a note': catalogue('rest_between_duties', line(starts_on='2026-11-01', ends_on='2026-10-01', **NOTED)),
    'no capacity behind a note': but(DAMAGE['capacity without its number'], 'rule', _note=1), 'no end behind a note': but(DAMAGE['counting block without its end'], 'rule', _note=1),
    'turns that must be applied': catalogue('fair_share', line(key='apply', value=None, settings=TIERS), version=2),
    'switched off with a negative number': but(but(LISTED, 'rule', on=False), *NUMBER, value=-5),
    'for a rota that is no id': {**LISTED, 'workspace_id': 'moon'},
    'a number too long to write': but(REST, 'rule', hours=10 ** 5000),
}
# What older releases stored, or what reads oddly and is applied as it says. An optional field that is missing is healthy.
HEALTHY = {
    'rest': REST, 'listed': LISTED, 'rest as advice with exceptions': {'scope': {}, 'severity': 'advisory', 'exception_allowed': True, 'rule': {'kind': 'min_rest', 'hours': 11}},
    'days in a row of zero': but(stored('max_consecutive_days', maximum=1), 'rule', maximum=0), 'linked quota set': {**REST, 'authoring_set_id': 'x', 'authoring_replaces': []},
    'fine weight': but(stored('balance_goal', 'advisory', metric='duties'), 'rule', weight=0.3333333), 'goal switched off': {**stored('balance_goal', 'advisory', metric='duties'), 'strength': 'off'},
    'private note': {**REST, '_note': 1}, 'line with a note': catalogue('rest_between_duties', line(**NOTED)), 'switched off': but(LISTED, 'rule', on=False), 'safety line as advice': catalogue('rest_between_duties', line(level='low')),
    'exception without a number': catalogue('rest_between_duties', line(), line(2, value=None, who=PEOPLE)), 'no line yet': catalogue('rest_between_duties'),
    'without its lines': but(LISTED, 'rule', lines=...), 'without scope and severity': but(but(LISTED, scope=...), severity=...),
    'incomplete advice': catalogue('fair_share', goal({}), version=2), 'incomplete older advice': {'scope': {}, 'severity': 'advisory', 'rule': {'kind': 'balance_goal'}},
    'share cap beside incomplete advice': catalogue('fair_share', CAP, goal({}, 2), version=2),
    'share cap beside an exception': catalogue('fair_share', CAP, goal({}, 2, key='target', level='mandatory', who=PEOPLE), version=2),
    'companions without a trigger': catalogue('companion_cover', version=2), 'spread as advice': stored('spread_evenly', 'advisory'),
    'aim with a limit for applying': catalogue('duties_per_period', line(key='target', value=1, level='medium', starts_on='2026-10-04', ends_on='2026-10-11', apply_max_deficit=0.0)),
    'quota for the dates of its rule': catalogue('other_counts_per_period', line(key='max', value=9, settings={'block_quota': {'metric': 'duties'}})),
    'smallest counting block': {'scope': {}, 'severity': 'mandatory', 'rule': {'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 5,
                                                                              'starts_on': '2026-10-01', 'ends_on': '2026-11-01'}},
    'for one rota': {**LISTED, 'workspace_id': uid(22)}, 'older rule for one rota': {**REST, 'workspace_id': uid(22)},
    'weight as text': catalogue('fair_share', goal({'metric': 'duties', 'weight': '5'}), version=2),
    'weight of the rule as text': catalogue('fair_share', goal({'metric': 'duties'}), version=2, balance_goal={'weight': '5'}),
    'supervision without its ranks': {'scope': {}, 'severity': 'mandatory', 'rule': {'kind': 'supervision_limit', 'mode': 'capacity', 'maximum': 1}},
}


def row(definition, **changes):
    return {'id': uid(20), 'department_id': uid(21), 'name': 'A rule', 'kind': 'min_rest', 'status': 'active', 'active': True, 'revision': 1,
            'starts_on': '2026-10-01', 'ends_on': '2027-10-01', 'definition': definition, **changes}


def test_every_damage_is_one_and_no_healthy_form_is():
    assert [name for name, body in {**DAMAGE, **HIDDEN}.items() if not damaged(row(body))] == []
    # A counting limit without dates counts over the dates of its rule. Without an end there is no block, and the check refuses it (#4395).
    assert [(name, dates) for name, body in HEALTHY.items() for dates in DATES if damaged(row(body, **dates))] == [
        ('quota for the dates of its rule', dates) for dates in DATES if dates['ends_on'] is None]


# Stored as text and still applied as if it were not, but explanations or the page of the rules fail beside them. Only a direct
# change stores these; the app never does.
APPLIED = {'listed number as text', 'weekdays of a line as text', 'weekdays of a second line as text'}


def test_no_damage_is_named_that_the_check_does_not_notice():
    """The check cannot read it, refuses it, or applies something else than the same body put right."""
    def applied(body):
        copies = active_rules([row(deepcopy(body), kind=kind_of(body))])
        return [{key: value for key, value in copy.items() if not key.startswith('_')} for copy in copies]

    def unnoticed(body):
        try:
            found = applied(body)
            if definition_issues(deepcopy(body), historical=True, defer_goals=True):
                return False
        except (KeyError, IndexError, TypeError, AttributeError, ValueError, OverflowError):
            return False
        return found == applied(schemas.PolicyDefinition.model_validate(deepcopy(body), context={'historical': True}).model_dump(mode='json'))
    assert {name for name, body in {**DAMAGE, **HIDDEN}.items() if unnoticed(body)} == APPLIED


def catalogue_forms(start):
    """Every entry of both catalogues with each number at each level, as the app stores it: what it needs filled in, dates written from its start."""
    needs = {'type_order': [uid(1), uid(2)], 'from_type_ids': [uid(1)], 'to_type_ids': [uid(2)], 'assignment_type_ids': [uid(1)], 'run_days': 2, 'from_location_id': uid(3),
             'to_location_id': uid(4), 'mode': 'together', 'person_ids': [uid(5), uid(6)], 'service_id': uid(7), 'from_type_id': uid(1), 'to_type_id': uid(2),
             'from_start': '08:00', 'to_start': '11:00'}
    for version, entries in ((1, RULE_CATALOGUE), (2, RULE_CATALOGUE_V2)):
        for entry in entries:
            settings = deepcopy(entry['default_settings'])
            for kind, fields in entry['needs'].items():
                settings.setdefault(kind, {}).update({field: needs[field] for field in fields})
            if entry['id'] == 'companion_cover':
                settings.setdefault('minimum_cover', {})['when_conditions'] = {'conditions': [{'field': 'category_ids', 'op': 'any', 'values': [uid(8)]}]}
            measure = {'measure': entry['measures'][0], 'period': {'kind': 'calendar_week'}} if entry.get('measures') else {}
            for key, level, amount in product(entry['numbers'], entry['levels'], (1, 2)):
                own = {**deepcopy(entry['default_line']), 'id': uid(1), 'numbers': {key: {'value': None if key == 'apply' else amount, 'level': level}},
                       **(measure if key != 'apply' else {})}
                body = {'severity': 'mandatory', 'rule': {'kind': 'catalogue', 'id': entry['id'], 'catalogue_version': version, 'on': True, 'settings': settings,
                                                         'lines': with_blocks(entry['id'], settings, [own], start, version)}}
                try:  # the app refuses the others when they are proposed, so they are never stored
                    made = schemas.PolicyDefinition.model_validate(body).model_dump(mode='json')
                except ValueError:
                    continue
                if not issues(made):
                    yield f"{version} {entry['id']} {key} {amount} {level}", made


def test_no_rule_the_app_stores_is_called_damaged(h):
    """Read back from the database as the notice reads them; with and without an end, begun or still to begin."""
    forms = [(name, body, dates) for dates in DATES for name, body in catalogue_forms(dates['starts_on'])]
    assert {name.split()[1] for name, *_ in forms} == {entry['id'] for entry in (*RULE_CATALOGUE, *RULE_CATALOGUE_V2)}
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(m.Policy.__table__.insert(), [{
            'id': str(uuid.uuid4()), 'revision': 1, 'department_id': h.seed['department_id'], 'name': name, 'kind': 'catalogue', 'definition': body, 'status': 'retired',
            'active': False, 'owner': 'Synthetic owner', 'source': 'Synthetic', 'created_by': h.seed['identities']['coordinator'],
            **{key: value and date.fromisoformat(value) for key, value in dates.items()}} for name, body, dates in forms])
    with transaction(h.app.state.engine) as db:
        rules, _ = department_rows(db, h.seed['department_id'], ('retired',))
    assert len(rules) == len(forms) > 1000
    assert [(rule['name'], rule['starts_on'], rule['ends_on']) for rule in rules if damaged(rule)] == []


def test_the_judge_never_raises():
    circle, deep = {}, {}
    circle['rule'] = circle
    for _ in range(3000):
        deep = {'rule': deep}
    for body in (circle, deep, 'x', 7, True, [], {'rule': {'kind': []}}, {'rule': {'kind': 'min_rest', 'hours': float('nan')}}):
        assert damaged(row(body)) and len(notices(row(body))) == 1
    assert len(notices({'definition': None})) == len(notices({'data': None})) == 1


def store(h, definition, cls=m.Policy, **columns):
    """One rule or personal limit as a direct change could leave it."""
    with transaction(h.app.state.engine, write=True) as db:
        common = {'department_id': h.seed['department_id'], 'status': 'active', 'starts_on': date(2026, 10, 1), 'ends_on': date(2027, 10, 1)}
        made = cls(**{**common, 'name': 'Stored rule', 'kind': 'min_rest', 'definition': deepcopy(definition), 'active': True, 'owner': 'Synthetic owner',
                      'source': 'Synthetic', 'created_by': h.seed['identities']['coordinator'], **columns} if cls is m.Policy else {
            **common, 'kind': 'workload', 'person_id': h.seed['people'][0], 'data': deepcopy(definition), 'on': True, 'proposed_by': h.seed['identities']['coordinator'],
            'reason': 'Synthetic', **columns})
        db.add(made)
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
        db.flush()
        return made.id


def change(h, ident, definition, **columns):
    with transaction(h.app.state.engine, write=True) as db:
        found = db.get(m.Policy, ident)
        found.definition = deepcopy(definition)
        for key, value in columns.items():
            setattr(found, key, value)
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1


def kind_of(body):
    kind = body['rule'].get('kind') if isinstance(body, dict) and isinstance(body.get('rule'), dict) else None
    return kind if kind in ('catalogue', 'max_duties', 'max_hours', 'minimum_cover', 'restriction', 'spread_evenly') else 'min_rest'


# Beside these the app behaves as before this notice, and nothing here repairs it (#4233): what a person finds.
NO_START = {'empty', 'a list'}  # the app itself does not start
NO_LINK = NO_START | set(UNKNOWN) | {'no rule', 'rule is null', 'counting block without its end', 'line is null', 'a null line beside a good one', 'lines are a word',
                      'switched off with a null line', 'line begins on no date'}  # its sheet cannot be drawn, or nobody is to retire it: the notice stands without a link
NO_RETIRE = NO_START | {'line is null', 'a null line beside a good one', 'lines are a word', 'switched off with a null line', 'word for a listed number',
                        'negative listed number', 'unknown listed number', 'unknown condition'}
NO_RULES_PAGE = NO_START | {'no rule', 'rule is null', 'scope is null', 'conditions of the scope are a word', 'condition that is a date', 'advice to spread without a scope',
                            'line is null', 'a null line beside a good one', 'lines are a word', 'switched off with a null line', 'unknown rule of the catalogue',
                            'word for a listed number', 'negative listed number', 'unknown listed number', 'unknown condition', 'line begins on no date',
                            'line ends on an impossible date'}


def problems(h, role='approver'):
    return [one for item in h.get(role, '/api/home')['attention'] if item['key'] == 'rule_problems' for one in item['sample']]


def alone(h):
    """No rule in force but the test's own: a department has one rule in force for an entry of the catalogue."""
    with transaction(h.app.state.engine, write=True) as db:
        for old in db.query(m.Policy).filter_by(status='active'):
            old.status, old.active = 'retired', False


def test_beside_every_damage_home_and_the_rota_list_name_it_and_what_a_person_can_do_is_known(h):
    """The notice stands also where the check of the rota ends with an error, and where the Rules page does not open."""
    from .governance_support import identity
    alone(h)
    identity(h, 'second_approver', ['approver'])
    made = h.shift(h.workspace(), people=h.seed['people'][:2])['workspace']
    ident, first, stopped = store(h, REST), h.client('approver'), set()
    for role in ('approver', 'second_approver'):
        h.client(role)._transport.raise_server_exceptions = False
    found = {'start': set(), 'link': set(), 'retire': set(), 'page': set()}
    for name, body in DAMAGE.items():
        change(h, ident, body, kind=kind_of(body), status='active', active=True)
        [said] = problems(h)
        assert (said['rule_id'], said['name'], said['effect'], said['message'], said['correction']) == (
            ident, 'Stored rule', *(('unreadable', CANNOT_READ + UNKNOWN[name], 'Do not retire it. Reload in a moment; if it stays, contact an administrator.') if name in UNKNOWN
                                    else ('damaged', 'This rule is damaged and may not apply as written.', 'Retire it, then add it again.'))), name
        [listed] = [one for one in h.get('approver', '/api/workspaces')['workspaces'] if one['id'] == made['id']]
        assert [one['rule_id'] for one in listed['rule_notices']] == [ident], name
        for version in (1, 2):
            page = first.get(f'/api/rules/catalogue?version={version}')
            if page.status_code != 200:
                found['page'].add(name)
            else:
                assert [one['rule_id'] for one in page.json()['rule_notices']] == [ident], name
        fix_list = first.get(f"/api/workspaces/{made['id']}/fix-list")
        if fix_list.status_code != 200:
            stopped.add(name)
        else:
            assert [one['rule_id'] for one in fix_list.json()['rule_notices']] == [ident], name
        found['start'] |= {name} if first.get('/api/me').status_code != 200 else set()
        found['link'] |= set() if said['opens'] else {name}
        for role in ('approver', 'second_approver'):
            with transaction(h.app.state.engine) as db:
                now = db.get(m.Policy, ident)
                state, revision = now.status, now.revision
            if state == 'active':
                h.client(role).post('/api/commands', headers={'idempotency-key': str(uuid.uuid4())}, json={
                    'kind': 'policy.retire', 'payload': {'reason': 'It is damaged'}, 'target_id': ident, 'expected_revision': revision})
        with transaction(h.app.state.engine) as db:
            found['retire'] |= {name} if db.get(m.Policy, ident).status == 'active' else set()
    page = NO_RULES_PAGE | {'lines are null', 'unknown field of an offer'}
    assert {key: names ^ expected for (key, names), expected in zip(found.items(), (NO_START, NO_LINK, NO_RETIRE, page), strict=True)} == dict.fromkeys(found, set())
    assert found == {'start': NO_START, 'link': NO_LINK, 'retire': NO_RETIRE, 'page': NO_RULES_PAGE | {'lines are null', 'unknown field of an offer'}}
    assert len(stopped) > 20 and 'unknown rule of the catalogue' in stopped and 'unknown kind' not in stopped


# One of each way a page or the check can fail beside a damage, and some where none does.
SEVERAL = ('empty', 'no rule', 'hours as text', 'scope is null', 'condition that is a date', 'overtime as text', 'line is null', 'line begins on no date', 'negative listed number')


def test_a_counting_limit_without_any_end_is_named_where_the_rules_page_and_the_rota_do_not_open(h):
    alone(h)
    made = h.workspace()
    ident = store(h, HEALTHY['quota for the dates of its rule'], kind='catalogue', ends_on=None)
    h.client('approver')._transport.raise_server_exceptions = False
    assert h.client('approver').get('/api/rules/catalogue?version=1').status_code == 422
    assert [(one['rule_id'], one['effect']) for one in problems(h)] == [(ident, 'damaged')]
    [listed] = [one for one in h.get('approver', '/api/workspaces')['workspaces'] if one['id'] == made['id']]
    assert [one['rule_id'] for one in listed['rule_notices']] == [ident]


def test_nothing_but_the_notice_changes(h, monkeypatch, several=SEVERAL):
    """Every page answers beside a damage as if nobody judged, errors included; and beside all healthy forms at once."""
    alone(h)
    made = h.shift(h.workspace(), people=h.seed['people'][:2])['workspace']
    ident, client, person = store(h, REST), h.client('coordinator'), h.seed['people'][0]
    client._transport.raise_server_exceptions = False
    pages = ['/api/me', '/api/home', '/api/workspaces', '/api/rules/catalogue?version=2', '/api/catalogues', '/api/rules-explained', '/api/policies?status=active',
             f'/api/people/{person}/scheduling-facts', f"/api/workspaces/{made['id']}/fix-list", f"/api/workspaces/{made['id']}/summary"]

    def answers():
        def plain(value):
            if isinstance(value, dict):
                return {key: plain(item) for key, item in value.items() if key not in ('rule_notices', 'as_of', 'correlation_id', 'input_revision')}
            return [plain(item) for item in value if not (isinstance(item, dict) and item.get('key') == 'rule_problems')] if isinstance(value, list) else value
        return {page: (reply.status_code, plain(reply.json())) for page in pages for reply in [client.get(page)]}
    judge = rule_damage.notices
    entries = {None}
    for body in HEALTHY.values():
        entry = body['rule'].get('id')
        if entry not in entries or entry is None:
            entries.add(entry)
            store(h, body, kind=kind_of(body), ends_on=date(2027, 9, 30))
    assert [one for one in problems(h) if one['effect'] == 'damaged'] == []
    for name in several:
        body = DAMAGE[name]
        change(h, ident, body, kind='min_rest')
        now = answers()
        monkeypatch.setattr(rule_damage, 'notices', lambda _record: [])
        change(h, ident, body)  # another state of the inputs, so nothing kept from the first answers is read again
        before = answers()
        monkeypatch.setattr(rule_damage, 'notices', judge)
        assert {page: (now[page], before[page]) for page in pages if now[page] != before[page]} == {}, name


FACT = {'catalogue_id': 'workload_limit', 'catalogue_version': 2, 'line': {**line(key='max', value=4), 'measure': 'duties', 'period': {'kind': 'calendar_week'}}}


def test_a_damaged_personal_limit_is_named_too(h):
    person = h.seed['people'][0]
    healthy = store(h, FACT, m.SchedulingFact)
    assert problems(h) == [] and h.get('approver', f'/api/people/{person}/scheduling-facts')['rule_notices'] == []
    broken = {'number as text': but(FACT, 'line', 'numbers', 'max', value='4'), 'unknown field': but(FACT, moon=1), 'unknown field of the line': but(FACT, 'line', moon=1),
              'line begins on no date': but(FACT, 'line', starts_on='not-a-date'), 'no line': but(FACT, line=None), 'unknown entry': but(FACT, catalogue_id='moon'),
              'empty': None, 'a list': [1], 'exception as text': {**FACT, 'exception_allowed': 'false'}, 'cap as text': {**FACT, 'overtime_duty_cap': '2'},
              'turned dates behind a note': but(FACT, 'line', starts_on='2026-11-01', ends_on='2026-10-01', **NOTED)}
    broken['unknown level'] = but(FACT, 'line', 'numbers', 'max', level='moon')
    unknown = {'unknown level': FIELD, 'unknown entry': ENTRY, 'later version of the catalogue': ENTRY, 'later version of the contract': FIELD, 'unknown field': FIELD, 'unknown field of the line': FIELD, 'unknown condition': FIELD}
    broken |= {'later version of the catalogue': but(FACT, catalogue_version=3), 'later version of the contract': but(FACT, schema_version=2), 'unknown condition': but(FACT, 'line', who=MOON)}
    for name, data in broken.items():
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.SchedulingFact, healthy).data = data
            db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
        [said] = problems(h)
        assert (said['rule_id'], said['person_id'], said['effect'], said['source_kind']) == (healthy, person, 'unreadable' if name in unknown else 'damaged', 'fact'), name
        assert name not in unknown or (said['message'], said['mandatory'], said['opens']) == (CANNOT_READ + unknown[name], True, False), name


def said_of(body, **columns):
    [said] = notices(row(body, kind=kind_of(body), **columns))
    assert (said['effect'], said['mandatory'], said['opens']) in (('unreadable', True, False), ('damaged', said['mandatory'], said['opens']))
    return said['message'].removeprefix(CANNOT_READ) if said['effect'] == 'unreadable' else 'damaged'


def test_what_this_version_does_not_know_is_never_called_damaged():
    """Also beside a damage: nobody is told to retire what a newer version may have written."""
    assert {name: said_of(body) for name, body in DAMAGE.items()} == {name: UNKNOWN.get(name, 'damaged') for name in DAMAGE}
    assert {name: said_of(body) for name, body in HIDDEN.items()} == dict.fromkeys(HIDDEN, 'damaged')
    unknown = {
        'later version of the catalogue': (but(LISTED, 'rule', catalogue_version=3), ENTRY), 'later version of the contract': (but(REST, schema_version=2), FIELD),
        'later version without a rule': (but(REST, schema_version=2, rule=None), FIELD), 'unknown kind of a later version': (but(but(REST, schema_version=2), 'rule', kind='moon'), KIND),
        'unknown field beside a damage': (but(but(REST, 'rule', hours='20'), moon=1), FIELD), 'unknown field beside a null line': (but(but(LISTED, 'rule', lines=[None]), moon=1), FIELD),
        'unknown settings of the rule': (catalogue('rest_between_duties', line(), moon={'a': 1}), FIELD), 'unknown settings of a line': (but(LISTED, *ONE, settings={'moon': {}}), FIELD),
        'unknown field of a setting': (catalogue('fair_share', goal({'metric': 'duties', 'moon': 1}), version=2), FIELD),
        'version of the catalogue as text': (but(LISTED, 'rule', catalogue_version='3'), FIELD), 'version zero': (but(LISTED, 'rule', catalogue_version=0), FIELD),
        'version of the contract as text': (but(REST, schema_version='2'), FIELD), 'unknown window': (but(HOURS, 'rule', window='moon'), FIELD),
        'unknown measure of advice': (catalogue('fair_share', goal({'metric': 'moon'}), version=2), FIELD),
        'unknown measure of an older goal': (but(stored('balance_goal', 'advisory', metric='duties'), 'rule', metric='moon'), FIELD),
        'unknown operator of a condition': (but(LISTED, *ONE, who={'match': 'all', 'conditions': [{**PEOPLE['conditions'][0], 'op': 'moon'}]}), FIELD),
        'switched off, with an unknown field': (but(LISTED, 'rule', on=False, moon=1), FIELD),
        'unknown field of a number': (but(LISTED, *NUMBER, moon=1), FIELD), 'unknown field of a condition': (but(LISTED, *ONE, who={'match': 'all', 'conditions': [{**PEOPLE['conditions'][0], 'moon': 1}]}), FIELD),
    }
    assert {name: said_of(body) for name, (body, _) in unknown.items()} == {name: words for name, (_, words) in unknown.items()}
    known = {
        'no kind': but(REST, 'rule', kind=...), 'kind is a number': but(REST, 'rule', kind=5), 'values of a condition are a number': but(LISTED, *ONE, who={'match': 'all', 'conditions': [{**PEOPLE['conditions'][0], 'values': 7}]}),
    }
    assert {name: said_of(body) for name, body in known.items()} == dict.fromkeys(known, 'damaged')


def test_what_is_said_of_the_check_beside_an_unknown_rule_is_true(h):
    """Two duties four hours apart: a rest of 48 hours is found broken, also of a later version; of an unknown kind nobody checks it."""
    alone(h)
    older = h.shift(h.workspace())['workspace']  # without the rule
    ident, client = store(h, REST), h.client('coordinator')
    client._transport.raise_server_exceptions = False

    def found(body):
        """In a rota made beside it: a rota is checked with the rules it began with."""
        change(h, ident, body)
        first = h.shift(h.workspace())['workspace']
        made = h.shift(first, start='2026-10-04T16:00:00+02:00', end='2026-10-04T20:00:00+02:00')['workspace']
        reply = client.get(f"/api/workspaces/{made['id']}/fix-list")
        return reply.status_code, 'MIN_REST|' + ident in reply.text
    long = but(REST, 'rule', hours=48)
    assert [found(body) for body in (long, but(long, schema_version=2), but(long, 'rule', kind='moon'))] == [(200, True), (200, True), (200, False)]
    for body in (but(LISTED, 'rule', id='moon'), but(LISTED, 'rule', catalogue_version=3)):
        change(h, ident, body, kind='catalogue')
        made = client.post('/api/commands', headers={'idempotency-key': str(uuid.uuid4())}, json={'kind': 'workspace.create', 'payload': {
            'name': 'Another rota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'base_publication_id': None, 'purpose': 'sandbox'}})
        assert (client.get(f"/api/workspaces/{older['id']}/fix-list").status_code, made.status_code) == (500, 500)


def test_staff_see_nothing_and_the_rule_of_a_private_draft_is_its_owners(h):
    from .governance_support import identity
    identity(h, 'second_coordinator', ['coordinator'])
    made = h.command('coordinator', 'workspace.create', {'name': 'Private draft', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'base_publication_id': None,
                                                         'visibility': 'private', 'purpose': 'sandbox'})['workspace']
    store(h, {**but(REST, 'rule', hours='20'), 'workspace_id': made['id']}, name='Private rule')
    pages = ['/api/home', '/api/workspaces', '/api/rules/catalogue?version=2', f"/api/workspaces/{made['id']}/fix-list", f"/api/workspaces/{made['id']}/summary"]
    seen = {role: [page for page in pages if 'may not apply as written' in h.client(role).get(page).text] for role in ('coordinator', 'second_coordinator', 'approver', 'staff')}
    assert seen == {'coordinator': [pages[1], *pages[3:]], 'second_coordinator': [], 'approver': [], 'staff': []}


def test_a_rule_that_is_damaged_only_in_the_copy_of_a_rota_has_no_notice(h):
    ident = store(h, DAMAGE['hours as text'])
    made = h.workspace()
    change(h, ident, REST)
    for page in ('/api/home', '/api/workspaces', f"/api/rules/catalogue?version=2&workspace_id={made['id']}", f"/api/workspaces/{made['id']}/fix-list"):
        assert 'may not apply as written' not in str(h.get('coordinator', page)), page


def test_only_what_protects_someone_or_may_comes_first():
    first = {name for name, body in DAMAGE.items() for said in notices(row(body, kind=kind_of(body))) if said['mandatory']}
    assert {'empty', 'hours as text', 'line is null', 'a null line beside a good one', 'lines are null', *UNKNOWN} <= first
    assert not first & {'duties as text', 'overtime as text', 'advice to spread without a scope', 'weight is a word'}
    assert notices(row(None, active=False)) == []  # switched off, it applies to nothing
    severity = [notices(row(but(HOURS, severity=None), kind='max_hours')), notices(row(HIDDEN['switched off with a negative number'], kind='catalogue'))]
    assert [said['mandatory'] for [said] in severity] == [True, False]


def test_the_default_lines_of_a_department_are_healthy():
    """They are kept beside a rule and read together with it."""
    types = [{'id': uid(30), 'name': 'Synthetic duty', 'definition': {'lead': {'most_turns': 2, 'most_turns_per': per}}} for per in ('week', 'month')]
    lines = [(version, entry, made) for version in (1, 2) for typ in types for entry, made in additions(uid(21), [typ], [], catalogue_version=version).items()]
    assert len(lines) == 8 and all(made for *_, made in lines)
    assert [(version, entry, dates) for version, entry, made in lines for dates in DATES
            if damaged(row(catalogue(entry, *made, version=version), kind='catalogue', **dates))] == []


def test_a_change_of_one_rota_that_this_version_cannot_read_is_named():
    dates = {'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}
    whole = {'id': uid(40), 'policy_id': uid(20), 'policy_name': 'A rule', 'policy_revision': 1, 'mode': 'set', 'amount': 2.0, 'line_id': None, 'number': None,
             'person_id': None, 'starts_on': None, 'ends_on': None, 'reason': 'Synthetic', 'by': uid(41), 'at': '2026-10-03T06:00:00+00:00'}
    older = {'policy_id': uid(20), 'policy_revision': 1, 'mode': 'off', 'amount': None, 'by': None, 'at': None}
    target = {'id': uid(42), 'policy_id': uid(20), 'person_id': uid(7), 'amount': 2, 'reason': 'Synthetic', 'policy_name': 'A rule', 'policy_revision': 1,
              'rule_fingerprints': ['x'], 'by': uid(41), 'at': '2026-10-03T06:00:00+00:00'}
    healthy = [whole, older, {**whole, **dates, 'line_id': uid(1), 'number': 'max', 'person_id': uid(7)}, {**whole, 'mode': 'off', 'amount': None, 'inherited_from_publication_id': uid(43)}]
    assert rule_damage.change_notices(uid(22), healthy, [target, {**target, 'inherited_from_publication_id': uid(43)}]) == []
    assert rule_damage.change_notices(uid(22), None, None) == []
    for changes, targets in (([{**whole, 'mode': 'moon'}], []), ([{**whole, 'number': 'moon'}], []), ([{**whole, 'moon': 1}], []), ([but({'x': whole}, 'x', mode=...)['x']], []),
                             ([], [{**target, 'moon': 1}])):
        [said] = rule_damage.change_notices(uid(22), changes, targets)
        assert (said['rule_id'], said['name'], said['effect'], said['mandatory'], said['workspace_id']) == (uid(20), 'A rule', 'unreadable', True, uid(22))
    assert len(rule_damage.change_notices(uid(22), ['x'], [None])) == 2
