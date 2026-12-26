"""Two dead ends of the Schedule (#4627): Copy proposes only days the rota holds, and a place over its limit leads to a
session to move or remove, never to a rule page without that rule."""
import json

import pytest

from .test_client_autoschedule_live import node
from .test_client_unscripted_findings import _run_node

WEEK = {'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}
OCTOBER = {'starts_on': '2026-10-01', 'ends_on': '2026-11-01'}


@pytest.mark.parametrize('rota,first,last,day,presets,top', [
    # A week later fits: proposed as before.
    (OCTOBER, '2026-10-14', '2026-10-14', '2026-10-21', ['+1 day', '+1 week', '+2 weeks'], '2026-10-31'),
    # A one-week rota: the day after, and no shortcut that would only be refused.
    (WEEK, '2026-10-05', '2026-10-05', '2026-10-06', ['+1 day'], '2026-10-10'),
    # Its last day: the day before, no shortcut left.
    (WEEK, '2026-10-10', '2026-10-10', '2026-10-09', [], '2026-10-10'),
    # Sessions that start on several days: the last copy has to start in the rota too.
    (WEEK, '2026-10-05', '2026-10-08', '2026-10-06', ['+1 day'], '2026-10-07'),
    # They fill the rota: nothing to propose.
    (WEEK, '2026-10-04', '2026-10-10', '', [], '2026-10-04'),
])
def test_copy_proposes_only_days_the_rota_holds(client_modules, rota, first, last, day, presets, top):
    got = node(client_modules, 'planner_logic.js',
               f"console.log(JSON.stringify(m.copyDays({json.dumps(rota)},{json.dumps(first)},{json.dumps(last)},'2026-11-14')));")
    assert (got['day'], [label for label, _ in got['presets']], got['max']) == (day, presets, top)
    assert got['min'] == rota['starts_on']


def test_a_night_can_be_copied_to_the_last_day_of_the_rota(client_modules):
    """It belongs to the rota it starts in, so its morning after the rota's last day is no reason to leave that day out."""
    nights = [{'start': f'2026-10-{day:02}T18:00:00+00:00', 'end': f'2026-10-{day + 1:02}T06:00:00+00:00'} for day in (6, 5)]
    got = node(client_modules, 'planner_logic.js', f"""
        const days = nights => m.startDays(nights, 'Etc/GMT-2'), nights = {json.dumps(nights)};
        const may = nights => m.copyDays({json.dumps(WEEK)}, ...days(nights), '2026-11-05').max;
        console.log(JSON.stringify([days(nights), may(nights), may(nights.slice(1)), days([])]));""")
    assert got == [['2026-10-05', '2026-10-06'], '2026-10-09', '2026-10-10', []]


def test_a_place_over_its_limit_is_named_and_leads_to_a_session(client_modules):
    cause = {'id': 'c', 'level': 'must', 'sentence': 'Too many sessions at this place at the same time', 'finding_keys': ['k1'],
             'shift_ids': ['s1', 's2'], 'rule_lines': [], 'evidence': [], 'action': {'kind': 'open_line', 'scope': {}}, 'fixes': []}
    findings = [{'code': 'RESOURCE_CAPACITY', 'finding_key': 'k1', 'shift_id': 's1',
                 'detail': {'resource_id': 'room', 'scheduled_sessions': 3, 'capacity': 1}},
                {'code': 'RESOURCE_CAPACITY', 'finding_key': 'other', 'shift_id': 's9',
                 'detail': {'resource_id': 'hall', 'scheduled_sessions': 9, 'capacity': 2}}]
    got = _run_node(client_modules, 'fix_list.js', """
        const {cause, findings} = a, at = m.placeLimit(cause, findings);
        const row = m.fixRow(cause, {act: () => {}, place: () => ({line: `North room · ${at.sessions} sessions at once, limit ${at.limit}`, run: () => {}, more: []})}, {detail: false});
        const plain = m.fixRow(cause, {act: () => {}}, {detail: false});
        console.log(JSON.stringify({at, row: row.textContent, plain: plain.textContent,
          rule: m.placeLimit({...cause, rule_lines: [{rule_id: 'r'}]}, findings), none: m.placeLimit({...cause, finding_keys: ['x']}, findings)}));
        """, {'cause': cause, 'findings': findings})
    assert got['at'] == {'resource_id': 'room', 'sessions': 3, 'limit': 1}
    assert 'North room · 3 sessions at once, limit 1' in got['row'] and 'Edit session' in got['row']
    assert 'Change the rule' not in got['row'] and 'Change the rule' in got['plain']
    # A limit a rule sets keeps its rule; another cause's place is not named here.
    assert got['rule'] is None and got['none'] is None
