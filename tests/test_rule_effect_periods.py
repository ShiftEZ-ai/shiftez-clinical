"""Changed-line date sets stay exact at the supported catalogue size."""
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import rule_effects
from .test_rule_catalogue_api import approve, line, propose


@pytest.mark.parametrize('database', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_thousand_dated_lines_activate_with_exact_affected_rotas_and_audit(request, database):
    h = request.getfixturevalue(database)
    first = date(2027, 1, 1)
    last = first + timedelta(days=1998)
    early = h.workspace('First changed day', str(first), str(first + timedelta(days=1)))
    gap = h.workspace('Unchanged gap', str(first + timedelta(days=1)), str(first + timedelta(days=2)))
    late = h.workspace('Last changed day', str(last), str(last + timedelta(days=1)))
    lines = [line(numbers={'max': {'value': 5}}, starts_on=str(first + timedelta(days=2 * n)),
                  ends_on=str(first + timedelta(days=2 * n + 1))) for n in range(1000)]
    pending = propose(h, 'duties_per_week', lines)['record']
    with transaction(h.app.state.engine) as db:
        affected = rule_effects.affected_workspaces(db, SimpleNamespace(department_id=h.seed['department_id']),
                                                   [db.get(m.Policy, pending['id'])])
        assert [w.id for w in affected] == [early['id'], late['id']]
        assert gap['id'] not in {w.id for w in affected}
    activated = approve(h, pending)
    assert activated['status'] == 'active' and len(activated['definition']['rule']['lines']) == 1000
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.AuditEvent.id).where(m.AuditEvent.action == 'policy.activate',
            m.AuditEvent.target_id == pending['id']))
        versions = list(db.scalars(select(m.DefinitionHistory).where(m.DefinitionHistory.kind == 'policy',
            m.DefinitionHistory.object_id == pending['id']).order_by(m.DefinitionHistory.object_revision)))
        assert [v.snapshot['status'] for v in versions] == ['proposed', 'active']


