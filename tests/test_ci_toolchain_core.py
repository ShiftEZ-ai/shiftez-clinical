from hashlib import sha256
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import sys
import tarfile

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
MANIFEST = Path("requirements/ci-toolchain.lock.json")
RECIPE = Path("infra/ci-toolchain.Dockerfile")
SCRIPT = Path(".github/scripts/ci_toolchain.sh")
INSTALLER = ROOT / ".github/scripts/ci_toolchain_inputs.py"
CORE_TAG = "ci-toolchain-core:verified"
CORE_BUILD = f"bash {SCRIPT} core"
IMAGE_ID = "sha256:" + "1" * 64
PUSHED_DIGEST = "sha256:" + "2" * 64


def load_lock():
    return json.loads((ROOT / MANIFEST).read_bytes())


@pytest.fixture
def workflow():
    path = ROOT / ".github/workflows/ci-toolchain.yml"
    return yaml.load(path.read_bytes(), Loader=yaml.BaseLoader)


def test_core_apt_packages_exclude_browser_dependencies():
    apt = load_lock()["apt"]
    core = apt["core_packages"]
    assert core and core == sorted(set(core)) and set(core) < set(apt["packages"])
    assert not [pkg for pkg in core if re.search(r"font|^libx|xvfb|gtk|cairo|pango|libnss3|asound", pkg)]


@pytest.fixture
def apt_install(tmp_path, monkeypatch):
    lock = load_lock()
    releases = {row["suite"]: row["suite"].encode() for row in lock["apt"]["sources"]}
    for row in lock["apt"]["sources"]:
        row["inrelease_sha256"] = sha256(releases[row["suite"]]).hexdigest()
    monkeypatch.chdir(tmp_path)
    MANIFEST.parent.mkdir()

    commands = []

    def apt_get(args, *, check, timeout):
        assert args[0] == "apt-get" and check and timeout > 0
        if args[-1] == "update":
            lists = next(arg.split("=", 1)[1] for arg in args if arg.startswith("Dir::State::lists="))
            for suite, content in releases.items():
                (Path(lists) / f"{suite}_InRelease").write_bytes(content)
            commands.append("update")
        else:
            commands.append(args[args.index("install"):])

    monkeypatch.setattr(subprocess, "run", apt_get)

    def run(target):
        MANIFEST.write_text(json.dumps(lock), encoding="utf-8")
        monkeypatch.setattr(sys, "argv", [str(INSTALLER), target])
        runpy.run_path(str(INSTALLER), run_name="__main__")

    return lock["apt"], releases, commands, run


def test_apt_targets_install_the_verified_partition(apt_install):
    apt, _, commands, run = apt_install
    run("apt-core")
    run("apt-browser")
    core = apt["core_packages"]
    browser = sorted(set(apt["packages"]) - set(core))
    assert commands == [
        "update", ["install", "-y", "--no-install-recommends", *core],
        "update", ["install", "-y", "--no-install-recommends", *browser],
    ]


@pytest.mark.parametrize("target", ["apt-core", "apt-browser"])
@pytest.mark.parametrize("malformed_digest", [False, True])
def test_apt_targets_reject_unverified_indexes(apt_install, target, malformed_digest):
    apt, releases, commands, run = apt_install
    release = apt["sources"][0]
    if malformed_digest:
        release["inrelease_sha256"] = "0" * 63
    else:
        releases[release["suite"]] = b"tampered index"
    with pytest.raises(ValueError, match="Invalid SHA-256" if malformed_digest else "signed snapshot lock"):
        run(target)
    assert commands == ([] if malformed_digest else ["update"])


@pytest.mark.parametrize("target", ["apt-core", "apt-browser"])
@pytest.mark.parametrize("bad_lists", [
    {"core_packages": []}, {"core_packages": ["unlisted-package"]},
    {"packages": ["apt"], "core_packages": ["apt"]},
    {"packages": "apt"}, {"packages": ["apt", None]}, {"packages": ["apt", "apt"]},
    {"packages": ["apt", "--no-install-recommends"]},
])
def test_apt_targets_reject_malformed_package_lists(apt_install, target, bad_lists):
    apt, _, commands, run = apt_install
    apt.update(bad_lists)
    with pytest.raises(ValueError, match="APT .*packages"):
        run(target)
    assert commands == []


