from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
from io import BytesIO
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tomllib

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
INSTALL = 'timeout --kill-after=30 "$attempt_seconds" python -m playwright install-deps chromium'
LOOP = "for ((attempt = 1; attempt <= attempts; attempt++)); do"
STOP = "sudo pkill -KILL -x apt-get || true; sudo pkill -KILL -x dpkg || true"
REPAIR = "sudo dpkg --configure -a || true"

# These harnesses parse fixture JSON even when ci-core has no jq binary.
JQ_STUB = '''
jq() {
    python -I -c '
import json
from pathlib import Path
import sys

flags, query, *files = sys.argv[1:]
assert flags == "-er"
group, key = {
    (".scanner.url | strings", 1): ("scanner", "url"),
    (".scanner.sha256 | strings", 1): ("scanner", "sha256"),
    (".config.digest", 0): ("config", "digest"),
}[query, len(files)]
data = json.loads(Path(files[0]).read_bytes()) if files else json.load(sys.stdin)
value = data[group][key]
assert isinstance(value, str)
print(value)
' "$@"
}
'''


def test_toolchain_build_is_lock_triggered_and_read_only_on_pull_requests():
    workflow = yaml.load((ROOT / ".github/workflows/ci-toolchain.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    inputs = workflow["on"]["pull_request"]["paths"]
    assert inputs == workflow["on"]["push"]["paths"]
    script = (ROOT / ".github/scripts/ci_toolchain.sh").read_text(encoding="utf-8")
    arrays = {name: next(line.removeprefix(f"{name}=(").removesuffix(")").split()
                         for line in script.splitlines() if line.startswith(f"{name}=("))
              for name in ("locks", "context_files", "build_files")}
    assert set(arrays["context_files"]) == {
        "package.json", "package-lock.json", ".github/scripts/hosted_ci.py", ".github/scripts/ci_toolchain_inputs.py",
    }
    assert set(arrays["build_files"]) == {
        ".github/scripts/ci_toolchain.sh", ".github/workflows/ci-toolchain.yml", ".github/ci-toolchain-trivy-ignore.yaml",
    }
    assert "ci-toolchain.lock.json" in arrays["locks"]
    assert set(inputs) == {"infra/ci-toolchain.Dockerfile", *arrays["context_files"], *arrays["build_files"],
                           *(f"requirements/{name}" for name in arrays["locks"])}
    for name in arrays["locks"]:
        if name.endswith(".lock"):
            for line in (ROOT / "requirements" / name).read_text(encoding="utf-8").splitlines():
                if line.startswith(("-r ", "-c ")):
                    assert line[3:] in arrays["locks"], f"{name} includes {line[3:]}"
    assert workflow["permissions"] == {"contents": "read"}
    assert "permissions" not in workflow["jobs"]["validate"]
    assert workflow["jobs"]["validate"]["if"] == "github.event_name == 'pull_request'"
    assert workflow["jobs"]["publish"]["if"].startswith("github.event_name == 'push' && ")
    manifest = json.loads((ROOT / "requirements/ci-toolchain.lock.json").read_bytes())
    recipe = (ROOT / "infra/ci-toolchain.Dockerfile").read_bytes().replace(b"\r\n", b"\n")
    assert manifest["recipe_sha256"] == sha256(recipe).hexdigest()


def test_toolchain_real_lock_has_full_sha256_digests():
    lock = json.loads((ROOT / "requirements/ci-toolchain.lock.json").read_bytes())
    _, separator, base_digest = lock["base"].rpartition("@sha256:")
    assert separator
    digests = {"base image": base_digest, "recipe": lock["recipe_sha256"], "scanner": lock["scanner"]["sha256"]}
    digests.update({row["suite"]: row["inrelease_sha256"] for row in lock["apt"]["sources"]})
    digests.update({row["name"]: row["sha256"] for row in lock["browser"]["archives"]})
    for label, digest in digests.items():
        assert re.fullmatch(r"[a-f0-9]{64}", digest), f"Unexpected SHA-256 for {label}"


@pytest.fixture
def toolchain_installer():
    spec = spec_from_file_location("ci_toolchain_inputs", ROOT / ".github/scripts/ci_toolchain_inputs.py")
    installer = module_from_spec(spec)
    spec.loader.exec_module(installer)
    return installer


@pytest.mark.parametrize("malformed", [False, True])
def test_toolchain_refuses_unverified_apt_indexes(toolchain_installer, monkeypatch, malformed):
    commands = []

    def run(args, **kwargs):
        commands.append(args[-1])
        lists = next(arg.removeprefix("Dir::State::lists=") for arg in args if arg.startswith("Dir::State::lists="))
        (Path(lists) / "debian_InRelease").write_bytes(b"different signed index")

    monkeypatch.setattr(toolchain_installer.subprocess, "run", run)
    apt = json.loads((ROOT / "requirements/ci-toolchain.lock.json").read_bytes())["apt"]
    if malformed:
        apt["sources"][-1]["inrelease_sha256"] = "a" * 62
    with pytest.raises(ValueError, match="Invalid SHA-256" if malformed else "signed snapshot lock"):
        toolchain_installer.install_system(apt)
    assert commands == ([] if malformed else ["update"])


@pytest.mark.parametrize("malformed", [False, True])
def test_toolchain_refuses_unverified_browser_archives(toolchain_installer, monkeypatch, tmp_path, malformed):
    browser = json.loads((ROOT / "requirements/ci-toolchain.lock.json").read_bytes())["browser"]
    downloads = []

    def download(url, timeout):
        downloads.append(url)
        return BytesIO(b"unexpected archive")

    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path))
    monkeypatch.setattr(toolchain_installer, "version", lambda name: browser["playwright_version"])
    monkeypatch.setattr(toolchain_installer, "urlopen", download)
    if malformed:
        browser["archives"][-1]["sha256"] = "a" * 62

    with pytest.raises(ValueError, match="Invalid SHA-256" if malformed else "archive does not match its lock"):
        toolchain_installer.install_browsers(browser)
    assert len(downloads) == (0 if malformed else 1)
    assert not list(tmp_path.iterdir())


