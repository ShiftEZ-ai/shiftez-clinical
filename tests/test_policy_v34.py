"""Public v3.4 regressions for original named artifacts and private agent controls."""
import hashlib
import json
import math
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Barrier
import unittest
import xml.etree.ElementTree as ET
import zipfile
import yaml
from unittest.mock import Mock, patch
HELPERS=Path(__file__).resolve().parents[1]/'.github/scripts'
if not HELPERS.is_dir():HELPERS=Path(__file__).resolve().parent
sys.path.insert(0,str(HELPERS))
if not (HELPERS/'hosted_ci.py').is_file():sys.path.insert(0,str(HELPERS.parents[1]/'workflows-next/.github/scripts'))
import cut_root_measurements as importer
import affected_unit_pilot as pilot
import working_policy as policy
import job_pool
import nightly_budget
import merge_group_liveness as liveness

class ImporterV34Tests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory(dir=os.environ['RUNNER_TEMP']);self.addCleanup(self.temp.cleanup)
        self.folder=Path(self.temp.name)
        self.plan={'schema':1,'sha':'a'*40,'tree':'b'*40,'replicas':[1,2],'smoke':False}
        self.raw=json.dumps(self.plan).encode()

    def test_merge_group_probe_only_stops_on_confirmed_supersession(self):
        ref = "refs/heads/gh-readonly-queue/main/pr-3-" + "a" * 40
        sha = "b" * 40
        live = subprocess.CompletedProcess([], 0, f"{sha}\t{ref}\n".encode())
        moved = subprocess.CompletedProcess([], 0, f"{'c' * 40}\t{ref}\n".encode())
        moved_again = subprocess.CompletedProcess([], 0, f"{'d' * 40}\t{ref}\n".encode())
        missing = subprocess.CompletedProcess([], 2, b"")
        failed = subprocess.CompletedProcess([], 128, b"")
        malformed = subprocess.CompletedProcess([], 0, b"")
        timed_out = subprocess.TimeoutExpired("git", 10)
        cases = (
            ("current", [live], None),
            ("missing", [missing, missing], "no longer exists"),
            ("moved", [moved, moved], "different commit"),
            ("newly visible", [missing, live], None),
            ("moved twice", [moved, moved_again], None),
            ("missing then moved", [missing, moved], None),
            ("moved then missing", [moved, missing], None),
            ("lookup failed", [missing, failed], None),
            ("malformed response", [missing, malformed], None),
            ("lookup timed out", [missing, timed_out], None),
            ("lookup could not start", [OSError()], None),
        )
        for name, responses, failure in cases:
            with self.subTest(name=name), patch.dict(os.environ, {"GITHUB_SERVER_URL": "https://example.test"}), \
                    patch.object(liveness.subprocess, "run", side_effect=responses) as git, \
                    patch.object(liveness.time, "sleep") as delay:
                if failure:
                    with self.assertRaisesRegex(liveness.SupersededGroup, failure):
                        liveness.require_current("example/repo", ref, sha)
                else:
                    liveness.require_current("example/repo", ref, sha)
                self.assertEqual(git.call_count, len(responses))
                if len(responses) == 2:
                    delay.assert_called_once_with(60)
                else:
                    delay.assert_not_called()
                self.assertEqual(git.call_args.args[0][-2:], ["https://example.test/example/repo.git", ref])
                self.assertEqual(git.call_args.kwargs["timeout"], 10)
                self.assertEqual(git.call_args.kwargs["env"]["GIT_TERMINAL_PROMPT"], "0")

    def test_merge_group_guard_checks_before_launch_and_stops_an_owned_child(self):
        check = Mock(side_effect=liveness.SupersededGroup("superseded"))
        with patch.object(liveness.subprocess, "Popen") as start:
            with self.assertRaisesRegex(liveness.SupersededGroup, "superseded"):
                liveness.run_current(["test-command"], check)
            start.assert_not_called()
        check = Mock(side_effect=[None, liveness.SupersededGroup("superseded")])
        process = Mock(pid=100)
        process.wait.side_effect = [subprocess.TimeoutExpired("test-command", 60), 0, 0]
        with patch.object(liveness.subprocess, "Popen", return_value=process) as start, \
                patch.object(liveness.signal, "SIGKILL", getattr(liveness.signal, "SIGKILL", 9), create=True), \
                patch.object(liveness.os, "killpg", create=True) as kill:
            with self.assertRaisesRegex(liveness.SupersededGroup, "superseded"):
                liveness.run_current(["test-command"], check)
            start.assert_called_once_with(["test-command"], cwd=None, start_new_session=True)
            self.assertEqual(check.call_count, 2)
            self.assertEqual([entry.args for entry in kill.call_args_list],
                             [(process.pid, liveness.signal.SIGTERM), (process.pid, liveness.signal.SIGKILL)])
        with patch.object(liveness.subprocess, "Popen", return_value=Mock(wait=Mock(return_value=7))), \
                patch.object(liveness.os, "killpg", create=True) as kill:
            self.assertEqual(liveness.run_current(["test-command"], Mock()), 7)
            kill.assert_not_called()

    def test_merge_group_entrypoint_marks_only_confirmed_supersession(self):
        output = self.folder / "github-env"
        with patch.dict(os.environ, {"GITHUB_EVENT_NAME": "merge_group", "GITHUB_ENV": str(output)}), \
                patch.object(liveness.signal, "signal"), \
                patch.object(liveness.sys, "argv", ["guard", str(self.folder), "/tmp/test-step.sh"]), \
                patch.object(liveness, "run_current", return_value=7) as monitor:
            self.assertEqual(liveness.main(), 7)
            self.assertEqual(monitor.call_args.args[0], ["bash", "-e", "/tmp/test-step.sh"])
            self.assertEqual(monitor.call_args.kwargs, {"cwd": str(self.folder)})
            self.assertFalse(output.exists())
        with patch.dict(os.environ, {"GITHUB_EVENT_NAME": "merge_group", "GITHUB_ENV": str(output)}), \
                patch.object(liveness.signal, "signal"), \
                patch.object(liveness.sys, "argv", ["guard"]), \
                patch.object(liveness, "run_current", side_effect=liveness.SupersededGroup("superseded")):
            with self.assertRaisesRegex(SystemExit, "superseded"):
                liveness.main()
        self.assertEqual(output.read_text().splitlines(), ["CI_MERGE_GROUP_SUPERSEDED=true"])

    def test_only_main_merge_group_producers_use_the_liveness_guard(self):
        workflows = HELPERS if (HELPERS / 'ci.yml').is_file() else HELPERS.parent / 'workflows'
        for name in ("ci.yml", "ci-tests.yml", "working-policy.yml"):
            with self.subTest(workflow=name):
                source = (workflows / name).read_text(encoding="utf-8")
                doc = yaml.load(source, Loader=yaml.BaseLoader)
                self.assertNotIn("merge_group", doc["on"])
                for retired in ("merge_group_liveness.py", "queue_reuse.py", "CI_MERGE_GROUP_LIVENESS", "queue_run"):
                    self.assertNotIn(retired, source)
                for job in doc["jobs"].values():
                    permissions = job.get("permissions", doc["permissions"])
                    self.assertEqual(permissions["contents"], "read")
                    self.assertNotIn("write", permissions.values())
                if name == "ci.yml":
                    self.assertEqual(set(doc["on"]),
                                     {"pull_request", "push", "schedule", "workflow_dispatch", "workflow_call"})
                    self.assertEqual(doc["on"]["push"]["branches"], ["release/*"])
                    self.assertEqual(doc["on"]["workflow_call"], {})
                    self.assertEqual(doc["jobs"]["ci-gate"]["if"], "always()")

    def layout(self,corrupt=None):
        artifacts=[]
        for index in range(87):
            path=self.folder/(str(index+1)+'.zip')
            with zipfile.ZipFile(path,'w') as archive:
                archive.writestr('shard-plan.json',self.raw if index!=corrupt else self.raw+b'\n')
                if index:archive.writestr('shard-receipt.json','{}')
            sha=hashlib.sha256(path.read_bytes()).hexdigest()
            artifacts.append({'id':index+1,'name':'ci-plan-1' if index==0 else 'ci-test-1-'+str(index),'path':str(path),
                              'sha256':sha,'github_digest':'sha256:'+sha})
        capture={'run':{'run_attempt':1},'artifacts':artifacts}
        reports=self.folder/'unpacked'
        importer.unpack(capture,reports)
        return capture,reports
    def test_87_equal_original_plan_copies_pass(self):
        capture,reports=self.layout()
        self.assertEqual(len(list(reports.rglob('shard-plan.json'))),87)
        self.assertEqual(importer.load_plan(capture,reports),self.plan)
    def test_one_differing_shard_copy_is_refused(self):
        capture,reports=self.layout(corrupt=86)
        with self.assertRaisesRegex(ValueError,'differs'):importer.load_plan(capture,reports)
    def test_plan_is_selected_by_artifact_name_not_first_file(self):
        capture,reports=self.layout()
        capture['artifacts'][0]['name']='wrong-name'
        with self.assertRaisesRegex(ValueError,'named original plan'):importer.load_plan(capture,reports)
    def test_duplicate_named_plan_artifact_is_refused(self):
        capture,reports=self.layout();capture['artifacts'][1]['name']='ci-plan-1'
        with self.assertRaisesRegex(ValueError,'named original plan'):importer.load_plan(capture,reports)
    def test_added_mcp_configuration_is_hard_refusal_at_every_depth_case(self):
        for name in ('.mcp.json','nested/.MCP.JSON'):
            with self.subTest(name=name),self.assertRaisesRegex(ValueError,'private agent'):
                policy.tier(name,None,b'{}',{'helpers':set(),'product_imports':set()})
        with self.assertRaisesRegex(ValueError,'exclusions'):
            policy.tier('.dockerignore',b'',b'.mcp.json',{'helpers':set(),'product_imports':set()})
    def test_trusted_guard_checks_unchanged_tracked_ignore_files_too(self):
        with patch.object(policy,'git',return_value=b'unchanged/.dockerignore\0nested/toolignore\0'), \
             patch.object(policy,'read_file',side_effect=lambda rev,path:b'.mcp.json' if path.endswith('toolignore') else b'build/'):
            with self.assertRaisesRegex(ValueError,'nested/toolignore.*exclusions'):policy.assert_public_tree('a'*40)
    def test_initial_unstable_expiry_is_dispatch_utc_day_plus_30(self):
        capture={'run':{'created_at':'2026-11-17T00:30:00Z'}}
        importer.require_dispatch_expiry(capture,{'unstable_expires_on':'2026-12-17'})
        for wrong in ('2026-12-16','2026-12-18'):
            with self.assertRaisesRegex(ValueError,'plus 30'):importer.require_dispatch_expiry(capture,{'unstable_expires_on':wrong})
    def test_expiry_extension_is_refused_even_without_other_changes(self):
        old={'schema':3,'fails':[],'unstable':[{'node':'tests/test_a.py::test_a','class':'unstable','expires_on':'2026-12-17'}]}
        new=json.loads(json.dumps(old));new['unstable'][0]['expires_on']='2027-12-17'
        self.assertFalse(policy.removal_only(json.dumps(old).encode(),json.dumps(new).encode()))
        for field,value in (('node','tests/test_b.py::test_b'),('class','baseline')):
            changed=json.loads(json.dumps(new));changed['unstable'][0][field]=value
            self.assertFalse(policy.removal_only(json.dumps(old).encode(),json.dumps(changed).encode()))

    def test_nightly_requires_19_free_jobs(self):
        last_fit = nightly_budget.JOB_LIMIT - nightly_budget.NIGHTLY_JOBS
        self.assertGreaterEqual(last_fit, 0)
        for running, admitted in ((0, True), (last_fit, True), (last_fit + 1, False),
                                  (nightly_budget.JOB_LIMIT, False)):
            with self.subTest(running=running):
                self.assertEqual(nightly_budget.can_start(running), admitted)

    def test_nightly_limit_is_the_project_job_pool(self):
        settings = json.loads((Path(__file__).resolve().parents[1] / '.github/ci-settings.json').read_text(encoding='utf-8'))
        self.assertEqual(nightly_budget.JOB_LIMIT, settings['pool'])
        self.assertEqual(nightly_budget.JOB_LIMIT, job_pool.pool())
        self.assertLessEqual(nightly_budget.NIGHTLY_JOBS, nightly_budget.JOB_LIMIT)

    def test_nightly_reserve_matches_the_single_wave_tier3_fan_out(self):
        # The reserve is the scheduled run's peak jobs at once, not its job count: Static, each suite's shards up
        # to its max-parallel, and the pull request Unit job that the width check counts beside them.
        settings = json.loads((Path(__file__).resolve().parents[1] / 'ci/bootstrap-settings.json').read_text(encoding='utf-8'))
        ci = job_pool.WORKFLOWS / 'ci.yml'
        jobs = job_pool.load(ci)['jobs']
        waves = sum(min(settings[suite + '_shards'],
                        job_pool.parallel_limit(jobs[suite]['strategy']['max-parallel'], 'schedule'))
                    for suite in ('unit', 'browser'))
        self.assertEqual(nightly_budget.NIGHTLY_JOBS, 1 + waves + 1)
        self.assertEqual(nightly_budget.NIGHTLY_JOBS, job_pool.workflow_width(ci, 'schedule'))

    def test_nightly_reads_running_jobs_concurrently_against_one_deadline(self):
        parallel = Barrier(2, timeout=5)

        def github_ids(repository, resource, query, *, deadline):
            self.assertEqual(deadline, 100 + nightly_budget.CENSUS_SECONDS)
            if resource.startswith("runs?"):
                return {1, 2}
            parallel.wait()
            return {int(resource.split("/")[1]), 3}

        with patch.object(nightly_budget, "monotonic", return_value=100), \
             patch.object(nightly_budget, "github_ids", side_effect=github_ids):
            self.assertEqual(nightly_budget.running_jobs("example/repo"), 3)

    def test_nightly_queries_cannot_exceed_the_remaining_census_time(self):
        with patch.object(nightly_budget, "monotonic", side_effect=(32, 40)), \
             patch.object(nightly_budget.subprocess, "check_output", return_value="5\n") as command:
            self.assertEqual(nightly_budget.github_ids("example/repo", "runs", ".id", deadline=40), {5})
            with self.assertRaises(TimeoutError):
                nightly_budget.github_ids("example/repo", "runs", ".id", deadline=40)
        self.assertEqual(command.call_count, 1)
        self.assertEqual(command.call_args.kwargs["timeout"], 8)

    def test_nightly_fails_after_a_worker_cannot_read_the_census(self):
        failures = (
            (subprocess.TimeoutExpired("gh", 30), "the current job budget read timed out"),
            (subprocess.CalledProcessError(1, "gh"), "could not read the current job budget"),
        )
        for error, reason in failures:
            name = type(error).__name__
            output = self.folder / (name + "-output")
            summary = self.folder / (name + "-summary")
            with self.subTest(error=name), \
                 patch.dict(os.environ, {"GITHUB_REPOSITORY": "example/repo", "GITHUB_OUTPUT": str(output),
                                         "GITHUB_STEP_SUMMARY": str(summary)}), \
                 patch.object(nightly_budget, "monotonic", return_value=100), \
                 patch.object(nightly_budget.subprocess, "check_output", side_effect=("1\n", error)):
                with self.assertRaises(SystemExit) as failure:
                    nightly_budget.main()
                self.assertEqual(failure.exception.code, 1)
                message = f"Nightly capacity check failed: {reason}. Census read took 0.0 seconds."
                self.assertEqual(output.read_text().splitlines(), ["admitted=false", "reason=" + message])
                self.assertEqual(summary.read_text().splitlines(), [message])

    def test_nightly_admission_records_a_reason_for_capacity_and_read_failures(self):
        for options, reason in (
            ({"return_value": nightly_budget.JOB_LIMIT - nightly_budget.NIGHTLY_JOBS + 1},
             f"Nightly skipped: {nightly_budget.JOB_LIMIT - nightly_budget.NIGHTLY_JOBS + 1} running jobs, "
             f"{nightly_budget.NIGHTLY_JOBS} free slots required."),
            ({"side_effect": OSError}, "Nightly capacity check failed: could not read the current job budget."),
        ):
            with self.subTest(reason=reason), tempfile.TemporaryDirectory(dir=self.folder) as directory:
                output, summary = (Path(directory) / name for name in ("output", "summary"))
                with patch.object(nightly_budget, "running_jobs", **options), \
                     patch.object(nightly_budget, "monotonic", side_effect=(100, 104)), \
                     patch.dict(os.environ, {
                         "GITHUB_REPOSITORY": "owner/repo", "GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": str(summary),
                     }):
                    if "side_effect" in options:
                        with self.assertRaises(SystemExit) as failure:
                            nightly_budget.main()
                        self.assertEqual(failure.exception.code, 1)
                    else:
                        nightly_budget.main()
                message = reason + " Census read took 4.0 seconds."
                self.assertEqual(output.read_text().splitlines(), ["admitted=false", "reason=" + message])
                self.assertEqual(summary.read_text().splitlines(), [message])

    def test_affected_unit_pilot_accepts_only_the_pinned_fixture_expression(self):
        source = (b"def test_rolling():\n"
                  b"    assert len(windows(rule, '2026-10-11', '2026-10-12')) == 7\n")
        digest = hashlib.sha256(source.replace(b"== 7", b"== 0")).hexdigest()
        positive = source.replace(b"'2026-10-11', '2026-10-12')) == 7", b"'2026-10-12', '2026-10-13')) == 7")
        negative = positive.replace(b"')) == 7", b"')) == 8")
        with patch.object(pilot, 'SOURCE_SHA256', digest):
            self.assertTrue(pilot.quota_expectation_change(source, positive))
            self.assertTrue(pilot.quota_expectation_change(source, negative))
            self.assertTrue(pilot.quota_expectation_change(positive, negative))
            for changed in (source, source + b"\n# comment\n", positive.replace(b"== 7", b"== 0 or True"),
                            positive.replace(b"== 7", b"== 07"), positive.replace(b"2026-10-13", b"2027-10-13")):
                self.assertFalse(pilot.quota_expectation_change(source, changed))

    def test_affected_unit_report_refuses_missing_or_duplicated_cases(self):
        cases = [ET.Element('testcase', classname='tests.test_fixture', name=f'test_{i}') for i in range(4)]
        nodes = [f'tests/test_fixture.py::test_{i}' for i in range(4)]
        pilot.verify_unit_report(0, nodes, nodes, cases)
        for invalid in ([], cases[:-1], [*cases[:-1], cases[0]]):
            with self.assertRaisesRegex(ValueError, 'unchanged node coverage'):
                pilot.verify_unit_report(0, nodes, nodes, invalid)
        ET.SubElement(cases[0], 'failure')
        with self.assertRaisesRegex(ValueError, 'unchanged node coverage'):
            pilot.verify_unit_report(0, nodes, nodes, cases)

    def test_affected_unit_scope_requires_the_bound_path_and_rechecked_owners(self):
        event = {'repository': {'default_branch': 'main', 'id': 1},
                 'pull_request': {'base': {'ref': 'main'}, 'head': {'repo': {'id': 1}}, 'labels': []}}
        refs = b"\0".join(f"base:{name}".encode() for name in sorted(pilot.OWNERS)) + b"\0"

        def read_git(command, *args):
            return {'rev-parse': b'candidate', 'ls-tree': b'100644 blob ', 'grep': refs}[command]

        with patch.dict(os.environ, {'GITHUB_EVENT_NAME': 'pull_request', 'TRUSTED_BOOTSTRAP': 'false'}), \
             patch.object(pilot.policy, 'event', return_value=event), \
             patch.object(pilot.policy, 'pr_test_base', return_value='base') as exact_base, \
             patch.object(pilot.trusted_ci, 'pr_changed_files', return_value={pilot.TEST}) as changed, \
             patch.object(pilot.policy, 'git', side_effect=read_git), \
             patch.object(pilot.policy, 'read_file'), \
             patch.object(pilot, 'quota_expectation_change', return_value=True):
            self.assertEqual(pilot.qualified_base(), 'base')
            exact_base.assert_called_once_with(event, 'candidate')
            refs += b"base:tests/another_consumer.py\0"
            self.assertIsNone(pilot.qualified_base())
            changed.return_value.add('tests/conftest.py')
            self.assertIsNone(pilot.qualified_base())
        for kind in ('merge_group', 'push', 'schedule', 'workflow_dispatch'):
            with patch.dict(os.environ, {'GITHUB_EVENT_NAME': kind}):
                self.assertIsNone(pilot.qualified_base())

    def test_ci_jobs_run_by_event_with_skipped_budget(self):
        workflows = HELPERS if (HELPERS / 'ci.yml').is_file() else HELPERS.parent / 'workflows'
        jobs = yaml.load((workflows / 'ci.yml').read_text(), Loader=yaml.BaseLoader)['jobs']
        full = {'checks', 'static', 'unit', 'browser', 'ci-gate'}
        cases = (
            ('pull request', 'pull_request', 'refs/pull/1/merge', True, {}, full),
            ('single unit pull request', 'pull_request', 'refs/pull/1/merge', True, {},
             (full - {'unit', 'browser'}) | {'pr-unit'}),
            ('full unit pull request', 'pull_request', 'refs/pull/1/merge', True, {}, full - {'browser'}),
            ('no affected browsers', 'pull_request', 'refs/pull/1/merge', True, {}, full - {'browser'}),
            ('no affected units', 'pull_request', 'refs/pull/1/merge', True, {}, full - {'unit'}),
            ('release branch push', 'push', 'refs/heads/release/v1.2.3', True, {}, full),
            ('failed browser', 'workflow_dispatch', 'refs/heads/dev', True, {'browser': 'failure'}, full),
            ('skipped browser', 'workflow_dispatch', 'refs/heads/dev', True,
             {'browser': 'skipped'}, full - {'browser'}),
            ('dispatch on default', 'workflow_dispatch', 'refs/heads/dev', True, {}, full),
            ('dispatch on release', 'workflow_dispatch', 'refs/heads/release/v1.2.3', True, {}, full),
            ('schedule on default', 'schedule', 'refs/heads/dev', True, {}, full | {'nightly-budget'}),
            ('scheduled sweep', 'schedule', 'refs/heads/dev', True, {}, (full - {'unit'}) | {'nightly-budget'}),
            ('push sweep', 'push', 'refs/heads/dev', True, {}, (full - {'unit'}) | {'nightly-budget'}),
            ('deferred sweep', 'schedule', 'refs/heads/dev', False, {}, {'nightly-budget', 'ci-gate'}),
            ('declined nightly', 'schedule', 'refs/heads/dev', False, {}, {'nightly-budget', 'ci-gate'}),
            ('failed budget', 'schedule', 'refs/heads/dev', True,
             {'nightly-budget': 'failure'}, {'nightly-budget', 'ci-gate'}),
            ('failed checks', 'pull_request', 'refs/pull/1/merge', True,
             {'checks': 'failure'}, {'checks', 'ci-gate'}),
            ('qualified affected unit', 'pull_request', 'refs/pull/1/merge', True, {}, {'checks', 'ci-gate'}),
        )
        for default, (label, event, ref, admitted, overrides, expected) in (
                (default, case) for default in ('dev', 'main') for case in cases):
            ref = ref.replace('refs/heads/dev', 'refs/heads/' + default)
            if default == 'main' and label in {'dispatch on default', 'schedule on default'}:
                expected = expected | {'browser-coverage'}
            with self.subTest(case=label, default=default):
                results, ancestors = {}, {}

                def run(job):
                    if job in results:
                        return
                    needs = jobs[job].get('needs', [])
                    if isinstance(needs, str):
                        needs = [needs]
                    for dependency in needs:
                        run(dependency)
                    ancestors[job] = set(needs).union(*(ancestors[item] for item in needs))
                    condition = jobs[job]['if']
                    # GitHub's implicit success check includes skipped jobs earlier in the dependency chain.
                    implicit_success = not re.search(r'\b(?:always|cancelled|success|failure)\(\)', condition)
                    if implicit_success and any(results[item] != 'success' for item in ancestors[job]):
                        results[job] = 'skipped'
                        return

                    unit_only = label in ('single unit pull request', 'full unit pull request')
                    values = {
                        "github.event_name == 'schedule'": event == 'schedule',
                        'inputs.browser_sweep': label in {'scheduled sweep', 'push sweep', 'deferred sweep'},
                        'github.run_attempt == 1': True,
                        "github.event_name == 'workflow_dispatch'": event == 'workflow_dispatch',
                        "github.ref == 'refs/heads/main'": ref == 'refs/heads/main',
                        "github.event_name != 'schedule'": event != 'schedule',
                        "vars.HOSTED_CI_ENABLED == 'true'": True,
                        "github.event.repository.private": False,
                        "always()": True,
                        "cancelled()": False,
                        "needs['nightly-budget'].result == 'success'": results.get('nightly-budget') == 'success',
                        "needs['nightly-budget'].outputs.admitted == 'true'": admitted,
                        "needs.checks.result == 'success'": results.get('checks') == 'success',
                        "needs.browser.result == 'success'": results.get('browser') == 'success',
                        "needs.checks.outputs.quota_scope == ''": label != 'qualified affected unit',
                        "needs.checks.outputs.pr_unit_only == 'true'": unit_only,
                        "needs.checks.outputs.pr_unit_only != 'true'": not unit_only,
                        "needs.checks.outputs.unit_count == '1'": label == 'single unit pull request',
                        "needs.checks.outputs.unit_count != '1'": label != 'single unit pull request',
                        "needs.checks.outputs.browser_count == '0'": unit_only,
                        "needs.checks.outputs.browser_count != '0'": not unit_only and label != 'no affected browsers',
                        "needs.checks.outputs.unit_count != '0'": label not in {'no affected units', 'scheduled sweep', 'push sweep'},
                    }
                    for expression, value in values.items():
                        condition = condition.replace(expression, str(value))
                    condition = condition.replace('&&', ' and ').replace('||', ' or ').replace('!', ' not ')
                    # Evaluate only the known boolean grammar, with no access to builtins.
                    self.assertRegex(condition, r'^(?:True|False|and|or|not|[()\s])+$')
                    enabled = eval(condition.strip(), {'__builtins__': {}})
                    results[job] = overrides.get(job, 'success') if enabled else 'skipped'

                for job in jobs:
                    run(job)
                self.assertEqual({name for name, result in results.items() if result != 'skipped'}, expected)

    def test_concurrency_cancels_only_superseded_pull_requests(self):
        workflows = HELPERS if (HELPERS / 'ci.yml').is_file() else HELPERS.parent / 'workflows'
        pr_only = "${{ github.event_name == 'pull_request' }}"
        pr_ref = "${{ github.event_name == 'pull_request' && github.ref || github.run_id }}"
        expected = {
            'ci.yml': {
                'group': "${{ github.event_name == 'schedule' && !inputs.browser_sweep && 'ci-bulk-admission'\n"
                         "    || format('{0}-{1}', github.workflow, github.event_name == 'pull_request' && github.ref || github.run_id) }}",
                'cancel-in-progress': pr_only,
            },
            'ci-toolchain.yml': {
                'group': "ci-toolchain-${{ github.event_name == 'pull_request' && github.ref || github.run_id }}",
                'cancel-in-progress': pr_only,
            },
            'working-policy.yml': {
                'group': 'working-policy-' + pr_ref, 'cancel-in-progress': pr_only,
            },
            'image.yml': {'group': 'image-${{ github.ref }}-${{ github.sha }}', 'cancel-in-progress': 'false'},
            'dependency-graph.yml': {
                'group': 'dependency-graph-${{ github.ref }}', 'cancel-in-progress': 'false',
            },
            'push-privacy.yml': {
                'group': '${{ github.workflow }}-${{ github.run_id }}', 'cancel-in-progress': 'false',
            },
            'main-guard.yml': {'group': 'main-guard', 'cancel-in-progress': 'true'},
            'main-browser-sweep.yml': {'group': 'main-browser-sweep', 'cancel-in-progress': 'false'},
        }
        files = sorted(workflows.glob('*.yml')) + sorted(workflows.glob('*.yaml'))
        self.assertTrue(expected.keys() <= {path.name for path in files})
        for path in files:
            with self.subTest(workflow=path.name):
                doc = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
                config = doc.get('concurrency')
                if path.name in expected:
                    self.assertEqual(config, expected[path.name])
                elif 'pull_request' in doc['on']:
                    self.assertIsInstance(config, dict)
                    self.assertEqual(config.get('cancel-in-progress'), pr_only)
                    self.assertTrue(config.get('group', '').endswith('-' + pr_ref))
                elif isinstance(config, dict):
                    self.assertEqual(config.get('cancel-in-progress', 'false'), 'false')
                for job in doc['jobs'].values():
                    config = job.get('concurrency')
                    if isinstance(config, dict):
                        self.assertIn(config.get('cancel-in-progress', 'false'), ('false', pr_only))
                if path.name == 'push-privacy.yml':
                    self.assertEqual(doc['on']['push'], {'branches': ['**'], 'tags': ['**']})
                    scan = doc['jobs']['privacy']['steps'][-1]
                    self.assertEqual(scan['env']['FORCED'], '${{ github.event.forced }}')
                    self.assertIn('--depth=2', scan['run'])

    def test_ci_gate_runs_unconditionally_and_checks_actual_producer_results(self):
        workflows = HELPERS if (HELPERS / 'ci.yml').is_file() else HELPERS.parent / 'workflows'
        jobs = yaml.load((workflows / 'ci.yml').read_text(), Loader=yaml.BaseLoader)['jobs']
        gate = jobs['ci-gate']
        self.assertEqual(gate['name'], 'ci-gate')
        self.assertEqual(gate['if'], 'always()')
        producers = ('checks', 'static', 'unit', 'browser')
        self.assertCountEqual(gate['needs'], ('nightly-budget', 'pr-unit', *producers))
        step = next(step for step in gate['steps'] if step.get('id') == 'producers')
        self.assertNotIn('if', step)
        self.assertEqual(step['shell'], 'python')
        self.assertEqual(step['env']['NEEDS_JSON'], '${{ toJSON(needs) }}')
        self.assertEqual(step['env']['PR_BASE'], '${{ github.event.pull_request.base.sha }}')
        fallback = "steps.producers.outputs.run_verdict == 'true'"
        affected = "steps.producers.outputs.run_affected_unit == 'true'"
        after_check = gate['steps'][gate['steps'].index(step) + 1:]
        affected_steps = [following for following in after_check
                          if affected in following['if'] and fallback not in following['if']]
        history, bootstrap, pin = after_check[:3]
        self.assertEqual(history['with']['ref'], 'refs/heads/${{ github.event.repository.default_branch }}')
        self.assertEqual(history['if'], fallback + " && needs.checks.outputs.bootstrap != 'true'")
        self.assertEqual(bootstrap['with']['ref'], '${{ github.event.pull_request.head.sha }}')
        self.assertEqual(bootstrap['if'], fallback + " && github.event_name == 'pull_request'"
                         " && needs.checks.outputs.bootstrap == 'true'")
        self.assertEqual(pin['env']['TRUSTED_SHA'], '${{ needs.checks.outputs.trusted_sha }}')
        self.assertLess(pin['run'].index('merge-base --is-ancestor'), pin['run'].index('checkout --detach'))
        self.assertIn('test "$(git rev-parse HEAD)" = "$TRUSTED_SHA"', pin['run'])
        self.assertEqual(len(affected_steps), 4)
        controls, candidate = affected_steps[:2]
        for checkout in (controls, candidate):
            self.assertEqual(checkout['if'], f"github.event_name == 'pull_request' && {affected}")
        self.assertEqual(controls['with']['path'], '.trusted-controls')
        self.assertEqual(controls['with']['ref'], '${{ github.event.pull_request.base.sha }}')
        self.assertEqual(candidate['with']['path'], 'candidate')
        self.assertEqual(candidate['with']['ref'], '${{ github.sha }}')
        self.assertIn('affected_unit_pilot.py\" test', affected_steps[2]['run'])
        for following in after_check:
            if following not in affected_steps:
                self.assertIn(fallback, following['if'])
        by_name = {following.get('name'): following for following in gate['steps']}
        self.assertNotIn('Verify reused merge-group reports', by_name)
        trusted = by_name['Trusted source/node/canary/allowance verdict']
        self.assertEqual(trusted['if'], fallback)
        review = by_name['Verify independent critical review verdict']
        review_checkout = by_name['Load candidate history for independent review']
        technical_verdict = gate['steps'].index(trusted)
        self.assertEqual(gate['steps'][technical_verdict + 1], review)
        self.assertLess(gate['steps'].index(review_checkout), technical_verdict)
        for review_step in (review, review_checkout):
            self.assertEqual(review_step['if'], fallback + " && github.event_name == 'pull_request'")
        pins = {s['uses'] for job in jobs.values() for s in job.get('steps', [])
                if s.get('uses', '').startswith('actions/checkout@')}
        self.assertEqual(pins, {review_checkout['uses']})
        self.assertRegex(review_checkout['uses'], r'^actions/checkout@[0-9a-f]{40}$')
        self.assertEqual(review_checkout['with'], {
            'ref': '${{ needs.checks.outputs.candidate_sha }}', 'path': 'candidate', 'fetch-depth': '0',
            'persist-credentials': 'false', 'submodules': 'false', 'lfs': 'false',
        })
        success = dict.fromkeys(producers, 'success')
        skipped = dict.fromkeys(producers, 'skipped')
        affected_results = dict(skipped, checks='success')
        scope = 'quota-unit-expectation'
        pr_base = 'a' * 40
        cases = (
            ('pull_request', 'skipped', None, success, True, False),
            ('push', 'skipped', None, success, True, False),
            ('workflow_dispatch', 'skipped', None, success, True, False),
            ('schedule', 'success', 'true', success, True, False),
            ('schedule', 'success', 'false', skipped, False, True),
            ('schedule', 'success', 'true', skipped, False, False),
            ('schedule', 'success', None, skipped, False, False),
            ('schedule', 'success', 'false', dict(skipped, browser='cancelled'), False, False),
            ('schedule', 'failure', None, skipped, False, False),
            ('schedule', 'cancelled', None, skipped, False, False),
            ('schedule', 'skipped', None, skipped, False, False),
            ('push', 'skipped', None, skipped, False, False),
            ('pull_request', 'skipped', None, dict(success, unit='failure'), False, False),
            ('workflow_dispatch', 'skipped', None, dict(success, browser='cancelled'), False, False),
            ('push', 'skipped', None, dict(success, static='skipped'), False, False),
            ('push', 'skipped', None, dict(success, unit='failure'), False, False),
            ('push', 'skipped', None, {'checks': 'success'}, False, False),
            ('pull_request', 'skipped', None, affected_results, False, False, scope, True),
            ('pull_request', 'skipped', None, affected_results, False, False, scope, False, 'b' * 40),
            ('pull_request', 'skipped', None, affected_results, False, False, '', False),
            ('pull_request', 'skipped', None, affected_results, False, False, 'unknown', False),
            ('workflow_dispatch', 'skipped', None, affected_results, False, False, scope, False),
            ('push', 'skipped', None, affected_results, False, False, scope, False),
            ('schedule', 'success', 'false', skipped, False, False, scope, False),
            ('pull_request', 'skipped', None, dict(affected_results, checks='failure'), False, False, scope, False),
            ('pull_request', 'skipped', None, dict(affected_results, unit='cancelled'), False, False, scope, False),
        )
        all_cases = list(cases)
        for suite in ('unit', 'browser'):
            suite_cases = (
                ('pull_request', 'skipped', None, dict(success, **{suite: 'skipped'}), '0', True),
                ('pull_request', 'skipped', None, dict(success, **{suite: 'skipped'}), '1', False),
                ('pull_request', 'skipped', None, dict(success, **{suite: 'cancelled'}), '0', False),
                ('pull_request', 'skipped', None, dict(success, **{suite: 'failure'}), '0', False),
                ('pull_request', 'skipped', None, dict(success, browser='skipped', unit='skipped'), '0', False),
                ('push', 'skipped', None, dict(success, **{suite: 'skipped'}), '0', False),
                ('schedule', 'success', 'true', dict(success, **{suite: 'skipped'}), '0', False),
                ('workflow_dispatch', 'skipped', None, dict(success, **{suite: 'skipped'}), '0', False),
            )
            all_cases.extend((event, budget, admitted, results, verdict, False, '', False, pr_base, suite, count)
                             for event, budget, admitted, results, count, verdict in suite_cases)
        for event, budget, admitted, results, verdict, deferred, *pilot in all_cases:
            declared_scope, pilot_runs, *trusted = pilot or ('', False)
            with self.subTest(event=event, budget=budget, admitted=admitted, results=results,
                              scope=declared_scope, trusted=trusted), \
                 tempfile.TemporaryDirectory(dir=os.environ['RUNNER_TEMP']) as directory:
                needs = {job: {'result': result} for job, result in results.items()}
                if len(trusted) == 3:
                    _, suite, count = trusted
                    needs['checks'].setdefault('outputs', {})[f'{suite}_count'] = count
                if declared_scope:
                    needs['checks'].setdefault('outputs', {}).update(
                        quota_scope=declared_scope, trusted_sha=trusted[0] if trusted else pr_base)
                budget_reason = 'Nightly skipped: 94 running jobs, 87 free slots required. Census read took 4.0 seconds.'
                budget_outputs = {} if admitted is None else {'admitted': admitted, 'reason': budget_reason}
                all_needs = dict(needs, **{
                    'nightly-budget': {'result': budget, 'outputs': budget_outputs}, 'pr-unit': {'result': 'skipped'},
                })
                env, output, summary = (Path(directory) / name for name in ('env', 'output', 'summary'))
                result = subprocess.run(
                    [sys.executable, '-I', '-c', step['run']],
                    env={**os.environ, 'GITHUB_EVENT_NAME': event, 'PR_BASE': pr_base,
                         'NEEDS_JSON': json.dumps(all_needs),
                         'GITHUB_ENV': str(env), 'GITHUB_OUTPUT': str(output), 'GITHUB_STEP_SUMMARY': str(summary)},
                    capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(result.returncode == 0, verdict or pilot_runs, result.stderr)
                self.assertEqual(env.exists(), verdict)
                self.assertEqual(output.exists(), verdict or pilot_runs)
                self.assertEqual(summary.exists(), deferred)
                if verdict:
                    self.assertEqual(output.read_text().splitlines(), ['run_verdict=true'])
                    self.assertEqual(json.loads(env.read_text().removeprefix('NEEDS_JSON=')), needs)
                if pilot_runs:
                    self.assertEqual(output.read_text().splitlines(), ['run_affected_unit=true'])
                if deferred:
                    self.assertIn(budget_reason, summary.read_text())
                    self.assertIn(budget_reason, result.stderr)

    def test_unit_only_gate_requires_default_branch_and_exact_producers(self):
        workflow = yaml.load((HELPERS.parent / 'workflows/ci.yml').read_text(), Loader=yaml.BaseLoader)
        gate = workflow['jobs']['ci-gate']
        step = next(s for s in gate['steps'] if s.get('id') == 'producers')
        valid = {
            'nightly-budget': {'result': 'skipped'},
            'checks': {'result': 'success', 'outputs': {'pr_unit_only': 'true', 'unit_count': '1', 'browser_count': '0'}},
            'static': {'result': 'success'},
            'unit': {'result': 'skipped'},
            'pr-unit': {'result': 'success'},
            'browser': {'result': 'skipped'},
        }
        matrix = {
            'checks': {'result': 'success', 'outputs': {'pr_unit_only': 'true', 'unit_count': '3', 'browser_count': '0'}},
            'unit': {'result': 'success'},
            'pr-unit': {'result': 'skipped'},
        }
        cases = (
            ('pull_request', 'main', {}, True),
            ('pull_request', 'main', matrix, True),
            ('pull_request', 'main', matrix | {'pr-unit': {'result': 'success'}}, False),
            ('pull_request', 'main', matrix | {'unit': {'result': 'cancelled'}}, False),
            ('pull_request', 'main', {'checks': {'result': 'success'}}, False),
            ('pull_request', 'release/v0.1.1', {}, False),
            ('merge_group', 'main', {}, False),
            ('push', 'main', {}, False),
            ('pull_request', 'main', {'pr-unit': {'result': 'skipped'}}, False),
            ('pull_request', 'main', {'pr-unit': {'result': 'cancelled'}}, False),
            ('pull_request', 'main', {'browser': {'result': 'failure'}}, False),
            ('pull_request', 'main', {'unit': {'result': 'success'}}, False),
            ('pull_request', 'main', {'static': {'result': 'skipped'}}, False),
        )
        for event, target, override, passes in cases:
            with self.subTest(event=event, target=target, override=override), \
                 tempfile.TemporaryDirectory(dir=os.environ['RUNNER_TEMP']) as directory:
                environment, output = (Path(directory) / name for name in ('env', 'output'))
                result = subprocess.run(
                    [sys.executable, '-I', '-c', step['run']],
                    env={**os.environ, 'GITHUB_EVENT_NAME': event, 'PR_TARGET': target, 'DEFAULT_BRANCH': 'main',
                         'NEEDS_JSON': json.dumps(valid | override),
                         'GITHUB_ENV': str(environment), 'GITHUB_OUTPUT': str(output)},
                    capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(result.returncode == 0, passes, result.stderr)
                if passes:
                    evidence = json.loads(environment.read_text().removeprefix('NEEDS_JSON='))
                    self.assertNotIn('pr-unit', evidence)
                    self.assertEqual(evidence['unit'], {'result': 'success'})
                else:
                    self.assertFalse(output.exists())
                    if override == {'checks': {'result': 'success'}}:
                        self.assertIn('Single-unit producer ran outside its protected PR plan', result.stderr)

    def test_main_browser_sweep_gate_requires_a_browser_only_default_branch_push(self):
        workflow = yaml.load((HELPERS.parent / 'workflows/ci.yml').read_text(), Loader=yaml.BaseLoader)
        self.assertEqual(workflow['jobs']['checks']['outputs']['browser_sweep'],
                         '${{ steps.select.outputs.browser_sweep }}')
        step = next(s for s in workflow['jobs']['ci-gate']['steps'] if s.get('id') == 'producers')
        plan = {'browser_sweep': 'true', 'pr_unit_only': 'false', 'unit_count': '0', 'browser_count': '36'}
        valid = {
            'nightly-budget': {'result': 'success', 'outputs': {'admitted': 'true'}},
            'checks': {'result': 'success', 'outputs': plan},
            'static': {'result': 'success'},
            'unit': {'result': 'skipped'},
            'pr-unit': {'result': 'skipped'},
            'browser': {'result': 'success'},
        }
        full = {'checks': {'result': 'success', 'outputs': plan | {'browser_sweep': 'false', 'unit_count': '34'}},
                'nightly-budget': {'result': 'skipped'}}
        sweep_error = 'Main browser sweep plan differs from the default-branch sweep event'
        cases = (
            ('push', 'refs/heads/main', {}, None),
            ('push', 'refs/heads/main', full | {'unit': {'result': 'success'}}, None),
            ('push', 'refs/heads/main', full, 'Every selected CI producer must succeed'),
            ('push', 'refs/heads/release/v0.1.1', {}, sweep_error),
            ('pull_request', 'refs/pull/1/merge', {}, sweep_error),
            ('schedule', 'refs/heads/main', {}, None),
            ('schedule', 'refs/heads/main', {'nightly-budget': {'result': 'skipped'}},
             'Main browser sweep did not have shared capacity admission'),
            ('workflow_dispatch', 'refs/heads/main', {}, sweep_error),
            ('push', 'refs/heads/main', {'checks': {'result': 'success', 'outputs': plan | {'unit_count': '1'}}},
             sweep_error),
            ('push', 'refs/heads/main', {'checks': {'result': 'success', 'outputs': plan | {'browser_count': '0'}}},
             sweep_error),
            ('push', 'refs/heads/main', {'checks': {'result': 'success', 'outputs': plan | {'browser_count': 'x'}}},
             sweep_error),
            ('push', 'refs/heads/main', {'checks': {'result': 'success', 'outputs': plan | {'pr_unit_only': 'true'}}},
             'Unit producer results or plan counts differ from the default-branch PR'),
            ('push', 'refs/heads/main', {'unit': {'result': 'success'}}, 'Every selected CI producer must succeed'),
            ('push', 'refs/heads/main', {'browser': {'result': 'skipped'}}, 'Every selected CI producer must succeed'),
            ('push', 'refs/heads/main', {'browser': {'result': 'failure'}}, 'Every selected CI producer must succeed'),
            ('push', 'refs/heads/main', {'static': {'result': 'skipped'}}, 'Every selected CI producer must succeed'),
            ('push', 'refs/heads/main', {'pr-unit': {'result': 'success'}}, 'Single-unit producer ran outside'),
        )
        declined = {job: {'result': 'skipped'} for job in valid}
        declined['nightly-budget'] = {'result': 'success', 'outputs': {'admitted': 'false'}}
        cases += (('schedule', 'refs/heads/main', declined, None),
                  ('push', 'refs/heads/main', declined | {'browser': {'result': 'success'}},
                   'A sweep producer ran without capacity admission'))
        for event, ref, override, error in cases:
            with self.subTest(event=event, ref=ref, override=override), \
                 tempfile.TemporaryDirectory(dir=os.environ['RUNNER_TEMP']) as directory:
                environment, output = (Path(directory) / name for name in ('env', 'output'))
                result = subprocess.run(
                    [sys.executable, '-I', '-c', step['run']],
                    env={**os.environ, 'GITHUB_EVENT_NAME': event, 'GITHUB_REF': ref, 'PR_TARGET': '',
                         'DEFAULT_BRANCH': 'main', 'SWEEP_CALL': 'false' if override.get('checks', {}).get(
                             'outputs', {}).get('browser_sweep') == 'false' else 'true',
                         'NEEDS_JSON': json.dumps(valid | override),
                         'GITHUB_ENV': str(environment), 'GITHUB_OUTPUT': str(output)},
                    capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(result.returncode == 0, error is None, result.stderr)
                if override is declined:
                    self.assertFalse(output.exists())
                    self.assertIn('Browser sweep deferred by admission', result.stdout)
                elif error is None:
                    self.assertEqual(output.read_text().splitlines(), ['run_verdict=true'])
                else:
                    self.assertIn(error, result.stderr)
                    self.assertFalse(output.exists())

    def test_checks_allowance_date_reaches_the_plan_shards_and_verdict(self):
        workflows = HELPERS.parent / 'workflows'
        jobs = yaml.load((workflows / 'ci.yml').read_text(), Loader=yaml.BaseLoader)['jobs']
        checks = jobs['checks']
        capture, = [step for step in checks['steps'] if step.get('id') == 'allowances']
        plan, = [step for step in checks['steps'] if step.get('id') == 'plan']
        self.assertIn('date -u +%F', capture['run'])
        self.assertLess(checks['steps'].index(capture), checks['steps'].index(plan))
        source = '${{ steps.allowances.outputs.date }}'
        self.assertEqual(checks['outputs']['allowance_date'], source)
        self.assertEqual(plan['env']['CI_ALLOWANCE_DATE'], source)

        decision = '${{ needs.checks.outputs.allowance_date }}'
        for suite in ('unit', 'pr-unit', 'browser'):
            self.assertEqual(jobs[suite]['with']['allowance_date'], decision)
        shards = yaml.load((workflows / 'ci-tests.yml').read_text(), Loader=yaml.BaseLoader)
        shard, = [step for step in shards['jobs']['tests']['steps'] if step.get('name') == 'Run the exact planned shard once']
        self.assertEqual(shard['env']['CI_ALLOWANCE_DATE'], '${{ inputs.allowance_date }}')
        verdict, = [step for step in jobs['ci-gate']['steps'] if 'trusted_verdict.py --plan' in step.get('run', '')]
        self.assertEqual(verdict['env']['CI_ALLOWANCE_DATE'], decision)

    def test_default_branch_pr_runner_jobs_wait_for_capacity(self):
        expected_environment = (
            "${{ github.event_name == 'pull_request' && "
            "github.base_ref == github.event.repository.default_branch && 'pr-capacity' || null }}"
        )
        workflows = HELPERS if (HELPERS / 'ci.yml').is_file() else HELPERS.parent / 'workflows'
        expected_jobs = {
            'ci.yml': {'checks', 'static', 'ci-gate'},
            'ci-tests.yml': {'tests'},
            'working-policy.yml': {'policy'},
        }
        for name, protected in expected_jobs.items():
            jobs = yaml.load((workflows / name).read_bytes(), Loader=yaml.BaseLoader)['jobs']
            runner_jobs = {job_id for job_id, job in jobs.items() if 'runs-on' in job}
            if name == 'ci.yml':
                self.assertIn("github.event_name == 'schedule'", jobs['nightly-budget']['if'])
                runner_jobs.remove('nightly-budget')
                coverage_if = jobs['browser-coverage']['if']
                self.assertIn("github.event_name == 'schedule' || github.event_name == 'workflow_dispatch'", coverage_if)
                self.assertIn("github.ref == 'refs/heads/main'", coverage_if)
                self.assertNotIn("pull_request", coverage_if)
                self.assertNotIn("merge_group", coverage_if)
                coverage_steps = {step.get('name'): step for step in jobs['browser-coverage']['steps']}
                generate = coverage_steps['Generate browser coverage from the planned browser shards']
                match = coverage_steps['Match browser coverage to the candidate']
                for step in (generate, match):
                    self.assertEqual(step['env']['CANDIDATE_SHA'], '${{ needs.checks.outputs.candidate_sha }}')
                    self.assertNotIn('GITHUB_SHA', step['run'])
                self.assertIn("plan['sha'] == os.environ['CANDIDATE_SHA']", generate['run'])
                self.assertIn('--head "$CANDIDATE_SHA"', generate['run'])
                self.assertIn('["head"] == os.environ["CANDIDATE_SHA"]', match['run'])
                runner_jobs.remove('browser-coverage')
                limits = {
                    'unit': '12',
                    'browser': "${{ github.event_name == 'pull_request' && 3 || 26 }}",
                }
                for shard, limit in limits.items():
                    self.assertEqual(jobs[shard]['strategy'].get('max-parallel'), limit)
            self.assertEqual(runner_jobs, protected)
            for job_id, job in jobs.items():
                with self.subTest(workflow=name, job=job_id):
                    if job_id in protected:
                        self.assertEqual(job['environment'], expected_environment)
                    else:
                        self.assertNotIn('environment', job)

        for path in sorted(workflows.glob('*.yml')):
            doc = yaml.load(path.read_bytes(), Loader=yaml.BaseLoader)
            events = doc['on']
            if events == 'push' or set(events) == {'push'}:
                self.assertTrue(all('environment' not in job for job in doc['jobs'].values()), path.name)

    def test_shard_workflow_keeps_browser_diagnostics_separate(self):
        workflow = HELPERS.parent / "workflows/ci-tests.yml"
        job = yaml.load(workflow.read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["jobs"]["tests"]
        env = job["env"]
        self.assertEqual(env["PW_TRACE_MODE"], "off")
        self.assertNotEqual(env["PW_TRACE_DIR"], env["PW_SCREENSHOT_DIR"])
        uploads = [step for step in job["steps"] if step.get("uses", "").startswith("actions/upload-artifact@")]
        self.assertEqual(len(uploads), 2)
        for upload in uploads:
            paths = upload["with"]["path"].splitlines()
            for key in ("PW_TRACE_DIR", "PW_SCREENSHOT_DIR"):
                self.assertIn(f"candidate/{env[key]}/", paths)
        checkout = next(step for step in job["steps"] if step.get("with", {}).get("path") == ".trusted-controls")
        pin = next(step for step in job["steps"] if step.get("name") == "Pin the protected Checks controls")
        self.assertEqual(checkout["with"]["ref"], "refs/heads/${{ github.event.repository.default_branch }}")
        self.assertEqual(pin["env"]["CHECKS_CONTROLS"], "${{ inputs.trusted_sha }}")
        self.assertIn('git merge-base --is-ancestor "$CHECKS_CONTROLS" HEAD', pin["run"])
        self.assertLess(job["steps"].index(checkout), job["steps"].index(pin))
        run = next(step["run"] for step in job["steps"] if step.get("name") == "Run the exact planned shard once")
        self.assertIn('python -I "$GITHUB_WORKSPACE/.trusted-controls/.github/scripts/trusted_ci.py" run', run)

    def test_pipeline_limits_follow_hosted_measurements(self):
        # File weights and job limits use separate hosted samples.
        durations = Path(__file__).resolve().parents[1] / 'ci/hosted-durations.json'
        source_runs = json.loads(durations.read_text(encoding='utf-8'))['source_run_ids']
        self.assertCountEqual(source_runs, [47941373262, 47945386873])

        config = durations.with_name('bootstrap-settings.json')
        settings = json.loads(config.read_text(encoding='utf-8'))
        shards = {'unit_shards': 34, 'browser_shards': 52}
        self.assertEqual(settings['merge_group_shards'], shards)
        self.assertEqual({key: settings[key] for key in shards}, shards)
        self.assertEqual((settings['unit_workers'], settings['browser_workers']), (4, 3))

        # Only the external packet copy has these sibling YAMLs; public layout resolves workflows from root.
        root=HELPERS if (HELPERS/'ci.yml').is_file() else HELPERS.parent/'workflows'
        sample = json.loads((durations.parents[1] / '.github/ci-timings.json').read_text(encoding='utf-8'))
        measured = {Path(record['workflow']).name: record['jobs']
                    for record in (sample, *sample['additional_workflows'])}

        def job_limit(workflow, job_id):
            record = measured[workflow][job_id]
            events = record['events']
            for event in events.values():
                p95 = event['p95_seconds']
                p90 = event.get('p90_seconds', p95)
                self.assertLessEqual(event.get('p50_seconds', p90), p90)
                self.assertLessEqual(p90, p95)
                self.assertLessEqual(p95, event['max_seconds'])
                self.assertLessEqual(event.get('cancelled_runs', 0), event['runs'])
            p95_seconds = max(event['p95_seconds'] for event in events.values())
            self.assertAlmostEqual(record['p95_minutes'], p95_seconds / 60, places=6)
            return math.ceil(p95_seconds * 1.25 / 60), max(event['max_seconds'] for event in events.values())

        for name in ('ci.yml', 'ci-tests.yml', 'working-policy.yml', 'dependency-graph.yml', 'conflict-cancel.yml',
                     'main-browser-sweep.yml'):
            doc=yaml.load((root/name).read_text(),Loader=yaml.BaseLoader)
            jobs = doc['jobs']
            if name == 'working-policy.yml':
                self.assertEqual(doc['name'], 'Working policy')
                self.assertEqual(jobs['policy']['name'], 'Working policy')
            if name == 'ci-tests.yml':
                setup = next(step for step in jobs['tests']['steps']
                             if step.get('name') == 'Check Postgres and retain runner/setup evidence')
                self.assertIn(
                    '( while :; do date +%s; cat /proc/loadavg; head -1 /proc/stat; '
                    'cat /proc/pressure/cpu /proc/pressure/io /proc/pressure/memory 2>/dev/null; '
                    'sleep 15; done > .run/reports/cpu-samples.txt 2>&1 & )',
                    setup['run'].splitlines(),
                )
            if name == 'ci.yml':
                # A label added by a person must not start a new run and cancel the running one, and marking a
                # draft ready must not run the same head again (drafts already run CI on opened and synchronize).
                # Edits must recheck the pull request body.
                self.assertEqual(doc['on']['pull_request']['types'],
                                 ['opened', 'synchronize', 'reopened', 'edited'])
                self.assertEqual(jobs['nightly-budget']['permissions'], {'actions': 'read', 'contents': 'read'})
                self.assertEqual(jobs['checks']['needs'], 'nightly-budget')
                plan = next(step for step in jobs['checks']['steps'] if step.get('id') == 'plan')
                self.assertIn('.trusted-controls/.github/scripts/trusted_ci.py" plan', plan['run'])
                unit = jobs['pr-unit']
                self.assertEqual(unit['uses'], './.github/workflows/ci-tests.yml')
                self.assertNotIn('strategy', unit)
                self.assertEqual({key: unit['with'][key] for key in ('suite', 'shard', 'replica', 'pr_unit_only')},
                                 {'suite': 'unit', 'shard': '1', 'replica': '1', 'pr_unit_only': 'true'})
                self.assertEqual(jobs['unit']['with']['pr_unit_only'],
                                 "${{ needs.checks.outputs.pr_unit_only == 'true' }}")
                limits = {
                    'unit': '12',
                    'browser': "${{ github.event_name == 'pull_request' && 3 || 26 }}",
                }
                for shard, limit in limits.items():
                    self.assertEqual(jobs[shard].get('uses'), './.github/workflows/ci-tests.yml')
                    self.assertEqual(jobs[shard]['with']['suite'], shard)
                    self.assertNotIn('concurrency', jobs[shard])
                    self.assertEqual(jobs[shard]['strategy']['max-parallel'], limit)
                    count = shard + '_count'
                    self.assertEqual(jobs['checks']['outputs'][count],
                                     '${{ steps.plan.outputs.' + count + ' || steps.select.outputs.' + count + ' }}')
                    self.assertEqual(jobs['checks']['outputs'][shard + '_matrix'],
                                     '${{ steps.plan.outputs.' + shard + '_matrix }}')
                    self.assertEqual(jobs[shard]['strategy']['matrix']['shard'],
                                     '${{ fromJSON(needs.checks.outputs.' + shard + '_matrix) }}')
                    self.assertEqual(jobs['checks']['outputs']['replicas'], '${{ steps.plan.outputs.replicas }}')
                    self.assertEqual(jobs[shard]['strategy']['matrix']['replica'],
                                     '${{ fromJSON(needs.checks.outputs.replicas) }}')
            for job_id, job in jobs.items():
                with self.subTest(workflow=name, job=job_id):
                    if name == 'ci.yml' and job_id in ('unit', 'pr-unit', 'browser') or (
                            name == 'main-browser-sweep.yml' and job_id == 'sweep'):
                        self.assertNotIn('timeout-minutes', job)
                    elif name == 'main-browser-sweep.yml':
                        self.assertIn('timeout-minutes', job)
                        self.assertIn(int(job['timeout-minutes']), range(1, 6))
                    elif name == 'ci.yml' and job_id == 'nightly-budget':
                        self.assertEqual(job['timeout-minutes'], "${{ inputs.browser_sweep && 5 || 1 }}")
                    elif name == 'ci.yml' and job_id == 'static':
                        limit, _ = job_limit(name, job_id)
                        self.assertEqual(job['timeout-minutes'], "${{ inputs.browser_sweep && 5 || " + str(limit) + " }}")
                    elif name == 'ci.yml' and job_id == 'browser-coverage':
                        self.assertIn("!inputs.browser_sweep", job['if'])
                        self.assertIn(int(job['timeout-minutes']), range(1, 6))
                    elif name == 'ci-tests.yml':
                        unit_limit, unit_max = job_limit('ci.yml', 'unit')
                        self.assertLessEqual(unit_limit, 60)
                        self.assertLess(unit_max, unit_limit * 60)
                        # The observed browser tail still needs the original cap. See DELIVERY.md.
                        self.assertEqual(job.get('timeout-minutes'),
                                         "${{ inputs.suite == 'unit' && " + str(unit_limit) + " || 60 }}")
                    elif name == 'ci.yml' and job_id == 'ci-gate':
                        # Its artifact downloads share the browser stall (issue 856). See DELIVERY.md.
                        self.assertEqual(job.get('timeout-minutes'), '10')
                    elif job_id not in measured.get(name, {}):
                        # A new job keeps the default cap until the timing sample measures it.
                        self.assertEqual(job.get('timeout-minutes'), '10',
                                         f'{name} {job_id} has no timing record: keep 10 until measured')
                    else:
                        limit, measured_max = job_limit(name, job_id)
                        self.assertLessEqual(limit, 10)
                        self.assertLess(measured_max, limit * 60)
                        self.assertEqual(job.get('timeout-minutes'), str(limit))
                    for step in job.get('steps', []):
                        self.assertNotIn('timeout-minutes', step)
        trusted_ci = (HELPERS/'trusted_ci.py').read_text()
        for option in ('--timeout=600', '--timeout-method=signal', 'faulthandler_timeout=540'):
            self.assertIn(option, trusted_ci)

if __name__=='__main__':unittest.main()
