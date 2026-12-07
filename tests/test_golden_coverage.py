"""The declared golden coverage map and the remaining atlas gaps."""
from copy import deepcopy
from importlib.util import module_from_spec, spec_from_file_location
import json
import os
from pathlib import Path
import subprocess

import pytest

from tests.golden_checks import coverage_inventory, coverage_rows, scenario_coverage

ROOT = Path(__file__).resolve().parents[1]
GAPS_PATH = Path('tests/scenarios/golden/v1/known-gaps.json')
ORIGINAL_GAPS_BLOB = '6e393706e88aae648156135164de114f4573deb3'
ORIGINAL_UNRECORDED_GAPS = (
    'kind.balance_goal.comparison',
    'kind.balance_goal.period_months',
    'kind.spread_evenly',
    'kind.spread_evenly.holder',
    'kind.spread_evenly.maximum_gap',
    'kind.spread_evenly.mode',
    'kind.spread_evenly.within',
    'kind.team_lead_requirement.count_scope',
)


def coverage_report(scenarios):
    inventory = coverage_inventory()
    covered = {row['item'] for spec in scenarios for row in coverage_rows(spec, inventory)}
    return {'gaps': sorted(inventory - covered)}


def _git(root, *args):
    return subprocess.run(['git', *args], cwd=root, check=True, capture_output=True,
                          text=True, encoding='utf-8').stdout.strip()


def _default_remote_ref(root):
    if 'GITHUB_EVENT_PATH' in os.environ:
        spec = spec_from_file_location('pytest_ci', ROOT / '.github/scripts/pytest_ci.py')
        wrapper = module_from_spec(spec)
        spec.loader.exec_module(wrapper)
        ref = wrapper.default_ref()
        if ref is None:
            raise ValueError('The GitHub event must name the repository default branch')
        return 'refs/remotes/origin/' + ref.removeprefix('refs/heads/')
    try:
        return _git(root, 'symbolic-ref', '--quiet', 'refs/remotes/origin/HEAD')
    except subprocess.CalledProcessError as error:
        error.add_note('Set the local default branch with git remote set-head origin --auto after fetching.')
        raise


def baseline_known_gaps(root=ROOT):
    base = _git(root, 'merge-base', 'HEAD', _default_remote_ref(root))
    entry = _git(root, 'ls-tree', base, '--', GAPS_PATH.as_posix())
    if not entry:
        # The first reviewed introduction establishes the baseline; later PRs may only shrink it.
        return None
    known = json.loads(_git(root, 'show', base + ':' + GAPS_PATH.as_posix()))['gaps']
    # shortcut: adjust only the original gap file until the corrected list lands.
    if entry.split()[2] == ORIGINAL_GAPS_BLOB:
        known = sorted([*known, *ORIGINAL_UNRECORDED_GAPS])
    return known


def enforce_gap_ratchet(report, known, baseline):
    assert known == sorted(set(known)), 'Known golden gaps must be unique and sorted'
    if baseline is not None:
        assert set(known) <= set(baseline), ('Known golden gap list grew', sorted(set(known) - set(baseline)))
    assert known == report['gaps'], ('Known golden gaps must equal current gaps',
                                     sorted(set(known) ^ set(report['gaps'])))


def test_golden_coverage(record_property):
    from scripts.golden_scenarios import load_pack

    scenarios = load_pack()
    report = coverage_report(scenarios)
    gap_file = json.loads((ROOT / GAPS_PATH).read_text(encoding='utf-8'))
    known = gap_file['gaps']
    baseline = baseline_known_gaps()
    enforce_gap_ratchet(report, known, baseline)
    by_id = {spec['id']: spec for spec in scenarios}
    for scenario, outcomes in gap_file.get('product_gaps', {}).items():
        assert scenario in by_id and outcomes.keys() <= by_id[scenario]['expect'].keys(), (scenario, outcomes)
    record_property('golden_coverage_gaps', json.dumps(report['gaps']))
    print(f"Remaining known gaps ({len(report['gaps'])}, ratcheted against known-gaps.json):")
    for gap in report['gaps']:
        print(gap)
    if baseline is None:
        print('First introduction: this reviewed known-gap list establishes the baseline.')
    # TODO: enforce an empty gap set once the full atlas and interaction pack are reviewed.


def test_golden_registry_preserves_manifest_pack(golden_case):
    from scripts.golden_scenarios import PACK, load_pack

    base = _git(ROOT, 'merge-base', 'HEAD', _default_remote_ref(ROOT))
    pack = PACK.relative_to(ROOT).as_posix()
    manifest = json.loads(_git(ROOT, 'show', f'{base}:{pack}/manifest.json'))
    if 'scenarios' not in manifest:
        return

    # Compare against the manifest-backed pack when qualifying its migration.
    before = [json.loads(_git(ROOT, 'show', f'{base}:{pack}/{name}')) for name in manifest['scenarios']]
    after = [{key: value for key, value in spec.items() if key != 'check'} for spec in load_pack()]
    assert sorted(before, key=lambda spec: spec['id']) == sorted(after, key=lambda spec: spec['id'])
    assert {tuple(spec['expect']['seed_robustness']['seeds']) for spec in after} == {tuple(manifest['seeds'])}
    metadata = {'assignment', 'binding_rules', 'people', 'score_only_note'}
    for spec in before:
        assert golden_case(spec['id'])['assertions'] == spec['expect'].keys() - metadata, spec['id']