def test_toolchain_digest_changes_with_each_build_input(tmp_path):
    workflow = yaml.load((ROOT / ".github/workflows/ci-toolchain.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    paths = [tmp_path / name for name in workflow["on"]["push"]["paths"]]
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"original\n")

    script = (ROOT / ".github/scripts/ci_toolchain.sh").read_text(encoding="utf-8")
    inputs = ("recipe=", "locks=(", "build_files=(", "context_files=(", "lock_digest=")
    command = "\n".join(line for line in script.splitlines() if line.startswith(inputs))
    shell = ["bash", "-euo", "pipefail", "-c", command + '\nprintf "%s\\n" "$lock_digest"']
    baseline = subprocess.check_output(shell, cwd=tmp_path, text=True, timeout=5)
    for path in paths:
        path.write_bytes(b"changed\n")
        assert subprocess.check_output(shell, cwd=tmp_path, text=True, timeout=5) != baseline, path.name
        path.write_bytes(b"original\n")


@pytest.mark.parametrize(("scan_status", "tag_moved"), [(0, False), (1, False), (0, True)])
def test_toolchain_records_only_the_unchanged_scanned_image(tmp_path, scan_status, tag_moved):
    scanner = tmp_path / "trivy"
    scanner.write_text(f"""#!/bin/sh
printf '%s\\n' "$@" > "$SCAN_ARGS"
exit {scan_status}
""", encoding="utf-8")
    scanner.chmod(0o755)
    fixture = tmp_path / "fixture.tar.gz"
    with tarfile.open(fixture, "w:gz") as archive:
        archive.add(scanner, arcname="trivy")
    manifest = tmp_path / "lock.json"
    manifest.write_text(json.dumps({"scanner": {"url": "https://example.test/scanner.tar.gz",
                                                "sha256": sha256(fixture.read_bytes()).hexdigest()}}),
                        encoding="utf-8")
    context = tmp_path / "build"
    context.mkdir()
    output = tmp_path / "output"
    scan_args = tmp_path / "scan-args"
    script = (ROOT / ".github/scripts/ci_toolchain.sh").read_text(encoding="utf-8")
    stubs = JQ_STUB + '''
manifest=$1 context=$2 fixture=$3 GITHUB_OUTPUT=$4 lock_digest=test-lock
export SCAN_ARGS=$5
tag_moved=$6
curl() { cp "$fixture" "$context/scanner.tar.gz"; }
docker() {
    test "$*" = 'image inspect --format {{.Id}} ci-toolchain:verified'
    if [[ -f "$SCAN_ARGS" && "$tag_moved" == yes ]]; then
        printf 'sha256:%064d\\n' 1
    else
        printf 'sha256:%064d\\n' 0
    fi
}
'''
    command = stubs + script[script.index("scanner_url="):]
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", command, "scan", manifest, context, fixture, output, scan_args,
         "yes" if tag_moved else "no"],
        capture_output=True, text=True, timeout=5,
    )
    assert scan_args.read_text(encoding="utf-8").splitlines() == [
        "image", "--image-src", "docker", "--scanners", "vuln", "--severity", "HIGH,CRITICAL", "--ignore-unfixed",
        "--ignorefile", ".github/ci-toolchain-trivy-ignore.yaml", "--exit-code", "1", "--timeout", "3m",
        "ci-toolchain:verified",
    ]
    assert result.returncode == (1 if tag_moved else scan_status), result.stdout + result.stderr
    if result.returncode == 0:
        assert output.read_text(encoding="utf-8").splitlines() == ["lock_digest=test-lock", "image_id=sha256:" + "0" * 64]
    else:
        assert not output.exists()


