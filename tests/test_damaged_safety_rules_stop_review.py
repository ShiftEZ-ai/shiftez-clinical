"""A rota is not submitted, approved or published beside a rule that protects someone, or may, and is damaged or of a newer version (#4546)."""
from datetime import date

import pytest

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts.rule_catalogue import RULE_CATALOGUE
from packages.contracts.schemas import RULE_DAMAGED_STOPS, RULES_DAMAGED_FIX
from packages.domain import rule_damage
from packages.domain.rule_damage import notices
from .governance_support import second_department
from .test_draft_config_items import take_all_defaults
from .test_organisation_isolation import second_organisation
from .test_rule_damage import DAMAGE, FACT, HIDDEN, HOURS, LISTED, NUMBER, ONE, REST, alone, but, catalogue, change, goal, kind_of, line, store

BOTH = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
STEPS = {'submit': 'coordinator', 'approve': 'approver', 'publish': 'coordinator'}
UNKNOWN_KIND, SWITCH_IS_NULL = DAMAGE['unknown kind'], DAMAGE['switch is null']


def reach(h, rota, step, monkeypatch):
    """The rota just before this step, as a release without the stop left it: the damage was there all along, so no input changed."""
    with monkeypatch.context() as patch:
        patch.setattr(rule_damage, 'notices', lambda _record: [])
        for before in list(STEPS)[:list(STEPS).index(step)]:
            rota = h.lifecycle(rota, before, STEPS[before])['workspace']
    return rota


def refused(h, rota, step='submit', **payload):
    status = h.detail(rota)['workspace']['status']
    error = h.command(STEPS[step], f'workspace.{step}', {'reason': 'Synthetic decision', **payload}, rota['id'], rota['revision'], status=422)['error']
    assert error['code'] == 'VALIDATION_FAILED', error
    assert h.detail(rota)['workspace']['status'] == status
    return error


@BOTH
@pytest.mark.parametrize('step', STEPS)
@pytest.mark.parametrize('name', ['unknown kind', 'switch is null'])
def test_each_step_stops_beside_a_damaged_safety_rule(h, monkeypatch, name, step):
    alone(h)
    ident = store(h, DAMAGE[name], kind=kind_of(DAMAGE[name]))
    rota = reach(h, h.shift(h.workspace())['workspace'], step, monkeypatch)
    error = refused(h, rota, step)
    assert [(one['rule_id'], one['mandatory']) for one in error['details']['rule_notices']] == [(ident, True)]
    # A rule of a newer version is never to be retired; a damaged one is.
    assert ('Do not retire it.' in error['message'], 'Retire it, then add it again.' in error['message']) == (
        (True, False) if name == 'unknown kind' else (False, True))
    assert not h.get('coordinator', '/api/publications')['publications']


def test_acknowledging_a_gap_does_not_waive_a_damaged_rule(h, monkeypatch):
    alone(h)
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'metric': 'duties', 'comparison': 'minimum', 'amount': 3},
             {'person_id': h.seed['people'][0]})
    ident = store(h, UNKNOWN_KIND)
    rota = h.shift(h.workspace())['workspace']
    [cause] = [one for one in h.get('coordinator', f"/api/workspaces/{rota['id']}/fix-list")['causes'] if one['acknowledgeable']]
    gaps = {'acknowledgements': [{'cause_id': cause['id'], 'reason': 'Acknowledge the shortfall'}]}
    assert [one['rule_id'] for one in refused(h, rota, **gaps)['details']['rule_notices']] == [ident]
    refused(h, rota, acknowledgements=[*gaps['acknowledgements'], {'cause_id': ident, 'reason': 'Accept the damaged rule'}])
    with monkeypatch.context() as patch:
        patch.setattr(rule_damage, 'notices', lambda _record: [])
        rota = h.command('coordinator', 'workspace.submit', {'reason': 'Synthetic decision', **gaps}, rota['id'], rota['revision'])['workspace']

    def decide(accept):
        return {'decisions': [{'item_id': cause['id'], 'kind': 'gap', 'accept': accept, 'reason': 'Synthetic review'}]}
    refused(h, rota, 'approve', **decide(True))
    # The rota can still go back to its coordinator.
    returned = h.command('approver', 'workspace.approve', {'reason': 'Return it', **decide(False)}, rota['id'], rota['revision'])
    assert returned['workspace']['status'] == 'draft'


