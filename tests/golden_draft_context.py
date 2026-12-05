"""Check rest, quota and currency across two adjacent drafts."""
import copy

from packages.domain.validation import evaluate
from tests.golden_checks import disabled, expected_findings, feasible, place, register_check, shift, solve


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

    publication = expected['published_credit']
    earlier = harness.lifecycle(harness.detail(earlier['id'])['workspace'], 'undo')['workspace']
    issued = harness.publish(harness.refresh_draft_baseline(earlier))
    published = harness.snapshot(harness.detail(wid)['workspace'])
    assert 'context_draft' not in published
    report = evaluate(published)['quota_report']
    assert report['source_publications'] == [{'publication_id': issued['publication_id'], 'sequence': 1,
                                              'workspace_id': earlier['id']}]
    [row] = [r for r in report['rows'] if r['policy_id'] == ids['quota']]
    assert (row['actual'], row['amount'], row['status']) == tuple(publication['result'])
    assert row['display'] == publication['display']
    for seed in expected['seed_robustness']['seeds']:
        solved = feasible(published, solve(published, seed))
        assert [r['person_id'] for r in shift(solved, current)['participants']] == [ids['p1']]
        assert shift(solved, prior)['participants'] == shift(published, prior)['participants']

    return {'assertions': {'rest', 'quota', 'staleness', 'published_credit', 'seed_robustness'},
            'bindings': {'rest': len(rest), 'quota': 1}}
