"""The reviewed golden scenarios and their executed coverage receipts."""
from contextlib import contextmanager
import json

import pytest

from scripts.golden_scenarios import PACK, load_pack
from tests.conftest import sqlite_harness
from tests.golden_checks import check_scenario, scenario_checks, scenario_coverage
from .test_autoschedule_budget_api import budget_h  # noqa: F401


@pytest.mark.parametrize('spec', load_pack(), ids=lambda spec: spec['id'])
def test_golden_scenario(spec, golden_case, record_property):
    receipt = golden_case(spec['id'])
    report = scenario_coverage(spec, receipt)
    product_gaps = json.loads((PACK / 'known-gaps.json').read_text(encoding='utf-8')).get('product_gaps', {})
    assert product_gaps.get(spec['id'], {}).keys() <= receipt['assertions'], (spec['id'], product_gaps.get(spec['id']))
    assert receipt['bindings'] and all(value > 0 for value in receipt['bindings'].values())
    record_property('golden_coverage', json.dumps(report, sort_keys=True))


def test_golden_first_trainee_place_choices(golden_case):
    from tests.golden_atlas import check_first_place_choices

    golden_case('A-SPREAD-01', check_first_place_choices)


def test_golden_distinct_trainee_reach(golden_case):
    from tests.golden_atlas import check_distinct_trainee_reach

    golden_case('A-SPREAD-01', check_distinct_trainee_reach)


def test_golden_pack_registers_every_scenario_and_check():
    manifest = json.loads((PACK / 'manifest.json').read_text(encoding='utf-8'))
    files = sorted(path for folder in PACK.iterdir() if folder.is_dir()
                   for path in folder.rglob('*.json'))
    on_disk = [json.loads(path.read_text(encoding='utf-8')) for path in files]
    loaded = load_pack()
    assert manifest.keys() == {'version', 'seeds'}
    assert files and len(loaded) == len(files)
    assert loaded == on_disk
    assert {spec['check'] for spec in loaded} == scenario_checks().keys()


@pytest.mark.parametrize('registration', [{}, {'check': 'unknown'}, {'check': []}])
def test_golden_dispatch_rejects_invalid_registration(registration):
    with pytest.raises(ValueError, match='Golden scenario .* needs a registered check'):
        check_scenario(None, None, {'id': 'example', **registration})


@pytest.fixture
def golden_harness(tmp_path_factory, database_template):
    from dataclasses import replace
    from apps.api.main import create_app

    @contextmanager
    def isolated():
        # Department-wide rules must not check drafts seeded by another scenario.
        fixture = sqlite_harness(tmp_path_factory.mktemp('golden-compiler'), database_template)
        h = next(fixture)
        try:
            h.app.state.engine.dispose()
            h.settings = replace(h.settings, generation_engine='cp_sat', rate_commands_per_minute=10_000)
            h.app = create_app(h.settings)
            yield h
        finally:
            next(fixture, None)

    return isolated


def test_golden_compiler_is_idempotent(golden_harness):
    from functools import partial
    from scripts.golden_scenarios import compile_scenario, command_key
    from apps.worker.main import process_one

    def compile(h, spec):
        # A replay's command receipt is immutable. A fresh detail read only describes the current draft.
        return compile_scenario(partial(h.command, hydrate_validation=False), spec, read=h.get, committed=h.committed,
            work=lambda: process_one(h.app.state.engine, solver_workers=1))

    specs = load_pack()
    for spec in specs:
        with golden_harness() as h:
            first = compile(h, spec)
            before = h.snapshot(first['workspace'])
            second = compile(h, spec)
            assert first == second
            assert h.snapshot(second['workspace']) == before
    spec = next(spec for spec in specs if spec['id'] == 'A-REST-01')
    assert command_key(spec, 'rest') == command_key(spec, 'rest')
    assert command_key(spec, 'rest') != command_key({**spec, 'revision': spec['revision'] + 1}, 'rest')