def test_a_rota_in_review_can_be_reopened_and_goes_on_once_the_rule_is_replaced(h, monkeypatch):
    alone(h)
    ident = store(h, SWITCH_IS_NULL, kind='catalogue')
    rota = reach(h, h.shift(h.workspace())['workspace'], 'approve', monkeypatch)
    refused(h, rota, 'approve')
    rota = h.lifecycle(rota, 'reopen')['workspace']
    refused(h, rota)
    change(h, ident, LISTED)
    assert h.publish(rota)['workspace']['status'] == 'published'


def test_a_rule_the_check_cannot_read_at_all_is_a_refusal_and_not_an_error(h):
    alone(h)
    rota = h.shift(h.workspace())['workspace']
    ident = store(h, REST)
    for name in ('unknown rule of the catalogue', 'empty', 'line is null', 'hours as text'):
        change(h, ident, DAMAGE[name], kind=kind_of(DAMAGE[name]))
        error = h.lifecycle(rota, 'submit', status=422)['error']
        assert (error['code'], [one['rule_id'] for one in error['details']['rule_notices']]) == ('VALIDATION_FAILED', [ident]), name


def test_a_personal_limit_this_version_cannot_read_stops_it_too(h):
    alone(h)
    rota = h.shift(h.workspace())['workspace']
    ident = store(h, but(FACT, moon=1), m.SchedulingFact)
    assert [(one['rule_id'], one['source_kind']) for one in refused(h, rota)['details']['rule_notices']] == [(ident, 'fact')]


def test_only_a_rule_in_force_on_a_day_of_this_rota_stops_it(h):
    """The rota has the days 4 to 10 October; the end of a rule is the first day without it."""
    alone(h)
    rota = h.shift(h.workspace())['workspace']
    other = h.workspace('Another rota', '2026-11-01', '2026-11-08')
    ident = store(h, UNKNOWN_KIND)
    for days in ((date(2026, 9, 1), date(2026, 10, 5)), (date(2026, 10, 10), None), (date(2026, 10, 6), date(2026, 10, 7))):
        change(h, ident, UNKNOWN_KIND, starts_on=days[0], ends_on=days[1])
        refused(h, rota)
    change(h, ident, {**UNKNOWN_KIND, 'workspace_id': rota['id']})
    refused(h, rota)
    change(h, ident, UNKNOWN_KIND, status='retired', active=False)

    department = second_department(h)
    with transaction(h.app.state.engine, write=True) as db:
        second_organisation(db, 'not-a-password')
        foreign = db.query(m.Department).filter_by(name='Second organisation department (test)').one().id
    entries = iter([one['id'] for one in RULE_CATALOGUE if one['safety'] and one['id'] != 'rest_between_duties'])
    for harmless in (
            {'status': 'retired', 'active': False}, {'status': 'retired'}, {'active': False}, {'status': 'proposed'},
            {'starts_on': date(2026, 9, 1), 'ends_on': date(2026, 10, 4)}, {'starts_on': date(2026, 10, 11)},
            {'department_id': department}, {'department_id': foreign}):
        store(h, UNKNOWN_KIND, **harmless)
        body = {**SWITCH_IS_NULL, 'rule': {**SWITCH_IS_NULL['rule'], 'id': next(entries)}}  # one rule in force for an entry
        assert notices({'id': '', 'definition': body, 'kind': 'catalogue'})[0]['mandatory']
        store(h, body, **{'kind': 'catalogue', **harmless})
    store(h, {**UNKNOWN_KIND, 'workspace_id': other['id']})
    store(h, HIDDEN['switched off with a negative number'], kind='catalogue')
    store(h, DAMAGE['overtime as text'], kind='max_hours')  # damaged, and protects nobody
    store(h, REST)
    store(h, FACT, m.SchedulingFact)
    published = h.publish(rota)
    assert published['workspace']['status'] == 'published'


def test_beside_two_kinds_of_damage_the_refusal_tells_nobody_to_retire_the_wrong_rule(h):
    alone(h)
    rota = h.shift(h.workspace())['workspace']
    found = {store(h, UNKNOWN_KIND, name='Night rest'), store(h, DAMAGE['hours as text'], name='Weekend rest')}
    error = refused(h, rota)
    assert {one['rule_id'] for one in error['details']['rule_notices']} == found
    # The whole of it: neither correction of one rule alone ("Retire it", "Do not retire it"), and no name.
    assert error['message'] == f'{RULE_DAMAGED_STOPS} {RULES_DAMAGED_FIX}'
    assert 'do not retire a rule yet' in error['message']