def test_apt_install_rejects_unknown_target(apt_install):
    apt, _, commands, _ = apt_install
    install_system = runpy.run_path(str(INSTALLER))["install_system"]
    with pytest.raises(ValueError, match="Unknown APT toolchain target"):
        install_system(apt, "unknown")
    assert commands == []


@pytest.mark.parametrize("args", [("unknown",), ("",), ("core", "browser")])
def test_toolchain_rejects_invalid_target_args(tmp_path, args):
    result = subprocess.run(["bash", str(ROOT / SCRIPT), *args], cwd=tmp_path, capture_output=True, text=True, timeout=5)
    assert result.returncode == 2, result.stdout + result.stderr
    assert result.stderr == f"Usage: {ROOT / SCRIPT} [browser|core]\n"
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(("scan_status", "tag_moved"), [(0, False), (1, False), (0, True)])
def test_core_outputs_only_the_unchanged_scanned_image(tmp_path, workflow, scan_status, tag_moved):
    for path in map(Path, workflow["on"]["push"]["paths"]):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / path, tmp_path / path)

    scanner = tmp_path / "trivy"
    scanner.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > scan-args\nexit "$SCAN_STATUS"\n', encoding="utf-8")
    scanner.chmod(0o755)
    archive = tmp_path / "scanner-fixture.tar.gz"
    with tarfile.open(archive, "w:gz") as fixture:
        fixture.add(scanner, arcname="trivy")
    lock = load_lock()
    lock["scanner"]["sha256"] = sha256(archive.read_bytes()).hexdigest()
    (tmp_path / MANIFEST).write_text(json.dumps(lock), encoding="utf-8")
    env = os.environ | {
        "RUNNER_TEMP": str(tmp_path), "GITHUB_OUTPUT": str(tmp_path / "output"),
        "GITHUB_SERVER_URL": "https://example.test", "GITHUB_REPOSITORY": "example/repo",
        "SCAN_STATUS": str(scan_status), "TAG_MOVED": str(tag_moved), "CORE_TAG": CORE_TAG,
        "IMAGE_ID": IMAGE_ID, "PUSHED_DIGEST": PUSHED_DIGEST,
    }
    stubs = '''
curl() { cp scanner-fixture.tar.gz "$context/scanner.tar.gz"; }
docker() {
    case "$1 $2" in
        'buildx build') [[ " $* " == *" --target core --tag $CORE_TAG "* ]] ;;
        'run --rm')
            test "$3 $4 $5" = "--network none $CORE_TAG"
            case "$6" in
                sh)
                    [[ "$*" == *"test ! -e /opt/ci/chromium"* && "$*" == *'test -z "${PLAYWRIGHT_BROWSERS_PATH:-}"'* ]]
                    [[ "$*" == *"import pytest, yaml"* && "$*" == *"from setuptools.config.pyprojecttoml import read_configuration"* ]]
                    ;;
                node) test "$*" = "run --rm --network none $CORE_TAG node node_modules/typescript/bin/tsc --version" ;;
                *) return 1 ;;
            esac ;;
        'image inspect')
            test "$*" = "image inspect --format {{.Id}} $CORE_TAG" || return 1
            if [[ -f scan-args && "$TAG_MOVED" == True ]]; then
                printf '%s\n' "$PUSHED_DIGEST"
            else
                printf '%s\n' "$IMAGE_ID"
            fi ;;
        *) return 1 ;;
    esac
}
source "$1" core
'''
    result = subprocess.run(["bash", "-euo", "pipefail", "-c", stubs, "scan", str(SCRIPT)], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=5)
    assert (tmp_path / "scan-args").read_text(encoding="utf-8").splitlines() == [
        "image", "--image-src", "docker", "--scanners", "vuln", "--severity", "HIGH,CRITICAL", "--ignore-unfixed",
        "--ignorefile", ".github/ci-toolchain-trivy-ignore.yaml", "--exit-code", "1", "--timeout", "3m", CORE_TAG,
    ]
    assert result.returncode == (1 if tag_moved else scan_status), result.stdout + result.stderr
    output = tmp_path / "output"
    if tag_moved or scan_status:
        assert not output.exists()
    else:
        assert re.fullmatch(rf"lock_digest=[0-9a-f]{{64}}\nimage_id={IMAGE_ID}\n", output.read_text(encoding="utf-8"))


