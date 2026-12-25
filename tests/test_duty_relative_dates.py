"""Dates relative to the duty cannot limit a rule: each one holds for every duty or for none, in the rota check and in the
solver alike. Writing one is refused with that reason; a stored one keeps every Rules read working."""
import json
from copy import deepcopy
from datetime import date, datetime, time, timedelta, timezone

import pytest
from hypothesis import given
from hypothesis import strategies as st

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from packages.contracts.schemas import CONDITION_OPERATORS, DUTY_RELATIVE_TOKENS, PolicyDefinition
from packages.domain.conditions import conditions_match
from packages.domain.cp_sat import generate
from packages.domain.duty_relative_dates import date_effect, notices
from packages.domain.validation import evaluate, finding_observations
from scripts.manage import check_rule_dates
from tests.rota_strategies import profile, uid
from tests.scheduler_departments import apply
from tests.test_postgres_roles import runtime  # noqa: F401 (the application's restricted role)
from tests.test_rule_catalogue_api import approve, line

TOKENS = sorted(DUTY_RELATIVE_TOKENS)
# What each comparison says about a duty and a range that always holds the duty's own day.
ALWAYS = {'is': True, 'within': True, 'on_or_before': True, 'on_or_after': True, 'before': False, 'after': False}


def relative(token):
    return {'kind': 'relative', 'token': token, **({'n': 3} if token.startswith('days_') else {})}


def where(token, op='within'):
    return {'match': 'all', 'conditions': [{'field': 'date', 'op': op, 'value': relative(token)}]}


def test_every_token_and_comparison_is_covered():
    assert TOKENS == ['days_after_duty', 'days_before_duty', 'duty_day', 'duty_month', 'duty_week']
    assert set(CONDITION_OPERATORS['date']) == {*ALWAYS, 'between', 'empty', 'not_empty'}


@pytest.mark.parametrize('token', TOKENS)
@pytest.mark.parametrize('week_start', [0, 6])
def test_no_comparison_ever_separates_one_day_from_another(token, week_start):
    """Two years of day and night duties, so across every week, month and year boundary."""
    data = {'organisation': {'timezone': 'Europe/London', 'week_start': week_start}}
    fixed = [relative(token), '2027-01-01']
    for offset in range(731):
        for clock in (time(8), time(23, 30)):
            start = datetime.combine(date(2026, 6, 1) + timedelta(days=offset), clock, timezone.utc)
            duty = {'id': 'duty', 'start': start.isoformat(), 'end': (start + timedelta(hours=10)).isoformat(), 'participants': [],
                    'service_ids': [], 'location_id': None, 'assignment_type_id': 'type'}
            for op, answer in ALWAYS.items():
                assert conditions_match(data, where(token, op), None, duty, None, None) is answer, (op, start)
            # Even beside a fixed date the range still reaches back to, or forward to, the duty itself.
            for pair in (fixed, fixed[::-1]):
                tree = {'conditions': [{'field': 'date', 'op': 'between', 'value': pair}]}
                assert conditions_match(data, tree, None, duty, None, None) is True, (pair, start)


