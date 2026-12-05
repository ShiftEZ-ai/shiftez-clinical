"""Public v3.2 guard, original-root importer and node-census regressions."""
import copy
from datetime import timedelta
import hashlib
import json
import os
import subprocess
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

HERE=Path(__file__).resolve().parents[1]/".github/scripts"
if not HERE.is_dir(): HERE=Path(__file__).resolve().parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0,str(HERE))
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"ci"))
if not (HERE/"hosted_ci.py").is_file(): sys.path.insert(0,str(HERE.parents[1]/"workflows-next/.github/scripts"))
import hosted_ci as hosted
import working_policy as policy
import known_skips
import make_known_failures as maker
import cut_root_measurements as importer
import failure_classifications
import node_census
import trusted_verdict
from quarantine_registry import utc_today

class PublicV32Cases(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(prefix="v32-public-",dir=os.environ["RUNNER_TEMP"])
        self.addCleanup(self.temp.cleanup)
        self.folder=Path(self.temp.name)
        self.root={"sha":"a"*40,"tree":"b"*40,"base_sha":"c"*40}
        self.run={"id":10,"repository_id":1459752401,"run_attempt":1,"head_sha":self.root["sha"],
                  "head_branch":"p3/pipeline","event":"pull_request","status":"completed","path":".github/workflows/ci.yml",
                  "pull_requests":[{"head_sha":self.root["sha"],"base_sha":self.root["base_sha"]}]}
        self.capture={"schema":1,"run":self.run,"run_readback_after_download":copy.deepcopy(self.run),"artifacts":[{"id":1}]}
        self.plan={"schema":1,"sha":self.root["sha"],"tree":self.root["tree"],"base_sha":self.root["base_sha"],
            "replicas":[1,2],"smoke":False,"suites":{
                "unit":{"shards":[{"files":["tests/test_unit.py"]}]},
                "browser":{"shards":[{"files":["tests/test_browser_x.py"]}]}}}
        self.capture['performance']=[{'suite':suite,'shard':1,'replica':replica,'queue_seconds':1.0,'runtime_seconds':2.0,'status':'completed','conclusion':'success'}
            for suite in ('unit','browser') for replica in (1,2)]
        self.capture['performance'].append({'name':'Checks','suite':None,'queue_seconds':1.0,'runtime_seconds':2.0,'status':'completed','conclusion':'success'})
        self.reports=self.folder/"reports";self.reports.mkdir()
        self.inventory={"helpers":set(),"product_imports":set()}

    def write_reports(self, error=False):
        for suite,row in self.plan["suites"].items():
            stem=row["shards"][0]["files"][0]
            for replica in self.plan['replicas']:
                folder=self.reports/f"ci-test-1-{suite}-1-{replica}";folder.mkdir(exist_ok=True)
                node=stem+"::test_case"
                report=folder/"junit.xml"
                outcome='<error message="synthetic setup error">synthetic</error>' if error and suite=="unit" else ''
                report.write_text('<testsuites><testsuite><testcase classname="'+stem[:-3].replace('/','.')+'" name="test_case">'+outcome+'</testcase></testsuite></testsuites>')
                selection=folder/"junit.selection.json";selection.write_text(json.dumps([node]))
                deselected=folder/"junit.deselected.json";deselected.write_text('[]')
                receipt={"schema":1,"sha":self.root["sha"],"tree":self.root["tree"],"plan_sha256":hosted.digest(self.plan),
                    "suite":suite,"shard":1,"replica":replica,"run_id":"10","run_attempt":"1","reports":[
                    {"file":"junit.xml","exit_code":1 if outcome else 0,"sha256":{p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in (report,selection,deselected)}}]}
                (folder/"shard-receipt.json").write_text(json.dumps(receipt))

    def test_guard_changed_binary_is_flagged(self):
        for name,raw in (("image.png",b'\x89PNG\xff'),("font.woff2",b'\x00wOFF'),("sheet.xlsx",b'PK\xff')):
            self.assertEqual(policy.tier(name,b'old',raw,self.inventory)[0],2)

    def test_guard_mkdir_p_does_not_block(self):
        self.assertEqual(policy.tier("docs/example.md",b'',b'mkdir -p output\ngit add -p\n',self.inventory)[0],0)

    def test_guard_startup_packages_are_tier1(self):
        for name in ("sitecustomize/__init__.py","usercustomize/__init__.py","nested/sitecustomize/other.py"):
            self.assertEqual(policy.tier(name,None,b'x=1',self.inventory)[0],1)

    def test_guard_all_documented_pytest_config_names(self):
        for name in ("pytest.toml",".pytest.toml","pytest.ini",".pytest.ini","tox.ini","setup.cfg"):
            self.assertEqual(policy.tier(name,b'',b'',self.inventory)[0],1)
        self.assertEqual(policy.tier("pyproject.toml",b'',b'[tool.pytest]\naddopts=["-p","x"]',self.inventory)[0],1)

    def test_guard_nonpython_plugin_name_is_ordinary(self):
        self.assertEqual(policy.tier("apps/plugins.ts",None,b'export const x=1',self.inventory)[0],0)

    def test_empty_bootstrap_baseline_and_template_ledger_are_valid(self):
        baseline=self.folder/'baseline.json';baseline.write_text(maker.encoded([]))
        ledger=self.folder/'ledger.json';ledger.write_text(maker.encoded({'schema':2,'removed':[],'removed_nodes':[]}))
        self.assertEqual(maker.load_frozen_baseline(baseline)[0],set())
        self.assertEqual(maker.load_removed_tests(ledger)[0],[])
        self.write_reports()
        runs,_=importer.import_runs(self.capture,self.plan,self.reports,self.root,maker)
        self.assertEqual(len(runs),2)
        with patch.object(maker,'load_frozen_baseline',side_effect=AssertionError('Hand-read must not consume allowance files')):
            importer.validate_capture(self.capture,self.root)

    def test_pr1_evidence_reader_accepts_only_root_parent_bound_measurement(self):
        data={'schema':1,'sha':self.root['sha'],'tree':self.root['tree'],'base_sha':self.root['base_sha'],
              'baseline_sha256':'a'*64,'runs':[{'run_id':'10','run_attempt':'1','replica':i} for i in (1,2)],
              'counts':{'baseline':0,'cleanup':0,'unstable':0},'receipts_sha256':'b'*64}
        path=self.folder/'evidence.json';path.write_text(maker.encoded(data))
        def git(*args):return self.root['tree'] if args[0]=='rev-parse' else self.root['base_sha']
        with patch.object(maker,'git',side_effect=git):
            self.assertEqual(maker.load_root_evidence(path,'a'*64)[0],data)
        path.write_text(maker.encoded({k:v for k,v in data.items() if k!='base_sha'}))
        with self.assertRaises(ValueError):maker.load_root_evidence(path,'a'*64)

    def ancestry_history(self):
        repo = self.folder / 'history'
        subprocess.run(['git', 'init', str(repo)], check=True, capture_output=True)
        env = {**os.environ, 'GIT_AUTHOR_NAME':'Test', 'GIT_AUTHOR_EMAIL':'test@example.invalid',
               'GIT_COMMITTER_NAME':'Test', 'GIT_COMMITTER_EMAIL':'test@example.invalid'}
        def git(*args, **kwargs):
            return subprocess.check_output(['git', '-C', str(repo), *args], env=env, **kwargs)
        tree = git('mktree', input=b'').decode().strip()
        root = git('commit-tree', tree, input=b'Root\n').decode().strip()
        first = git('commit-tree', tree, '-p', root, input=b'Initial controls\n').decode().strip()
        head = git('commit-tree', tree, '-p', first, input=b'Bootstrap controls\n').decode().strip()
        orphan = git('commit-tree', tree, input=b'Unrelated root\n').decode().strip()
        git('update-ref', 'refs/heads/main', head)
        git('symbolic-ref', 'HEAD', 'refs/heads/main')
        return git, root, first, head, orphan, tree

    def ancestry_inputs(self, head, tree, base):
        root = {'sha':head, 'tree':tree, 'base_sha':base}
        capture = copy.deepcopy(self.capture)
        capture['run'].update(head_sha=head, pull_requests=[{'head_sha':head,'base_sha':base}])
        capture['run_readback_after_download'] = copy.deepcopy(capture['run'])
        evidence = {'schema':1, **root, 'baseline_sha256':'a'*64,
                    'runs':[{'run_id':'10','run_attempt':'1','replica':i} for i in (1,2)],
                    'counts':{'baseline':0,'cleanup':0,'unstable':0},'receipts_sha256':'b'*64}
        path = self.folder / 'ancestry-evidence.json'
        path.write_text(maker.encoded(evidence))
        return root, capture, evidence, path

    def test_two_commit_pr1_chain_is_accepted_by_both_readers(self):
        git, base, first, head, orphan, tree = self.ancestry_history()
        root, capture, evidence, path = self.ancestry_inputs(head, tree, base)
        self.assertNotEqual(git('show','-s','--format=%P',head).decode().strip(), base)
        with patch.object(policy, 'git', side_effect=git), \
             patch.object(maker, 'git', side_effect=lambda *args:git(*args).decode().strip()):
            importer.validate_capture(capture, root)
            importer.validate_source(root)
            self.assertEqual(maker.load_root_evidence(path, 'a'*64)[0], evidence)

    def test_pr1_head_outside_root_history_is_refused_by_both_readers(self):
        git, base, first, head, orphan, tree = self.ancestry_history()
        root, capture, evidence, path = self.ancestry_inputs(orphan, tree, base)
        with patch.object(policy, 'git', side_effect=git), \
             patch.object(maker, 'git', side_effect=lambda *args:git(*args).decode().strip()):
            importer.validate_capture(capture, root)
            with self.assertRaises((ValueError, subprocess.CalledProcessError)):
                importer.validate_source(root)
            with self.assertRaises((ValueError, subprocess.CalledProcessError)):
                maker.load_root_evidence(path, 'a'*64)

    def test_pr1_base_other_than_root_is_refused_by_both_readers(self):
        git, base, first, head, orphan, tree = self.ancestry_history()
        root, capture, evidence, path = self.ancestry_inputs(head, tree, first)
        with patch.object(policy, 'git', side_effect=git), \
             patch.object(maker, 'git', side_effect=lambda *args:git(*args).decode().strip()):
            with self.assertRaises(ValueError):
                importer.validate_capture(capture, {**root, 'base_sha':base})
            with self.assertRaises(ValueError):
                maker.load_root_evidence(path, 'a'*64)

    def check_event_replicas(self, event, replicas):
        accepted={'schema':3,'fails':[],'unstable':[]}
        planner=importer.trusted_ci
        nightly_config = self.folder / "ci/nightly-selection.json"
        nightly_config.parent.mkdir()
        nightly_config.write_text("{}\n", encoding="utf-8")
        def git(*args):
            return self.root['tree'] if args[-1]=='HEAD^{tree}' else 'tests/test_policy_importer_v32.py\ntests/test_browser_recurring_sessions.py' if args[0]=='ls-files' else self.root['sha']
        durations={'suites':{'unit':{'files':{'tests/test_policy_importer_v32.py':1.0}},'browser':{'files':{'tests/test_browser_recurring_sessions.py':1.0}}}}
        base, candidate, head = self.root['base_sha'], self.root['sha'], 'd' * 40
        payload = {'pull_request': {'base': {'ref': 'dev', 'sha': base}, 'head': {'sha': head}, 'labels': []},
                   'repository': {'default_branch': 'dev'}}
        git_rows = {
            'rev-list': f'{candidate} {base} {head}'.encode(),
            'merge-base': b'',
            'diff': b'',
        }
        env = {'GITHUB_EVENT_NAME': event, 'GITHUB_SHA': candidate, 'TRUSTED_BOOTSTRAP': 'false'}
        with patch.dict(os.environ, env), patch.object(maker,'at_revision',return_value=accepted):
            context=maker.context(self.root['base_sha'])
            self.assertEqual(context['replicas'],replicas)
            with patch.object(planner,'TRUSTED',self.folder), \
                 patch.object(planner.subprocess, 'check_output', return_value=base + '\n'), \
                 patch.object(planner,'settings',return_value={'unit_shards':1,'browser_shards':1}), \
                 patch.object(hosted,'git',side_effect=git),patch.object(hosted,'load_durations',return_value=durations), \
                 patch.object(planner.canaries,'sha',return_value='f'*64), \
                 patch.object(policy, 'event', return_value=payload), \
                 patch.object(policy, 'git', side_effect=lambda command, *args: git_rows[command]), \
                 patch.object(policy, 'control_inventory', return_value=self.inventory):
                self.assertEqual(planner.plan(self.root['base_sha'],False)['replicas'],context['replicas'])
            self.plan['replicas']=replicas
            self.write_reports()
            self.assertEqual(len(maker.collect_reports(self.plan,self.reports,'10','1')),len(replicas))
        with patch.dict(os.environ,{'GITHUB_EVENT_NAME':event}),patch.object(maker,'at_revision',return_value=None):
            self.assertEqual(maker.context(self.root['base_sha'])['replicas'],[1,2])

    def test_ordinary_pull_request_uses_one_replica(self):
        self.check_event_replicas('pull_request',[1])

    def test_merge_group_uses_two_replicas(self):
        self.check_event_replicas('merge_group',[1])

    def test_pr1_wrong_head_is_refused(self):
        self.capture['run']['head_sha']='d'*40
        with self.assertRaises(ValueError):importer.validate_capture(self.capture,self.root)

    def test_pr1_wrong_base_is_refused(self):
        self.capture['run']['pull_requests'][0]['base_sha']='d'*40
        with self.assertRaises(ValueError):importer.validate_capture(self.capture,self.root)

    def test_pr1_single_replica_is_refused(self):
        self.plan['replicas']=[1]
        with self.assertRaises(ValueError):importer.import_runs(self.capture,self.plan,self.reports,self.root,maker)

    def test_pr1_wrong_plan_base_is_refused(self):
        self.plan['base_sha']='d'*40
        with self.assertRaises(ValueError):importer.import_runs(self.capture,self.plan,self.reports,self.root,maker)

    def test_pr1_attempt_two_is_refused(self):
        self.capture['run']['run_attempt']=2
        with self.assertRaises(ValueError):importer.validate_capture(self.capture,self.root)

    def test_parentless_root_dispatch_is_no_longer_accepted(self):
        self.capture['run'].update(event='workflow_dispatch',head_branch='main')
        with self.assertRaises(ValueError):importer.validate_capture(self.capture,self.root)

    def test_pr1_checks_red_or_incomplete_shard_is_refused(self):
        for index,field,value in ((-1,'conclusion','failure'),(0,'status','in_progress'),(0,'conclusion','cancelled')):
            capture=copy.deepcopy(self.capture)
            capture['performance'][index][field]=value
            with self.subTest(index=index,field=field),self.assertRaises(ValueError):
                importer.import_runs(capture,self.plan,self.reports,self.root,maker)

    def test_stop2_one_run_two_replicas_is_imported(self):
        self.write_reports()
        runs,measurements=importer.import_runs(self.capture,self.plan,self.reports,self.root,maker)
        self.assertEqual(len(runs),2);self.assertEqual([m["replica"] for m in measurements],[1,2])
        self.assertEqual({m["run_id"] for m in measurements},{"10"})

    def test_stop2_attempt_two_is_refused(self):
        self.capture["run"]["run_attempt"]=2
        with self.assertRaises(ValueError):importer.validate_capture(self.capture,self.root)

    def test_stop2_duplicate_replica_is_refused(self):
        self.write_reports();path=self.reports/"ci-test-1-unit-1-2/shard-receipt.json";data=json.loads(path.read_text());data["replica"]=1;path.write_text(json.dumps(data))
        with self.assertRaises(ValueError):importer.import_runs(self.capture,self.plan,self.reports,self.root,maker)

    def test_stop2_missing_replica_is_refused(self):
        self.write_reports();(self.reports/"ci-test-1-unit-1-2/shard-receipt.json").rename(self.reports/"ci-test-1-unit-1-2/held.json")
        with self.assertRaises(ValueError):importer.import_runs(self.capture,self.plan,self.reports,self.root,maker)

    def test_stop2_wrong_run_receipt_is_refused(self):
        self.write_reports();path=self.reports/"ci-test-1-unit-1-1/shard-receipt.json";data=json.loads(path.read_text());data["run_id"]="11";path.write_text(json.dumps(data))
        with self.assertRaises(ValueError):importer.import_runs(self.capture,self.plan,self.reports,self.root,maker)

    def test_stop2_wrong_root_tree_is_refused(self):
        plan=copy.deepcopy(self.plan);plan["tree"]="c"*40
        with self.assertRaises(ValueError):importer.import_runs(self.capture,plan,self.reports,self.root,maker)

    def test_stop2_altered_junit_hash_is_refused(self):
        self.write_reports();(self.reports/"ci-test-1-unit-1-1/junit.xml").write_text('changed')
        with self.assertRaises(ValueError):importer.import_runs(self.capture,self.plan,self.reports,self.root,maker)

    def test_stop2_root_error_has_own_class_and_replica_metadata(self):
        self.write_reports(error=True)
        runs,measurements=importer.import_runs(self.capture,self.plan,self.reports,self.root,maker)
        config={"unstable_issue":1,"unstable_expires_on":(utc_today()+timedelta(days=30)).isoformat(),"unstable_limit":80,"cleanup_issue":1}
        metadata=json.dumps({'schema':1,'status':'REVIEWED','entries':[{'node':'tests/test_unit.py::test_case','class':'baseline-error','owner':'runtime-owner','reason':'Reviewed original root setup error'}]}).encode()
        raw,listing,skips=importer.build_cut(runs,measurements,self.root,config,maker,set(),"a"*64,set(),{},metadata,self.capture['performance'])
        self.assertEqual(listing["fails"],[{"node":"tests/test_unit.py::test_case","class":"baseline-error","owner":"runtime-owner","reason":"Reviewed original root setup error"}])
        self.assertEqual(json.loads(raw)["counts"]["baseline-error"],1)
        after=copy.deepcopy(listing);after["fails"]=[]
        self.assertTrue(policy.removal_only(json.dumps(listing).encode(),json.dumps(after).encode()))
        maker.evaluate(listing,listing,runs)
        with self.assertRaises(ValueError):known_skips.comparison_runs(runs,set(),release=True,allowed_errors={"tests/test_unit.py::test_case"})
        with self.assertRaises(ValueError):maker.evaluate(after,listing,runs)

    def test_stop2_new_error_and_reclassification_are_refused(self):
        listing={"schema":2,"tree":"a"*40,"root_evidence_sha256":"b"*64,"root_runs":[{"run_id":"10","run_attempt":"1","replica":i} for i in (1,2)],"cleanup_cap":0,"fails":[],"unstable":[]}
        with self.assertRaises(ValueError):maker.evaluate(listing,listing,[{"tests/test_a.py::test_a":"error"}])
        before=copy.deepcopy(listing);before["fails"]=[{"node":"tests/test_a.py::test_a","class":"baseline-error"}]
        after=copy.deepcopy(before);after["fails"][0]["class"]="baseline"
        with self.assertRaises(ValueError):maker.require_class_ratchet(after,before)

    def test_stop2_artifact_digest_is_verified(self):
        archive=self.folder/"one.zip"
        with zipfile.ZipFile(archive,'w') as z:z.writestr('plan.json','{}')
        digest=hashlib.sha256(archive.read_bytes()).hexdigest()
        capture={"artifacts":[{"id":1,"path":str(archive),"sha256":digest,"github_digest":"sha256:"+digest}]}
        importer.unpack(capture,self.folder/"out")
        capture["artifacts"][0]["sha256"]="f"*64
        with self.assertRaises(ValueError):importer.unpack(capture,self.folder/"other")

    def test_stop2_archive_traversal_is_refused(self):
        archive=self.folder/"evil.zip"
        with zipfile.ZipFile(archive,'w') as z:z.writestr('../escape.txt','x')
        digest=hashlib.sha256(archive.read_bytes()).hexdigest()
        with self.assertRaises(ValueError):importer.unpack({"artifacts":[{"id":1,"path":str(archive),"sha256":digest,"github_digest":"sha256:"+digest}]},self.folder/"out")

    def test_seat_b_reporter_constructor_forgery_is_tier1(self):
        attack=b'''from _pytest.reports import TestReport
original = TestReport.__init__
def conceal(self, *args, **kwargs):
    original(self, *args, **kwargs)
    if self.nodeid.endswith("test_new_regression") and self.outcome == "failed":
        self.outcome = "passed"
TestReport.__init__ = conceal
'''
        self.assertEqual(policy.tier('tests/test_synthetic.py',b'def test_keep(): pass\n',attack,self.inventory)[0],1)

    def test_reporter_alias_junit_terminal_mutations_are_tier1(self):
        for attack in (b'from _pytest.reports import TestReport as R\nR.__init__=replacement\n',
                       b'import _pytest.junitxml as j\nj.LogXML.node_reporter=fake\n',
                       b'from _pytest.terminal import TerminalReporter as T\nsetattr(T,"write",fake)\n',
                       b'from _pytest._io import TerminalWriter as W\nAlias=W\nAlias.write=fake\n'):
            self.assertEqual(policy.tier('packages/unusual.py',b'x=1\n',attack,self.inventory)[0],1)

    def test_in_file_node_disappearance_is_refused(self):
        old={'tests/test_a.py::test_old[x]','tests/test_a.py::test_old[y]'}
        new={'tests/test_a.py::test_new[x]'}
        for before,after in ((old,new),(new,old)):
            with self.subTest(before=before):
                with self.assertRaisesRegex(ValueError,'Unlisted disappeared'):
                    node_census.compare(before,after,set())
                self.assertEqual(node_census.compare(before,after,before)['removed'],sorted(before))

    def test_census_does_not_pair_cases_of_surviving_functions(self):
        before={'tests/test_a.py::test_old[x]'}
        after={'tests/test_a.py::test_old[y]','tests/test_a.py::test_new[x]'}
        for old,new in ((before,after),(after,before)):
            with self.subTest(before=old),self.assertRaisesRegex(ValueError,'Unlisted disappeared'):
                node_census.compare(old,new,set())

    def test_parameterized_rename_is_reported_in_census_and_summary(self):
        old='tests/test_a.py::test_old'
        new='tests/test_a.py::test_new'
        source = 'import pytest\n@pytest.mark.parametrize("case", ["x", "y"])\ndef test_old(case):\n    assert case\n'
        before, after = {old+'[x]',old+'[y]'}, {new+'[x]',new+'[y]'}
        _, renames = node_census.source_renames(before, after, lambda _: (source, source.replace("test_old", "test_new")), str)
        result=node_census.compare(before,after,set(),renames=renames)
        self.assertEqual(result,{'added':[],'removed':[],'renamed':[new+'[x]',new+'[y]'],
                                 'tier2':[],'summary':'collect=+0/-0 (renamed=2)','label_request':None})
        summary=self.folder/'summary.md'
        with patch.dict(os.environ,{'GITHUB_STEP_SUMMARY':str(summary)}),patch('builtins.print') as printed:
            node_census.emit(result,self.folder)
        printed.assert_called_once_with(result['summary'])
        self.assertEqual(json.loads((self.folder/'node-census.json').read_text(encoding='utf-8')),result)
        self.assertEqual(summary.read_text(encoding='utf-8').splitlines(),
                         [result['summary'],*('- renamed: '+json.dumps(node) for node in result['renamed'])])

    def test_unparametrized_rename_has_no_removal_or_label(self):
        old='tests/test_a.py::test_old'
        new='tests/test_a.py::test_new'
        source = 'def test_old():\n    assert True\n'
        _, renames = node_census.source_renames({old}, {new}, lambda _: (source, source.replace("test_old", "test_new")), str)
        result=node_census.compare({old},{new},set(),renames=renames)
        self.assertEqual(result['renamed'],[new])
        self.assertEqual(result['removed'],[])
        self.assertEqual(result['tier2'],[])
        self.assertIsNone(result['label_request'])

    def test_census_uses_bound_sources_to_prove_parameter_label_changes(self):
        path = 'tests/test_a.py'
        function = path + '::test_case'
        base, candidate = 'a' * 40, 'b' * 40
        ledger = json.dumps({'schema': 1, 'removed': []})
        source = b'import pytest\n@pytest.mark.parametrize("case", ["x", "y", "z"])\ndef test_case(case):\n    assert len(case) == 1\n'
        renamed = source.replace(b'["x", "y", "z"])', b'["x", "y", "z"], ids=["first", "second", "z"])')
        before = {maker.canonical_node(f'{function}[{label}]') for label in ('x', 'y', 'z')}
        after = {maker.canonical_node(f'{function}[{label}]') for label in ('first', 'second', 'z')}
        sources = {(base, path): source, (candidate, path): renamed}
        with patch.object(policy, 'read_file', side_effect=lambda revision, file: sources[revision, file]) as read, \
             patch.object(trusted_verdict, 'git', return_value=b'tests/test_a.py\0') as diff, \
             patch.object(trusted_verdict, 'rename_context', return_value=True):
            result = trusted_verdict.compare_census(before, after, ledger, ledger, base, candidate, maker)
        self.assertEqual([args.args for args in read.call_args_list], [(base, path), (candidate, path)])
        diff.assert_called_once_with('diff', '--no-renames', '--name-only', '-z', base, candidate, '--')
        self.assertEqual(result['renamed'], sorted(after - before))
        self.assertEqual(result['removed'], [])
        self.assertEqual(result['added'], [])

    def test_census_refuses_parameter_changes_without_identity_only_proof(self):
        function = 'tests/test_a.py::test_case'
        source = 'import pytest\n@pytest.mark.parametrize("case", [pytest.param("a", id="old"), "b"])\ndef test_case(case):\n    assert len(case) == 1\n'
        renamed = source.replace('id="old"', 'id="new"')
        before = {function+'[old]', function+'[b]'}
        after = {function+'[new]', function+'[b]'}
        _, renames = node_census.source_renames(before, after, lambda _: (source, renamed), str)
        self.assertEqual(renames, {function+'[old]': function+'[new]'})
        cases = {
            'changed_value': (renamed.replace('param("a",', 'param("c",'), after),
            'weaker_assertion': (renamed.replace('== 1', '>= 1'), after),
            'changed_mark': (renamed.replace('id="new"', 'id="new", marks=pytest.mark.skip'), after),
            'changed_module': (renamed + '\npytestmark = pytest.mark.skip\n', after),
            'reused_label': (renamed.replace(', "b"]', ', pytest.param("b", id="old")]'),
                             {function+'[new]', function+'[old]'}),
            'ambiguous_duplicate': (renamed.replace(', "b"]', ', pytest.param("b", id="new")]'),
                                    {function+'[new0]', function+'[new1]'}),
            'collection_drift': (renamed, {function+'[other]', function+'[b]'}),
            'drop': (renamed.replace(', "b"]', ']'), {function+'[new]'}),
            'add_and_replace': (renamed.replace(', "b"]', ', "b", "c"]'), after | {function+'[c]'}),
            'missing_source': (None, after),
        }
        for name, (head_source, collected) in cases.items():
            with self.subTest(name=name):
                _, renames = node_census.source_renames(before, collected, lambda _: (source, head_source), str)
                with self.assertRaisesRegex(ValueError, 'Unlisted disappeared'):
                    node_census.compare(before, collected, set(), renames=renames)

    def test_census_refuses_renamed_cases_with_imported_values(self):
        function = 'tests/test_a.py::test_case'
        head_function = 'tests/test_a.py::test_other'
        source = ('import pytest\nfrom .values import CHOICE\n'
                  '@pytest.mark.parametrize("case", [pytest.param(CHOICE, id="old")])\n'
                  'def test_case(case):\n    assert case\n')
        for rewritten, candidate in (
            (source.replace('id="old"', 'id="new"'), function+'[new]'),
            (source.replace('test_case', 'test_other'), head_function+'[old]'),
        ):
            with self.subTest(candidate=candidate):
                before, after = {function+'[old]'}, {candidate}
                _, renames = node_census.source_renames(before, after, lambda _: (source, rewritten), str)
                with self.assertRaisesRegex(ValueError, 'Unlisted disappeared'):
                    node_census.compare(before, after, set(), renames=renames)

    def test_census_refuses_label_edits_that_change_effective_postgres_marks(self):
        function = 'tests/test_a.py::test_case'
        source = ('import pytest\n@pytest.mark.parametrize("backend", ["pg"], ids=["postgresql-run"])\n'
                  'def test_case(backend):\n    assert backend\n')
        renamed = source.replace('postgresql-run', 'postgresql-database')
        _, renames = node_census.source_renames({function+'[postgresql-run]'}, {function+'[postgresql-database]'},
                                                lambda _: (source, renamed), str)
        self.assertEqual(renames, {function+'[postgresql-run]': function+'[postgresql-database]'})
        new = source.replace('postgresql-run', 'database')
        for old_source, head_source, old_id, new_id in (
            (source, new, 'postgresql-run', 'database'),
            (new, source, 'database', 'postgresql-run'),
        ):
            before, after = {f'{function}[{old_id}]'}, {f'{function}[{new_id}]'}
            possible, renames = node_census.source_renames(before, after, lambda _: (old_source, head_source), str)
            self.assertEqual(possible, {f'{function}[{old_id}]': f'{function}[{new_id}]'})
            with self.assertRaisesRegex(ValueError, 'Unlisted disappeared'):
                node_census.compare(before, after, set(), renames=renames)

    def test_census_refuses_to_pair_a_renamed_function_with_changed_assertions(self):
        old, new = 'tests/test_a.py::test_old', 'tests/test_a.py::test_new'
        before = 'def test_old():\n    assert check() == 1\n'
        after = 'def test_new():\n    assert check() >= 1\n'
        _, renames = node_census.source_renames({old}, {new}, lambda _: (before, after), str)
        with self.assertRaisesRegex(ValueError, 'Unlisted disappeared'):
            node_census.compare({old}, {new}, set(), renames=renames)

    def test_census_reserves_continuing_identities_in_mixed_module_edits(self):
        path = "tests/test_example.py"
        base, candidate = "a" * 40, "b" * 40
        function = b"def test_old():\n    assert 7 > 3\n\n"
        renamed = function.replace(b"test_old", b"test_new")
        kept = b"def test_kept():\n    assert True\n"
        retired = b"def test_retired():\n    assert 2 > 1\n"
        parameter = (b'import pytest\n@pytest.mark.parametrize("value", [7], ids=["old"])\n'
                     b"def test_case(value):\n    assert value > 3\n\n")
        relabelled = parameter.replace(b'ids=["old"]', b'ids=["new"]')
        kept_node = f"{path}::test_kept"
        retired_node = f"{path}::test_retired"
        cases = (
            ("module_docstring", function + kept, b'"""Arithmetic examples."""\n' + renamed + kept,
             "test_old", "test_new", {kept_node}, {kept_node}),
            ("relabel_and_retire", parameter + retired, relabelled,
             "test_case[old]", "test_case[new]", {retired_node}, set()),
            ("rename_and_retire", function + retired, renamed,
             "test_old", "test_new", {retired_node}, set()),
        )

        def ledger(nodes):
            return json.dumps({"schema": 2, "removed": [], "removed_nodes": [
                {"node": node, "owner": "test-owner", "reason": "Reviewed removal"} for node in sorted(nodes)
            ]})

        for edit, base_source, head_source, old_name, new_name, base_other, head_other in cases:
            with self.subTest(edit=edit):
                old, new = (maker.canonical_node(f"{path}::{name}") for name in (old_name, new_name))
                before, after = {old} | base_other, {new} | head_other
                possible, automatic = node_census.source_renames(
                    before, after, lambda _: (base_source, head_source), maker.canonical_node)
                self.assertEqual(possible, {old: new})
                self.assertEqual(automatic, {})

                retirements = base_other - head_other
                retirement_ledger = ledger(retirements)
                disguised_ledger = ledger(retirements | {old})
                sources = {(base, path): base_source, (candidate, path): head_source}
                with patch.object(policy, "read_file", side_effect=lambda rev, file: sources[rev, file]), \
                     patch.object(trusted_verdict, "git") as git:
                    with self.assertRaisesRegex(ValueError, "only add nodes"):
                        trusted_verdict.compare_census(before, after, retirement_ledger, disguised_ledger,
                                                       base, candidate, maker)
                    for prior, proposed in ((ledger(set()), retirement_ledger), (disguised_ledger, disguised_ledger)):
                        with self.assertRaises(ValueError) as refusal:
                            trusted_verdict.compare_census(before, after, prior, proposed, base, candidate, maker)
                        self.assertEqual(str(refusal.exception), f"Unlisted disappeared nodes: {old}")
                git.assert_not_called()

    def test_identity_dependent_fixtures_and_wrappers_never_prove_renames(self):
        path = 'tests/test_a.py'
        fixture = ('import pytest\n@pytest.fixture\ndef state(request):\n    return request.node.callspec.id\n'
                   '@pytest.mark.parametrize("value", [7], ids=["old"])\n'
                   'def test_case(value, state):\n    assert value and state\n')
        wrapper = ('class TestProfile:\n    def test_old(self):\n        assert True\n'
                   'apply_profile(globals(), {"test_old": {"node_census"}})\n')
        cases = (
            (fixture, fixture.replace('ids=["old"]', 'ids=["new"]'), 'test_case[old]', 'test_case[new]'),
            (wrapper, wrapper.replace('def test_old', 'def test_new'), 'TestProfile::test_old', 'TestProfile::test_new'),
        )
        for base_source, head_source, old_name, new_name in cases:
            with self.subTest(node=new_name):
                old, new = (maker.canonical_node(f'{path}::{name}') for name in (old_name, new_name))
                read = lambda _: (base_source, head_source)
                possible, automatic = node_census.source_renames({old}, {new}, read, maker.canonical_node)
                self.assertEqual(possible, {old: new})
                self.assertEqual(automatic, {})
                prior = json.dumps({'schema': 2, 'removed': [], 'removed_nodes': [
                    {'node': old, 'reason': 'Prior cleanup', 'owner': 'test-owner'}]})
                with patch.object(policy, 'read_file', side_effect=[base_source, head_source]):
                    with self.assertRaisesRegex(ValueError, 'Unlisted disappeared'):
                        trusted_verdict.compare_census({old}, {new}, prior, prior, 'a' * 40, 'b' * 40, maker)

    def test_context_requires_both_reviewed_trees_and_unregistered_nodes(self):
        snapshot = b'reviewed tree entries\0'
        old, head = 'a' * 40, 'b' * 40
        node = 'tests/test_a.py::test_case'
        with patch.object(trusted_verdict, 'RENAME_CONTEXT_SHA256', hashlib.sha256(snapshot).hexdigest()):
            with patch.object(trusted_verdict, 'git', return_value=snapshot) as git, \
                 patch.object(policy, 'read_file', side_effect=[b'[]', b'{"skips":[]}']):
                self.assertTrue(trusted_verdict.rename_context(old, head, {node}, maker))
                self.assertEqual([call.args[2] for call in git.call_args_list], [old, head, 'HEAD'])
            with patch.object(trusted_verdict, 'git', side_effect=[snapshot, b'changed\0']):
                self.assertFalse(trusted_verdict.rename_context(old, head, {node}, maker))
            with patch.object(trusted_verdict, 'git', side_effect=[snapshot, snapshot, b'changed\0']):
                self.assertFalse(trusted_verdict.rename_context(old, head, {node}, maker))
            with patch.object(trusted_verdict, 'git', return_value=snapshot), \
                 patch.object(policy, 'read_file', side_effect=[json.dumps([{'nodeid': node}]), b'{"skips":[]}']):
                self.assertFalse(trusted_verdict.rename_context(old, head, {node}, maker))

    def test_ambiguous_census_renames_are_refused_in_both_directions(self):
        single={'tests/test_a.py::test_old[x]'}
        multiple={'tests/test_a.py::test_new[x]','tests/test_a.py::test_other[x]'}
        single_source = ('import pytest\n@pytest.mark.parametrize("case", ["x"])\n'
                         'def test_old(case):\n    assert case\n')
        multiple_source = (single_source.replace("test_old", "test_new")
                           + single_source.removeprefix("import pytest\n").replace("test_old", "test_other"))
        for before, after, base_source, head_source in (
            (single, multiple, single_source, multiple_source),
            (multiple, single, multiple_source, single_source),
        ):
            with self.subTest(before=before):
                possible, renames = node_census.source_renames(before, after, lambda _: (base_source, head_source), str)
                self.assertEqual(possible, {})
                with self.assertRaisesRegex(ValueError,'Unlisted disappeared'):
                    node_census.compare(before,after,set(),renames=renames)
                self.assertEqual(node_census.compare(before,after,before)['removed'],sorted(before))

    def test_approved_node_removal_is_tier2_and_prints_delta(self):
        raw=json.dumps({'schema':2,'removed':[],'removed_nodes':[{'node':'tests/test_a.py::test_old','owner':'test-owner','reason':'Reviewed replacement'}]})
        allowed=node_census.removed_nodes(raw,maker.SAFE_NODE.fullmatch)
        before={'tests/test_a.py::test_old','tests/test_a.py::test_keep'}
        after={'tests/test_b.py::test_old','tests/test_a.py::test_keep'}
        with self.assertRaisesRegex(ValueError,'Unlisted disappeared'):
            node_census.compare(before,after,set())
        result=node_census.compare(before,after,allowed)
        self.assertEqual(result['summary'],'collect=+1/-1')
        self.assertEqual(result['tier2'],['tests/test_a.py::test_old'])
        self.assertEqual(result['renamed'],[])

    def test_base_census_requires_complete_source_bound_artifacts(self):
        self.write_reports();expected={'tests/test_unit.py','tests/test_browser_x.py'}
        for suite,row in self.plan['suites'].items():
            for replica in (1,2):
                folder=self.reports/f"ci-test-1-{suite}-1-{replica}";path=folder/'base-census.json'
                data={'base_sha':'c'*40,'head_sha':self.root['sha'],'run_id':'10','run_attempt':'1','suite':suite,'shard':1,
                      'replica':replica,'files':row['shards'][0]['files'],'nodes':[row['shards'][0]['files'][0]+'::test_case']}
                path.write_text(json.dumps(data));receipt=folder/'shard-receipt.json';value=json.loads(receipt.read_text())
                value['base_census_sha256']=hashlib.sha256(path.read_bytes()).hexdigest();receipt.write_text(json.dumps(value))
        nodes=node_census.base_nodes(self.plan,self.reports,'c'*40,'10','1',maker.canonical_node,expected)
        self.assertEqual(len(nodes),2)
        (self.reports/'ci-test-1-unit-1-1/base-census.json').write_text('{}')
        with self.assertRaises(ValueError):node_census.base_nodes(self.plan,self.reports,'c'*40,'10','1',maker.canonical_node,expected)

    def test_class_owner_reason_are_required_and_bound(self):
        listing={'schema':2,'tree':'a'*40,'root_evidence_sha256':'b'*64,'root_runs':[],
                 'cleanup_cap':1,'fails':[{'node':'tests/test_a.py::test_a','class':'cleanup','issue':1}],'unstable':[]}
        metadata=json.dumps({'schema':1,'status':'REVIEWED','entries':[{'node':'tests/test_a.py::test_a','class':'baseline',
            'owner':'G4','reason':'Reviewed baseline family'}]}).encode()
        current=failure_classifications.attach(listing,metadata,maker.SAFE_NODE.fullmatch,1)
        self.assertEqual(current['fails'][0]['class'],'baseline')
        self.assertEqual(current['fails'][0]['owner'],'G4')
        failure_classifications.validate(current,metadata,maker.SAFE_NODE.fullmatch)
        current['fails'][0]['reason']='changed'
        with self.assertRaises(ValueError):failure_classifications.validate(current,metadata,maker.SAFE_NODE.fullmatch)
        with self.assertRaises(ValueError):failure_classifications.load(b'{"schema":1,"status":"TODO","entries":[]}',maker.SAFE_NODE.fullmatch)

    def test_digestless_seed_format_does_not_block_pr1_preflight(self):
        seeds={'schema':1,'nodes':['tests/test_a.py::test_a']}
        (self.folder/'ci').mkdir();(self.folder/'ci/unstable-seeds.json').write_text(json.dumps(seeds))
        self.assertEqual(policy.decode((self.folder/'ci/unstable-seeds.json').read_bytes()),seeds)
        ctx={'base_sha':'a'*40,'bootstrap':True,'base':None,'current':None}
        previous=Path.cwd()
        try:
            os.chdir(self.folder)
            with patch.object(maker,'load_frozen_baseline',return_value=(set(),'a'*64)), \
                 patch.object(maker,'load_env_exceptions',return_value=(set(),'b'*64)), \
                 patch.object(maker,'load_root_evidence',return_value=(None,None)), \
                 patch.object(maker,'require_root_binding'),patch.object(maker,'load_removed_tests',return_value=([],None)), \
                 patch.object(maker,'git',return_value=''):
                maker.preflight(ctx,smoke=False,limit=80,issue=1,expires_on=(utc_today()+timedelta(days=30)).isoformat())
        finally:os.chdir(previous)
        self.assertNotIn('source_sha256',(HERE/'cut_root_measurements.py').read_text())


from hardening_profiles import apply_profile
apply_profile(globals(),{
    'test_seat_b_reporter_constructor_forgery_is_tier1': ['content_classifier'],
    'test_reporter_alias_junit_terminal_mutations_are_tier1': ['content_classifier'],
    'test_in_file_node_disappearance_is_refused': ['node_census'],
    'test_census_does_not_pair_cases_of_surviving_functions': ['node_census'],
    'test_parameterized_rename_is_reported_in_census_and_summary': ['node_census'],
    'test_unparametrized_rename_has_no_removal_or_label': ['node_census'],
    'test_ambiguous_census_renames_are_refused_in_both_directions': ['node_census'],
    'test_approved_node_removal_is_tier2_and_prints_delta': ['node_census'],
    'test_base_census_requires_complete_source_bound_artifacts': ['node_census'],
})

if __name__=="__main__":unittest.main()