def test_core_validation_is_hosted_and_read_only_on_pull_requests(workflow):
    job = workflow["jobs"]["validate-core"]
    assert workflow["permissions"] == {"contents": "read"}
    assert "permissions" not in job
    assert job["if"] == "github.event_name == 'pull_request'"
    assert job["runs-on"] == "ubuntu-24.04" and job["timeout-minutes"] == "12"
    hosted, checkout, build = job["steps"]
    assert hosted["env"] == {"HOSTED_KIND": "${{ runner.environment }}"}
    assert 'test "$HOSTED_KIND" = "github-hosted"' in hosted["run"]
    assert re.fullmatch(r"actions/checkout@[a-f0-9]{40}", checkout["uses"])
    assert checkout["with"]["persist-credentials"] == "false"
    assert build["run"] == CORE_BUILD


@pytest.mark.parametrize("config_matches", [True, False])
def test_core_publication_attests_only_the_scanned_image(tmp_path, workflow, config_matches):
    job = workflow["jobs"]["publish-core"]
    assert job["if"] == (
        "github.event_name == 'push' && github.ref == format('refs/heads/{0}', github.event.repository.default_branch)"
    )
    assert job["permissions"] == {
        "contents": "read", "packages": "write", "id-token": "write", "attestations": "write",
    }
    _, _, build, login, publish, attest = job["steps"]
    assert build["id"] == "build" and build["run"] == CORE_BUILD
    assert login["with"]["registry"] == "ghcr.io"
    assert publish["id"] == "publish"
    assert publish["env"] == {
        "LOCK_DIGEST": "${{ steps.build.outputs.lock_digest }}", "IMAGE_ID": "${{ steps.build.outputs.image_id }}",
    }
    assert re.fullmatch(r"actions/attest-build-provenance@[a-f0-9]{40}", attest["uses"])
    assert attest["with"] == {
        "subject-name": "${{ steps.publish.outputs.image }}", "subject-digest": "${{ steps.publish.outputs.digest }}",
        "push-to-registry": "true", "create-storage-record": "false",
    }
    image = "ghcr.io/example/repo-public"
    output = tmp_path / "output"
    env = os.environ | {
        "GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
        "GITHUB_SHA": "3" * 40, "GITHUB_REPOSITORY": "Example/Repo", "LOCK_DIGEST": "4" * 64,
        "EXPECTED_TAG": f"{image}:ci-core-{'4' * 16}-{'3' * 12}", "IMAGE_ID": IMAGE_ID,
        "PUSHED_DIGEST": PUSHED_DIGEST, "CONFIG_DIGEST": IMAGE_ID if config_matches else PUSHED_DIGEST,
    }
    stubs = '''
docker() {
    case "$1" in
        tag) test "$*" = "tag $IMAGE_ID $EXPECTED_TAG" ;;
        push)
            test "$2" = "$EXPECTED_TAG" || return 1
            printf '%s: digest: %s size: 1\n' "$tag" "$PUSHED_DIGEST" ;;
        buildx)
            test "$*" = "buildx imagetools inspect --raw $image@$PUSHED_DIGEST" || return 1
            printf '{"config":{"digest":"%s"}}\n' "$CONFIG_DIGEST" ;;
        *) return 1 ;;
    esac
}
'''
    result = subprocess.run(["bash", "-euo", "pipefail", "-c", stubs + publish["run"]], env=env,
                            capture_output=True, text=True, timeout=5)
    assert result.returncode == (0 if config_matches else 1), result.stdout + result.stderr
    if config_matches:
        assert output.read_text(encoding="utf-8").splitlines() == [f"image={image}", f"digest={PUSHED_DIGEST}"]
    else:
        assert not output.exists()


def test_only_the_default_browser_image_contains_chromium():
    recipe = (ROOT / RECIPE).read_text(encoding="utf-8")
    stages = {}
    for stage in recipe.split("\nFROM ")[1:]:
        header, _, body = stage.partition("\n")
        stages[header.split()[-1]] = body
    assert list(stages)[-1] == "browser"
    paths = ["/opt/ci/python", "/opt/ci/node/bin/node", "/opt/ci/venv", "/opt/ci/node_modules"]
    assert re.findall(r"^COPY .+ (\S+)$", stages["core"], flags=re.M) == paths
    assert "/opt/ci/chromium" not in stages["core"] and "PLAYWRIGHT_BROWSERS_PATH" not in stages["core"]
    assert re.findall(r"^COPY .+ (\S+)$", stages["browser"], flags=re.M) == [*paths, "/opt/ci/chromium"]
    assert "PLAYWRIGHT_BROWSERS_PATH=/opt/ci/chromium" in stages["browser"]
