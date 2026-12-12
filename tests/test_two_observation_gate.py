"""Ordinary gate observations never grant an implicit committed allowance."""
from contextlib import chdir
from datetime import date, timedelta
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "ci"), str(ROOT / ".github/scripts"), str(ROOT / "tests")]
import make_known_failures as maker
import known_skips
from quarantine_registry import utc_today

NODE = "tests/test_product.py::test_a"
STALE_SHA = "a" * 40


def is_early_daily_off_peak_cron(cron):
    """Require one fixed daily run before 06:00 UTC, away from quarter hours."""
    fields = cron.split()
    if len(fields) != 5 or fields[2:] != ["*", "*", "*"]:
        return False
    if not all(re.fullmatch(r"[0-9]{1,2}", field) for field in fields[:2]):
        return False
    minute, hour = map(int, fields[:2])
    return minute < 60 and minute % 15 != 0 and hour < 6


class TwoObservationGateTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(dir=os.environ["RUNNER_TEMP"])
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        passed = {NODE: "passed"}
        self.current = maker.candidate_list([passed, passed], set(), "a" * 40, 1,
            (utc_today() + timedelta(days=30)).isoformat(), 80, cleanup_cap=0,
            root_evidence_sha256="b" * 64,
            root_runs=[{"run_id": "1", "run_attempt": "1", "replica": r} for r in (1, 2)])

    def evaluate(self, values, **kwargs):
        return maker.evaluate(self.current, self.current, [{NODE: v} for v in values], **kwargs)

    def report(self, tag, message, trace="tests/test_product.py:9: fixture"):
        suite = ET.Element("testsuite")
        case = ET.SubElement(suite, "testcase", classname="tests.test_product", name="test_a")
        ET.SubElement(case, tag, message=message).text = trace
        ET.ElementTree(suite).write(self.folder / "junit.xml")
        (self.folder / "shard-receipt.json").write_text(json.dumps({"reports": [{"file": "junit.xml"}]}))

    def test_assertion_once_is_unstable_without_rewriting_list(self):
        self.assertTrue(self.evaluate(["failed", "passed"]))
        before = maker.encoded(self.current)
        summary = self.folder / "summary.md"
        with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary)}):
            rows = maker.report_outside(self.current, [{NODE: "failed"}, {NODE: "passed"}], self.folder)
        self.assertIn("UNSTABLE outside-list nodes: 1", summary.read_text())
        self.assertIn(NODE, summary.read_text())
        self.assertEqual(json.loads((self.folder / "outside-observations.json").read_text())["unstable_count"], 1)
        self.assertEqual(rows[0]["test_file"], "tests/test_product.py")
        self.assertEqual(rows[0]["status"], "PROPOSED")
        self.assertEqual(maker.encoded(self.current), before)
        self.assertFalse((self.folder / "known-failures.json").exists())

    def test_assertion_twice_blocks(self):
        with self.assertRaisesRegex(ValueError, "New failures"):
            self.evaluate(["failed", "failed"])

    def test_product_error_once_is_unstable_after_classification(self):
        self.report("error", "TypeError: invalid product collection")
        reviewed = maker.product_error_nodes(self.folder)
        self.assertEqual(reviewed, {NODE})
        self.assertTrue(self.evaluate(["error", "passed"], product_errors=reviewed))

    def test_product_error_twice_blocks(self):
        with self.assertRaisesRegex(ValueError, "New errors"):
            self.evaluate(["error", "error"], product_errors={NODE})

    def test_mixed_error_and_failure_is_red_twice(self):
        with self.assertRaises(ValueError):
            self.evaluate(["error", "failed"], product_errors={NODE})

    def test_unreviewed_error_cannot_be_softened(self):
        with self.assertRaisesRegex(ValueError, "New errors"):
            self.evaluate(["error", "passed"])

    def test_service_error_blocks_on_either_report_tag(self):
        for tag in ("failure", "error"):
            with self.subTest(tag=tag):
                self.report(tag, "ConnectionError: connection refused")
                for event in ("pull_request", "push"):
                    with patch.dict(os.environ, {"GITHUB_EVENT_NAME": event}):
                        with self.assertRaisesRegex(ValueError, "Infrastructure"):
                            maker.product_error_nodes(self.folder)
                with patch.dict(os.environ, {"GITHUB_EVENT_NAME": "merge_group"}):
                    single = maker.first_attempt_gate({"replicas": [1]})
                    self.assertEqual(maker.product_error_nodes(self.folder, single_replica=single), {NODE} if tag == "error" else set())
                    path = self.folder / "junit.xml"
                    report = ET.parse(path)
                    case = ET.SubElement(report.getroot(), "testcase",
                                         classname="tests.test_product", name="test_b")
                    ET.SubElement(case, "failure", message="ConnectionError: connection refused")
                    report.write(path)
                    with self.assertRaisesRegex(ValueError, "Infrastructure failure in multiple test nodes"):
                        maker.product_error_nodes(self.folder, single_replica=single)
                    with patch.object(maker, "recovered_nodes", return_value={NODE, "tests/test_product.py::test_b"}):
                        with self.assertRaisesRegex(ValueError, "Infrastructure failure in multiple test nodes"):
                            maker.product_error_nodes(self.folder, single_replica=single)

    def test_pr_recovery_cannot_hide_multiple_infrastructure_failures(self):
        self.report("error", "ConnectionError: connection refused")
        path = self.folder / "junit.xml"
        report = ET.parse(path)
        case = ET.SubElement(report.getroot(), "testcase", classname="tests.test_product", name="test_b")
        ET.SubElement(case, "failure", message="ConnectionError: connection refused")
        report.write(path)
        with patch.dict(os.environ, {"GITHUB_EVENT_NAME": "pull_request"}):
            single = maker.first_attempt_gate({"replicas": [1]})
            with patch.object(maker, "recovered_nodes", return_value={NODE, "tests/test_product.py::test_b"}):
                with self.assertRaisesRegex(ValueError, "Infrastructure failure in multiple test nodes"):
                    maker.product_error_nodes(self.folder, single_replica=single)

    def test_database_lock_is_infrastructure(self):
        self.report("error", "sqlalchemy.exc.OperationalError: database is locked")
        with patch.dict(os.environ, {"GITHUB_EVENT_NAME": "pull_request"}):
            with self.assertRaisesRegex(ValueError, "Infrastructure"):
                maker.product_error_nodes(self.folder)
        with patch.dict(os.environ, {"GITHUB_EVENT_NAME": "merge_group"}):
            single = maker.first_attempt_gate({"replicas": [1]})
            classified = maker.product_error_nodes(self.folder, single_replica=single)
            self.assertEqual(classified, {NODE})
            runs, _ = known_skips.comparison_runs([{NODE: "error"}, {NODE: "passed"}], set(),
                                                  release=False, allowed_errors=classified)
            self.assertTrue(maker.evaluate(self.current, self.current, runs, product_errors=classified))
            with self.assertRaisesRegex(ValueError, "New errors.*test_a"):
                self.evaluate(["error", "error"], product_errors=classified)
            self.report("error", "error collecting tests/test_product.py")
            with self.assertRaisesRegex(ValueError, "Collection error"):
                maker.product_error_nodes(self.folder, single_replica=single)

    def test_schema_error_with_product_frame_is_product(self):
        self.report("error", "sqlalchemy.exc.OperationalError: no such table: example")
        self.assertEqual(maker.product_error_nodes(self.folder), {NODE})

    def test_unknown_error_and_third_party_only_trace_require_review(self):
        for message, trace in (("RuntimeError: unexplained", "tests/test_product.py:9"),
                               ("TypeError: invalid", "site-packages/example/lib.py:9")):
            with self.subTest(message=message):
                self.report("error", message, trace)
                with self.assertRaisesRegex(ValueError, "Unclassified"):
                    maker.product_error_nodes(self.folder)

    def test_single_or_incomplete_observation_does_not_grant_a_pass(self):
        for runs in ([{NODE: "failed"}], [{NODE: "failed"}, {}], [{NODE: "failed"}, {NODE: "skipped"}]):
            with self.subTest(runs=runs), self.assertRaises(ValueError):
                maker.evaluate(self.current, self.current, runs)

    def test_single_replica_pr_refuses_and_reports_new_red_outcomes(self):
        self.assertTrue(self.evaluate(["passed"], expected_replicas=1))
        for outcome, reason in (("failed", "New failures"), ("error", "New errors")):
            with self.subTest(outcome=outcome):
                with self.assertRaisesRegex(ValueError, reason + ".*" + NODE) as refused:
                    self.evaluate([outcome], expected_replicas=1, product_errors={NODE})
                self.assertNotIn("complete replica", str(refused.exception))
                self.assertEqual(maker.report_outside(self.current, [{NODE: outcome}], self.folder), [])
                report = json.loads((self.folder / "outside-observations.json").read_text())
                self.assertEqual(report["observations"][0]["observations"], [outcome])
                self.assertEqual(report["observations"][0]["red_count"], 1)

    def test_main_release_remains_strict_for_single_sighting(self):
        for outcome in ("failed", "error"):
            with self.subTest(outcome=outcome), self.assertRaises(ValueError):
                known_skips.comparison_runs([{NODE: outcome}, {NODE: "passed"}], set(), release=True, allowed_errors={NODE})

    def test_listed_nodes_are_exempt_from_both_classifiers(self):
        for tag in ("failure", "error"):
            for message in ("OperationalError: database is locked", "RuntimeError: unexplained",
                            "FileNotFoundError: absent", "PermissionError: permission denied"):
                with self.subTest(tag=tag, message=message):
                    self.report(tag, message)
                    self.assertEqual(maker.product_error_nodes(self.folder, listed={NODE}), set())
        self.report("error", "error collecting tests/test_product.py")
        with self.assertRaisesRegex(ValueError, "Collection"):
            maker.product_error_nodes(self.folder, listed={NODE})

    def test_listed_mixed_red_is_reported_and_proposed_for_remark(self):
        self.current["fails"] = [{"node": NODE, "class": "baseline"}]
        before = maker.encoded(self.current)
        for outcome in ("failed", "error"):
            for values in ([outcome, "passed"], ["passed", outcome]):
                with self.subTest(values=values):
                    runs = [{NODE: value} for value in values]
                    self.assertTrue(maker.evaluate(self.current, self.current, runs))
                    maker.report_outside(self.current, runs, self.folder)
                    report = json.loads((self.folder / "outside-observations.json").read_text())
                    self.assertEqual(report["listed_unstable_count"], 1)
                    self.assertEqual(report["listed_unstable"][0]["status"], "PROPOSED_REMARK")
                    self.assertEqual(report["listed_unstable"][0]["observations"], values)
                    self.assertEqual(report["listed_unstable"][0]["test_file"], "tests/test_product.py")
        self.assertEqual(maker.encoded(self.current), before)

    @patch.dict(os.environ, {"GITHUB_RUN_ID": "17"})
    def test_listed_green_twice_is_stale_and_red_twice_is_allowed(self):
        for kind, red in (("baseline", "failed"), ("baseline-error", "error")):
            self.current["fails"] = [{"node": NODE, "class": kind}]
            with self.subTest(kind=kind):
                self.assertTrue(self.evaluate([red, red]))
                self.assertTrue(self.evaluate([red, "passed"]))
                with self.assertRaisesRegex(ValueError, "Stale passing"):
                    self.evaluate(["passed", "passed"])

        summary = self.folder / "summary.md"
        for event in ("pull_request", "workflow_dispatch", "merge_group", "push"):
            with self.subTest(event=event), patch.dict(os.environ, {"GITHUB_EVENT_NAME": event}):
                stale_output = maker.stale_report_dir(self.folder)
                if event in {"merge_group", "push"}:
                    self.assertTrue(self.evaluate(["passed", "passed"], stale_output=stale_output, stale_sha=STALE_SHA))
                else:
                    with self.assertRaisesRegex(ValueError, "Stale passing"):
                        self.evaluate(["passed", "passed"], stale_output=stale_output)

        artifact = self.folder / "stale-report.json"
        with patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": str(summary)}):
            report = {"run_id": "17", "sha": STALE_SHA, "nodes": [NODE]}
            output = {"stale_output": self.folder, "stale_sha": STALE_SHA}
            self.assertTrue(self.evaluate(["passed", "passed"], **output))
            self.assertEqual(json.loads(artifact.read_text()), report)
            self.assertIn("- " + NODE, summary.read_text())
            self.assertTrue(self.evaluate(["passed"], group=True, expected_replicas=1, **output))
            self.assertEqual(json.loads(artifact.read_text()), report)
            self.assertTrue(self.evaluate(["error"], group=True, expected_replicas=1, recovered={NODE: "error"}, **output))
            self.assertEqual(json.loads(artifact.read_text()), {**report, "nodes": []})
            self.assertTrue(self.evaluate(["passed", "error"], **output))
            self.assertEqual(json.loads(artifact.read_text()), {**report, "nodes": []})
            down = "tests/test_product.py::test_unlisted"
            runs = [{NODE: "passed", down: "failed"}] * 2
            with self.assertRaisesRegex(ValueError, "New failures.*test_unlisted"):
                maker.evaluate(self.current, self.current, runs, **output)
            self.assertEqual(json.loads(artifact.read_text()), report)

    def test_pr_merge_base_uses_target_history_and_exact_event_head(self):
        import trusted_ci

        def git(*args, **kwargs):
            return subprocess.check_output(["git", "-C", str(self.folder),
                                            "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                                            *args], **kwargs)

        git("init", "-q")
        tree = git("mktree", input=b"").decode().strip()

        def revision(name, *parents):
            args = [arg for parent in parents for arg in ("-p", parent)]
            return git("commit-tree", tree, *args, "-m", name).decode().strip()

        event_base = revision("Event base")
        base = revision("Generated merge base", event_base)
        tip = revision("Current target tip", base)
        head = revision("PR head", event_base)
        candidate = revision("Generated merge", base, head)
        different_head = revision("Different head merge", base, event_base)
        unrelated = revision("Unrelated history")
        git("update-ref", "refs/remotes/origin/main", tip)
        output = self.folder / "output"

        def payload(sha):
            return {"pull_request": {"base": {"ref": "main", "sha": sha}, "head": {"sha": head}},
                    "repository": {"default_branch": "main"}}

        policy = trusted_ci.policy
        with patch.object(policy, "git", side_effect=git), \
             patch.object(policy, "event", return_value=payload(event_base)), \
             patch.dict(os.environ, {"GITHUB_EVENT_NAME": "pull_request", "GITHUB_SHA": candidate,
                                     "GITHUB_OUTPUT": str(output), "TRUSTED_BOOTSTRAP": "false"}):
            git("update-ref", "HEAD", candidate)
            policy.ci_context()
            self.assertEqual(dict(line.split("=", 1) for line in output.read_text().splitlines()),
                             {"base_sha": base, "census_base_sha": base, "release": "false"})
            with self.assertRaisesRegex(ValueError, "match the event merge commit"):
                policy.pr_test_base(payload(event_base), different_head)
            with self.assertRaisesRegex(ValueError, "does not contain the event base"):
                policy.pr_test_base(payload(unrelated), candidate)
            with patch.dict(os.environ, {"GITHUB_SHA": different_head}), \
                 self.assertRaisesRegex(ValueError, "event head second"):
                policy.pr_test_base(payload(event_base), different_head)
            git("update-ref", "refs/remotes/origin/main", revision("Diverged target", event_base))
            with self.assertRaisesRegex(ValueError, "not on the target branch"):
                policy.pr_test_base(payload(event_base), candidate)

    def test_default_branch_full_suites_use_first_attempt_verdicts(self):
        import working_policy as policy

        event_path = self.folder / "replica-event.json"
        event_path.write_text(json.dumps({"repository": {
            "id": policy.REPOSITORY,
            "full_name": "ShiftEZ-ai/shiftez-clinical",
            "default_branch": "main",
        }}), encoding="utf-8")
        cases = (
            ("schedule", "main", False, [1]),
            ("workflow_dispatch", "main", False, [1]),
            ("push", "release/v0.1.1", False, [1, 2]),
            ("workflow_dispatch", "release/v0.1.1", False, [1, 2]),
            ("schedule", "main", True, [1, 2]),
            ("workflow_dispatch", "main", True, [1, 2]),
        )
        for event, branch, bootstrap, replicas in cases:
            with self.subTest(event=event, branch=branch, bootstrap=bootstrap), \
                 patch.dict(os.environ, {"GITHUB_EVENT_NAME": event, "GITHUB_REF": "refs/heads/" + branch,
                                         "GITHUB_EVENT_PATH": str(event_path)}), \
                 patch.object(maker, "at_revision", return_value=None if bootstrap else self.current):
                context = maker.context("b" * 40)
                self.assertEqual(context["bootstrap"], bootstrap)
                self.assertEqual(context["replicas"], replicas)
                self.assertEqual(maker.first_attempt_gate(context), replicas == [1])

    def test_plan_and_reader_use_event_replica_counts(self):
        import trusted_ci
        from tests import test_cpu_budget

        owner = "tests/test_quick_owner.py"
        release_owner = "tests/test_release_owner.py"
        compiled_owner = "tests/test_release_bundle.py"
        web_source = "apps/web/src/release_view.ts"
        timing_violation = "tests/test_unmarked_timing.py"
        timing_guard = "tests/test_cpu_budget.py"
        linked_doc = "docs/linked.md"
        nested_helper = "tests/indirect_fixture.py"
        nested_browser = "tests/test_browser_indirect_owner.py"
        linked_test = "tests/test_linked_fixture.py"
        owned = "apps/api/quick_fixture.py"
        shared = "apps/api/models.py"
        shared_owner = "tests/test_shared_owner.py"
        slow_browser = "tests/test_browser_model_owner.py"
        browser_owners = {slow_browser, "tests/test_browser_shared_owner.py", "tests/test_browser_third_owner.py"}
        indirect_owner = "tests/test_indirect_owner.py"
        fixture = "tests/fixtures/test_sample.py"
        nested_conftest = "tests/fixtures/conftest.py"
        unknown = "apps/api/unknown_fixture.py"
        unknown_doc = "docs/unowned.md"
        unrelated = {"tests/test_other.py", "tests/test_browser_other.py", indirect_owner}
        guarded_tests = {fixture, "tests/test_product_helper.py", "tests/test_runner_hook.py",
                         "tests/test_existing_hook.py", "tests/test_legacy_encoding.py"}
        hard_limits = {"tests/test_mandatory_safety_rules.py", "tests/test_cp_sat_generation.py",
                       "tests/test_golden_scenarios.py", "tests/test_organisation_isolation.py",
                       "tests/test_data_safety.py"}
        model_guards = {"tests/test_organisation_isolation.py", "tests/test_data_safety.py",
                        "tests/test_migration_ids.py"}
        files = (trusted_ci.PR_SMOKE | trusted_ci.TEST_SOURCE_GUARDS
                 | {owner, shared_owner, timing_violation, linked_test, nested_browser}
                 | browser_owners | unrelated | guarded_tests | hard_limits)
        release_files = (files - {owner}) | {release_owner, compiled_owner}
        weights = {path: 120 + index for index, path in enumerate(sorted(files | release_files))}
        weights[slow_browser] = 1000
        durations = {"suites": {suite: {"files": weights} for suite in ("unit", "browser")}}
        settings_path = ROOT / "ci/bootstrap-settings.json"
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
        settings.update(unit_shards=3, browser_shards=2, merge_group_shards={"unit_shards": 4, "browser_shards": 3})
        candidate_settings = self.folder / settings_path.relative_to(ROOT)
        candidate_settings.parent.mkdir()
        candidate_settings.write_text(json.dumps(settings), encoding="utf-8")
        candidate_settings.with_name("nightly-selection.json").write_text("{}\n", encoding="utf-8")
        sources = dict.fromkeys(files | release_files, "def test_a(): pass\n")
        sources.update(dict.fromkeys(browser_owners, "from apps.api.models import value\n"))
        sources.update({owner: "from apps.api.quick_fixture import value\n# docs/linked.md\n",
                        owned: "value = 1\n", linked_doc: "# Linked\n",
                        linked_test: "value = 1\n",
                        nested_helper: "from tests.test_linked_fixture import value\n",
                        nested_browser: "from tests.indirect_fixture import value\n",
                        timing_violation: "from time import perf_counter\n"
                                          "def test_sample():\n"
                                          "    assert perf_counter() - perf_counter() < 1\n",
                        shared: "value = 1\n", shared_owner: "from apps.api.models import value\n",
                        "apps/api/consumer.py": "from apps.api.models import value\n",
                        indirect_owner: "from apps.api.consumer import value\n",
                        unknown: "value = 2\n", unknown_doc: "# Example\n",
                        "scripts/affected_tests.py": (ROOT / "scripts/affected_tests.py").read_text(encoding="utf-8")})
        def write_sources(items):
            for name, content in items.items():
                target = self.folder / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")

        def fixture_git(*args):
            return subprocess.check_output(["git", "-C", str(self.folder),
                                            "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                                            *args], text=True).strip()

        release_sources = {
            owned: sources[owned],
            linked_doc: sources[linked_doc],
            release_owner: sources[owner] + f'SOURCE = "{web_source}"\n',
            compiled_owner: 'def test_bundle(output):\n    assert (output / "release_bundle.js").read_text()\n',
            "apps/web/src/release_bundle.ts": 'import "./release_view.js";\n',
            web_source: "export const value = 1;\n",
        }
        write_sources(release_sources)
        fixture_git("init", "-q")
        fixture_git("add", "--", *release_sources)
        release_base = fixture_git("commit-tree", fixture_git("write-tree"), "-m", "Release base")
        write_sources(sources)
        candidate, main_base, head = "a" * 40, "b" * 40, "c" * 40
        with patch.object(sys, "path", list(sys.path)), chdir(self.folder):
            added = "tests/test_new_product_case.py"
            with patch.object(trusted_ci, "TRUSTED", self.folder):
                self.assertEqual(trusted_ci.affected_files({shared, added}, files | {added}),
                                 trusted_ci.PR_SMOKE | trusted_ci.TEST_SOURCE_GUARDS
                                 | {shared_owner, added} | browser_owners | model_guards)
                self.assertEqual(trusted_ci.affected_files({linked_test}, files),
                                 trusted_ci.PR_SMOKE | trusted_ci.TEST_SOURCE_GUARDS | {linked_test, nested_browser})
                self.assertEqual(trusted_ci.affected_files({linked_test}, files, exact_base=True),
                                 trusted_ci.TEST_SOURCE_GUARDS | {linked_test})
                self.assertIsNone(trusted_ci.affected_files({added}, (files | {added}) - {timing_guard}))
                self.assertIsNone(trusted_ci.affected_files({shared}, files - {"tests/test_organisation_isolation.py"}))
            with patch.object(test_cpu_budget, "__file__", str(self.folder / timing_guard)):
                modules = test_cpu_budget.parsed_test_modules.__wrapped__()
            with self.assertRaisesRegex(AssertionError, "test_unmarked_timing.py"):
                test_cpu_budget.test_unmarked_tests_do_not_assert_timing_budgets(modules)
            full_paths = ("scripts/tool.py", ".github/workflows/ci.yml", "ci/settings.json", "tools/control.py",
                          "requirements/test.lock", "package-lock.json", "package.json", "pyproject.toml",
                          "tests/conftest.py", nested_conftest, fixture, "apps/api/conftest.py",
                          "tests/fixtures/sample.json", "test_support/fixture.py",
                          "tests/test_product_helper.py", "tests/test_runner_hook.py", "tests/test_existing_hook.py",
                          "tests/test_legacy_encoding.py",
                          "migrations/env.py", "packages/contracts/schemas.py", "apps/web/src/generated.ts",
                          unknown, unknown_doc)
            cases = [(path, [], "dev", False, False) for path in full_paths]
            cases += [(owned, [], "dev", False, True), (shared, [], "dev", False, True), (owner, [], "dev", False, True),
                      (timing_violation, [], "dev", False, True),
                      (owned, ["full-ci"], "dev", False, False), (owned, [], "main", False, False),
                      (owned, [], "dev", True, True), (unknown, [], "dev", True, False), (owner, [], "dev", True, False)]
            events = [("pull_request", *case) for case in cases]
            events.append(("merge_group", timing_violation, [], "dev", False, False))
            events += [(event, owned, [], "dev", False, False)
                       for event in ("workflow_dispatch", "push", "schedule")]
            events = [(*case, "dev") for case in events]
            events += [("schedule", owned, [], "main", False, False, "main"),
                       ("workflow_dispatch", owned, [], "main", False, False, "main"),
                       ("push", owned, [], "main", False, False, "main"),
                       ("push", owned, [], "main", False, False, "dev")]
            # After the rename the default branch main selects, and a dev target runs in full.
            events += [("pull_request", owned, [], "main", False, True, "main"),
                       ("pull_request", shared, [], "main", False, True, "main"),
                       ("pull_request", owned, [], "dev", False, False, "main")]
            events += [("pull_request", owner, ["stale-base-fixture"], "main", False, False, "main"),
                       ("pull_request", owned, ["stable-ownership-fixture"], "main", False, True, "main"),
                       ("pull_request", owned, ["new-module-fixture"], "main", False, False, "main"),
                       ("pull_request", linked_doc, [], "main", False, True, "main"),
                       ("pull_request", unknown_doc, [], "main", False, False, "main")]
            events += [("pull_request", owned, [], "release/v1.2.3", False, True, "main"),
                       ("pull_request", owned, ["matching-release-base-fixture"], "release/v1.2.3", False, True, "main"),
                       ("pull_request", linked_doc, [], "release/v1.2.3", False, True, "main"),
                       ("pull_request", owned, ["full-ci"], "release/v1.2.3", False, False, "main"),
                       ("merge_group", owned, [], "release/v1.2.3", False, False, "main"),
                       ("workflow_dispatch", owned, [], "release/v1.2.3", False, False, "main"),
                       ("push", owned, [], "release/v1.2.3", False, False, "main")]
            events.append(("pull_request", owned, [], "dev", False, False, "dev"))
            for index, (event, path, labels, branch, deleted, partial, default) in enumerate(events):
                if index == len(events) - 1:
                    # The real selector raises when reading this inventory entry as a file.
                    (self.folder / "tests/test_unreadable.py").mkdir()
                release = branch.startswith("release/")
                base = release_base if release else main_base
                candidate_files = release_files if release else files
                event_base = "d" * 40 if event == "pull_request" and (release or path == shared) else base

                def source_git(*args):
                    return "\n".join(sorted(candidate_files)) if args[0] == "ls-files" else candidate

                repo = "ShiftEZ-ai/shiftez-clinical"
                payload = {"pull_request": {"head": {"sha": head}, "base": {"sha": event_base, "ref": branch},
                                            "labels": [{"name": label} for label in labels]},
                           "repository": {"id": trusted_ci.policy.REPOSITORY, "full_name": repo,
                                          "default_branch": default}}
                def event_git(*args):
                    if args[0] == "rev-list":
                        return f"{candidate} {base} {head}".encode()
                    if args[0] == "merge-base":
                        self.assertIn(args, [("merge-base", "--is-ancestor", event_base, base),
                                             ("merge-base", "--is-ancestor", base, "refs/remotes/origin/" + branch),
                                             ("merge-base", "--is-ancestor", base, trusted_sha)])
                        return b""
                    if "--name-status" in args:
                        self.assertEqual(args[-3:], (base, trusted_sha, "--"))
                        return ownership_delta
                    self.assertEqual(args[-3:], (base, candidate, "--"))
                    changed = [path, owner] if path == shared else [path]
                    if release and path == owned:
                        changed.append(web_source)
                    return ("\0".join(changed) + "\0").encode()
                def file_at(revision, name):
                    if deleted and revision == candidate:
                        return None
                    if name == "package.json":
                        return b'{"dependencies":{"example":"1"}}' if revision == base else b'{"dependencies":{"example":"2"}}'
                    if name == "tests/test_runner_hook.py" and revision == candidate:
                        return b"def pytest_configure(config): pass\n"
                    if name == "tests/test_existing_hook.py":
                        return b"def pytest_configure(config): pass\n" + (
                            b"x = 2\n" if revision == candidate else b"x = 1\n")
                    if name == "tests/test_legacy_encoding.py":
                        return b"# coding: latin-1\nvalue = '\xe9'\n"
                    return b"x = 1\n"
                ownership_delta = {("stale-base-fixture",): b"M\0tests/test_quick_owner.py\0",
                                   ("stable-ownership-fixture",): b"M\0apps/api/quick_fixture.py\0",
                                   ("new-module-fixture",): b"A\0apps/api/new_fixture.py\0"}.get(tuple(labels))
                exact_base = branch == default
                matching_base = exact_base and ownership_delta is None or "matching-release-base-fixture" in labels
                trusted_sha = base if matching_base else head
                def control_inventory(revision):
                    self.assertEqual(revision, base)
                    return {"helpers": {"tools/control.py"},
                            "product_imports": {shared, "tests/test_product_helper.py"}}
                with self.subTest(event=event, path=path, labels=labels, branch=branch, deleted=deleted, case=index,
                                  default=default), \
                     patch.dict(os.environ, {"GITHUB_EVENT_NAME": event, "GITHUB_SHA": candidate, "TRUSTED_BOOTSTRAP": "false",
                                             "GITHUB_WORKFLOW_REF": f"{repo}/.github/workflows/ci.yml@refs/heads/{branch}",
                                             "GITHUB_REF": "refs/heads/" + branch, "CI_ALLOWANCE_DATE": "2026-01-01"}), \
                     patch("quarantine_registry.utc_calendar_date", return_value=date(2026, 1, 1)), \
                     patch.object(maker, "at_revision", return_value=self.current) as at_revision, \
                     patch.object(trusted_ci, "TRUSTED", self.folder), \
                     patch.object(trusted_ci.hosted, "git", side_effect=source_git), \
                     patch.object(trusted_ci.subprocess, "check_output", return_value=trusted_sha), \
                     patch.object(trusted_ci.policy, "git", side_effect=event_git), \
                     patch.object(trusted_ci.policy, "event", return_value=payload), \
                     patch.object(trusted_ci.policy, "read_file", side_effect=file_at), \
                     patch.object(trusted_ci.policy, "control_inventory", side_effect=control_inventory), \
                     patch.object(trusted_ci.hosted, "load_durations", return_value=durations), \
                     patch.object(trusted_ci.canaries, "sha", return_value="b" * 64):
                    single = (event in ("pull_request", "merge_group")
                              or (event in ("push", "schedule", "workflow_dispatch") and branch == default))
                    replicas = [1] if single else [1, 2]
                    self.assertEqual(maker.context(base)["replicas"], replicas)
                    at_revision.reset_mock()
                    plan = trusted_ci.plan(event_base, False)
                    self.assertEqual(plan["sha"], candidate)
                    self.assertEqual(plan["allowance_date"], "2026-01-01")
                    self.assertEqual(plan["base_sha"], base)
                    self.assertEqual(at_revision.call_args_list[0].args, (base,))
                    self.assertEqual(plan["replicas"], replicas)
                    self.assertEqual(maker.first_attempt_gate(plan), single)
                    actual = {file for row in plan["suites"].values() for shard in row["shards"] for file in shard["files"]}
                    if partial:
                        self.assertEqual(plan["selection"], {"reason": "affected"})
                        if release:
                            expected = {release_owner}
                            if path == owned:
                                expected.add(compiled_owner)
                        elif path == shared:
                            expected = {shared_owner, owner} | trusted_ci.TEST_SOURCE_GUARDS | browser_owners | model_guards
                        elif path in {owner, timing_violation}:
                            expected = {path} | trusted_ci.TEST_SOURCE_GUARDS
                        else:
                            expected = {owner}
                        if path == owned:
                            expected.add("tests/test_organisation_isolation.py")
                        if not exact_base:
                            expected |= trusted_ci.PR_SMOKE
                        self.assertEqual(actual, expected)
                        self.assertEqual(trusted_ci.census_files(plan, candidate_files), actual)
                    else:
                        self.assertNotIn("selection", plan)
                        self.assertEqual(actual, candidate_files)
                    counts = settings["merge_group_shards"] if event in ("pull_request", "merge_group") else settings
                    for suite, row in plan["suites"].items():
                        selected = [p for p in actual if Path(p).name.startswith("test_browser") == (suite == "browser")]
                        expected_shards = min(counts[suite + "_shards"], len(selected))
                        if partial and path == shared and suite == "browser":
                            # Isolating the longest file already attains the lower bound at the smaller width.
                            self.assertEqual(len(selected), 3)
                            expected_shards = settings["browser_shards"]
                            self.assertEqual(max(shard["expected_seconds"] for shard in row["shards"]), weights[slow_browser])
                        if expected_shards:
                            self.assertEqual(row["shards"], trusted_ci.hosted.balance(selected, weights, expected_shards))
                        else:
                            self.assertEqual(row["shards"], [])

    def test_main_browser_sweep_is_one_first_attempt_browser_replica(self):
        import trusted_ci
        import trusted_verdict
        import working_policy as policy

        data = {"repository": {"id": policy.REPOSITORY, "full_name": "ShiftEZ-ai/shiftez-clinical",
                               "default_branch": "main"}}
        event_path = self.folder / "sweep-event.json"
        event_path.write_text(json.dumps(data), encoding="utf-8")
        caller = "ShiftEZ-ai/shiftez-clinical/" + trusted_ci.MAIN_BROWSER_SWEEP_WORKFLOW + "@refs/heads/main"
        browser_file = "tests/test_browser_product.py"
        browser = browser_file + "::test_a"
        plan = {"replicas": [1], "smoke": False, "selection": trusted_ci.MAIN_BROWSER_SWEEP,
                "suites": {"unit": {"shards": []}, "browser": {"shards": [{"files": [browser_file]}]}}}
        needs = {"checks": {"result": "success"}, "static": {"result": "success"},
                 "unit": {"result": "skipped"}, "browser": {"result": "success"}}
        sweep = {"GITHUB_EVENT_NAME": "schedule", "GITHUB_SHA": "c" * 40, "GITHUB_REF": "refs/heads/main",
                 "GITHUB_EVENT_PATH": str(event_path), "GITHUB_WORKFLOW_REF": caller}
        with patch.dict(os.environ, sweep), patch.object(maker, "at_revision", return_value=self.current):
            self.assertTrue(trusted_ci.main_browser_sweep(data, "schedule"))
            self.assertEqual(maker.context("b" * 40)["replicas"], [1])
            self.assertTrue(maker.first_attempt_gate(plan))
            self.assertEqual(trusted_verdict.stale_options("schedule", "main", data, "b" * 40, "c" * 40, None), {})
            trusted_verdict.required_producers(json.dumps(needs), plan, sweep=True)
            for override in ({"unit": {"result": "success"}}, {"browser": {"result": "skipped"}},
                             {"browser": {"result": "failure"}}, {"static": {"result": "skipped"}}):
                with self.subTest(override=override), self.assertRaisesRegex(ValueError, "Every selected producer"):
                    trusted_verdict.required_producers(json.dumps(needs | override), plan, sweep=True)
        with patch.dict(os.environ, sweep | {"GITHUB_WORKFLOW_REF": caller.replace("main-browser-sweep.yml", "ci.yml")}):
            self.assertEqual(trusted_verdict.stale_options("schedule", "main", data, "b" * 40, "c" * 40, None),
                             {"nightly": True})
        for override in ({"GITHUB_REF": "refs/heads/release/v0.1.1"}, {"GITHUB_EVENT_NAME": "push"}, {"GITHUB_EVENT_NAME": "workflow_dispatch"},
                         {"GITHUB_WORKFLOW_REF": caller.replace("main-browser-sweep.yml", "ci.yml")},
                         {"GITHUB_WORKFLOW_REF": caller.replace("refs/heads/main", "refs/heads/feature")}):
            with self.subTest(override=override), patch.dict(os.environ, sweep | override):
                self.assertFalse(trusted_ci.main_browser_sweep(data, os.environ["GITHUB_EVENT_NAME"]))
                with self.assertRaisesRegex(ValueError, "Every selected producer"):
                    trusted_verdict.required_producers(json.dumps(needs), dict(plan, selection={"reason": "affected"}))

        # A listed unit node outside the sweep is not observed, never vanished; one new browser failure blocks.
        self.current["fails"] = [{"node": NODE, "class": "baseline"}]
        gate = {"group": True, "expected_replicas": 1, "selected_files": {browser_file}}
        self.assertTrue(maker.evaluate(self.current, self.current, [{browser: "passed"}], **gate))
        with self.assertRaisesRegex(ValueError, "Vanished listed nodes"):
            maker.evaluate(self.current, self.current, [{browser: "passed"}], group=True, expected_replicas=1)
        for outcome, reason in (("failed", "New failures"), ("error", "New errors")):
            with self.subTest(outcome=outcome), self.assertRaisesRegex(ValueError, reason + ".*" + browser):
                maker.evaluate(self.current, self.current, [{browser: outcome}], product_errors={browser}, **gate)

    def test_retry_reads_the_quarantine_the_verdict_reads(self):
        import trusted_ci
        import trusted_verdict
        # main is the release branch only while it is not the default; after the rename it is integration.
        cases = {("main", "dev"): "base", ("dev", "dev"): "candidate", ("main", "main"): "candidate",
                 ("dev", "main"): "candidate", ("release/v1.2.3", "main"): "candidate"}
        for (branch, default), expected in cases.items():
            with self.subTest(branch=branch, default=default):
                self.assertEqual(trusted_ci.quarantine_revision(branch, default, "base", "candidate"), expected)
        source = Path(trusted_verdict.__file__).read_text(encoding="utf-8")
        self.assertIn("quarantine_revision(branch, default, base, candidate)", source)
        self.assertNotIn('base if branch == "main" else candidate', source)

    def test_nightly_uses_the_same_pinned_dev_source_for_checks_and_verdict(self):
        import trusted_ci
        import trusted_verdict
        import yaml

        config = yaml.load((ROOT / ".github/workflows/ci.yml").read_text(), Loader=yaml.BaseLoader)
        (schedule,) = config["on"]["schedule"]
        self.assertEqual(set(schedule), {"cron"}, "Nightly CI uses the default UTC time zone")
        self.assertTrue(is_early_daily_off_peak_cron(schedule["cron"]), schedule)
        for cron in ("0 2 * * *", "15 2 * * *", "30 2 * * *", "45 2 * * *",
                     "11 2 * * 1", "11 2 1 * *", "11 2 * 1 *", "11 * * * *", "11 6 * * *",
                     "*/11 2 * * *", "11 2,3 * * *", "11 1-3 * * *", "60 2 * * *", "11 2 * *", ""):
            with self.subTest(cron=cron):
                self.assertFalse(is_early_daily_off_peak_cron(cron))
        planned_sha = "${{ needs.checks.outputs.trusted_sha }}"
        self.assertIn(planned_sha, [step.get("with", {}).get("ref") for step in config["jobs"]["static"]["steps"]])
        verdict_steps = config["jobs"]["ci-gate"]["steps"]
        binding, = (step for step in verdict_steps if step.get("env", {}).get("TRUSTED_SHA") == planned_sha)
        reader = next(step for step in verdict_steps if "trusted_verdict.py --plan" in step.get("run", ""))
        self.assertEqual(binding["working-directory"], ".trusted-verdict")
        self.assertEqual(reader["if"], binding["if"])
        self.assertLess(verdict_steps.index(binding), verdict_steps.index(reader))
        repo = "ShiftEZ-ai/shiftez-clinical"
        pin, default_sha = "a" * 40, "b" * 40
        for default in ("dev", "main"):
            ref = "refs/heads/" + default
            event = self.folder / f"{default}.json"
            data = {"repository": {"id": trusted_ci.policy.REPOSITORY, "full_name": repo, "default_branch": default}}
            event.write_text(json.dumps(data), encoding="utf-8")
            output = self.folder / f"{default}.out"
            nightly = {"GITHUB_EVENT_NAME": "schedule", "GITHUB_EVENT_PATH": str(event),
                       "GITHUB_WORKFLOW_REF": f"{repo}/.github/workflows/ci.yml@{ref}",
                       "GITHUB_REF": ref, "GITHUB_SHA": default_sha, "GITHUB_OUTPUT": str(output)}
            with self.subTest(default=default), patch.dict(os.environ, nightly):
                with patch.object(trusted_ci.subprocess, "check_output", return_value=pin + "\n"), \
                     patch.object(trusted_ci, "output") as selected:
                    trusted_ci.select()
                    result = selected.call_args.args[0]
                    self.assertEqual(result["browser_sweep"], "false")
                    self.assertEqual(result["candidate_sha"], pin)
                    self.assertEqual(result["trusted_sha"], pin)
                with patch.object(trusted_ci.policy, "git", return_value=pin.encode()):
                    trusted_ci.policy.ci_context()
                    self.assertCountEqual(output.read_text().splitlines(),
                                          ["base_sha=" + pin, "census_base_sha=" + pin, "release=false"])
                with patch.object(trusted_verdict, "git", return_value=pin.encode()):
                    self.assertEqual(trusted_verdict.policy_context(data, "schedule", pin), (default, pin))
                    with self.assertRaisesRegex(ValueError, "pinned dev"):
                        trusted_verdict.policy_context(data, "schedule", default_sha)
                    with self.assertRaisesRegex(ValueError, "Unexpected repository or default branch"):
                        trusted_verdict.policy_context({}, "schedule", pin)

    def test_dispatch_and_push_fetch_the_measured_pr_before_reader(self):
        import test_working_policy as fixtures
        from unittest.mock import call
        for event in ("workflow_dispatch", "push"):
            with self.subTest(event=event):
                fixture = fixtures.PolicyTests()
                fixture.setUp()
                fetched = fixture.exercise_verdict_materialization("dev", event=event)
                self.assertIn(call("e" * 40, "e" * 40), fetched)


if __name__ == "__main__":
    unittest.main()