@pytest.fixture
def new_year(h):
    """Empty sessions on both sides of a week, month and year boundary, one of them overnight."""
    kind = h.configure('assignment_types', {'name': 'Synthetic boundary duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 0}], 'maximum_duration_minutes': 960}})['record']['id']
    draft = h.workspace(start='2026-12-30', end='2027-01-05')
    for start, end in (('2026-12-31T08', '2026-12-31T12'), ('2026-12-31T22', '2027-01-01T06'), ('2027-01-02T08', '2027-01-02T12'),
                       ('2027-01-03T08', '2027-01-03T12'), ('2027-01-04T08', '2027-01-04T12')):
        draft = h.shift(draft, start + ':00:00+02:00', end + ':00:00+02:00', people=[], typ=kind)['workspace']
    return h.snapshot(draft)


def one_person_each(data, tree):
    """A rota under "at least one person" on these sessions: which ones the check reports, and which ones the solver fills."""
    definition = PolicyDefinition.model_validate({'rule': {'kind': 'catalogue', 'id': 'people_per_session', 'catalogue_version': 2,
        'lines': [line(numbers={'min': {'value': 1, 'level': 'mandatory'}}, where=tree)]}}).model_dump(mode='json')
    policy = {'id': '00000000-0000-4000-8000-00000000abcd', 'name': 'One person', 'kind': 'catalogue', 'status': 'active', 'active': True,
              'revision': 1, 'department_id': data['workspace']['department_id'], 'starts_on': '2020-01-01', 'ends_on': None,
              'definition': definition}
    data = {**deepcopy(data), 'policies': [policy]}
    reported = {row['shift_id'] for row in finding_observations(evaluate(deepcopy(data))) if row.get('rule_id') == policy['id']}
    result = generate(deepcopy(data), 5, workers=1, deterministic=True)
    assert result['status'] == 'candidate_feasible', result
    return reported, {row['id'] for row in apply(data, result)['shifts'] if row['participants']}


@pytest.mark.parametrize('token', TOKENS)
def test_the_check_and_the_solver_apply_it_to_every_session_or_to_none(new_year, token):
    sessions = set(new_year['focus_ids'])
    assert len(sessions) == 5
    assert one_person_each(new_year, where(token)) == one_person_each(new_year, None) == (sessions, sessions)
    reported, _ = one_person_each(new_year, where(token, 'before'))
    assert reported == set()


def test_a_fixed_date_does_select_days(new_year):
    """The same rule with real dates, so the comparison above is a finding and not a blind spot."""
    tree = {'conditions': [{'field': 'date', 'op': 'on_or_after', 'value': '2027-01-03'}]}
    reported, _ = one_person_each(new_year, tree)
    assert len(reported) == 2


def old_style(token):
    return {'name': 'Relative limit', 'owner': 'Rule coordinator', 'source': 'Synthetic rule', 'starts_on': '2020-01-01',
            'definition': {'scope': {'conditions': where(token)}, 'rule': {'kind': 'max_duties', 'maximum': 1, 'window': 'day'}}}


@pytest.mark.parametrize('token', TOKENS)
def test_writing_one_is_refused_with_the_line_and_the_reason(h, token):
    lines = [line(numbers={'max': {'value': 4, 'level': 'mandatory'}}), line(numbers={'max': {'value': 2, 'level': 'mandatory'}}, where=where(token))]
    [issue] = h.client('coordinator').post('/api/rules/catalogue/people_per_session/check',
                                           json={'catalogue_version': 2, 'lines': lines}).json()['issues']
    assert issue['field'].endswith('lines.1.where') and issue['message'] == 'Line 2: ' + s.DUTY_RELATIVE_REASON
    proposal = {'catalogue_id': 'people_per_session', 'catalogue_version': 2, 'lines': lines, 'reason': 'Relative dates'}
    refused = h.command('coordinator', 'rule.propose', proposal, status=422)['error']
    assert s.DUTY_RELATIVE_REASON in str(refused['details'])
    refused = h.command('coordinator', 'policy.create', old_style(token), status=422)['error']
    assert (refused['code'], refused['message']) == ('DUTY_RELATIVE_DATE', s.DUTY_RELATIVE_REASON)


def test_a_stored_one_keeps_the_rules_reads_working(h, monkeypatch):
    """Such a rule could be stored before this refusal, and then the whole Rules page failed."""
    monkeypatch.setattr(s, 'duty_relative_dates', lambda node: False)
    record = approve(h, h.command('coordinator', 'policy.create', old_style('duty_week'))['record'])
    monkeypatch.undo()
    page = h.get('coordinator', '/api/rules/catalogue?version=2')
    assert any(row['id'] == record['id'] for row in page['not_on_catalogue']) or any(
        row['id'] == record['id'] for entry in page['entries'] for row in entry['also_in_force'])
    applies = h.get('coordinator', f"/api/policies/applies?person_id={h.seed['people'][0]}")
    assert any(row['policy_id'] == record['id'] and row['applies'] for row in applies['rules'])


# --- What a stored one does now, said wherever it matters; nothing is changed for anyone. ---

NEVER, EVERY = 'before', 'within'


def test_rule_settings_cannot_carry_one_past_the_refusal(h):
    settings = {'balance_goal': {'distribution': 'share', 'metric': 'duties', 'within': where('duty_week')}}
    body = {'catalogue_version': 2, 'settings': settings, 'lines': [line(numbers={'target': {'value': 1, 'level': 'medium'}})]}
    [issue] = h.client('coordinator').post('/api/rules/catalogue/fair_share/check', json=body).json()['issues']
    assert issue['message'] == s.DUTY_RELATIVE_REASON
    entries = h.get('coordinator', '/api/rules/catalogue?version=2')['entries']
    current = next(row for row in entries if row['id'] == 'fair_share')['rule']
    refused = h.command('coordinator', 'rule.propose', {**body, 'catalogue_id': 'fair_share', 'reason': 'Relative dates',
                        'expected_policy_id': current['id'], 'expected_revision': current['revision']}, status=422)['error']
    assert s.DUTY_RELATIVE_REASON in str(refused['details'])


leaves = st.one_of(
    st.builds(lambda token, op: where(token, op)['conditions'][0], st.sampled_from(TOKENS), st.sampled_from(sorted(ALWAYS))),
    st.sampled_from([{'field': 'date', 'op': 'on_or_after', 'value': '2027-01-03'}, {'field': 'weekdays', 'op': 'any', 'values': ['5']},
                     {'field': 'assignment_type_ids', 'op': 'any', 'values': ['type']}]))
groups = st.builds(lambda match, rows: {'match': match, 'conditions': rows}, st.sampled_from(['all', 'any']), st.lists(leaves, min_size=1, max_size=3))
trees = st.builds(lambda match, rows: {'match': match, 'conditions': rows}, st.sampled_from(['all', 'any']),
                  st.lists(st.one_of(leaves, groups), min_size=1, max_size=3))


def without_relative(tree):
    """The same tree with every date relative to the duty left out; None: nothing is left."""
    if 'conditions' not in tree:
        return None if s.duty_relative_dates(tree) else tree
    rows = [row for child in tree['conditions'] if (row := without_relative(child))]
    return {**tree, 'conditions': rows} if rows else None


@profile(200)
@given(trees)
def test_the_stated_effect_is_what_the_real_evaluator_does(tree):
    data = {'organisation': {'timezone': 'Europe/London', 'week_start': 0}}
    held = []
    for offset in range(14):
        for kind in ('type', 'other'):
            start = datetime(2026, 12, 28, 8, tzinfo=timezone.utc) + timedelta(days=offset)
            duty = {'id': 'duty', 'start': start.isoformat(), 'end': (start + timedelta(hours=8)).isoformat(), 'participants': [],
                    'service_ids': [], 'location_id': None, 'assignment_type_id': kind}
            held.append(conditions_match(data, tree, None, duty, None, None))
    effect = date_effect(tree)
    assert (effect is None) == (not s.duty_relative_dates(tree))
    if effect == 'never':
        assert not any(held)
    elif effect == 'every_date' and without_relative(tree) is None:
        assert all(held)


@pytest.mark.parametrize('tree,effect', [
    (where('duty_week', 'before'), 'never'), (where('duty_day', 'after'), 'never'), (where('duty_month'), 'every_date'),
    ({'conditions': [*where('duty_week')['conditions'], {'field': 'weekdays', 'op': 'any', 'values': ['5']}]}, 'every_date'),
    ({'match': 'any', 'conditions': [*where('duty_week', 'before')['conditions'], {'field': 'weekdays', 'op': 'any', 'values': ['5']}]}, 'no_effect'),
    ({'conditions': [{'field': 'date', 'op': 'between', 'value': [relative('duty_day'), '2027-01-01']}]}, 'every_date'),
    ({'conditions': [{'field': 'date', 'op': 'is', 'value': '2027-01-01'}]}, None)])
def test_each_effect_by_example(tree, effect):
    assert date_effect(tree) == effect


@pytest.fixture
def store(h, monkeypatch):
    """Store rules the way they could be stored before they were refused."""
    def keep(kind, payload, approved=True):
        with monkeypatch.context() as patch:
            patch.setattr(s, 'duty_relative_dates', lambda node: False)
            reply = h.command('coordinator', kind, payload)
            if kind.startswith('person.'):
                fact = reply['fact']
                return h.command('approver', kind.replace('.propose', '.activate'), {'reason': 'Independent review'}, fact['id'], fact['revision'])['fact'] if approved else fact
            return approve(h, reply['record']) if approved else reply['record']
    return keep


def cover(op, **dates):
    return {'name': 'Synthetic cover', 'owner': 'Rule coordinator', 'source': 'Synthetic rule', 'starts_on': '2020-01-01', **dates,
            'definition': {'scope': {'conditions': where('duty_week', op)}, 'rule': {'kind': 'minimum_cover', 'minimum': 2}}}


def catalogue_cover(op):
    lines = [line(numbers={'min': {'value': 1, 'level': 'mandatory'}}),
             line(numbers={'min': {'value': 2, 'level': 'mandatory'}}, where=where('duty_week', op))]
    return {'catalogue_id': 'people_per_session', 'catalogue_version': 2, 'lines': lines, 'reason': 'Synthetic rule'}


@pytest.mark.parametrize('op,effect', [(NEVER, 'never'), (EVERY, 'every_date')])
@pytest.mark.parametrize('approved', [True, False])
@pytest.mark.parametrize('old', [True, False])
def test_the_rules_pages_say_what_it_does_now(h, store, op, effect, approved, old):
    row = store('policy.create', cover(op), approved) if old else store('rule.propose', catalogue_cover(op), approved)
    page = h.get('coordinator', '/api/rules/catalogue?version=2')
    [notice] = page['rule_notices']
    assert (notice['rule_id'], notice['effect'], notice['mandatory']) == (row['id'], effect, True)
    assert notice['line'] == (None if old else 1) and notice['status'] == ('active' if approved else 'proposed')
    assert s.DUTY_RELATIVE_EFFECTS[effect] in notice['message'] and notice['correction'] == s.DUTY_RELATIVE_FIX
    assert (s.DUTY_RELATIVE_UNPROTECTED in notice['message']) == (effect == 'never')
    assert (s.DUTY_RELATIVE_BLOCKED in notice['message']) == (not approved)
    if approved or not old:
        own = h.get('coordinator', '/api/rules/catalogue/people_per_session/detail?version=2')
        assert own['rule_notices'] == [notice]
    # What waits for approval stays with those who may read it.
    assert bool(h.get('auditor', '/api/rules/catalogue?version=2')['rule_notices']) or not approved


def test_a_waiting_one_cannot_be_approved(h, store):
    for row in (store('policy.create', cover(NEVER), False), store('rule.propose', catalogue_cover(EVERY), False)):
        for kind, payload in (('policy.activate', {'reason': 'Independent review'}),
                              ('policy.activate_many', None)):
            if payload is None:
                refused = h.command('approver', kind, {'items': [{'policy_id': row['id'], 'expected_revision': row['revision']}],
                                                       'reason': 'Independent review'}, status=422)['error']
            else:
                refused = h.command('approver', kind, payload, row['id'], row['revision'], status=422)['error']
            assert (refused['code'], refused['message']) == ('DUTY_RELATIVE_DATE', s.DUTY_RELATIVE_REASON)
        # It can still be declined.
        assert h.command('approver', 'policy.decline', {'reason': 'Choose dates'}, row['id'], row['revision'])


def test_a_stored_one_can_be_corrected_or_retired(h, store):
    row = store('rule.propose', catalogue_cover(NEVER))
    lines = deepcopy(row['definition']['rule']['lines'])
    keep = ('id', 'numbers', 'who', 'where', 'settings', 'starts_on', 'ends_on')
    lines = [{key: value for key, value in item.items() if key in keep} for item in lines]
    lines[1]['where'] = {'match': 'all', 'conditions': [{'field': 'date', 'op': 'on_or_after', 'value': '2027-01-03'}]}
    corrected = h.command('coordinator', 'rule.propose', {**catalogue_cover(NEVER), 'lines': lines,
                                                          'expected_policy_id': row['id'], 'expected_revision': row['revision']})['record']
    approve(h, corrected)
    assert h.get('coordinator', '/api/rules/catalogue?version=2')['rule_notices'] == []

    old = store('policy.create', {**cover(NEVER), 'definition': {'scope': {'conditions': where('duty_week', NEVER)},
                                                                 'rule': {'kind': 'max_duties', 'maximum': 1, 'window': 'week'}}})
    assert h.get('coordinator', '/api/rules/catalogue?version=2')['rule_notices']
    h.command('approver', 'policy.retire', {'reason': 'It never applied'}, old['id'], old['revision'])
    assert h.get('coordinator', '/api/rules/catalogue?version=2')['rule_notices'] == []


@pytest.mark.parametrize('op', [NEVER, EVERY])
def test_a_rota_says_so_beside_its_check_and_nothing_else_moves(h, store, op):
    advice = {'severity': 'advisory', 'scope': {'conditions': where('duty_week', op)}, 'rule': {'kind': 'max_duties', 'maximum': 1, 'window': 'week'}}
    row = store('policy.create', {**cover(op), 'definition': advice})
    draft = h.shift(h.workspace(), people=h.seed['people'][:1])['workspace']
    draft = h.lifecycle(draft, 'validate')['workspace']
    path = f"/api/workspaces/{draft['id']}/fix-list"
    for view in ('full', 'lean'):
        reply = h.get('coordinator', f'{path}?view={view}')
        [notice] = reply['rule_notices']
        assert (notice['rule_id'], notice['effect'], notice['mandatory']) == (row['id'], 'never' if op == NEVER else 'every_date', False)
        # A notice, not a finding: no cause, count or finding carries it, and the stored check holds nothing new.
        assert not [c for c in reply['causes'] if 'duty itself' in c['sentence']]
    assert 'rule_notices' not in draft['validation'] and h.detail(draft)['workspace']['validation_current'] is True


def test_a_mandatory_one_that_never_applies_does_not_stop_a_rota_being_submitted(h, store):
    store('policy.create', cover(NEVER))
    draft = h.lifecycle(h.shift(h.workspace())['workspace'], 'validate')['workspace']
    fix = h.get('coordinator', f"/api/workspaces/{draft['id']}/fix-list")
    assert fix['rule_notices'][0]['mandatory'] and fix['summary']['submit_blocked'] is False
    assert h.lifecycle(draft, 'submit')['workspace']['status'] == 'submitted'


def test_only_rotas_in_the_period_of_the_rule_say_so(h, store):
    store('policy.create', cover(NEVER, ends_on='2026-01-01'))
    draft = h.shift(h.workspace())['workspace']
    path = f"/api/workspaces/{draft['id']}/fix-list"
    assert h.get('coordinator', path)['rule_notices'] == []  # before the first check it reads the rules in force
    store('policy.create', cover(NEVER))
    assert len(h.get('coordinator', path)['rule_notices']) == 1
    h.lifecycle(draft, 'validate')
    assert len(h.get('coordinator', path)['rule_notices']) == 1


def test_a_rule_switched_off_is_not_named(h, store, capsys):
    row = store('policy.create', cover(EVERY))
    draft = h.shift(h.workspace())['workspace']
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Policy, row['id']).active = False
    assert h.get('coordinator', '/api/rules/catalogue?version=2')['rule_notices'] == []
    assert h.get('coordinator', f"/api/workspaces/{draft['id']}/fix-list")['rule_notices'] == []
    check_rule_dates(str(h.app.state.engine.url))
    assert capsys.readouterr().out.startswith('None found')


def test_a_rule_of_one_rota_is_named_there_only(h, store, capsys):
    own, other = h.shift(h.workspace())['workspace'], h.shift(h.workspace())['workspace']
    definition = {**cover(NEVER)['definition'], 'workspace_id': own['id']}
    row = store('policy.create', {**cover(NEVER), 'definition': definition})
    [notice] = h.get('coordinator', f"/api/workspaces/{own['id']}/fix-list")['rule_notices']
    assert (notice['rule_id'], notice['workspace_id']) == (row['id'], own['id'])
    assert h.get('coordinator', f"/api/workspaces/{other['id']}/fix-list")['rule_notices'] == []
    assert h.get('coordinator', '/api/rules/catalogue?version=2')['rule_notices'] == []
    check_rule_dates(str(h.app.state.engine.url))
    assert f"| only in the rota {own['name']} ({own['id']})" in capsys.readouterr().out


def test_the_rules_a_rota_was_planned_with_name_personal_limits_too(h, monkeypatch):
    limit = {'kind': 'workload', 'catalogue_id': 'workload_limit', 'catalogue_version': 2, 'person_id': h.seed['people'][0], 'reason': 'Synthetic limit',
             'line': line(numbers={'max': {'value': 2, 'level': 'mandatory'}}, where=where('duty_week', NEVER), settings={'max_duties': {'window': 'week'}})}
    with monkeypatch.context() as patch:
        patch.setattr(s, 'duty_relative_dates', lambda node: False)
        fact = h.command('coordinator', 'person.workload.propose', limit)['fact']
        h.command('approver', 'person.workload.activate', {'reason': 'Independent review'}, fact['id'], fact['revision'])
    live = h.get('coordinator', '/api/rules/catalogue?version=2')['rule_notices']
    draft = h.workspace()
    captured = h.get('coordinator', f"/api/rules/catalogue?version=2&workspace_id={draft['id']}")['rule_notices']
    assert [(notice['rule_id'], notice['effect'], notice['mandatory']) for notice in captured] == [(fact['id'], 'never', True)]
    assert captured == live


def test_describing_a_rule_never_changes_it():
    policy = {'id': 'rule', 'name': 'Synthetic', 'status': 'active', 'starts_on': '2026-01-01', 'ends_on': None, 'definition': {'rule': {
        'kind': 'catalogue', 'id': 'people_per_session', 'catalogue_version': 2, 'on': True, 'settings': {},
        'lines': catalogue_cover(EVERY)['lines']}}}
    before = deepcopy(policy)
    [notice] = notices(policy)
    assert policy == before and (notice['line'], notice['effect']) == (1, 'every_date')
    assert notices({**policy, 'definition': {'rule': {**policy['definition']['rule'], 'on': False}}}) == []


def test_the_host_command_names_each_one_and_writes_nothing(h, store, capsys):
    from sqlalchemy import func, select
    url = str(h.app.state.engine.url)
    check_rule_dates(url)
    assert capsys.readouterr().out.startswith('None found')
    waiting, active = store('rule.propose', catalogue_cover(EVERY), False), store('policy.create', cover(NEVER))

    def rows():
        with h.app.state.engine.connect() as db:
            return [db.execute(select(func.count(), func.sum(cls.revision)).select_from(cls)).one() for cls in (m.Policy, m.AuditEvent)]
    before = rows()
    check_rule_dates(url)
    said = capsys.readouterr().out.splitlines()
    [first] = [text for text in said if active['id'] in text]
    [second] = [text for text in said if waiting['id'] in text]
    assert 'the whole rule | active | mandatory | never applies' in first
    assert 'line 2 | waiting for approval | mandatory | applies on every date' in second
    assert said[-1].startswith('2 rule lines') and rows() == before
    unmet = store('policy.create', {**cover(NEVER), 'definition': {'severity': 'advisory', 'scope': {'conditions': where('duty_week', NEVER)},
                                                                   'rule': {'kind': 'supervision_continuity', 'minimum_pairings': 1}}})
    check_rule_dates(url)
    [third] = [text for text in capsys.readouterr().out.splitlines() if unmet['id'] in text]
    assert 'the whole rule | active | advisory | can never be met' in third


def test_a_personal_limit_is_described_and_refused_like_a_rule(h, monkeypatch, capsys):
    person = h.seed['people'][0]
    limit = {'kind': 'workload', 'catalogue_id': 'workload_limit', 'catalogue_version': 2, 'person_id': person, 'reason': 'Synthetic limit',
             'line': line(numbers={'max': {'value': 2, 'level': 'mandatory'}}, where=where('duty_week', EVERY),
                          settings={'max_duties': {'window': 'week'}})}
    with monkeypatch.context() as patch:
        patch.setattr(s, 'duty_relative_dates', lambda node: False)
        fact = h.command('coordinator', 'person.workload.propose', limit)['fact']
    [notice] = h.get('coordinator', '/api/rules/catalogue?version=2')['rule_notices']
    assert (notice['source_kind'], notice['person_id'], notice['rule_id'], notice['effect']) == ('fact', person, fact['id'], 'every_date')
    check_rule_dates(str(h.app.state.engine.url))
    assert 'line 1 | waiting for approval | mandatory | applies on every date' in capsys.readouterr().out
    refused = h.command('approver', 'person.workload.activate', {'reason': 'Independent review'}, fact['id'], fact['revision'], status=422)['error']
    assert refused['code'] == 'DUTY_RELATIVE_DATE'
    h.command('approver', 'person.workload.decline', {'reason': 'Choose dates'}, fact['id'], fact['revision'])
    assert h.get('coordinator', '/api/rules/catalogue?version=2')['rule_notices'] == []


def test_the_host_command_says_what_it_looked_at_and_refuses_an_empty_database(h, tmp_path, capsys):
    from sqlalchemy import create_engine, func, select
    with h.app.state.engine.connect() as db:
        rules = sum(db.scalar(select(func.count()).select_from(cls).where(cls.status.in_(('active', 'proposed')))) for cls in (m.Policy, m.SchedulingFact))
    assert rules
    check_rule_dates(str(h.app.state.engine.url))
    assert capsys.readouterr().out == f"None found: 1 organisation and {rules} rule{'' if rules == 1 else 's'} checked, personal limits included.\n"
    for name, tables in (('blank.db', []), ('empty.db', None)):
        engine = create_engine(f'sqlite:///{tmp_path / name}')
        m.Base.metadata.create_all(engine, tables=tables)
        engine.dispose()
        with pytest.raises(SystemExit, match='^Not checked: this database holds no organisation'):
            check_rule_dates(f'sqlite:///{tmp_path / name}')
    assert capsys.readouterr().out == ''


def two_organisations(pg, monkeypatch):
    """Each organisation with one such rule and one such personal limit: {organisation name: [their ids]}."""
    from tests.test_organisation_isolation import second_organisation
    person = pg.seed['people'][0]
    with monkeypatch.context() as patch:
        patch.setattr(s, 'duty_relative_dates', lambda node: False)
        rule = approve(pg, pg.command('coordinator', 'policy.create', cover(NEVER))['record'])
        fact = pg.command('coordinator', 'person.workload.propose', {'kind': 'workload', 'catalogue_id': 'workload_limit', 'catalogue_version': 2,
            'person_id': person, 'reason': 'Synthetic limit', 'line': line(numbers={'max': {'value': 2, 'level': 'mandatory'}},
                where=where('duty_week', EVERY), settings={'max_duties': {'window': 'week'}})})['fact']
        fact = pg.command('approver', 'person.workload.activate', {'reason': 'Independent review'}, fact['id'], fact['revision'])['fact']
    with transaction(pg.app.state.engine, write=True) as db:
        other = second_organisation(db, None)
        names = [db.get(m.Organisation, key).name for key in (pg.seed['organisation_id'], other['organisation_id'])]
        copies = []
        for source, changes in ((db.get(m.Policy, rule['id']), {}), (db.get(m.SchedulingFact, fact['id']), {'person_id': other['people'][0]})):
            values = {c.key: getattr(source, c.key) for c in source.__mapper__.column_attrs if c.key not in ('id', 'seq')}
            copies.append(type(source)(**{**values, 'department_id': other['department_id'], **changes}))
        db.add_all(copies)
        db.flush()
        return dict(zip(names, ([rule['id'], fact['id']], [row.id for row in copies])))


def stored_rows(engine):
    """Everything a write could have left behind: the rows, their revisions and the audit log."""
    from sqlalchemy import func, select
    with engine.connect() as db:
        return [db.execute(select(func.count(), func.sum(cls.revision)).select_from(cls)).one()
                for cls in (m.Organisation, m.Department, m.Policy, m.SchedulingFact, m.AuditEvent)]


def listed(said, organisations):
    return {name: sorted(key for key in keys if any(text.startswith(name + ' | ') and f'({key})' in text for text in said)) for name, keys in organisations.items()}


@pytest.fixture
def migrator(pg):
    """The host's role for manage.py (infra/database-roles.sql): it owns the schema and is no superuser."""
    import os
    import secrets
    import uuid
    from sqlalchemy import text
    from sqlalchemy.engine import make_url
    if os.getenv('ROTA_ALLOW_TEST_ROLES') != 'yes':
        pytest.fail('ROTA_ALLOW_TEST_ROLES=yes is required: this creates and drops one random test-only PostgreSQL role')
    engine, name, password = pg.app.state.engine, 'rota_migrator_' + uuid.uuid4().hex, secrets.token_hex(32)
    with engine.begin() as db:
        schema, owner = db.execute(text('SELECT current_schema(), current_user')).one()
        tables = db.scalars(text('SELECT tablename FROM pg_tables WHERE schemaname = :schema'), {'schema': schema}).all()
        db.execute(text("SELECT set_config('rota.test_role_password', :secret, true)"), {'secret': password})
        db.execute(text(f'CREATE ROLE {name} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS'))
        db.execute(text(f"DO $$ BEGIN EXECUTE format('ALTER ROLE %I PASSWORD %L', '{name}', current_setting('rota.test_role_password')); END $$"))
        db.execute(text(f'ALTER SCHEMA {schema} OWNER TO {name}'))
        for table in tables:
            db.execute(text(f'ALTER TABLE {schema}."{table}" OWNER TO {name}'))
    try:
        yield make_url(pg.settings.database_url).set(username=name, password=password).render_as_string(hide_password=False)
    finally:
        with engine.begin() as db:
            db.execute(text(f'REASSIGN OWNED BY {name} TO "{owner}"'))
            db.execute(text(f'DROP OWNED BY {name}'))
            db.execute(text(f'DROP ROLE {name}'))


@pytest.mark.postgres
def test_the_host_command_names_every_organisations_rules_on_postgresql(pg, migrator, monkeypatch, capsys):
    """As the role that runs manage.py there; it can write nothing, from its first transaction on."""
    from sqlalchemy import event
    from sqlalchemy.engine import Engine, make_url
    role = make_url(migrator).username
    check_rule_dates(migrator)
    assert capsys.readouterr().out.startswith('None found: 1 organisation and ')
    organisations = two_organisations(pg, monkeypatch)
    before, refused = stored_rows(pg.app.state.engine), {}

    def write(connection, cursor, statement, *_):
        for table in ('organisations', 'policies', 'scheduling_facts'):
            if connection.engine.url.username == role and f'FROM {table}' in statement:
                with connection.connection.cursor() as other:
                    other.execute('SAVEPOINT attempt')
                    try:
                        other.execute(f'UPDATE {table} SET revision = revision')
                    except Exception as error:
                        refused.setdefault(table, set()).add(error.sqlstate)
                    else:
                        refused.setdefault(table, set()).add('written')
                    other.execute('ROLLBACK TO SAVEPOINT attempt')
    event.listen(Engine, 'before_cursor_execute', write)
    try:
        check_rule_dates(migrator)
    finally:
        event.remove(Engine, 'before_cursor_execute', write)
    said = capsys.readouterr().out.splitlines()
    assert listed(said, organisations) == {name: sorted(keys) for name, keys in organisations.items()}
    assert len(said) == 5 and said[-1].startswith('4 rule lines with a date relative to the duty: 2 organisations and ')
    assert refused == dict.fromkeys(('organisations', 'policies', 'scheduling_facts'), {'25006'})  # read_only_sql_transaction
    assert stored_rows(pg.app.state.engine) == before


@pytest.mark.postgres
@pytest.mark.parametrize('table', ['organisations', 'departments', 'policies', 'scheduling_facts'])
def test_the_host_command_never_takes_hidden_rows_for_none(pg, migrator, runtime, monkeypatch, capsys, table):  # noqa: F811
    """Row security that hides a table fails the command, for the owner and for the application's restricted role alike."""
    organisations = two_organisations(pg, monkeypatch)
    restricted = runtime.settings.database_url
    for url in (migrator, restricted):  # nothing is hidden yet
        check_rule_dates(url)
        assert listed(capsys.readouterr().out.splitlines(), organisations) == {name: sorted(keys) for name, keys in organisations.items()}
    with pg.app.state.engine.begin() as db:
        db.exec_driver_sql(f'ALTER TABLE {table} ENABLE ROW LEVEL SECURITY')
        db.exec_driver_sql(f'ALTER TABLE {table} FORCE ROW LEVEL SECURITY')
    for url in (migrator, restricted):
        with pytest.raises(SystemExit) as refused:
            check_rule_dates(url)
        assert refused.value.code.startswith('Not checked: this database role may not read every rule')
        assert 'None found' not in capsys.readouterr().out


def test_the_host_command_reads_a_schema_older_than_this_release(tmp_path, capsys):
    """It names its columns, so columns a later migration adds are not asked for."""
    import sqlite3
    path = tmp_path / 'older.db'
    with sqlite3.connect(path) as db:
        db.executescript("""
            CREATE TABLE organisations (id TEXT, name TEXT); CREATE TABLE departments (id TEXT, name TEXT, organisation_id TEXT);
            CREATE TABLE policies (id TEXT, department_id TEXT, name TEXT, kind TEXT, status TEXT, active BOOLEAN, starts_on DATE, ends_on DATE, definition JSON);
            CREATE TABLE scheduling_facts (id TEXT, department_id TEXT, kind TEXT, person_id TEXT, status TEXT, "on" BOOLEAN,
                starts_on DATE, ends_on DATE, data JSON);
            INSERT INTO organisations VALUES ('o', 'Synthetic organisation'); INSERT INTO departments VALUES ('d', 'Synthetic department', 'o');""")
        db.execute("INSERT INTO policies VALUES ('p', 'd', 'Synthetic cover', 'minimum_cover', 'active', 1, '2020-01-01', NULL, ?)",
                   (json.dumps(cover(NEVER)['definition']),))
        # An offer from before offers could belong to one request: its cap is a mandatory limit.
        offer = {'catalogue_id': 'overtime_offers', 'catalogue_version': 1, 'overtime_duty_cap': 1, 'line': line(
            numbers={'apply': {'value': None, 'level': 'medium'}}, where=where('duty_week', NEVER), starts_on='2026-01-01', ends_on='2026-02-01')}
        db.execute("INSERT INTO scheduling_facts VALUES ('f', 'd', 'overtime_offer', ?, 'active', 1, '2026-01-01', '2026-02-01', ?)", (uid('q'), json.dumps(offer)))
    before = path.read_bytes()
    check_rule_dates(f'sqlite:///{path}')
    said = capsys.readouterr().out
    assert 'Synthetic organisation | Synthetic department | Synthetic cover (p) | the whole rule | active | mandatory | never applies' in said
    assert '(f) | line 1 | active | mandatory | never applies | from 2026-01-01 until 2026-02-01' in said
    assert path.read_bytes() == before


def test_the_rota_list_and_home_say_so_at_once_and_stop_when_it_is_retired(h, store):
    draft = h.shift(h.workspace())['workspace']
    advice = {'scope': {'conditions': where('duty_week', NEVER)}, 'rule': {'kind': 'max_duties', 'maximum': 1, 'window': 'week'}}
    client = h.client('coordinator')

    def said():
        # As the page reads them: with the tag of the reply it holds, so an unchanged tag would keep an old answer.
        reply = client.get('/api/workspaces', headers={'If-None-Match': said.tag} if said.tag else {})
        assert reply.status_code == 200
        said.tag = reply.headers['ETag']
        rota = next(row for row in reply.json()['workspaces'] if row['id'] == draft['id'])
        home = [row for row in h.get('coordinator', '/api/home')['attention'] if row['key'] == 'rule_problems']
        return [n['rule_id'] for n in rota.get('rule_notices', [])], [(row['count'], row['sample'][0]['rule_id']) for row in home]
    said.tag = None
    assert said() == ([], [])
    row = store('policy.create', {**cover(NEVER), 'definition': advice})
    assert said() == ([row['id']], [(1, row['id'])])
    h.command('approver', 'policy.retire', {'reason': 'It never applied'}, row['id'], row['revision'])
    assert said() == ([], [])


def test_a_rota_list_kept_from_the_release_before_is_read_again(h, store, monkeypatch):
    """That release sent no notices: its tag must not confirm the list it left in a browser."""
    from apps.api.services import workspace_reads
    store('policy.create', cover(NEVER))
    h.shift(h.workspace())
    client, tagged = h.client('coordinator'), workspace_reads.revision_etag
    with monkeypatch.context() as patch:
        patch.setattr(workspace_reads, 'revision_etag', lambda name, *values: tagged(name.replace('workspace-list-6', 'workspace-list'), *values))
        kept = client.get('/api/workspaces').headers['ETag']
    reply = client.get('/api/workspaces', headers={'If-None-Match': kept})
    assert reply.status_code == 200 and reply.json()['workspaces'][0]['rule_notices']


def test_a_fix_list_without_one_says_so(h, store):
    """An empty list, not a missing one: a page that holds an older answer replaces it."""
    row = store('policy.create', {**cover(NEVER), 'definition': {  # not a safety rule, so one person can retire it
        'scope': {'conditions': where('duty_week', NEVER)}, 'rule': {'kind': 'max_duties', 'maximum': 1, 'window': 'week'}}})
    draft = h.shift(h.workspace())['workspace']
    path = f"/api/workspaces/{draft['id']}/fix-list?view=lean"
    assert len(h.get('coordinator', path)['rule_notices']) == 1
    h.command('approver', 'policy.retire', {'reason': 'It never applied'}, row['id'], row['revision'])
    assert h.get('coordinator', path)['rule_notices'] == []


def test_home_says_it_to_everyone_who_may_read_the_rules_and_to_nobody_else(h, store):
    from .test_home import identity
    row = store('policy.create', cover(NEVER))
    identity(h, 'programme', ['programme_lead'])
    for role in ('coordinator', 'approver', 'auditor', 'programme', 'staff', 'credentialer'):
        said = [item['sample'][0]['rule_id'] for item in h.get(role, '/api/home')['attention'] if item['key'] == 'rule_problems']
        assert said == ([] if role in ('staff', 'credentialer') else [row['id']]), role


def test_a_personal_limit_is_explained_to_those_who_read_the_rules_only(h, store):
    person = h.seed['people'][0]
    fact = store('person.workload.propose', {'kind': 'workload', 'catalogue_id': 'workload_limit', 'catalogue_version': 2, 'person_id': person,
        'reason': 'Synthetic limit', 'line': line(numbers={'max': {'value': 2, 'level': 'mandatory'}}, where=where('duty_week', NEVER),
                                                  settings={'max_duties': {'window': 'week'}})})
    path = f'/api/people/{person}/scheduling-facts'
    [notice] = h.get('coordinator', path)['rule_notices']
    assert (notice['rule_id'], notice['person_id'], notice['effect']) == (fact['id'], person, 'never')
    assert 'rule_notices' not in h.get('staff', path)


@pytest.mark.parametrize('ending', ['ended', 'retired', 'declined'])
def test_a_personal_limit_that_has_ended_is_explained_in_the_record_a_retired_one_is_not(h, store, ending):
    """An older published rota names it, and Open rule leads to the person's record."""
    person = h.seed['people'][0]
    dates = {'starts_on': '2026-09-01', 'ends_on': '2026-10-01'} if ending == 'ended' else {}
    fact = store('person.workload.propose', {'kind': 'workload', 'catalogue_id': 'workload_limit', 'catalogue_version': 2, 'person_id': person,
        'reason': 'Synthetic limit', 'line': line(numbers={'max': {'value': 2, 'level': 'mandatory'}}, where=where('duty_week', NEVER),
                                                  settings={'max_duties': {'window': 'week'}}, **dates)}, ending != 'declined')
    if ending != 'ended':
        h.command('approver', 'person.workload.' + {'retired': 'retire', 'declined': 'decline'}[ending], {'reason': 'It never applied'}, fact['id'], fact['revision'])
    read = h.get('coordinator', f'/api/people/{person}/scheduling-facts')
    assert [row['id'] for row in read['active' if ending == 'ended' else 'history']] == [fact['id']]
    assert [notice['rule_id'] for notice in read['rule_notices']] == ([fact['id']] if ending == 'ended' else [])


def test_a_line_that_has_ended_is_explained_on_its_rule_page(h, store):
    """An older rota names it, and Open rule leads to this page."""
    body = catalogue_cover(NEVER)
    body['lines'][1]['ends_on'] = '2026-10-05'
    row = store('rule.propose', body)
    assert h.get('coordinator', '/api/rules/catalogue?version=2&day=2026-10-10')['rule_notices'] == []
    own = h.get('coordinator', '/api/rules/catalogue/people_per_session/detail?version=2&day=2026-10-10')['rule_notices']
    assert [(notice['rule_id'], notice['line']) for notice in own] == [(row['id'], 1)]
