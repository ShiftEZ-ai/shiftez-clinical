"""Public v3.3 regressions: dispatch, private paths, YAML, expiry and ledger boundaries."""
import copy
from datetime import date
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import yaml
HELPERS=Path(__file__).resolve().parents[1]/'.github/scripts'
if not HELPERS.is_dir():HELPERS=Path(__file__).resolve().parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0,str(HELPERS))
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'ci'))
if not (HELPERS/'hosted_ci.py').is_file():sys.path.insert(0,str(HELPERS.parents[1]/'workflows-next/.github/scripts'))
import working_policy as policy
import agent_names as names
import trusted_ci
import trusted_verdict
import workflow_privacy as privacy
import node_census
import make_known_failures as maker

class V33Tests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=os.environ['RUNNER_TEMP']);self.addCleanup(self.temp.cleanup)
        self.folder=Path(self.temp.name)
        self.inventory={'helpers':set(),'product_imports':set()}
        self.node='tests/test_a.py::test_old'
        self.before={'schema':2,'removed':[],'removed_nodes':[]}
        self.after={**self.before,'removed_nodes':[{'node':self.node,'owner':'test-owner','reason':'Reviewed redundant assertion'}]}
    def test_dispatch_null_absent_or_empty_inputs_works(self):
        for event in ({},{'inputs':None},{'inputs':{}}):
            path=self.folder/'event.json';path.write_text(json.dumps(event))
            with patch.dict(os.environ,{'GITHUB_EVENT_PATH':str(path),'GITHUB_SHA':'a'*40,'GITHUB_EVENT_NAME':'workflow_dispatch'}), \
                 patch.object(trusted_ci,'settings',return_value={'unit_shards':1,'browser_shards':1}), \
                 patch.object(trusted_ci.subprocess,'check_output',return_value='b'*40),patch.object(trusted_ci,'output') as output:
                trusted_ci.select()
                self.assertEqual(output.call_args.args[0]['measurement'],'false')
                self.assertEqual(output.call_args.args[0]['candidate_sha'],'a'*40)
    def test_root_measurement_dispatches_only_from_the_default_branch(self):
        path=self.folder/'event.json'
        for default in ('dev','main',None):
            path.write_text(json.dumps({'inputs':{'root_measurement':'true'},'repository':{'default_branch':default}}))
            for ref in ('refs/heads/dev','refs/heads/main'):
                with self.subTest(default=default,ref=ref), \
                     patch.dict(os.environ,{'GITHUB_EVENT_PATH':str(path),'GITHUB_EVENT_NAME':'workflow_dispatch','GITHUB_REF':ref}), \
                     patch.object(trusted_ci,'settings',return_value={'unit_shards':1,'browser_shards':1}), \
                     patch.object(trusted_ci,'pinned_root',return_value={'sha':'c'*40}), \
                     patch.object(trusted_ci.subprocess,'check_output',return_value='b'*40),patch.object(trusted_ci,'output') as output:
                    if ref=='refs/heads/'+str(default):
                        trusted_ci.select()
                        self.assertEqual(output.call_args.args[0]['candidate_sha'],'c'*40)
                    else:
                        with self.assertRaises(ValueError): trusted_ci.select()
    def test_every_private_agent_variant_is_a_guard_refusal(self):
        cases = set(names.AGENT_FILES) | set(names.AGENT_SPECIAL_PATHS)
        for directory in names.AGENT_DIRECTORIES:
            cases.update((directory, directory + '/state', directory + '/rules/local.md'))
        for prefix in names.AGENT_PREFIXES:
            cases.update((prefix, prefix + '.conf.yml', prefix + 'ignore'))
        for name in sorted(cases):
            for path in (name, 'x/' + name.upper()):
                with self.subTest(path=path),self.assertRaisesRegex(ValueError,'private agent'):
                    policy.tier(path,None,b'private',self.inventory)
    def test_only_the_root_public_agent_files_are_public(self):
        self.assertEqual(len(policy.PUBLIC_AGENT_FILES), 2)
        self.assertIn('AGENTS.md', policy.PUBLIC_AGENT_FILES)
        self.assertEqual({name.casefold() for name in policy.PUBLIC_AGENT_FILES} - names.AGENT_FILES, set())
        for path in sorted(policy.PUBLIC_AGENT_FILES):
            with self.subTest(path=path):
                self.assertFalse(policy.private_agent_path(path))
                policy.tier(path, None, b'# Rules', self.inventory)
        refused = set(names.AGENT_FILES) | {directory + '/settings.json' for directory in names.AGENT_DIRECTORIES}
        for name in policy.PUBLIC_AGENT_FILES:
            refused.update(('docs/' + name, 'x/' + name, './' + name, name.lower(), name.upper()))
        for path in sorted(refused):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, 'private agent'):
                policy.tier(path, None, b'private', self.inventory)
    def test_every_tracked_ignore_variant_refuses_private_patterns(self):
        patterns = set(names.AGENT_FILES) | set(names.AGENT_SPECIAL_FILES)
        patterns.update(directory + '/' for directory in names.AGENT_DIRECTORIES)
        for prefix in names.AGENT_PREFIXES:
            patterns.update((prefix + '*', prefix + '.conf.yml'))
        for name in ('.dockerignore','nested/.gitignore','nested/toolignore','.npmignore'):
            for pattern in sorted(patterns):
                raw = ('safe/' + pattern.upper() + '/suffix').encode()
                with self.subTest(name=name,pattern=pattern),self.assertRaisesRegex(ValueError,'exclusions'):
                    policy.tier(name,b'build/',raw,self.inventory)
                self.assertTrue(policy.private_ignore_content(name,raw))
            self.assertEqual(policy.tier(name,b'build/',b'build/\n',self.inventory)[0],0)
    def test_invalid_python_refuses_with_path_and_syntax_error(self):
        for name in ('tests/test_bad.py','packages/bad.py','.github/scripts/bad.py'):
            with self.subTest(name=name),self.assertRaisesRegex(ValueError,name+': syntax error'):
                policy.tier(name,b'x=1',b'def broken(:',self.inventory)
    def test_unicode_runner_key_and_external_reusable_are_refused(self):
        with self.assertRaisesRegex(ValueError,'hosted'):
            privacy.check('"runs\\u002don": self-hosted')
        with self.assertRaisesRegex(ValueError,'External'):
            privacy.check('jobs:\n  external:\n    uses: other/repo/.github/workflows/test.yml@'+'a'*40)
    def test_hosted_label_alone_is_insufficient(self):
        with self.assertRaisesRegex(ValueError,'runner.environment'):
            privacy.check('jobs:\n  test:\n    runs-on: ubuntu-24.04\n    steps: []')
        doc={'jobs':{'test':{'runs-on':'ubuntu-24.04','steps':[copy.deepcopy(privacy.HOSTED_STEP)]}}}
        privacy.check(yaml.safe_dump(doc))
        doc['jobs']['test']['steps'][0]['if']='false'
        with self.assertRaises(ValueError):privacy.check(yaml.safe_dump(doc))
    def test_workflow_cache_event_boundaries(self):
        workflows=HELPERS.parent/'workflows' if (HELPERS.parent/'workflows').is_dir() else HELPERS
        caches = {}
        for name in ('ci.yml', 'ci-tests.yml'):
            doc = yaml.load((workflows / name).read_text(), Loader=yaml.BaseLoader)
            for job_name, job in doc['jobs'].items():
                for step in (s for s in job.get('steps', []) if s.get('uses', '').startswith('actions/cache')):
                    action = step['uses'].split('@')[0].removeprefix('actions/cache/')
                    family = step['with']['key'].split('${{', 1)[0]
                    identity = (name, job_name, action, family)
                    self.assertNotIn(identity, caches)
                    if (action, family) != ('restore', 'tsbuildinfo-v1-'):
                        self.assertNotIn('restore-keys', step['with'])
                    caches[identity] = step
        self.assertEqual(set(caches), {
            ('ci.yml', 'checks', 'restore', 'public-ci-'), ('ci.yml', 'checks', 'save', 'public-ci-'),
            ('ci.yml', 'checks', 'restore', 'ci-core-bundle-v1-'), ('ci.yml', 'checks', 'save', 'ci-core-bundle-v1-'),
            ('ci.yml', 'browser-bundle', 'restore', 'public-ci-'),
            ('ci.yml', 'browser-bundle', 'restore', 'ci-core-bundle-v1-'),
            ('ci.yml', 'browser-bundle', 'restore', 'ci-chromium-v1-'),
            ('ci.yml', 'browser-bundle', 'save', 'ci-chromium-v1-'),
            ('ci-tests.yml', 'tests', 'restore', 'ci-core-bundle-v1-'),
            ('ci.yml', 'static', 'restore', 'tsbuildinfo-v1-'), ('ci.yml', 'static', 'save', 'tsbuildinfo-v1-'),
        })
        protected_save = ("(github.event_name == 'push' || github.event_name == 'schedule' "
                          "|| github.event_name == 'workflow_dispatch') && github.ref == "
                          "format('refs/heads/{0}', github.event.repository.default_branch)")
        wheel_restore = caches['ci.yml', 'checks', 'restore', 'public-ci-']
        wheel_save = caches['ci.yml', 'checks', 'save', 'public-ci-']
        wheel_key = ("public-ci-${{ runner.os }}-${{ runner.arch }}-"
                     "${{ hashFiles('candidate/requirements/*.lock', 'candidate/requirements/ci-runtimes.json', "
                     "'candidate/package-lock.json', '.trusted-controls/requirements/policy.lock') }}")
        self.assertEqual(wheel_restore['with']['key'], wheel_key)
        self.assertEqual(wheel_restore['with']['path'].splitlines(), [
            '${{ runner.temp }}/public-ci-wheels', '${{ runner.temp }}/public-ci-npm/_cacache',
            '${{ runner.temp }}/runtime-archives',
        ])
        self.assertEqual(wheel_save['with'], wheel_restore['with'])
        self.assertEqual(caches['ci.yml', 'browser-bundle', 'restore', 'public-ci-']['with'], wheel_restore['with'])
        self.assertEqual(wheel_restore['if'], "steps.affected-scope.outputs.scope == ''"
                         " && !(github.event_name == 'pull_request'"
                         " && github.event.pull_request.base.ref == github.event.repository.default_branch"
                         " && steps.plan.outputs.browser_count == '0'"
                         " && steps.plan.outputs.unit_count != '0')")
        self.assertEqual(wheel_save['if'], protected_save
                         + " && steps.dependency-cache.outputs.cache-hit != 'true' && env.CI_CORE_INPUTS != 'true'")
        chromium_restore = caches['ci.yml', 'browser-bundle', 'restore', 'ci-chromium-v1-']
        chromium_save = caches['ci.yml', 'browser-bundle', 'save', 'ci-chromium-v1-']
        self.assertEqual(chromium_restore['with'], {
            'path': '${{ runner.temp }}/public-ci-playwright',
            'key': "ci-chromium-v1-${{ runner.os }}-${{ runner.arch }}-${{ hashFiles('candidate/requirements/test.lock') }}",
        })
        self.assertEqual(chromium_save['with'], chromium_restore['with'])
        self.assertEqual(chromium_save['if'], protected_save + " && steps.browser-candidate.outputs.protected == 'true'"
                         " && steps.chromium-cache.outputs.cache-hit != 'true'")
        core_restore = caches['ci.yml', 'checks', 'restore', 'ci-core-bundle-v1-']
        self.assertEqual(caches['ci.yml', 'browser-bundle', 'restore', 'ci-core-bundle-v1-'], core_restore)
        core_save = caches['ci.yml', 'checks', 'save', 'ci-core-bundle-v1-']
        shard_restore = caches['ci-tests.yml', 'tests', 'restore', 'ci-core-bundle-v1-']
        lock_paths = ('requirements/build.lock', 'requirements/test.lock', 'requirements/postgres.lock',
                      'requirements/hosted-lint.lock', 'requirements/ci-runtimes.json', 'package-lock.json')
        for step, root in ((core_restore, '.trusted-controls'), (core_save, 'candidate'), (shard_restore, 'candidate')):
            lock_hash = "${{ hashFiles(" + ', '.join(f"'{root}/{path}'" for path in lock_paths) + ") }}"
            self.assertEqual(step['with'], {
                'path': '${{ runner.temp }}/ci-core-bundle.tar.zst',
                'key': 'ci-core-bundle-v1-${{ runner.os }}-${{ runner.arch }}-' + lock_hash
                       + "-${{ hashFiles('.trusted-controls/requirements/policy.lock') }}",
            })
        self.assertEqual(core_save['if'], protected_save + " && steps.select.outputs.measurement != 'true'"
                         " && steps.core-bundle-cache.outputs.cache-hit != 'true'")
        ts_restore = caches['ci.yml', 'static', 'restore', 'tsbuildinfo-v1-']
        ts_save = caches['ci.yml', 'static', 'save', 'tsbuildinfo-v1-']
        ts_prefix = ("tsbuildinfo-v1-${{ runner.os }}-${{ runner.arch }}-"
                     "${{ hashFiles('candidate/package-lock.json', 'candidate/apps/web/tsconfig.json') }}-")
        self.assertEqual(ts_save['with'], {
            'path': '${{ runner.temp }}/tsbuildinfo/web.tsbuildinfo', 'key': ts_prefix + '${{ github.sha }}',
        })
        self.assertEqual(ts_restore['with'], {**ts_save['with'], 'restore-keys': ts_prefix})
        self.assertEqual(ts_save['if'], protected_save + " && steps.select.outputs.measurement != 'true'"
                         " && steps.tsbuildinfo-cache.outputs.cache-hit != 'true'")
        doc = yaml.load((workflows / 'ci.yml').read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(doc['on']['push']['branches'], ['release/*'])
        browser_inputs = doc['jobs']['browser-bundle']['steps']
        install = next(step for step in browser_inputs if 'playwright install --no-shell chromium' in step.get('run', ''))
        upload = next(step for step in browser_inputs if step.get('id') == 'bundle')
        self.assertLess(browser_inputs.index(chromium_restore), browser_inputs.index(install))
        self.assertLess(browser_inputs.index(upload), browser_inputs.index(chromium_save))
        ordinary = "always() && !cancelled() && needs.checks.result == 'success'"
        no_scope = " && needs.checks.outputs.quota_scope == ''"
        self.assertEqual(doc['jobs']['static']['if'], ordinary + no_scope)
        shard_job = ordinary + no_scope
        self.assertEqual(doc['jobs']['unit']['if'], shard_job
                         + " && (needs.checks.outputs.pr_unit_only != 'true' || needs.checks.outputs.unit_count != '1')"
                         + " && needs.checks.outputs.unit_count != '0'")
        self.assertEqual(doc['jobs']['browser']['if'], ordinary + " && needs.browser-bundle.result == 'success'" + no_scope
                         + " && needs.checks.outputs.pr_unit_only != 'true' && needs.checks.outputs.browser_count != '0'")
        self.assertEqual(doc['jobs']['ci-gate']['if'], "always()")

    def test_duplicate_yaml_keys_refused(self):
        with self.assertRaisesRegex(ValueError,'Duplicate'):privacy.check('runs-on: ubuntu-24.04\nruns-on: self-hosted')
    def test_expiry_only_edit_is_refused_and_remains_tier1(self):
        old={'schema':3,'fails':[],'unstable':[{'node':self.node,'class':'unstable','owner':'test-owner','reason':'Reviewed flake','issue':1,'expires_on':'2026-11-01'}]}
        new=copy.deepcopy(old);new['unstable'][0]['expires_on']='2026-12-01'
        a,b=json.dumps(old).encode(),json.dumps(new).encode()
        self.assertFalse(policy.removal_only(a,b))
        self.assertTrue(policy.removal_only(a,json.dumps({**old,'unstable':[]}).encode()))
        self.assertEqual(policy.tier(policy.KNOWN,a,b,self.inventory)[0],1)
    def test_allowance_edit_cannot_add_or_change_metadata(self):
        old={'schema':3,'fails':[],'unstable':[{'node':self.node,'expires_on':'2026-11-01','owner':'test-owner'}]}
        for new in ({**old,'fails':['new']},{**old,'unstable':[{**old['unstable'][0],'owner':'changed','expires_on':'2026-12-01'}]},
                    {**old,'unstable':[{**old['unstable'][0],'expires_on':'2026-10-01'}]}):
            self.assertFalse(policy.removal_only(json.dumps(old).encode(),json.dumps(new).encode()))
    def test_expiry_edit_is_refused_while_the_reader_honors_a_valid_existing_entry(self):
        old={'schema':3,'tree':'a'*40,'root_evidence_sha256':'b'*64,'root_runs':[],
             'classifications_sha256':'c'*64,'cleanup_cap':0,'fails':[],
             'unstable':[{'node':self.node,'class':'unstable','issue':1,'owner':'test-owner','reason':'Reviewed flake','expires_on':'2026-11-01'}]}
        renewed=copy.deepcopy(old);renewed['unstable'][0]['expires_on']='2026-12-01'
        self.assertFalse(policy.removal_only(json.dumps(old).encode(),json.dumps(renewed).encode()))
        self.assertTrue(maker.evaluate(renewed,renewed,[{self.node:'failed'}],today=date(2026,11,17)))
        with self.assertRaisesRegex(ValueError,'Expired'):
            maker.evaluate(old,old,[{self.node:'failed'}],today=date(2026,11,17))
    def test_same_pr_node_ledger_addition_only_passes_actual_disappearance(self):
        a,b=json.dumps(self.before).encode(),json.dumps(self.after).encode()
        self.assertEqual(node_census.ledger_additions(a,b),{self.node})
        allowed=node_census.allowed_removals(a,b,{self.node,'tests/test_a.py::test_keep'},{'tests/test_a.py::test_keep'},lambda n:'::test_' in n)
        self.assertEqual(allowed,{self.node})
        self.assertEqual(node_census.compare({self.node,'tests/test_a.py::test_keep'},{'tests/test_a.py::test_keep'},allowed)['summary'],'collect=+0/-1')
    def test_census_rename_with_removal_only_flags_the_removal(self):
        old=maker.canonical_node('tests/test_a.py::test_a[x]')
        new=maker.canonical_node('tests/test_a.py::test_b[x]')
        before,after={self.node,old},{new}
        source=('import pytest\n@pytest.mark.parametrize("value", ["x"])\n'
                'def test_a(value):\n    assert value\n')
        base_source=source+'\ndef test_old():\n    assert True\n'
        head_source=source.replace('def test_a(', 'def test_b(')
        renames,approved=node_census.source_renames(
            before,after,lambda _: (base_source,head_source),maker.canonical_node)
        self.assertEqual(approved,{})
        base_ledger=json.dumps(self.before)
        with patch.object(policy,'read_file',side_effect=[base_source,head_source]):
            with self.assertRaises(ValueError) as rejected:
                trusted_verdict.compare_census(before,after,base_ledger,base_ledger,'a'*40,'b'*40,maker)
        self.assertEqual(str(rejected.exception),'Unlisted disappeared nodes: '+self.node)
        allowed=node_census.allowed_removals(
            base_ledger,json.dumps(self.after),before,after | renames.keys(),maker.SAFE_NODE.fullmatch)
        self.assertEqual(node_census.compare(before,after,allowed,renames=renames),
                         {'added':[],'removed':[self.node],'renamed':[new],'tier2':[self.node],
                          'summary':'collect=+0/-1 (renamed=1)','label_request':'changes what the checks run on'})
    def test_ledger_cannot_authorize_a_node_that_does_not_disappear(self):
        with self.assertRaisesRegex(ValueError,'actually removes'):
            node_census.allowed_removals(json.dumps(self.before),json.dumps(self.after),{self.node},{self.node},lambda n:True)
    def test_ledger_cannot_change_existing_metadata_or_file_ledger(self):
        for after in ({**self.after,'removed':[{'file':'extra'}]}, {**self.after,'removed_nodes':[{**self.after['removed_nodes'][0],'owner':'changed'}]}):
            before=self.before if after['removed'] else self.after
            self.assertIsNone(node_census.ledger_additions(json.dumps(before),json.dumps(after)))
    def test_current_dispatch_producer_and_workflow_triggers(self):
        # Runtime workflow fixtures are validated separately from this public source-only test.
        self.assertIn('(data.get("inputs") or {})',(HELPERS/'trusted_ci.py').read_text())

from hardening_profiles import apply_profile
apply_profile(globals(),{
    'test_invalid_python_refuses_with_path_and_syntax_error': ['content_classifier'],
    'test_same_pr_node_ledger_addition_only_passes_actual_disappearance': ['node_census'],
    'test_census_rename_with_removal_only_flags_the_removal': ['node_census'],
    'test_ledger_cannot_authorize_a_node_that_does_not_disappear': ['node_census'],
    'test_ledger_cannot_change_existing_metadata_or_file_ledger': ['node_census'],
})

if __name__=='__main__':unittest.main()