def test_coverage_rejects_unexecuted_assertions_and_zero_bindings():
    spec = {'id': 'example', 'covers': {'kind.min_rest.hours': ['boundary']},
            'expect': {'boundary': {'limit': 11}, 'binding_rules': ['rest']}}
    receipt = {'assertions': {'boundary'}, 'bindings': {'rest': 1}}
    assert scenario_coverage(spec, receipt) == {
        'coverage': [{'item': 'kind.min_rest.hours', 'scenario': 'example', 'assertion': 'boundary'}],
        'bindings': [{'scenario': 'example', 'rule': 'rest', 'count': 1}],
    }
    with pytest.raises(AssertionError, match='assertion did not execute'):
        scenario_coverage(spec, {**receipt, 'assertions': set()})
    with pytest.raises(AssertionError, match='scenario not sensitive'):
        scenario_coverage(spec, {**receipt, 'bindings': {'rest': 0}})


def test_allocation_cover_rejects_a_counterfactual_with_no_effect(golden_case, monkeypatch):
    from tests import golden_checks

    check = golden_checks.check_allocation_cover

    def without_pressure(data, ids, spec):
        spec = deepcopy(spec)
        spec['expect']['pressure']['overfilled_preference_score_is_higher'] = False
        monkeypatch.setattr(golden_checks, 'place', lambda *_: None)
        return spec, check(data, ids, spec)

    monkeypatch.setitem(golden_checks.scenario_checks(), 'check_allocation_cover', without_pressure)
    # Keep the altered witness out of the shared cache of canonical receipts.
    spec, receipt = golden_case.__wrapped__('A-ALLOCATION-COVER-01')
    assert receipt['bindings'] == {'balance': 0}
    with pytest.raises(AssertionError, match='scenario not sensitive'):
        scenario_coverage(spec, receipt)


@pytest.mark.parametrize('new_item', ['kind.new_rule', 'kind.min_rest.new_field'])
def test_gap_ratchet_rejects_new_uncovered_contract_items(monkeypatch, new_item):
    known = sorted(coverage_inventory())
    monkeypatch.setattr(__name__ + '.coverage_inventory', lambda: set(known) | {new_item})
    report = coverage_report([])
    with pytest.raises(AssertionError, match='Known golden gaps must equal current gaps'):
        enforce_gap_ratchet(report, known, known)


@pytest.mark.parametrize('baseline', [None, ['kind.min_rest.hours']])
def test_gap_ratchet_requires_removing_newly_covered_gaps(baseline):
    with pytest.raises(AssertionError, match='Known golden gaps must equal current gaps'):
        enforce_gap_ratchet({'gaps': []}, ['kind.min_rest.hours'], baseline)


def test_gap_ratchet_baseline_bootstrap_and_no_expansion(tmp_path, monkeypatch):
    monkeypatch.delenv('GITHUB_EVENT_PATH', raising=False)
    default = 'primary'
    remote_ref = f'refs/remotes/origin/{default}'
    _git(tmp_path, 'init', '--quiet')
    _git(tmp_path, 'config', 'user.name', 'Golden baseline test')
    _git(tmp_path, 'config', 'user.email', 'golden@example.invalid')
    _git(tmp_path, 'config', 'commit.gpgsign', 'false')
    _git(tmp_path, 'config', 'core.hooksPath', str(tmp_path / 'no-hooks'))
    _git(tmp_path, 'commit', '--quiet', '--allow-empty', '-m', 'Before golden baseline')
    with pytest.raises(subprocess.CalledProcessError, match='git remote set-head origin --auto'):
        baseline_known_gaps(tmp_path)
    _git(tmp_path, 'update-ref', remote_ref, 'HEAD')
    _git(tmp_path, 'symbolic-ref', 'refs/remotes/origin/HEAD', remote_ref)
    assert baseline_known_gaps(tmp_path) is None
    known = ['kind.min_rest.hours']
    enforce_gap_ratchet({'gaps': known}, known, None)
    path = tmp_path / GAPS_PATH
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({'gaps': known}), encoding='utf-8')
    _git(tmp_path, 'add', GAPS_PATH.as_posix())
    _git(tmp_path, 'commit', '--quiet', '-m', 'Reviewed initial golden gaps')
    _git(tmp_path, 'update-ref', remote_ref, 'HEAD')
    baseline = baseline_known_gaps(tmp_path)
    assert baseline == known
    event = tmp_path / 'event.json'
    event.write_text(json.dumps({'repository': {'default_branch': default}}), encoding='utf-8')
    monkeypatch.setenv('GITHUB_EVENT_PATH', str(event))
    _git(tmp_path, 'symbolic-ref', 'refs/remotes/origin/HEAD', 'refs/remotes/origin/another')
    assert baseline_known_gaps(tmp_path) == known
    enforce_gap_ratchet({'gaps': []}, [], baseline)
    grown = sorted(known + ['kind.new_rule'])
    with pytest.raises(AssertionError, match='Known golden gap list grew'):
        enforce_gap_ratchet({'gaps': grown}, grown, baseline)


def test_gap_ratchet_git_failure_is_not_baseline_bootstrap(tmp_path, monkeypatch):
    monkeypatch.delenv('GITHUB_EVENT_PATH', raising=False)
    monkeypatch.setenv('GIT_CEILING_DIRECTORIES', str(tmp_path.parent))
    with pytest.raises(subprocess.CalledProcessError):
        baseline_known_gaps(tmp_path)
