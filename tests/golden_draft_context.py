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


@register_check
def check_partial_draft_context(data, ids, spec):
    expected = spec['expect']
    current, preferred = ids['early'], ids['p0']
    external = {row['id'] for row in data['shifts']} - {current}
    context = expected['context_draft']
    assert {ids[key] for key in context['included']} <= external
    assert ids[context['replaced']] not in external

    harness = spec['_harness']
    workspace = harness.detail(ids['workspace'])['workspace']
    findings = harness.lifecycle(workspace, 'validate')['validation']['findings']
    bindings = {key: sum(row['code'] == code and row['rule_id'] == ids[key] and row['person_id'] == preferred
                         and row['severity'] == 'error' for row in findings)
                for key, code in expected['findings'].items()}
    assert all(bindings.values()), findings

    open_draft = copy.deepcopy(data)
    open_draft.pop('_person_rows', None)
    place(open_draft, current, [])
    without_uncovered = {**open_draft, 'shifts': [row for row in open_draft['shifts']
                                                 if row['id'] != ids['published_uncovered']]}

    def scheduled_person(value, seed):
        result = solve(value, seed)
        assert result['solver_status'] in {'OPTIMAL', 'FEASIBLE'}, result
        [participant] = shift(feasible(value, result), current)['participants']
        return participant['person_id']

    seeds = expected['seed_robustness']['seeds']
    for seed in seeds:
        assert scheduled_person(open_draft, seed) == ids['p1']
        assert scheduled_person(without_uncovered, seed) == preferred
    # Each rule must independently keep the preferred clinician off the later duty.
    for key in bindings:
        isolated = open_draft
        for other in bindings.keys() - {key}:
            isolated = disabled(isolated, ids[other])
        assert scheduled_person(isolated, seeds[0]) == ids['p1'], key

    return {'assertions': {'context_draft', 'findings', 'seed_robustness'}, 'bindings': bindings}