@pytest.mark.parametrize("config_matches", [True, False])
def test_toolchain_publishes_only_the_scanned_image(tmp_path, config_matches):
    workflow = yaml.load((ROOT / ".github/workflows/ci-toolchain.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    steps = workflow["jobs"]["publish"]["steps"]
    publish = next(step for step in steps if step.get("id") == "publish")
    assert publish["env"]["IMAGE_ID"] == "${{ steps.build.outputs.image_id }}"
    image_id = "sha256:" + "1" * 64
    digest = "sha256:" + "2" * 64
    output = tmp_path / "output"
    env = os.environ | {
        "GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        "GITHUB_SHA": "3" * 40, "GITHUB_REPOSITORY": "example/repo", "LOCK_DIGEST": "4" * 64,
        "IMAGE_ID": image_id, "PUSHED_DIGEST": digest, "CONFIG_DIGEST": image_id if config_matches else digest,
    }
    stubs = JQ_STUB + '''
docker() {
    case "$1" in
        tag) test "$2" = "$IMAGE_ID" && test "$3" = "$image:$tag" ;;
        push)
            test "$2" = "$image:$tag"
            printf '%s: digest: %s size: 1\\n' "$tag" "$PUSHED_DIGEST" ;;
        buildx)
            test "$*" = "buildx imagetools inspect --raw $image@$PUSHED_DIGEST"
            printf '{"config":{"digest":"%s"}}\\n' "$CONFIG_DIGEST" ;;
        *) return 1 ;;
    esac
}
'''
    result = subprocess.run(["bash", "-euo", "pipefail", "-c", stubs + publish["run"]], env=env,
                            capture_output=True, text=True, timeout=5)
    assert result.returncode == (0 if config_matches else 1), result.stdout + result.stderr
    if config_matches:
        assert output.read_text(encoding="utf-8").splitlines() == [
            "image=ghcr.io/example/repo-public", f"digest={digest}",
        ]
    else:
        assert not output.exists()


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


def run_script(tmp_path, stand_ins, script, *, expected=0, shell=("bash", "-e", "-o", "pipefail")):
    path = tmp_path / "step.sh"
    path.write_text(stand_ins + "\n" + script, encoding="utf-8", newline="\n")
    run = subprocess.run([*shell, "./step.sh"], cwd=tmp_path,
                         capture_output=True, text=True, timeout=60)
    assert run.returncode == expected, run.stdout + run.stderr
    return run.stdout.splitlines()


RETRY_CALL = 'bash -c "$CI_RETRY_INSTALL" retry_install'
TRANSIENT_PATTERN = re.compile(r"grep -Eiq \\\n\s*'([^']+)'")


def checks_retry_body(folder):
    """Expose the Checks job's retry body to a step harness, as GitHub does through the job environment."""
    jobs = yaml.load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["jobs"]
    (folder / "retry-install.sh").write_text(jobs["checks"]["env"]["CI_RETRY_INSTALL"], encoding="utf-8", newline="\n")
    return 'export CI_RETRY_INSTALL="$(cat retry-install.sh)"\n'


def test_checks_and_shard_retries_share_one_transient_error_pattern():
    jobs = yaml.load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["jobs"]
    shard = yaml.load((ROOT / ".github/workflows/ci-tests.yml").read_bytes(), Loader=yaml.BaseLoader)["jobs"]["tests"]
    fallback = next(step for step in shard["steps"] if step.get("name") == "Install hash-locked dependencies")
    patterns = [TRANSIENT_PATTERN.findall(text) for text in (jobs["checks"]["env"]["CI_RETRY_INSTALL"], fallback["run"])]
    assert len(patterns[0]) == len(patterns[1]) == 1 and patterns[0] == patterns[1]
    assert "server returned code (429|5[0-9][0-9])" in patterns[0][0] and "socket hang up" in patterns[0][0]
    assert sum(RETRY_CALL in step.get("run", "") for step in jobs["checks"]["steps"]) == len(CHECKS_RETRY_SITES)


@pytest.mark.parametrize(("pip_failures", "npm_failures", "transient", "expected_calls"), [
    (1, 1, True, ["pip", "pip", "npm", "npm"]),
    (3, 0, True, ["pip", "pip", "pip"]),
    (0, 3, True, ["pip", "npm", "npm", "npm"]),
    (3, 0, False, ["pip"]),
    (0, 3, False, ["pip", "npm"]),
])
def test_shard_fallback_retries_only_transient_download_errors(
        tmp_path, pip_failures, npm_failures, transient, expected_calls):
    job = yaml.load((ROOT / ".github/workflows/ci-tests.yml").read_bytes(),
                    Loader=yaml.BaseLoader)["jobs"]["tests"]
    steps = {step.get("name"): step for step in job["steps"]}
    fallback = steps["Install hash-locked dependencies"]
    assert fallback["if"] == steps["Install the committed runtime pins"]["if"] == (
        "steps.core-bundle-cache.outputs.cache-hit != 'true'"
    )
    stubs = f"""
    export RUNNER_TEMP=$PWD CI_PYTHON_TEMP=$PWD GITHUB_WORKSPACE=$PWD GITHUB_PATH=$PWD/runtime-path
    export PIP_FAILURES={pip_failures} NPM_FAILURES={npm_failures} TRANSIENT={int(transient)}
    install_stub() {{
      local tool=$1 failures=$2 calls
      printf '%s\n' "$tool" >> "$RUNNER_TEMP/calls"
      calls=$(grep -c "^$tool$" "$RUNNER_TEMP/calls")
      if [ "$calls" -gt "$failures" ]; then return 0; fi
      if [ "$TRANSIENT" = 1 ]; then
        if [ "$tool" = pip ]; then
          echo 'ERROR: Could not install packages due to an OSError: Connection reset by peer' >&2
        else
          echo 'npm error code ECONNRESET' >&2
        fi
      elif [ "$tool" = pip ]; then
        echo 'ERROR: THESE PACKAGES DO NOT MATCH THE HASHES FROM THE REQUIREMENTS FILE' >&2
      else
        echo 'npm error code EUSAGE' >&2
      fi
      return 19
    }}
    export -f install_stub
    python3() {{
      test "$1 $2" = '-m venv'
      mkdir -p "$3/bin"
      cat > "$3/bin/python" <<'PYTHON'
#!/bin/bash -e
[[ "$*" == '-m pip install '* && " $* " == *' --require-hashes '* && " $* " == *' --only-binary=:all: '* ]]
install_stub pip "$PIP_FAILURES"
PYTHON
      chmod +x "$3/bin/python"
    }}
    npm() {{
      [[ "$1 $2" == 'ci --ignore-scripts' ]]
      install_stub npm "$NPM_FAILURES"
    }}
    function sleep {{ printf '%s\n' "$1" >> "$RUNNER_TEMP/delays"; }}
    """
    recovered = pip_failures < 3 and npm_failures < 3
    output = run_script(tmp_path, stubs, fallback["run"], expected=0 if recovered else 19)
    assert (tmp_path / "calls").read_text().splitlines() == expected_calls
    if transient:
        assert (tmp_path / "delays").read_text().splitlines() == (["5", "5"] if recovered else ["5", "10"])
    else:
        assert not (tmp_path / "delays").exists()
    assert any(line.startswith("::error::") for line in output) == (not recovered)


@pytest.mark.parametrize(("line", "transient"), [
    ("ERROR: Could not install packages due to an OSError: Connection reset by peer", True),
    ("ERROR: HTTP error 503 while getting https://example.org/wheel.whl", True),
    ("ERROR: 429 Client Error: Too Many Requests for url: https://example.org/wheel.whl", True),
    ("npm error code ECONNRESET", True),
    ("npm error code E503", True),
    ("Error: Download failed: server returned code 503 body 'busy'. URL: https://example.org/browser.zip", True),
    ("Error: Request to https://example.org/browser.zip timed out after 30000ms", True),
    ("Error: socket hang up", True),
    ("Error: getaddrinfo EAI_AGAIN example.org", True),
    ("ERROR: THESE PACKAGES DO NOT MATCH THE HASHES FROM THE REQUIREMENTS FILE", False),
    ("npm error code EINTEGRITY", False),
    ("npm error code EUSAGE", False),
    ("ERROR: 404 Client Error: Not Found for url: https://example.org/wheel.whl", False),
    ("Error: Download failed: server returned code 404 body 'missing'. URL: https://example.org/browser.zip", False),
    ("Error: Download failed: size mismatch, file size: 1, expected size: 2", False),
    ("warning: connection reset by peer, then a later usage failure", False),
], ids=lambda value: None if isinstance(value, bool) else re.sub(r"\W+", "-", value)[:48].strip("-"))
@pytest.mark.parametrize("failures", [1, 3])
def test_retry_install_retries_only_transient_download_errors(tmp_path, line, transient, failures):
    (tmp_path / "message").write_text(line + "\n", encoding="utf-8")
    stand_ins = checks_retry_body(tmp_path) + f"""
    export RUNNER_TEMP=$PWD
    fetch() {{
      printf '%s\\n' "$*" >> "$RUNNER_TEMP/calls"
      if [ "$(wc -l < "$RUNNER_TEMP/calls")" -gt {failures} ]; then echo fetched; return 0; fi
      cat "$RUNNER_TEMP/message" >&2
      return 23
    }}
    function sleep {{ printf '%s\\n' "$1" >> "$RUNNER_TEMP/delays"; }}
    export -f fetch sleep
    """
    recovered = transient and failures < 3
    output = run_script(tmp_path, stand_ins, f'{RETRY_CALL} "Download" fetch --locked "two words"',
                        expected=0 if recovered else 23, shell=("bash", "-e"))
    attempts = min(failures + 1, 3) if transient else 1
    assert (tmp_path / "calls").read_text().splitlines() == ["--locked two words"] * attempts
    delays = (tmp_path / "delays").read_text().splitlines() if (tmp_path / "delays").exists() else []
    assert delays == ["5", "10"][:attempts - 1]
    assert output.count("::warning::Download attempt 1 failed during download; retrying") == int(transient)
    assert ("fetched" in output) == recovered
    assert any(line == f"::error::Download failed after {attempts} attempt(s)" for line in output) == (not recovered)
    assert not list(tmp_path.glob("ci-install.*"))


CHECKS_RETRY_SITES = {
    "Install the trusted workflow parser": (
        "pip",
        "ERROR: Could not install packages due to an OSError: Connection reset by peer",
        "ERROR: THESE PACKAGES DO NOT MATCH THE HASHES FROM THE REQUIREMENTS FILE",
    ),
    "Install hash-locked dependencies": ("npm", "npm error code ECONNRESET", "npm error code EINTEGRITY"),
    "Prepare the locked Chromium bundle": (
        "chromium",
        "Error: Download failed: server returned code 503 body 'busy'. URL: https://example.org/browser.zip",
        "Error: Download failed: server returned code 404 body 'missing'. URL: https://example.org/browser.zip",
    ),
}


@pytest.mark.parametrize("site", sorted(CHECKS_RETRY_SITES))
@pytest.mark.parametrize(("failures", "transient"), [(1, True), (3, True), (1, False)])
def test_checks_retries_only_transient_download_errors(tmp_path, site, failures, transient):
    tool, transient_line, permanent_line = CHECKS_RETRY_SITES[site]
    step = checks_steps()[site]
    assert RETRY_CALL in step["run"] and "shell" not in step
    (tmp_path / "message").write_text((transient_line if transient else permanent_line) + "\n", encoding="utf-8")
    stand_ins = checks_retry_body(tmp_path) + f"""
    export RUNNER_TEMP=$PWD GITHUB_WORKSPACE=$PWD GITHUB_PATH=$PWD/github-path GITHUB_ENV=$PWD/github-env
    fetch_stub() {{
      printf '%s\\n' "$1" >> "$RUNNER_TEMP/calls"
      if [ "$(grep -c "^$1$" "$RUNNER_TEMP/calls")" -gt {failures} ]; then return 0; fi
      cat "$RUNNER_TEMP/message" >&2
      return 19
    }}
    cat > policy-python <<'PYTHON'
#!/bin/bash -e
[[ "$*" == '-I -m pip install '* && " $* " == *' --require-hashes --only-binary=:all: '* ]]
[[ " $* " == *" --target $RUNNER_TEMP/policy-yaml -r requirements/policy.lock "* ]]
fetch_stub pip
PYTHON
    chmod +x policy-python
    python3() {{
      test "$1 $2" = '-m venv'
      mkdir -p "$3/bin"
      printf '#!/bin/bash -e\\n[[ " $* " == *" --require-hashes --only-binary=:all: "* ]]\\n' > "$3/bin/python"
      chmod +x "$3/bin/python"
    }}
    npm() {{
      [[ "$*" == 'ci --ignore-scripts --fetch-retries=3 --fetch-retry-mintimeout=5000 --fetch-retry-maxtimeout=20000' ]]
      fetch_stub npm
    }}
    python() {{
      test "$*" = '-m playwright install --no-shell chromium'
      fetch_stub chromium
    }}
    function sleep {{ printf '%s\\n' "$1" >> "$RUNNER_TEMP/delays"; }}
    export -f fetch_stub npm python sleep
    """
    script = step["run"].replace("${{ steps.policy-python.outputs.python }}", "$PWD/policy-python")
    recovered = transient and failures < 3
    # Checks steps have no explicit shell, so GitHub runs them under bash -e without pipefail.
    output = run_script(tmp_path, stand_ins, script, expected=0 if recovered else 19, shell=("bash", "-e"))
    attempts = min(failures + 1, 3) if transient else 1
    assert (tmp_path / "calls").read_text().splitlines() == [tool] * attempts
    delays = (tmp_path / "delays").read_text().splitlines() if (tmp_path / "delays").exists() else []
    assert delays == ["5", "10"][:attempts - 1]
    assert any(line.startswith("::error::") for line in output) == (not recovered)
    if site == "Install the trusted workflow parser":
        assert (tmp_path / "github-env").exists() == recovered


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
    assert LOOP in script
    # A stalled attempt's apt-get child survives the timeout and holds the apt lock; it is stopped before the repair.
    assert 'if [ "$attempt" != 1 ]; then ' + STOP + "; " + REPAIR + "; fi" in script
    assert 'if [ "$attempt" = "$attempts" ]; then' in script and "exit 1" in script
    assert "Acquire::Retries" in script and "Acquire::http::Timeout" in script


def install_budget():
    """The attempt count and per-attempt bound, read from their one definition in the install step."""
    match = re.search(r"^attempts=(\d+) attempt_seconds=(\d+)$", install_script(), re.MULTILINE)
    assert match, "the install step defines attempts and attempt_seconds on one line"
    return int(match[1]), int(match[2])


def test_every_browser_install_attempt_and_a_p95_shard_fit_the_job_limit():
    # Issue 1458: a fallback install that uses every attempt to its bound, each with its kill allowance, must still
    # leave the slowest measured p95 browser shard time to run its tests and upload evidence inside the job limit.
    # Configuration arithmetic only: every operand is a configured bound or the committed sample, never a clock.
    attempts, attempt_bound = install_budget()
    kill_after = int(re.search(r'timeout --kill-after=(\d+) "\$attempt_seconds"', install_script())[1])
    job = yaml.load((ROOT / ".github/workflows/ci-tests.yml").read_bytes(), Loader=yaml.BaseLoader)["jobs"]["tests"]
    limit = re.fullmatch(r"\$\{\{ inputs\.suite == 'unit' && \d+ \|\| (\d+) \}\}", job["timeout-minutes"])
    sample = json.loads((ROOT / ".github/ci-timings.json").read_text(encoding="utf-8"))["jobs"]["browser"]
    shard_p95 = max(event["p95_seconds"] for event in sample["events"].values())
    assert limit and attempts >= 1 and attempt_bound > 0
    install_worst_case = attempts * (attempt_bound + kill_after)
    assert install_worst_case + shard_p95 <= int(limit[1]) * 60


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
    offline = script[:script.index(LOOP)]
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
    attempts, _ = install_budget()
    # Each attempt after the first starts with a repair, so the step's attempt count caps the repairs a case sees.
    repairs = min(repairs, attempts - 1)
    loop = install_script()
    loop = loop[loop.index("attempts="):]
    stand_in = (loop.replace(INSTALL, f"timeout --kill-after=1 1 bash -c '{behaviour}'")
                .replace(STOP, "echo stop-leftovers").replace(REPAIR, "echo dpkg-repair"))
    run = subprocess.run([bash, "-c", stand_in], cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert run.returncode == code, run.stdout + run.stderr
    assert run.stdout.count("dpkg-repair") == repairs, run.stdout
    assert run.stdout.count("stop-leftovers\ndpkg-repair") == repairs, run.stdout
    if code:
        assert f"did not install in {attempts} attempts" in run.stdout


def test_the_shard_evidence_upload_is_retried_once():
    steps = yaml.load((ROOT / ".github/workflows/ci-tests.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)["jobs"]["tests"]["steps"]
    names = [step.get("name") for step in steps]
    first = steps[names.index("Retain first-attempt reports and failure evidence")]
    retry = steps[names.index("Retry the evidence upload once")]
    assert names.index("Retry the evidence upload once") == names.index("Retain first-attempt reports and failure evidence") + 1
    evidence = "always()"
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


def shard_postgres_steps():
    steps = shard_job()["steps"]
    start = next(step for step in steps if step.get("id") == "postgres")
    wait = next(step for step in steps if step.get("name") == "Wait for the disposable shard database")
    check = next(step for step in steps if step.get("name") == "Check Postgres and retain runner/setup evidence")
    return steps, start, wait, check


def test_shard_postgres_startup_refuses_a_timeout(tmp_path, monkeypatch):
    steps, start, wait, check = shard_postgres_steps()
    # Only the readiness wait sits on the path to the tests; the setup steps between them overlap start-up.
    assert steps.index(start) + 1 < steps.index(wait) == steps.index(check) - 1
    assert wait["if"] == "steps.postgres.outcome == 'success'"
    assert wait["env"] == start["env"]
    assert "--publish 127.0.0.1::5432/tcp" in start["run"] and '"$CI_POSTGRES_IMAGE"' in start["run"]
    assert "timeout --kill-after=2s 90s bash -eu <<'POSTGRES'" in wait["run"]
    assert "pg_isready -q -h 127.0.0.1" in wait["run"]
    assert "TEST_POSTGRES_URL=" in wait["run"] and "CI_POSTGRES_CONTAINER=" in wait["run"]

    result = run_with_timeout_status(wait["run"], 124, tmp_path, monkeypatch)
    assert result.returncode == 1, result.stderr
    assert "::error::Disposable shard PostgreSQL failed to become ready" in result.stdout


def test_shard_pulls_the_database_image_early_without_blocking():
    job = shard_job()
    steps = job["steps"]
    pull = next(step for step in steps if step.get("name") == "Pull the disposable database image in the background")
    assert steps.index(pull) == 1 and "if" not in pull
    assert pull["run"].startswith('( docker pull --quiet "$CI_POSTGRES_IMAGE" < /dev/null >') and pull["run"].endswith("& )")
    assert re.fullmatch(r"postgres@sha256:[0-9a-f]{64}", job["env"]["CI_POSTGRES_IMAGE"])


@pytest.mark.parametrize("run_status", [0, 1])
def test_shard_postgres_starts_in_the_background_and_is_ready_before_the_tests(tmp_path, run_status):
    _, start, wait, _ = shard_postgres_steps()
    job = shard_job()
    stubs = tmp_path / "bin"
    stubs.mkdir()
    docker = stubs / "docker"
    docker.write_text(f"""#!/bin/bash
case "$1" in
  run) printf '%s\\n' "$@" > "$RUNNER_TEMP/run-args"; sleep 3
       [ {run_status} = 0 ] || {{ echo 'synthetic pull failure' >&2; exit 1; }}; echo synthetic-container ;;
  port) test "$2 $3" = 'synthetic-container 5432/tcp' && echo 127.0.0.1:54321 ;;
  exec) test -f "$RUNNER_TEMP/probed" && exit 0; touch "$RUNNER_TEMP/probed"; exit 1 ;;
  *) exit 2 ;;
esac
""", encoding="utf-8")
    docker.chmod(0o755)
    env = {**os.environ, **start["env"], "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
           "RUNNER_TEMP": str(tmp_path), "GITHUB_ENV": str(tmp_path / "env"),
           "CI_POSTGRES_NAME": job["env"]["CI_POSTGRES_NAME"], "CI_POSTGRES_IMAGE": job["env"]["CI_POSTGRES_IMAGE"]}
    subprocess.run(["bash", "-e", "-c", start["run"]], env=env, check=True, timeout=10)
    # The step returns while docker run is still in progress.
    assert not (tmp_path / "ci-postgres/status").exists()
    result = subprocess.run(["bash", "-e", "-c", wait["run"]], env=env, capture_output=True, text=True, timeout=30)
    args = (tmp_path / "run-args").read_text().splitlines()
    assert args[:3] == ["run", "--detach", "--name"] and args[-1] == job["env"]["CI_POSTGRES_IMAGE"]
    assert "127.0.0.1::5432/tcp" in args
    if run_status:
        assert result.returncode == 1
        assert "synthetic pull failure" in result.stdout
        assert "::error::Disposable shard PostgreSQL failed to become ready" in result.stdout
        assert not (tmp_path / "env").exists()
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        credentials = f"{start['env']['POSTGRES_USER']}:{start['env']['POSTGRES_PASSWORD']}"
        assert (tmp_path / "env").read_text().splitlines() == [
            "CI_POSTGRES_CONTAINER=synthetic-container",
            f"TEST_POSTGRES_URL=postgresql+psycopg://{credentials}@127.0.0.1:54321/{start['env']['POSTGRES_DB']}",
        ]


@pytest.mark.parametrize("corrupt", [False, True])
def test_the_core_bundle_unpacks_in_the_background_and_is_checked_before_first_use(tmp_path, corrupt):
    steps = shard_job()["steps"]
    names = [step.get("name") for step in steps]
    restore = steps[names.index("Restore the prebuilt core CI bundle")]
    unpack = steps[names.index("Unpack the prebuilt core CI bundle in the background")]
    use = steps[names.index("Use the prebuilt core CI bundle")]
    hit = "steps.core-bundle-cache.outputs.cache-hit == 'true'"
    assert restore["id"] == "core-bundle-cache" and unpack["if"] == use["if"] == hit
    # Steps between the unpack and its use keep the runner's own Python: the bundle joins PATH only once it is whole.
    assert "GITHUB_PATH" not in unpack["run"] and "GITHUB_ENV" not in unpack["run"]
    assert names.index(unpack["name"]) < names.index("Bind the census revision to the triggering event")
    assert names.index("Install hash-locked dependencies") < names.index(use["name"])
    assert names.index(use["name"]) < names.index("Build web inputs on the shard")

    runner = tmp_path / "runner"
    runner.mkdir()
    bundle = tmp_path / "bundle-source/shiftez-ci-core"
    for tool in ("public-ci-venv/bin/python3", "node/bin/node"):
        (bundle / tool).parent.mkdir(parents=True)
        (bundle / tool).write_text("#!/bin/sh\n", encoding="utf-8")
        (bundle / tool).chmod(0o755)
    (bundle / "node_modules").mkdir()
    archive = runner / "ci-core-bundle.tar.zst"
    if corrupt:
        archive.write_bytes(b"not a bundle")
    else:
        subprocess.run(["tar", "--zstd", "-cf", str(archive), "-C", str(bundle.parent), bundle.name], check=True)
    # The workflow unpacks under /tmp; this harness uses its own folder.
    root = tmp_path / "unpacked"
    root.mkdir()
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    env = {**os.environ, "RUNNER_TEMP": str(runner), "GITHUB_PATH": str(tmp_path / "path"),
           "GITHUB_ENV": str(tmp_path / "env")}
    for step, cwd in ((unpack, tmp_path), (use, candidate)):
        script = step["run"].replace("-C /tmp", f"-C {root}").replace("bundle=/tmp/", f"bundle={root}/")
        result = subprocess.run(["bash", "-e", "-c", script], cwd=cwd, env=env, capture_output=True, text=True, timeout=60)
    unpacked = root / "shiftez-ci-core"
    if corrupt:
        assert result.returncode == 1
        assert "zstd" in result.stdout or "tar" in result.stdout
        assert not (tmp_path / "path").exists() and not (candidate / "node_modules").exists()
    else:
        assert result.returncode == 0, result.stdout + result.stderr
        assert (tmp_path / "path").read_text().splitlines() == [f"{unpacked}/public-ci-venv/bin", f"{unpacked}/node/bin"]
        assert (tmp_path / "env").read_text().splitlines() == [
            f"CI_PYTHON_TEMP={unpacked}", f"PLAYWRIGHT_BROWSERS_PATH={runner}/public-ci-playwright"]
        assert (candidate / "node_modules").resolve() == (unpacked / "node_modules").resolve()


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
    for module in ("make_known_failures", "trusted_ci", "trusted_verdict", "canary_evidence", "latest_reports", "working_policy",
                   "review_verdict", "ci_artifacts"):
        assert module in pattern.split("|")


def test_the_shard_clones_the_repository_once_with_the_protected_checkout_settings():
    steps = shard_job()["steps"]
    checkouts = [step for step in steps if step.get("uses", "").startswith("actions/checkout@")]
    # The protected default-branch clone and its bootstrap replacement share one path; every other revision is a worktree.
    assert [step.get("if") for step in checkouts] == [None, "steps.bootstrap.outputs.bootstrap == 'true'"]
    for checkout in checkouts:
        assert checkout["with"]["path"] == ".trusted-controls"
        assert {key: checkout["with"][key] for key in ("fetch-depth", "persist-credentials", "submodules", "lfs")} == {
            "fetch-depth": "0", "persist-credentials": "false", "submodules": "false", "lfs": "false"}
    names = [step.get("name") for step in steps]
    pin = names.index("Pin the protected Checks controls")
    for name, bound in (("Add the candidate from the protected clone", "Bind the candidate to the triggering event"),
                        ("Add the census revision from the protected clone", "Bind the census revision to the triggering event")):
        assert pin < names.index(bound) < names.index(name)


def git_fixture(tmp_path):
    env = {**os.environ, "HOME": str(tmp_path), "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "Synthetic",
           "GIT_AUTHOR_EMAIL": "synthetic@example.invalid", "GIT_COMMITTER_NAME": "Synthetic",
           "GIT_COMMITTER_EMAIL": "synthetic@example.invalid"}

    def git(*args, cwd):
        return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()

    origin = tmp_path / "origin"
    origin.mkdir()
    git("init", "-q", "-b", "main", cwd=origin)
    git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=origin)
    transport = origin / ".github/scripts/ci_artifacts.py"
    transport.parent.mkdir(parents=True)
    commits = []
    for version in ("base", "head"):
        transport.write_text(f"print('{version}')\n", encoding="utf-8")
        git("add", "-A", cwd=origin)
        git("commit", "-q", "-m", version, cwd=origin)
        commits.append(git("rev-parse", "HEAD", cwd=origin))
    # A pull request merge commit lies outside every branch the protected clone fetched.
    transport.write_text("print('merge')\n", encoding="utf-8")
    git("add", "-A", cwd=origin)
    tree = git("write-tree", cwd=origin)
    merge = git("commit-tree", tree, "-p", commits[1], "-m", "merge", cwd=origin)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    git("clone", "-q", "--no-hardlinks", str(origin), ".trusted-controls", cwd=workspace)
    stubs = tmp_path / "bin"
    stubs.mkdir()
    (stubs / "sleep").write_text("#!/bin/sh\n", encoding="utf-8")
    (stubs / "sleep").chmod(0o755)
    env.update({"GITHUB_WORKSPACE": str(workspace), "CI_FETCH_REVISION": shard_job()["env"]["CI_FETCH_REVISION"],
                "CENSUS_BASE_DIR": str(workspace / ".base-census"), "GITHUB_SHA": commits[1],
                "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}"})
    return workspace, env, git, commits, merge


def run_shard_step(name, workspace, env):
    step = next(step for step in shard_job()["steps"] if step.get("name") == name)
    assert step["working-directory"] == "."
    return subprocess.run(["bash", "-e", "-c", step["run"]], cwd=workspace, env=env, capture_output=True, text=True,
                          timeout=60)


@pytest.mark.parametrize("census_kind", ["base", "head", "merge", "measurement"])
def test_shard_revisions_are_exact_worktrees_of_the_protected_clone(tmp_path, census_kind):
    workspace, env, git, (base, head), merge = git_fixture(tmp_path)
    census = {"base": base, "head": head, "merge": merge, "measurement": ""}[census_kind]
    env.update({"CANDIDATE": merge, "CENSUS": census, "WORKFLOW_SHA": merge})
    for name in ("Add the candidate from the protected clone", "Add the census revision from the protected clone",
                 "Load artifact transport from the workflow commit"):
        result = run_shard_step(name, workspace, env)
        assert result.returncode == 0, result.stdout + result.stderr
    assert git("rev-parse", "HEAD", cwd=workspace / "candidate") == merge
    assert git("status", "--porcelain", cwd=workspace / "candidate") == ""
    # A root measurement has no census base and keeps the event commit.
    assert git("rev-parse", "HEAD", cwd=workspace / ".base-census") == (census or head)
    assert (workspace / ".artifact-transport/.github/scripts/ci_artifacts.py").read_text() == "print('merge')\n"
    assert sorted(path.name for path in (workspace / ".artifact-transport").rglob("*") if path.is_file()) == [
        "ci_artifacts.py"]


def test_an_identical_pr_census_base_reuses_the_verified_checkout(tmp_path):
    workspace, env, git, (base, head), _ = git_fixture(tmp_path)
    clone = workspace / ".trusted-controls"
    git("switch", "-q", "--detach", base, cwd=clone)
    # Without a reachable origin, any fetch fails: the verified clone alone must provide the census base.
    git("remote", "set-url", "origin", str(tmp_path / "missing-origin"), cwd=clone)
    env["CENSUS"] = git("rev-parse", "HEAD", cwd=clone)
    result = run_shard_step("Add the census revision from the protected clone", workspace, env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert git("rev-parse", "HEAD", cwd=workspace / ".base-census") == base
    common = git("rev-parse", "--path-format=absolute", "--git-common-dir", cwd=workspace / ".base-census")
    assert Path(common).resolve() == (clone / ".git").resolve()


@pytest.mark.parametrize("revision, message", [
    ("HEAD", "Revision is not a full commit SHA"),
    ("main", "Revision is not a full commit SHA"),
    ("f" * 40, "Revision fetch failed in 3 attempts"),
])
def test_shard_revisions_refuse_names_and_unknown_commits(tmp_path, revision, message):
    workspace, env, git, _, _ = git_fixture(tmp_path)
    env["CANDIDATE"] = revision
    result = run_shard_step("Add the candidate from the protected clone", workspace, env)
    assert result.returncode != 0
    assert message in result.stdout
    assert not (workspace / "candidate").exists()


def test_impact_coverage_keeps_the_default_coverage_core(tmp_path):
    # Measured 2026-12-08 with coverage 7.13.3 and Python 3.13.5: COVERAGE_CORE=sysmon records a line shared by several
    # tests only under the first test's context, with no warning, so impact selection would miss the later tests.
    for path in [*(ROOT / ".github/workflows").glob("*.yml"), ROOT / "pyproject.toml"]:
        assert "COVERAGE_CORE" not in path.read_text(encoding="utf-8"), path
    assert "core" not in tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"]["coverage"]["run"]
    (tmp_path / "shared.py").write_text("def shared(value):\n    return value + 1\n", encoding="utf-8")
    (tmp_path / "test_shared.py").write_text(
        "import shared\n\ndef test_first():\n    assert shared.shared(1) == 2\n\n"
        "def test_second():\n    assert shared.shared(2) == 3\n", encoding="utf-8")
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    env = {**os.environ, "COVERAGE_FILE": str(tmp_path / "coverage"), "PYTHONPATH": str(tmp_path)}
    env.pop("PYTEST_ADDOPTS", None)
    env.pop("PYTEST_PLUGINS", None)
    # The same capture flags as trusted_ci.py impact recording.
    subprocess.run([sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", "-n", "0", "--cov=shared",
                    "--cov-context=test", "--cov-report=", "test_shared.py"],
                   cwd=tmp_path, env=env, check=True, capture_output=True, timeout=120)
    from coverage import CoverageData
    data = CoverageData(basename=str(tmp_path / "coverage"))
    data.read()
    measured, = [name for name in data.measured_files() if name.endswith("shared.py")]
    assert sorted(data.contexts_by_lineno(measured)[2]) == ["test_shared.py::test_first|run", "test_shared.py::test_second|run"]