def test_golden_replayed_activation_still_rejects_changed_content(budget_h):
    import copy
    from apps.worker.main import process_one
    from scripts.golden_scenarios import compile_scenario

    h = budget_h
    spec = next(spec for spec in load_pack() if spec['id'] == 'A-REST-01')
    compile_scenario(h.command, spec, read=h.get, committed=h.committed,
                     work=lambda: process_one(h.app.state.engine, solver_workers=1))
    changed = copy.deepcopy(spec)
    next(row for row in changed['commands'] if row['kind'] == 'policy.activate')['payload']['reason'] = 'Changed content'
    def command(role, kind, *args, **kwargs):
        reply = h.command(role, kind, *args, status=409 if kind == 'policy.activate' else 200, **kwargs)
        if kind == 'policy.activate':
            assert reply['error']['code'] == 'IDEMPOTENCY_CONFLICT'
            raise ValueError('Changed activation rejected')
        return reply

    with pytest.raises(ValueError, match='Changed activation rejected'):
        compile_scenario(command, changed, read=h.get, committed=h.committed,
                         work=lambda: pytest.fail('Replayed activation created another check'))


def test_golden_fixed_usual_assignee_can_be_promoted_in_place(golden_harness):
    from apps.worker.main import process_one
    from scripts.golden_scenarios import compile_scenario

    spec = next(spec for spec in load_pack() if spec['id'] == 'A-LEAD-01')
    with golden_harness() as h:
        compiled = compile_scenario(h.command, spec, read=h.get, committed=h.committed,
            work=lambda: process_one(h.app.state.engine, solver_workers=1))
        workspace = h.refresh_draft_baseline(h.detail(compiled['workspace'])['workspace'])
        [shift] = [row for row in h.detail(workspace)['shifts'] if row.get('series_id') == compiled['ids']['lead_series']]
        [original] = shift['participants']
        job = h.command('coordinator', 'job.create', {'kind': 'generation', 'workspace_id': workspace['id'],
            'generation_options': {'mode': compiled['generation_options']['mode']}, 'session_ids': [shift['id']]},
            revision=workspace['revision'])['job']
        while process_one(h.app.state.engine, solver_workers=1):
            pass
        proposal = h.get('coordinator', '/api/jobs/' + job['id'])['job']['result']
        assert proposal['status'] == 'candidate_feasible'
        [addition] = proposal['additions']
        [removal] = proposal['removals']
        assert addition['participant']['id'] == removal['assignment_id'] == original['id']
        payload = {'workspace_id': workspace['id'], 'job_id': job['id'], 'reason': 'Apply reviewed team lead'}
        for selection in ({'addition_indexes': []}, {'removal_indexes': []}):
            reply = h.command('coordinator', 'generation.apply', {**payload, **selection},
                              revision=workspace['revision'], status=422)
            assert reply['error']['code'] == 'INCOMPLETE_REPLACEMENT'
        workspace = h.command('coordinator', 'generation.apply', payload, revision=workspace['revision'])['workspace']
        [applied] = [row for row in h.detail(workspace)['shifts'] if row['id'] == shift['id']]
        assert applied['participants'] == [{**original, 'team_lead': True, 'revision': original['revision'] + 1}]


