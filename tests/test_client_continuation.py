"""The later draft check in an auto-schedule review (continuation.ts): which drafts it offers, the request it sends
(the proposal Apply would send, absent selection meaning all), the key a result belongs to, the live changes that
clear it and the outcome each answer or refusal shows. The real compiled module in Node (logic only, no DOM)."""
import json
import subprocess


def run(client_modules, expression, *args):
    """The module's `m` and the JSON arguments `a` in one Node process: the expression's value, as JSON."""
    script = (f"const m=await import({json.dumps((client_modules/'continuation.js').as_uri())});"
              f"const a=JSON.parse(process.argv[1]);console.log(JSON.stringify({expression}));")
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps(args)],
                         capture_output=True, text=True, check=True, timeout=15)
    return json.loads(out.stdout)


JOB = {'id': 'job-1', 'workspace_id': 'early'}


def test_only_current_drafts_that_read_this_one_are_offered(client_modules):
    rows = [{'id': 'later', 'status': 'draft', 'context_draft_id': 'early'},
            {'id': 'archived', 'status': 'draft', 'archived_at': '2026-01-01T00:00:00Z', 'context_draft_id': 'early'},
            {'id': 'submitted', 'status': 'submitted', 'context_draft_id': 'early'},
            {'id': 'other', 'status': 'draft', 'context_draft_id': 'elsewhere'},
            {'id': 'unlinked', 'status': 'draft', 'context_draft_id': None},
            {'id': 'early', 'status': 'draft', 'context_draft_id': 'early'}]
    assert run(client_modules, 'm.laterDrafts(a[0],"early").map(w=>w.id)', rows) == ['later']


def test_the_request_is_the_apply_payload_with_both_revisions(client_modules):
    every = run(client_modules, 'm.continuationInput(a[0],undefined,4,"later",9)', JOB)
    assert every['proposal']['workspace_id'] == 'early' and every['proposal']['job_id'] == 'job-1'
    assert 'addition_indexes' not in every['proposal'] and 'removal_indexes' not in every['proposal']  # absent: all
    assert every['proposal']['reason']
    assert {k: every[k] for k in ('earlier_revision', 'later_workspace_id', 'later_revision')} == {
        'earlier_revision': 4, 'later_workspace_id': 'later', 'later_revision': 9}
    chosen = run(client_modules, 'm.continuationInput(a[0],a[1],4,"later",9).proposal', JOB,
                 {'addition_indexes': [2, 0], 'removal_indexes': []})
    assert chosen['addition_indexes'] == [2, 0] and chosen['removal_indexes'] == []


def test_a_result_key_changes_with_selection_draft_or_revision_but_not_order(client_modules):
    keys = run(client_modules, 'a[1].map(([pick,e,l,r])=>m.continuationKey(m.continuationInput(a[0],pick??undefined,e,l,r)))', JOB, [
        [{'addition_indexes': [0, 2], 'removal_indexes': [1]}, 4, 'later', 9],
        [{'addition_indexes': [2, 0], 'removal_indexes': [1]}, 4, 'later', 9],  # same selection, other order
        [{'addition_indexes': [0], 'removal_indexes': [1]}, 4, 'later', 9],
        [None, 4, 'later', 9],  # all
        [{'addition_indexes': [0, 2], 'removal_indexes': [1]}, 5, 'later', 9],
        [{'addition_indexes': [0, 2], 'removal_indexes': [1]}, 4, 'later', 10],
        [{'addition_indexes': [0, 2], 'removal_indexes': [1]}, 4, 'another', 9],
    ])
    assert keys[0] == keys[1]
    assert len(set(keys[1:])) == 6


def test_a_live_change_to_either_draft_clears_the_result(client_modules):
    cases = [None, [], [{'scope': 'workspace', 'id': 'later'}], [{'scope': 'workspace', 'id': 'early'}],
             [{'scope': 'workspace', 'id': None}], [{'scope': 'workspace', 'id': 'unrelated'}],
             [{'scope': 'people', 'id': None}, {'scope': 'jobs', 'id': 'job-1'}]]
    assert run(client_modules, 'a[0].map(c=>m.touchesDrafts(c,["early","later"]))', cases) == [
        True, False, True, True, True, False, False]


def test_each_answer_and_refusal_has_its_own_outcome(client_modules):
    replies = [{'status': s, 'solver_status': 'UNKNOWN', 'earlier_revision': 1, 'later_revision': 1}
               for s in ('feasible', 'requirements_conflict', 'inconclusive')]
    assert run(client_modules, 'a[0].map(r=>m.continuationOutcome(r))', replies) == [
        'feasible', 'requirements_conflict', 'inconclusive']
    codes = ['STALE_REVISION', 'STALE_INPUTS', 'RECONCILIATION_REQUIRED', 'ALLOCATION_QUALITY_HELD', 'RUN_SUPERSEDED', 'CHECK_BUSY',
             'INVALID_CONTEXT_DRAFT', 'SOLVER_UNAVAILABLE', None]
    assert run(client_modules, 'a[0].map(c=>m.continuationOutcome(null,c??undefined))', codes) == [
        'stale', 'stale', 'proposal', 'allocation_quality_held', 'superseded', 'busy', 'error', 'error', 'error']
