from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
INSTALL = "timeout --kill-after=30 600 python -m playwright install-deps chromium"
STOP = "sudo pkill -KILL -x apt-get || true; sudo pkill -KILL -x dpkg || true"
REPAIR = "sudo dpkg --configure -a || true"


def test_toolchain_build_is_lock_triggered_and_read_only_on_pull_requests():
    workflow = yaml.load((ROOT / ".github/workflows/ci-toolchain.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    locks = workflow["on"]["pull_request"]["paths"]
    assert locks == workflow["on"]["push"]["paths"]
    assert "requirements/ci-toolchain.lock.json" in locks and "package-lock.json" in locks
    assert all(path.endswith((".lock", "-lock.json", ".lock.json")) or path == "requirements/ci-runtimes.json"
               for path in locks)
    script = (ROOT / ".github/scripts/ci_toolchain.sh").read_text(encoding="utf-8")
    copied = next(line.removeprefix("locks=(").removesuffix(")").split()
                  for line in script.splitlines() if line.startswith("locks=("))
    assert set(locks) == {"package-lock.json", *(f"requirements/{name}" for name in copied)}
    for name in copied:
        if name.endswith(".lock"):
            for line in (ROOT / "requirements" / name).read_text(encoding="utf-8").splitlines():
                if line.startswith(("-r ", "-c ")):
                    assert line[3:] in copied, f"{name} includes {line[3:]}"
    assert workflow["permissions"] == {"contents": "read"}
    assert "permissions" not in workflow["jobs"]["validate"]
    assert workflow["jobs"]["validate"]["if"] == "github.event_name == 'pull_request'"
    assert workflow["jobs"]["publish"]["if"].startswith("github.event_name == 'push' && ")
    manifest = json.loads((ROOT / "requirements/ci-toolchain.lock.json").read_bytes())
    recipe = (ROOT / "infra/ci-toolchain.Dockerfile").read_bytes().replace(b"\r\n", b"\n")
    assert manifest["recipe_sha256"] == sha256(recipe).hexdigest()


def install_script():
    jobs = yaml.load((ROOT / ".github/workflows/ci-tests.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["jobs"]
    steps = [step for job in jobs.values() for step in job["steps"] if "install-deps" in step.get("run", "")]
    assert len(steps) == 1 and "timeout-minutes" not in steps[0]
    return steps[0]["run"]


def checks_steps():
    jobs = yaml.load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["jobs"]
    return {step["name"]: step for step in jobs["checks"]["steps"] if "name" in step}


def test_checks_prepares_one_image_bound_apt_bundle():
    steps = checks_steps()
    download = steps["Build web assets and compiled client modules"]
    archive = steps["Archive the browser downloads"]
    script = download["run"]
    prepared = "steps.affected-scope.outputs.scope == '' && steps.plan.outputs.browser_count != '0'"
    assert archive["if"] == steps["Prepare the locked Chromium bundle"]["if"] == prepared
    assert download["if"] == "steps.affected-scope.outputs.scope == ''"
    assert download["env"]["BROWSER_COUNT"] == "${{ steps.plan.outputs.browser_count }}"
    assert download["run"].index('if [ "$BROWSER_COUNT" = 0 ]') < download["run"].index("apt_work=")
    assert "apt_retry install --download-only -y --no-install-recommends" in script
    assert "mirror+file:" in script and script.count("https://") >= 3
    assert "arch=amd64" in script and 'Acquire::Languages "none"' in script
    assert 'Dir::Etc::sourcelist "$apt_work/ubuntu.list"' in script and 'Dir::Etc::sourceparts "-"' in script
    assert 'Acquire::Retries "0"' in script
    assert 'Acquire::http::Timeout "5"' in script and 'Acquire::https::Timeout "5"' in script
    # 3 x 120 s fits the Checks job's 10-min limit; a failed fetch leaves the shards their logged fallback.
    assert 'timeout --kill-after=15 120 sudo apt-get -c "$APT_CONFIG"' in script
    assert "for attempt in 1 2 3; do" in script
    assert '"${ImageVersion:' in script and '> "$apt_bundle/image-version"' in script
    assert 'ci-browser.tar" public-ci-playwright public-ci-apt' in archive["run"]


def run_script(tmp_path, stand_ins, script, *, expected=0):
    path = tmp_path / "step.sh"
    path.write_text(stand_ins + "\n" + script, encoding="utf-8", newline="\n")
    run = subprocess.run(["bash", "-e", "-o", "pipefail", "./step.sh"], cwd=tmp_path,
                         capture_output=True, text=True, timeout=60)
    assert run.returncode == expected, run.stdout + run.stderr
    return run.stdout.splitlines()


@pytest.mark.parametrize("matching_lock", [True, False])
def test_checks_reuses_only_python_already_verified_for_the_same_runtime_lock(tmp_path, matching_lock):
    candidate = tmp_path / "requirements"
    protected = tmp_path / ".trusted-controls" / "requirements"
    guard = tmp_path / "policy-guard" / "runtime-archives"
    for directory in (candidate, protected, guard):
        directory.mkdir(parents=True)
    (candidate / "ci-runtimes.json").write_text("candidate", encoding="utf-8")
    (protected / "ci-runtimes.json").write_text("candidate" if matching_lock else "other", encoding="utf-8")
    (guard / "python.tar").write_bytes(b"verified archive")
    stand_ins = """
    RUNNER_TEMP=$PWD
    GITHUB_WORKSPACE=$PWD
    GITHUB_PATH=$PWD/runtime-path
    POLICY_PYTHON=$PWD/python3
    python3() { printf '%s\n' "${@: -1}"; }
    """
    output = run_script(tmp_path, stand_ins, checks_steps()["Install the committed runtime pins"]["run"])
    archive = tmp_path / "runtime-archives" / "python.tar"
    assert output == (["node"] if matching_lock else ["python", "node"])
    assert archive.is_file() == matching_lock
    if matching_lock:
        assert archive.read_bytes() == b"verified archive"
        assert (tmp_path / "runtime-path").read_text().splitlines() == [str(tmp_path)]


def run_checks_download(tmp_path, plan, status, failing="", *, stall_first_update=False, build_status=0):
    (tmp_path / "playwright-plan").write_text(plan, encoding="utf-8", newline="\n")
    stand_ins = f"""
    RUNNER_TEMP=$PWD
    ImageVersion=matching
    BROWSER_COUNT=1
    python() {{
      if [ "$*" = 'scripts/build_web.py' ]; then return {build_status}; fi
      if [ "$*" = 'scripts/compiled_client.py stamp' ]; then touch "$RUNNER_TEMP"/web-stamped; return; fi
      test "$*" = '-m playwright install-deps --dry-run chromium' || return 2
      test -f "$APT_CONFIG" && test -f "$RUNNER_TEMP/indexes" || return 2
      cat "$RUNNER_TEMP/playwright-plan"
      return {status}
    }}
    timeout() {{
      test "$1 $2 $3 $4 $5" = '--kill-after=15 120 sudo apt-get -c' && test "$6" = "$APT_CONFIG" || return 2
      shift 6
      test "$1" = '{failing}' && return 1
      if [ '{int(stall_first_update)}' = 1 ]; then
        read -r _ _ _ mirror_uri _ < "$apt_work/ubuntu.list"
        [[ "$mirror_uri" == mirror+file:* ]] || return 2
        mapfile -t mirrors < "${{mirror_uri#mirror+file:}}"
        test "${{#mirrors[@]}}" = 1 || return 2
        priority=${{mirrors[0]##*$'\\t'}}
        printf 'apt %s %s\\n' "$1" "$priority"
        if [ "$1 $priority" = 'update priority:1' ]; then return 124; fi
      fi
      case "$1" in
        update) touch "$RUNNER_TEMP/indexes"; echo 'apt update';;
        install) test "$2 $3 $4 $5" = '--download-only -y --no-install-recommends -o' || return 2
                 archives=${{6#Dir::Cache::archives=}}
                 shift 6
                 printf 'download %s\\n' "$@"
                 for package in "$@"; do touch "$archives/${{package%%:*}}.deb"; done;;
        *) return 2;;
      esac
    }}
    """
    script = checks_steps()["Build web assets and compiled client modules"]["run"]
    output = run_script(tmp_path, stand_ins, script, expected=build_status)
    assert (tmp_path / "web-stamped").is_file() == (build_status == 0)
    apt_bundle = tmp_path / "public-ci-apt"
    assert (apt_bundle / "image-version").read_text(encoding="utf-8") == "matching\n"
    return output, sorted(deb.name for deb in apt_bundle.glob("*.deb"))


def test_checks_downloads_each_package_in_the_playwright_plan(tmp_path):
    output, debs = run_checks_download(tmp_path, "Missing system dependencies (2):\n  browser-fonts\n  browser-runtime:amd64\n", 1)
    assert output == ["apt update", "download browser-fonts", "download browser-runtime:amd64"]
    assert debs == ["browser-fonts.deb", "browser-runtime.deb"]
    mirror_list, = tmp_path.glob("ci-apt.*/mirrors.list")
    rows = mirror_list.read_text(encoding="utf-8").splitlines()
    assert [row.partition("\t")[2] for row in rows] == ["priority:1", "priority:2", "priority:3"]


def test_checks_uses_the_next_single_mirror_after_a_stalled_update(tmp_path):
    output, debs = run_checks_download(
        tmp_path, "Missing system dependencies (1):\n  browser-fonts\n", 1, stall_first_update=True,
    )
    assert output == [
        "apt update priority:1",
        "::warning::Browser APT update attempt 1 failed or stalled; retrying",
        "apt update priority:2",
        "apt update",
        "apt install priority:2",
        "download browser-fonts",
    ]
    assert debs == ["browser-fonts.deb"]


def test_checks_keeps_only_the_image_when_every_package_is_installed(tmp_path):
    assert run_checks_download(tmp_path, "All system dependencies are installed.\n", 0) == (["apt update"], [])


def test_a_failed_parallel_web_build_fails_checks_even_when_browser_setup_succeeds(tmp_path):
    run_checks_download(tmp_path, "All system dependencies are installed.\n", 0, build_status=19)


@pytest.mark.parametrize("plan, status", [
    ("Missing system dependencies (1):\n  --invalid\n", 1),
    ("Missing system dependencies (1):\n  browser-fonts\n", 2),
])
def test_checks_refuses_a_malformed_playwright_plan(tmp_path, plan, status):
    output, debs = run_checks_download(tmp_path, plan, status)
    assert output == ["apt update", "::warning::Playwright system package plan was invalid; browser shards will use fallback"]
    assert debs == []


def test_checks_refuses_a_playwright_plan_with_a_count_mismatch(tmp_path):
    output, debs = run_checks_download(tmp_path, "Missing system dependencies (2):\n  browser-fonts\n", 1)
    assert output == ["apt update", "::warning::Playwright system package plan was invalid; browser shards will use fallback"]
    assert debs == []


@pytest.mark.parametrize("failing, message", [
    ("update", "::warning::Browser APT index refresh failed; browser shards will use fallback"),
    ("install", "::warning::Browser APT package download failed; browser shards will use fallback"),
])
def test_a_failed_fetch_falls_back_without_failing_checks(tmp_path, failing, message):
    output, debs = run_checks_download(tmp_path, "Missing system dependencies (1):\n  browser-fonts\n", 1, failing)
    assert output[-1] == message and debs == []


def test_browser_system_dependencies_are_bounded_and_retried():
    script = install_script()
    assert INSTALL + " && break" in script
    assert "for attempt in 1 2 3; do" in script
    # A stalled attempt's apt-get child survives the timeout and holds the apt lock; it is stopped before the repair.
    assert 'if [ "$attempt" != 1 ]; then ' + STOP + "; " + REPAIR + "; fi" in script
    assert 'if [ "$attempt" = 3 ]; then' in script and "exit 1" in script
    assert "Acquire::Retries" in script and "Acquire::http::Timeout" in script


def run_browser_install(tmp_path, *, image="matching", with_debs=True, dpkg_status=0):
    apt_bundle = tmp_path / "public-ci-apt"
    apt_bundle.mkdir()
    (apt_bundle / "image-version").write_text("matching\n", encoding="utf-8", newline="\n")
    if with_debs:
        (apt_bundle / "browser.deb").touch()
    stand_ins = f"""
    RUNNER_TEMP=$PWD
    ImageVersion={image}
    tar() {{ :; }}
    sudo() {{
      case "$1 $2" in
        'apt-get install') test "${{*:3}}" = "-y --no-download --no-remove --no-install-recommends -o Dir::Cache::Archives=$RUNNER_TEMP/public-ci-apt/ $RUNNER_TEMP/public-ci-apt/browser.deb" \
                             && test "$#" = 9 || return 2
                           echo 'apt-get install'; return {dpkg_status};;
        'tee /etc/apt/apt.conf.d/80-ci-retries') cat;;
        *) return 2;;
      esac
    }}
    timeout() {{ echo 'online install'; }}
    """
    return run_script(tmp_path, stand_ins, install_script())


def test_browser_uses_offline_packages_for_a_matching_image(tmp_path):
    assert run_browser_install(tmp_path) == [
        "apt-get install", "::notice::browser system packages: offline (1 debs, image matching)",
    ]


def test_browser_falls_back_for_a_different_image(tmp_path):
    assert run_browser_install(tmp_path, image="different") == [
        "::warning::browser system packages: fallback (image version mismatch)", "online install",
    ]


def test_browser_falls_back_when_no_packages_were_bundled(tmp_path):
    assert run_browser_install(tmp_path, with_debs=False) == [
        "::warning::browser system packages: fallback (empty set)", "online install",
    ]


def test_browser_falls_back_when_the_offline_install_fails(tmp_path):
    assert run_browser_install(tmp_path, dpkg_status=1) == [
        "apt-get install", "::warning::browser system packages: fallback (offline install failed)", "online install",
    ]


def test_the_offline_set_is_planned_by_apt_not_raw_dpkg():
    # Issue 1842: raw dpkg unpacked a bundled runtime package upgrade after refusing its paired data package, and the
    # half-configured pair broke the online fallback too. APT orders the pair or refuses the set untouched.
    script = install_script()
    offline = script[:script.index("for attempt in 1 2 3; do")]
    assert "dpkg -i" not in offline and "--auto-deconfigure" not in offline
    # The bundle is APT's archive directory for this call, or --no-download would drop every named .deb.
    assert ('sudo apt-get install -y --no-download --no-remove --no-install-recommends \\\n'
            '    -o "Dir::Cache::Archives=$apt_bundle/" "${debs[@]}"') in offline


@pytest.mark.parametrize("behaviour, repairs, code", [
    ("exit 0", 0, 0),
    ("[ -f done ] && exit 0; touch done; exit 1", 1, 0),
    ("exit 1", 2, 1),
    ("exec sleep 5", 2, 1),  # a stalled install is killed and still retried after a dpkg repair
])
def test_the_install_loop_retries_and_repairs(tmp_path, behaviour, repairs, code):
    bash, timeout = shutil.which("bash"), shutil.which("timeout")
    assert bash and timeout, "bash and coreutils timeout are on every hosted runner"
    loop = install_script()
    loop = loop[loop.index("for attempt in 1 2 3; do"):]
    stand_in = (loop.replace(INSTALL, f"timeout --kill-after=1 1 bash -c '{behaviour}'")
                .replace(STOP, "echo stop-leftovers").replace(REPAIR, "echo dpkg-repair"))
    run = subprocess.run([bash, "-c", stand_in], cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert run.returncode == code, run.stdout + run.stderr
    assert run.stdout.count("dpkg-repair") == repairs, run.stdout
    assert run.stdout.count("stop-leftovers\ndpkg-repair") == repairs, run.stdout
    if code:
        assert "did not install in 3 attempts" in run.stdout


def test_the_shard_evidence_upload_is_retried_once():
    steps = yaml.load((ROOT / ".github/workflows/ci-tests.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["jobs"]["tests"]["steps"]
    names = [step.get("name") for step in steps]
    first = steps[names.index("Retain first-attempt reports and failure evidence")]
    retry = steps[names.index("Retry the evidence upload once")]
    assert names.index("Retry the evidence upload once") == names.index("Retain first-attempt reports and failure evidence") + 1
    evidence = "always() && (github.event_name != 'merge_group' || env.CI_MERGE_GROUP_SUPERSEDED != 'true')"
    assert first["id"] == "evidence" and first["continue-on-error"] == "true" and first["if"] == evidence
    assert retry["if"] == evidence + " && steps.evidence.outcome == 'failure'" and "continue-on-error" not in retry
    assert retry["uses"] == first["uses"]
    assert {**first["with"], "overwrite": "true"} == retry["with"]

    paths = set(first["with"]["path"].splitlines())
    assert {"candidate/.run/reports/", "candidate/.run/traces/", "candidate/.run/api-logs/"} <= paths
    assert "${{ inputs.suite == 'browser' && 'candidate/.run/captures/*.png' || '' }}" in paths


def shard_job():
    workflow = yaml.load((ROOT / ".github/workflows/ci-tests.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    return workflow["jobs"]["tests"]


def run_with_timeout_status(script, status, tmp_path, monkeypatch):
    timeout = tmp_path / "timeout"
    timeout.write_text(f'#!/bin/bash\nprintf "%s\\n" "$@"\nexit {status}\n', encoding="utf-8")
    timeout.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    return subprocess.run(["bash", "-eo", "pipefail", "-c", script],
                          capture_output=True, text=True, timeout=5)


def test_shard_postgres_startup_refuses_a_timeout(tmp_path, monkeypatch):
    start = next(step for step in shard_job()["steps"] if step.get("id") == "postgres")
    assert "timeout --kill-after=2s 90s bash -eu <<'POSTGRES'" in start["run"]
    assert "--publish 127.0.0.1::5432/tcp" in start["run"]
    assert "pg_isready -q -h 127.0.0.1" in start["run"]
    assert "TEST_POSTGRES_URL=" in start["run"] and "CI_POSTGRES_CONTAINER=" in start["run"]

    result = run_with_timeout_status(start["run"], 124, tmp_path, monkeypatch)
    assert result.returncode == 1, result.stderr
    assert "::error::Disposable shard PostgreSQL failed to become ready" in result.stdout


@pytest.mark.parametrize("cleanup_status", [0, 124])
def test_shard_postgres_cleanup_is_bounded_and_preserves_the_result(tmp_path, monkeypatch, cleanup_status):
    job = shard_job()
    assert "services" not in job
    steps = job["steps"]
    cleanup = steps[-1]
    assert cleanup["name"] == "Remove the disposable shard database"
    assert cleanup["if"] == "always() && steps.postgres.outcome != '' && steps.postgres.outcome != 'skipped'"
    assert steps[-2]["name"] == "Retry the evidence upload once"

    monkeypatch.setenv("CI_POSTGRES_NAME", job["env"]["CI_POSTGRES_NAME"])
    result = run_with_timeout_status(cleanup["run"], cleanup_status, tmp_path, monkeypatch)
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines()[:6] == [
        "--kill-after=2s", "15s", "docker", "rm", "--force", "--volumes",
    ]
    assert result.stdout.splitlines()[6] == job["env"]["CI_POSTGRES_NAME"]
    assert ("::warning::" in result.stdout) == (cleanup_status != 0)


def test_pull_request_checks_run_the_pipeline_tests_as_a_merge_group():
    jobs = yaml.load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["jobs"]
    step = next(step for step in jobs["static"]["steps"] if step.get("name") == "Pipeline tests under the merge-group event")
    assert step["if"] == "github.event_name == 'pull_request'"
    assert "GITHUB_EVENT_NAME=merge_group python" in step["run"]
    assert '"-m", "pytest"' in step["run"]
    assert step["env"]["AFFECTED_UNIT_FILES"] == "${{ needs.checks.outputs.affected_unit_files }}"
    assert 'if affected else glob.glob("tests/test_*.py")' in step["run"]
    pattern = step["run"].split('re.compile(rb"', 1)[1].split('"', 1)[0]
    for module in ("make_known_failures", "trusted_ci", "trusted_verdict", "canary_evidence", "latest_reports", "working_policy"):
        assert module in pattern.split("|")


def test_an_identical_pr_census_base_reuses_the_verified_checkout():
    workflow = yaml.load((ROOT / ".github/workflows/ci-tests.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    steps = workflow["jobs"]["tests"]["steps"]
    checkout = next(step for step in steps if step.get("with", {}).get("path") == ".base-census")
    reuse = next(step for step in steps if step.get("name") == "Reuse the verified commit for the PR base census")
    assert "inputs.census_base_sha != inputs.trusted_sha" in checkout["if"]
    assert "inputs.census_base_sha == inputs.trusted_sha" in reuse["if"]
    assert "github.event_name == 'pull_request'" in reuse["if"]
    assert 'test "$(git rev-parse HEAD)" = "$CENSUS_BASE_SHA"' in reuse["run"]
    assert 'git worktree add --detach "$CENSUS_BASE_DIR" "$CENSUS_BASE_SHA"' in reuse["run"]