# What a later version may write. After a rollback this version reads it beside its own.
LATER = {
    'kind': UNKNOWN_KIND, 'version of the contract': but(HOURS, schema_version=2), 'version of the contract as text': but(HOURS, schema_version='2'),
    'version of the catalogue': but(LISTED, 'rule', catalogue_version=3), 'entry of the catalogue': but(LISTED, 'rule', id='moon'),
    'field of the rule': but(HOURS, moon=1), 'field of a line': but(LISTED, *ONE, max_counts='all_work'), 'field of a number': but(LISTED, *NUMBER, moon=1),
    'kind of the settings of a line': but(LISTED, *ONE, settings={'moon': {}}), 'window of a limit': but(HOURS, 'rule', window='moon'),
    'field of advice': catalogue('fair_share', {**goal({'metric': 'duties'}), 'moon': 1}, version=2), 'measure of advice': catalogue('fair_share', goal({'metric': 'moon'}), version=2),
    'severity': but(HOURS, severity='strict'), 'rule that is off': but(LISTED, 'rule', on=False, moon=1),
}


def test_nothing_a_later_version_may_write_is_passed_over(h):
    """Also as advice, or switched off: what it says beside that is not known. Nobody is told to retire it."""
    alone(h)
    rota = h.shift(h.workspace())['workspace']
    ident = store(h, REST)
    for name, body in LATER.items():
        change(h, ident, body, kind=body['rule']['kind'] if body['rule']['kind'] in ('catalogue', 'max_hours') else 'min_rest')
        error = h.lifecycle(rota, 'submit', status=422)['error']
        assert (error['code'], [one['rule_id'] for one in error['details']['rule_notices']]) == ('VALIDATION_FAILED', [ident]), name
        assert 'Do not retire it.' in error['message'], name


@pytest.mark.parametrize('name', ['unknown kind', 'switch is null'])
def test_a_rule_only_the_rota_still_has_stops_it_until_the_rota_takes_the_rules_of_now(h, name):
    alone(h)
    ident = store(h, DAMAGE[name], kind=kind_of(DAMAGE[name]))
    rota = h.shift(h.workspace())['workspace']
    change(h, ident, DAMAGE[name], status='retired', active=False)
    error = refused(h, rota)
    assert [one['rule_id'] for one in error['details']['rule_notices']] == [ident]
    assert 'choose Use all defaults' in error['message']
    rota = take_all_defaults(h, h.detail(rota)['workspace'])
    assert h.publish(rota)['workspace']['status'] == 'published'


def test_a_default_line_kept_beside_a_rule_stops_it_too(h):
    alone(h)
    rota = h.shift(h.workspace())['workspace']
    ident = store(h, LISTED, kind='catalogue')
    with transaction(h.app.state.engine, write=True) as db:
        revision = db.get(m.Policy, ident).revision
        for ended, unknown in ((revision + 1, 'moon'), (revision, 'max_counts')):  # the first is of another version of the rule
            db.add(m.PolicySeedLine(department_id=h.seed['department_id'], policy_id=ident, policy_revision=ended, line={**line(5 + ended), unknown: 'x'}))
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    assert [one['rule_id'] for one in refused(h, rota)['details']['rule_notices']] == [ident]


def test_a_change_of_this_rota_that_cannot_be_read_stops_it(h):
    alone(h)
    rule = h.policy({'kind': 'max_duties', 'maximum': 5, 'window': 'week'})
    rota = h.shift(h.workspace())['workspace']
    rota = h.command('coordinator', 'workspace.rule_adjust', {'policy_id': rule['id'], 'mode': 'set', 'amount': 4, 'reason': 'Synthetic reason'},
                     rota['id'], rota['revision'])['workspace']
    with transaction(h.app.state.engine, write=True) as db:
        stored = db.get(m.Workspace, rota['id'])
        [saved] = stored.rule_adjustments
        stored.rule_adjustments = [{**saved, 'moon': 1}]
    assert [one['rule_id'] for one in refused(h, rota)['details']['rule_notices']] == [rule['id']]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Workspace, rota['id']).rule_adjustments = [saved]
    assert h.lifecycle(rota, 'submit')['workspace']['status'] == 'submitted'