def test_golden_fixed_recurring_duty_keeps_non_usual_participant(golden_harness):
    from apps.worker.main import process_one
    from packages.domain.proposal_reconciliation import participant, reconcile
    from scripts.golden_scenarios import compile_scenario

    spec = next(spec for spec in load_pack() if spec['id'] == 'A-LEAD-01')
    case = spec['expect']['existing_non_usual']
    series = next(row['payload']['value'] for row in spec['commands'] if row['key'] == 'lead_series')
    series['definition']['default_person_ids'] = ['$' + case['usual_assignee']]
    with golden_harness() as h:
        compiled = compile_scenario(h.command, spec, read=h.get, committed=h.committed,
            work=lambda: process_one(h.app.state.engine, solver_workers=1))
        ids = compiled['ids']
        existing, newcomer = ids[case['existing_participant']], ids[case['new_candidate']]
        workspace = h.refresh_draft_baseline(h.detail(compiled['workspace'])['workspace'])
        [duty] = [row for row in h.detail(workspace)['shifts'] if row.get('series_id') == ids['lead_series']]
        [usual] = duty['participants']
        assert usual['fixed'] and usual['person_id'] == ids[case['usual_assignee']]
        fields = {key: duty[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end', 'attributes')}
        workspace = h.command('coordinator', 'shift.update', {
            **fields, 'workspace_id': workspace['id'], 'shift_id': duty['id'],
            'participants': [participant(usual), {'person_id': existing, 'start': duty['start'], 'end': duty['end']}],
        }, revision=workspace['revision'])['workspace']
        current = h.snapshot(workspace)
        [original] = [p for row in current['shifts'] if row['id'] == duty['id']
                      for p in row['participants'] if p['person_id'] == existing]

        job = h.command('coordinator', 'job.create', {'kind': 'generation', 'workspace_id': workspace['id'],
            'generation_options': {'mode': compiled['generation_options']['mode']}, 'session_ids': [duty['id']]},
            revision=workspace['revision'])['job']
        while process_one(h.app.state.engine, solver_workers=1):
            pass
        proposal = h.get('coordinator', '/api/jobs/' + job['id'])['job']['result']
        assert proposal['status'] == 'candidate_feasible'
        [addition] = proposal['additions']
        [removal] = proposal['removals']
        assert (addition['shift_id'], addition['participant']['person_id'], addition['participant']['team_lead']) == (
            duty['id'], existing, True)
        assert removal['assignment_id'] == original['id']

        new_placement = {**proposal, 'additions': [
            {**addition, 'participant': {**addition['participant'], 'person_id': newcomer}}]}
        rejected = reconcile(current, current, new_placement, [0], [0],
                             subset_search_percent=h.settings.proposal_subset_search_percent)
        assert rejected['addition_indexes'] == rejected['removal_indexes'] == []
        assert [row['code'] for row in rejected['conflicting_placements']] == [case['refusal_code']]

        gap_start, gap_end = spec['expect']['continuity']['gaps'][0]
        partial_lead = {**proposal, 'additions': [{**addition, 'participant': {**addition['participant'],
            'segments': [{'start': duty['start'], 'end': gap_start}, {'start': gap_end, 'end': duty['end']}],
        }}]}
        unsafe = reconcile(current, current, partial_lead, [0], [0],
                           subset_search_percent=h.settings.proposal_subset_search_percent)
        assert unsafe['addition_indexes'] == unsafe['removal_indexes'] == []
        assert spec['expect']['continuity']['whole_duty_code'] in {
            finding['code'] for row in unsafe['conflicting_placements'] for finding in row['findings']}

        applied = h.command('coordinator', 'generation.apply', {'workspace_id': workspace['id'],
            'job_id': job['id'], 'reason': 'Apply reviewed team lead'}, revision=workspace['revision'])
        assert applied['reconciliation']['status'] == 'applied', applied['reconciliation']
        [saved] = [row for row in h.detail(applied['workspace'])['shifts'] if row['id'] == duty['id']]
        assert {p['person_id']: (p['team_lead'], p['fixed']) for p in saved['participants']} == {
            existing: (True, False), usual['person_id']: (False, True)}
        assert next(p['id'] for p in saved['participants'] if p['person_id'] == usual['person_id']) == usual['id']


def test_golden_configuration_reaches_api_generation_snapshots(golden_harness):
    import copy
    from scripts.golden_scenarios import compile_scenario
    from tests.test_p2_groups import fork
    from tests.test_staff_wishes import department_settings

    from apps.worker.main import process_one

    for spec in load_pack():
        with golden_harness() as h:
            compiled = compile_scenario(h.command, spec, read=h.get, committed=h.committed,
                work=lambda: process_one(h.app.state.engine, solver_workers=1))
            weights = [0, 100] if spec['id'] == 'A-PREF-01' else [None]
            for weight in weights:
                options = copy.deepcopy(compiled['generation_options'])
                if weight is not None:
                    options['scoring']['weights']['preferences'] = weight
                me = h.get('admin', '/api/me')
                h.command('admin', 'department.settings', {
                    **department_settings(h), 'generation_defaults': options},
                    me['department']['id'], me['organisation']['revision'])
                workspace = h.detail(compiled['workspace'])['workspace']
                payload = {'kind': 'generation', 'generation_options': options}
                if 'auto' in workspace['baseline']['included_sources']:
                    workspace = h.refresh_draft_baseline(workspace)
                else:
                    # Keep intentionally narrow golden baselines while exercising generation on the same rota.
                    refusal = h.command('coordinator', 'job.create', {**payload, 'workspace_id': workspace['id']},
                        workspace['id'], workspace['revision'], status=409)
                    assert refusal['error']['code'] == 'BASELINE_SCOPE_REQUIRED'
                    workspace = fork(h, workspace)
                reply = h.command('coordinator', 'job.create', {**payload, 'workspace_id': workspace['id']},
                    workspace['id'], workspace['revision'])
                assert reply['job']['effective_options'] == options
                assert h.snapshot(workspace)['generation_options'] == options
                h.command('coordinator', 'job.cancel', {'reason': 'Synthetic configuration proof; do not solve'},
                          reply['job']['id'], reply['job']['revision'])


@pytest.fixture
def check_spec():
    return {'id': 'check-guard', 'revision': 1, 'inputs': {'generation_options': {}}, 'commands': [
        {'key': 'workspace', 'role': 'coordinator', 'kind': 'workspace.create'},
        {'key': 'rule', 'role': 'coordinator', 'kind': 'policy.create'},
        {'key': 'activate', 'role': 'approver', 'kind': 'policy.activate',
         'target': '$rule', 'revision': '$rule.revision'}]}


@pytest.mark.parametrize('status', ['failed', 'queued', 'succeeded'])
def test_golden_compiler_never_activates_after_failed_or_timed_out_check(monkeypatch, check_spec, status):
    from scripts import golden_scenarios as golden

    posted = []
    def command(role, kind, payload=None, **kwargs):
        posted.append(kind)
        return {'workspace.create': {'workspace': {'id': 'workspace', 'revision': 1}},
                'policy.create': {'record': {'id': 'rule', 'revision': 1}},
                'job.create': {'job': {'id': 'check'}}}[kind]
    clock = [0]
    monkeypatch.setattr(golden.time, 'monotonic', lambda: clock[0])
    def read(role, path):
        if path.startswith('/api/jobs?'):
            return {'jobs': [], 'has_more': False}
        if path.startswith('/api/policies/'):
            return {'effect': [{'workspace_id': 'workspace', 'revision': 1}]}
        clock[0] = 121 if status != 'failed' else 0
        return {'job': {'id': 'check', 'status': status}}
    with pytest.raises(ValueError, match='failed or timed out'):
        golden.compile_scenario(command, check_spec, read=read, committed=lambda *_: None)
    assert posted == ['workspace.create', 'policy.create', 'job.create']


@pytest.mark.parametrize('historical_status', ['failed', 'cancelled'])
def test_golden_check_resume_reads_all_history_before_replacing_a_terminal_job(monkeypatch, check_spec, historical_status):
    from scripts import golden_scenarios as golden

    posted, offsets, serviced = [], [], []
    original_key = golden.command_key(check_spec, 'activate:check')
    replacement_key = golden.command_key(check_spec, 'activate:check:after:original')
    def command(role, kind, payload=None, **kwargs):
        posted.append((kind, payload, kwargs['key']))
        if kind == 'workspace.create':
            return {'workspace': {'id': 'workspace', 'revision': 1}}
        if kind.startswith('policy.'):
            return {'record': {'id': 'rule', 'revision': 1}}
        assert kind == 'job.create'
        assert kwargs['key'] in {original_key, replacement_key}
        return {'job': {'id': 'original' if kwargs['key'] == original_key else 'replacement'}}

    def read(role, path):
        if path.startswith('/api/jobs?'):
            offsets.append(path.rsplit('=', 1)[-1])
            if offsets[-1] == '0':
                return {'jobs': [{'id': f'other-{i}', 'status': 'succeeded'} for i in range(100)], 'has_more': True, 'limit': 100}
            assert offsets[-1] == '100'
            return {'jobs': [{'id': 'original', 'status': historical_status}], 'has_more': False}
        if path.startswith('/api/policies/'):
            return {'effect': [{'workspace_id': 'workspace', 'revision': 1}]}
        ident = path.rsplit('/', 1)[-1]
        return {'job': {'id': ident, 'status': historical_status if ident == 'original' else 'succeeded'}}

    monkeypatch.setattr(golden.time, 'monotonic', lambda: 0)
    golden.compile_scenario(command, check_spec, read=read, committed=lambda *_: None, work=lambda: serviced.append(True))
    assert offsets == ['0', '100']
    assert [key for kind, _, key in posted if kind == 'job.create'] == [original_key, replacement_key]
    assert posted[-1][1] == {'check_job_ids': ['replacement']}
    assert not serviced  # Replayed terminal checks never run another worker job.


def test_golden_incomplete_check_history_cannot_authorize_a_replacement(monkeypatch, check_spec):
    from scripts import golden_scenarios as golden

    posted, clock = [], [0]
    def command(role, kind, payload=None, **kwargs):
        posted.append(kind)
        return {'workspace.create': {'workspace': {'id': 'workspace', 'revision': 1}},
                'policy.create': {'record': {'id': 'rule', 'revision': 1}}}[kind]

    def read(role, path):
        assert path.startswith('/api/jobs?')
        clock[0] += 61
        return {'jobs': [{'id': 'original', 'status': 'failed'}], 'has_more': True, 'limit': 100}

    monkeypatch.setattr(golden.time, 'monotonic', lambda: clock[0])
    with pytest.raises(ValueError, match='failed or timed out'):
        golden.compile_scenario(command, check_spec, read=read, committed=lambda *_: None)
    assert posted == ['workspace.create', 'policy.create']


@pytest.mark.parametrize('status', ['succeeded', 'failed'])
@pytest.mark.parametrize('failed_rota', ['other', 'workspace'])
def test_golden_compiler_requires_checks_for_every_affected_rota(check_spec, status, failed_rota):
    from scripts import golden_scenarios as golden

    posted = []
    def command(role, kind, payload=None, **kwargs):
        posted.append((kind, payload, kwargs))
        if kind == 'workspace.create':
            return {'workspace': {'id': 'workspace', 'revision': 1}}
        if kind == 'job.create':
            assert payload['rule_changes'] == [{'policy_id': 'rule', 'expected_revision': 1}]
            assert kwargs['revision'] == {'workspace': 1, 'other': 7}[payload['workspace_id']]
            return {'job': {'id': 'check-' + payload['workspace_id']}}
        return {'record': {'id': 'rule', 'revision': 1}}

    def read(role, path):
        if path == '/api/policies/rule/review':
            return {'effect': [{'workspace_id': 'workspace', 'revision': 1},
                               {'workspace_id': 'other', 'revision': 7}]}
        if path.startswith('/api/jobs?'):
            return {'jobs': [], 'has_more': False}
        return {'job': {'id': path.rsplit('/', 1)[-1],
                        'status': status if path.endswith('check-' + failed_rota) else 'succeeded'}}

    if status == 'failed':
        with pytest.raises(ValueError, match='failed or timed out'):
            golden.compile_scenario(command, check_spec, read=read, committed=lambda *_: None)
        assert 'policy.activate' not in [kind for kind, _, _ in posted]
    else:
        golden.compile_scenario(command, check_spec, read=read, committed=lambda *_: None)
        assert posted[-1][1] == {'check_job_ids': ['check-other', 'check-workspace']}
    keys = [kwargs['key'] for kind, _, kwargs in posted if kind == 'job.create']
    expected = [golden.command_key(check_spec, 'activate:check:other')]
    if status == 'succeeded' or failed_rota == 'workspace':
        expected.append(golden.command_key(check_spec, 'activate:check:workspace'))
    assert keys == expected


def test_golden_compiler_replays_committed_approval_before_creating_checks(check_spec):
    from scripts import golden_scenarios as golden

    posted = []
    approved = {'id': 'rule', 'revision': 2, 'status': 'active'}
    receipt = {'record': approved, 'context_check_evidence': [
        {'workspace_id': 'workspace', 'check_job_id': 'original-check'}]}
    operation_key = golden.command_key(check_spec, 'activate')
    def command(role, kind, payload=None, **kwargs):
        posted.append(kind)
        if kind == 'policy.activate':
            assert role == 'approver'
            assert payload == {'check_job_ids': ['original-check']}
            assert kwargs == {'target': 'rule', 'revision': 1, 'key': operation_key}
            return receipt
        return {'workspace.create': {'workspace': {'id': 'workspace', 'revision': 1}},
                'policy.create': {'record': {'id': 'rule', 'revision': 1}}}[kind]

    def committed(role, key):
        assert (role, key) == ('approver', operation_key)
        return receipt

    compiled = golden.compile_scenario(command, check_spec, committed=committed,
        read=lambda *_: pytest.fail('Committed activation must not read new review or check state'))
    assert posted == ['workspace.create', 'policy.create', 'policy.activate']
    assert compiled['records']['rule'] == compiled['records']['activate'] == approved


@pytest.mark.parametrize('seeds,workers', [([11, 29], 1), ([11, 11, 47], 1), ([11, 29, 47], 2)])
def test_golden_micro_pack_requires_three_distinct_seeds_and_one_worker(tmp_path, monkeypatch, seeds, workers):
    from scripts import golden_scenarios as golden

    spec = load_pack()[0]
    spec['expect']['seed_robustness'].update(seeds=seeds, workers=workers)
    folder = tmp_path / 'cases'
    folder.mkdir()
    (folder / 'entry.json').write_text(json.dumps(spec), encoding='utf-8')
    (tmp_path / 'manifest.json').write_text(json.dumps({
        'version': 1, 'seeds': [11, 29, 47]}), encoding='utf-8')
    monkeypatch.setattr(golden, 'PACK', tmp_path)
    with pytest.raises(ValueError, match='three distinct seeds and one worker'):
        golden.load_pack()
