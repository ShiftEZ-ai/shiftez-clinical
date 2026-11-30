"""Check rest, quota and currency across two adjacent drafts."""
import copy

from packages.domain.validation import evaluate
from tests.golden_checks import disabled, expected_findings, feasible, place, register_check, shift, solve
from tests.test_draft_catalogue_safety import catalogue, change_place, finding


@register_check
def check_draft_context(data, ids, spec):
    expected = spec['expect']
    prior, current = ids['night'], ids['early']
    assert set(data['focus_ids']) == {current}
    assert shift(data, prior)['workspace_id'] == ids['earlier']

    forced = copy.deepcopy(data)
    forced.pop('_person_rows', None)
    place(forced, current, [ids['p0']])
    rest = expected_findings(forced, ids, expected['rest'], 'rest')
    assert rest and not expected_findings(disabled(forced, ids['rest']), ids, expected['rest'], 'rest')

    def quota_actual(value):
        [row] = [row for row in evaluate(value)['quota_report']['rows'] if row['policy_id'] == ids['quota']]
        return row['actual']

    without = {**data, 'shifts': [shift(data, current)]}
    without.pop('context_draft')
    without.pop('_person_rows', None)
    assert quota_actual(data) == expected['quota']['actual']
    assert quota_actual(without) == expected['quota']['without_context']

    for seed in expected['seed_robustness']['seeds']:
        result = solve(data, seed)
        solved = feasible(data, result)
        assert [row['person_id'] for row in shift(solved, current)['participants']] == [ids['p1']]
        assert shift(solved, prior)['participants'] == shift(data, prior)['participants']

    harness = spec['_harness']
    wid = ids['workspace']
    path = f'/api/workspaces/{wid}?view=compact'
    workspace = harness.detail(wid)['workspace']
    harness.lifecycle(workspace, 'validate')
    before = harness.get('coordinator', path)
    assert before['health']['fresh']
    change = expected['staleness']
    earlier = harness.detail(ids[change['earlier']])['workspace']
    harness.command('coordinator', 'shift.action', {
        'workspace_id': earlier['id'], 'action': change['edit'], 'shift_ids': [ids[change['session']]],
        'reason': 'Changed the earlier duty'}, revision=earlier['revision'])
    after = harness.get('coordinator', path)
    assert after['workspace']['revision'] == before['workspace']['revision']
    assert after['current_fingerprint'] != before['current_fingerprint']
    assert not after['health']['fresh']

    return {'assertions': {'rest', 'quota', 'staleness', 'seed_robustness'},
            'bindings': {'rest': len(rest), 'quota': 1}}


@register_check
def check_draft_catalogue_safety(data, ids, spec):
    h, expected = spec['_harness'], spec['expect']
    duty = catalogue(h, 'assignment_types', ids['duty_type'])
    room = catalogue(h, 'locations', ids['place'])
    draft = h.detail(ids['workspace'])['workspace']
    before = h.lifecycle(draft, 'validate')['workspace']
    assert finding(before['validation'], 'COVERAGE_GAP', required=expected['retained']['minimum'],
                   available=expected['retained']['available'])
    assert not finding(before['validation'], 'RESOURCE_CAPACITY')
    path = f"/api/workspaces/{ids['workspace']}?view=compact"
    assert h.get('coordinator', path)['health']['fresh']

    def change_type(row, minimum):
        fields = {key: row[key] for key in ('name', 'description', 'starts_on')}
        definition = {**row['definition'], 'requirements': [
            {**row['definition']['requirements'][0], 'minimum': minimum}]}
        return h.configure('assignment_types', {**fields, 'definition': definition},
                           row['id'], row['revision'])['record']

    tighter = expected['tightened']
    duty = change_type(duty, tighter['minimum'])
    room = change_place(h, room, capacity=tighter['capacity'])
    assert h.get('coordinator', path)['health']['fresh'] == (not expected['staleness'])
    tightened = h.lifecycle(before, 'validate')['workspace']
    assert finding(tightened['validation'], 'COVERAGE_GAP', required=tighter['minimum'], available=tighter['available'])
    assert finding(tightened['validation'], 'RESOURCE_CAPACITY', resource_id=room['id'],
                   capacity=tighter['capacity'], scheduled_sessions=tighter['scheduled_sessions'])

    retained = expected['retained']
    change_type(duty, retained['department_minimum'])
    change_place(h, room, capacity=retained['department_capacity'])
    checked = h.lifecycle(tightened, 'validate')['workspace']
    assert finding(checked['validation'], 'COVERAGE_GAP', required=retained['minimum'], available=retained['available'])
    assert not finding(checked['validation'], 'RESOURCE_CAPACITY')
    snapshot = h.snapshot(checked)
    assert snapshot['baseline']['snapshot_hash'] == data['baseline']['snapshot_hash']
    assert snapshot['place_capacity']['limits'][room['id']] == retained['capacity']
    for seed in expected['seed_robustness']['seeds']:
        solved = feasible(snapshot, solve(snapshot, seed))
        assert {row['person_id'] for row in shift(solved, ids['duty'])['participants']} == {ids['p0'], ids['p1']}

    return {'assertions': {'tightened', 'retained', 'staleness', 'seed_robustness'},
            'bindings': {'cover': 1, 'place_capacity': 1}}