@pytest.mark.parametrize('database', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_changed_period_query_preserves_exclusive_bounds_scope_and_open_end(request, database, monkeypatch):
    h = request.getfixturevalue(database)
    with transaction(h.app.state.engine, write=True) as db:
        rows = [m.Workspace(department_id=h.seed['department_id'], name=name,
            created_by=h.seed['identities']['coordinator'], last_edited_by=h.seed['identities']['coordinator'],
            starts_on=date.fromisoformat(start), ends_on=date.fromisoformat(end), status='draft')
            for name, start, end in [('match', '2027-01-01', '2027-01-02'),
                ('touching', '2027-01-02', '2027-01-03'), ('unscoped', '2030-01-01', '2030-01-02'),
                ('scoped', '2030-01-01', '2030-01-02')]]
        db.add_all(rows)
        db.flush()
        for periods, expected in [
            ([(date(2027, 1, 1), date(2027, 1, 2), None), (date(2028, 1, 1), None, rows[3].id)],
             [rows[0].id, rows[3].id]),
            ([(date(2028, 1, 1), None, None)], sorted([rows[2].id, rows[3].id])),
        ]:
            monkeypatch.setattr(rule_effects, 'changed_periods', lambda *_: periods)
            affected = rule_effects.affected_workspaces(db, SimpleNamespace(department_id=h.seed['department_id']), [])
            assert [w.id for w in affected] == expected


# Ending or extending a retained line (issue 2529): only the dates between its old and new end, widened by the
# longest duty-run reach before (31 run days + 2 overnight days) and the longest rest tail after, are rechecked.
START, JUNE, SEPTEMBER = date(2027, 1, 1), date(2027, 6, 1), date(2027, 9, 1)
BEFORE, AFTER = timedelta(days=33), timedelta(days=10)
APPLY = {'apply': {'value': None}}


def revise(h, entry, old_end, new_end, *, numbers=APPLY, settings=None, change=None, extra=None, version=None):
    """Activate a line (and optionally a second line), then propose it with a new end and optional other edits."""
    more = {'catalogue_version': version} if version else {}
    given = {'settings': settings} if settings else {}
    kept = line(numbers=numbers, starts_on=str(START), ends_on=old_end and str(old_end), **given)
    others = [line(who={'conditions': [{'field': 'person_ids', 'values': [h.seed['people'][1]]}]}, numbers=numbers,
                   starts_on=str(START), **given)] if extra else []
    current = approve(h, propose(h, entry, [kept, *others], **more)['record'])
    lines = [{**kept, 'ends_on': new_end and str(new_end), **(change or {})}, *({**o, **extra} for o in others)]
    return propose(h, entry, lines, policy_id=current['id'], revision=current['revision'], **more)['record']


def periods(h, pending):
    with transaction(h.app.state.engine) as db:
        return rule_effects.changed_periods(db, SimpleNamespace(department_id=h.seed['department_id']),
                                            [db.get(m.Policy, pending['id'])])


def affected(h, pending):
    with transaction(h.app.state.engine) as db:
        return {w.name for w in rule_effects.affected_workspaces(
            db, SimpleNamespace(department_id=h.seed['department_id']), [db.get(m.Policy, pending['id'])])}


def test_narrowed_margins_cover_the_longest_duty_run_overnight_duty_rest_and_spread_week():
    from math import ceil
    from packages.contracts.schemas import DUTY_RUN_MAX_DAYS, DUTY_RUN_MAX_REST_HOURS, MAX_DUTY_DURATION_MINUTES
    from packages.domain.duty_runs import rest_tail_days
    assert rule_effects.NARROWED_BEFORE == BEFORE == timedelta(days=DUTY_RUN_MAX_DAYS + ceil(MAX_DUTY_DURATION_MINUTES / 1440))
    assert rule_effects.NARROWED_AFTER == AFTER == timedelta(days=rest_tail_days(DUTY_RUN_MAX_REST_HOURS)) > timedelta(days=6)
    assert rule_effects.NARROWED_KINDS <= rule_effects.s.ALWAYS_MANDATORY_KINDS


def test_ending_an_open_line_skips_earlier_rotas_and_checks_the_ended_dates(h):
    for name, first, end in [('Jan-Apr', '2027-01-01', '2027-04-01'), ('May', '2027-05-01', '2027-06-01'),
                             ('July', '2027-07-01', '2027-08-01'), ('Later', '2030-01-01', '2030-02-01')]:
        h.workspace(name, first, end)
    pending = revise(h, 'keep_off', None, JUNE)
    assert periods(h, pending) == [(JUNE - BEFORE, None, None)]
    # May stays inside the cross-boundary margin; Jan-Apr has identical obligations before and after.
    assert affected(h, pending) == {'May', 'July', 'Later'}


@pytest.mark.parametrize('old_end,new_end', [(SEPTEMBER, JUNE), (JUNE, SEPTEMBER), (JUNE, None), (None, JUNE)],
                         ids=['shortened', 'extended', 'opened', 'ended'])
def test_shortened_and_extended_lines_emit_only_the_dates_between_both_ends(h, old_end, new_end):
    pending = revise(h, 'keep_off', old_end, new_end)
    assert periods(h, pending) == [(JUNE - BEFORE, None if None in (old_end, new_end) else SEPTEMBER + AFTER, None)]


def test_ends_beyond_the_policy_need_no_check_and_an_end_before_it_rechecks_the_old_span(h):
    pending = revise(h, 'keep_off', SEPTEMBER, JUNE)

    def policy_dates(starts_on, ends_on):
        with transaction(h.app.state.engine, write=True) as db:
            policy = db.get(m.Policy, pending['id'])
            [previous] = rule_effects.predecessor_rows(db, SimpleNamespace(department_id=h.seed['department_id']), [policy])
            for row in (policy, previous):
                row.starts_on, row.ends_on = starts_on, ends_on
    policy_dates(date(2027, 2, 1), date(2027, 4, 1))
    assert periods(h, pending) == []
    policy_dates(date(2027, 7, 1), None)
    assert periods(h, pending) == [(date(2027, 7, 1), SEPTEMBER, None)]


def test_any_other_edit_keeps_both_full_spans_and_a_mixed_batch_unions_them(h):
    pending = revise(h, 'keep_off', None, JUNE, change={'who': {'conditions': [
        {'field': 'person_ids', 'values': [h.seed['people'][0]]}]}})
    assert periods(h, pending) == [(START, JUNE, None), (START, None, None)]
    mixed = revise(h, 'people_per_session', None, JUNE, numbers={'min': {'value': 1}},
                   extra={'numbers': {'min': {'value': 2}}})
    assert periods(h, mixed) == [(START, None, None), (JUNE - BEFORE, None, None)]


@pytest.mark.parametrize('entry,kind,key,value,settings', [
    ('consecutive_duty_days', 'max_consecutive_duty_days', 'max', 31, {}),
    ('rest_after_duty_run', 'rest_after_duty_run', 'min', 168, {'run_days': 31}),
])
def test_duty_run_safety_lines_keep_the_longest_run_before_and_rest_after(h, entry, kind, key, value, settings):
    for name, first, end in [('Before run', '2027-04-01', '2027-04-29'), ('Run reaches end', '2027-04-29', '2027-05-01'),
                             ('Rest tail', '2027-09-10', '2027-09-11'), ('After tail', '2027-09-11', '2027-10-01')]:
        h.workspace(name, first, end)
    pending = revise(h, entry, SEPTEMBER, JUNE, numbers={key: {'value': value, 'level': 'mandatory'}},
                     settings={kind: {'assignment_type_ids': [h.seed['type']], **settings}}, version=2)
    assert periods(h, pending) == [(JUNE - BEFORE, SEPTEMBER + AFTER, None)]
    assert affected(h, pending) == {'Run reaches end', 'Rest tail'}


@pytest.mark.parametrize('entry,numbers,settings,old_end', [
    ('duties_per_period', {'max': {'value': 10, 'level': 'mandatory'}},
     {'block_quota': {'starts_on': '2027-01-01', 'ends_on': '2027-12-01'}}, date(2027, 12, 1)),
    ('duties_per_week', {'max': {'value': 5}}, None, None),
    ('rest_between_duties', {'min': {'value': 11}}, None, None),
    ('days_in_a_row', {'max': {'value': 5}}, None, None),
    ('fair_share', {'target': {'value': 100, 'level': 'medium'}}, {'balance_goal': {'metric': 'duties', 'aim': 'target'}}, None),
], ids=['finite-block-quota', 'weekly-count', 'rest-pair', 'run-window', 'fair-share'])
def test_quota_goal_window_and_pair_kinds_keep_full_spans(h, entry, numbers, settings, old_end):
    pending = revise(h, entry, None, JUNE, numbers=numbers, settings=settings)
    assert {(START, JUNE, None), (START, old_end, None)} <= set(periods(h, pending))


def test_inherited_level_lines_keep_full_spans(h):
    broad = line(numbers={'max': {'value': 5, 'level': 'high'}}, starts_on=str(START))
    narrow = line(who={'conditions': [{'field': 'person_ids', 'values': [h.seed['people'][0]]}]},
                  numbers={'max': {'value': 3, 'level': None}}, starts_on=str(START))
    current = approve(h, propose(h, 'duties_per_week', [broad, narrow])['record'])
    pending = propose(h, 'duties_per_week', [{**broad, 'ends_on': str(JUNE)}, narrow],
                      policy_id=current['id'], revision=current['revision'])['record']
    assert periods(h, pending) == [(START, JUNE, None), (START, None, None)]
