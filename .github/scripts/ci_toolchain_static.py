"""Prepare and measure the verified toolchain on protected main."""

from contextlib import contextmanager
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory, mkdtemp
from time import monotonic

sys.path.insert(0, str(Path(__file__).resolve().parent))
from ci_toolchain_probe import image_manifest


REPOSITORY = "ShiftEZ-ai/shiftez-clinical"
SOURCE = "4330aaa77f2f936e5febdd34c7a40c86e59ef266"
DIGEST = "sha256:3b2e35134fa645d95211638dea5d78a18a9ce85c4c01a657b211641734d5a01b"
LOCK = "4a08703ee493b75b55f3b9564449408c5271bd5dc000097e3c1124f526b1b709"
IMAGE = f"ghcr.io/{REPOSITORY.lower()}-public@{DIGEST}"
PLATFORM = "linux/amd64"
PROOF_WORKFLOW = ".github/workflows/ci-toolchain-proof.yml"
# In fingerprint order from ci_toolchain.sh. The build test checks this against the publisher.
INPUTS = (
    "infra/ci-toolchain.Dockerfile",
    ".github/scripts/ci_toolchain.sh",
    ".github/workflows/ci-toolchain.yml",
    ".github/ci-toolchain-trivy-ignore.yaml",
    "package.json",
    "package-lock.json",
    ".github/scripts/hosted_ci.py",
    ".github/scripts/ci_toolchain_inputs.py",
    "requirements/ci-runtimes.json",
    "requirements/build.lock",
    "requirements/test.lock",
    "requirements/postgres.lock",
    "requirements/runtime.lock",
    "requirements/policy.lock",
    "requirements/hosted-lint.lock",
    "requirements/ci-toolchain.lock.json",
)


def run(args, *, timeout=30, **kwargs):
    return subprocess.run(args, check=True, timeout=timeout, **kwargs)


@contextmanager
def measure(stage):
    started = monotonic()
    try:
        yield
    finally:
        print(f"{stage}: {monotonic() - started:.2f} s", flush=True)


def timed(stage, args, *, timeout=30, **kwargs):
    with measure(stage):
        try:
            return run(args, timeout=timeout, **kwargs)
        except subprocess.TimeoutExpired as error:
            raise RuntimeError(f"{stage} exceeded its {timeout}s limit") from error


def git(checkout, *args):
    return run(["git", "--no-replace-objects", "-C", checkout, *args], capture_output=True).stdout


def checksum(path):
    with path.open("rb") as source:
        return file_digest(source, "sha256").hexdigest()


def check_checkout(checkout, expected):
    if git(checkout, "rev-parse", "HEAD").decode().strip() != expected:
        raise ValueError("Unexpected protected proof checkout")
    if git(checkout, "status", "--porcelain=v1", "--untracked-files=all", "--ignored=matching"):
        raise ValueError("Protected proof requires a clean checkout")
    git(checkout, "merge-base", "--is-ancestor", SOURCE, expected)
    if git(checkout, "ls-tree", expected, "--", ".npmrc", "node_modules"):
        raise ValueError("Published toolchain does not cover tracked npm settings or installed modules")
    args = ["diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--name-only", "-z"]
    if git(checkout, *args, SOURCE, expected, "--", *INPUTS):
        raise ValueError("Protected proof inputs differ from the published toolchain source")
    fingerprint = sha256()
    for path in INPUTS:
        fingerprint.update(f"{checksum(checkout / path)}  {path}\n".encode())
    if fingerprint.hexdigest() != LOCK:
        raise ValueError("Toolchain inputs differ from the pinned lock fingerprint")


def check_push(checkout, before, expected):
    check_checkout(checkout, expected)
    if not re.fullmatch(r"[0-9a-f]{40}", before):
        raise ValueError("Invalid protected push base")
    git(checkout, "merge-base", "--is-ancestor", before, expected)
    if not git(checkout, "diff", "--no-ext-diff", "--no-textconv", "--name-only", "-z", before, expected,
               "--", PROOF_WORKFLOW):
        raise ValueError("This push did not change the proof workflow")


def verify_attestation(token):
    if not token:
        raise ValueError("A read-only GitHub token is required to verify the toolchain attestation")
    timed("Attestation", ["gh", "attestation", "verify", f"oci://{IMAGE}", "--repo", REPOSITORY,
          "--bundle-from-oci", "--signer-workflow", f"{REPOSITORY}/.github/workflows/ci-toolchain.yml",
          "--source-ref", "refs/heads/main", "--source-digest", SOURCE, "--deny-self-hosted-runners"],
          timeout=60, env={**os.environ, "GH_TOKEN": token})


def validate_image(config_digest, media_type):
    inspect = timed("Image inspection", ["docker", "image", "inspect", IMAGE], capture_output=True).stdout
    image, = json.loads(inspect)
    ids = {config_digest}
    # Docker's containerd image store can identify the same image by its manifest digest.
    if (descriptor := image.get("Descriptor")) is not None:
        if descriptor["digest"] != DIGEST or descriptor["mediaType"] != media_type:
            raise ValueError("Pulled image descriptor does not match the verified manifest")
        ids.add(DIGEST)
    if (f"{image['Os']}/{image['Architecture']}" != PLATFORM or image["Id"] not in ids
            or IMAGE not in image["RepoDigests"] or image["Config"]["Labels"]["ci.toolchain.lock"] != LOCK):
        raise ValueError("Pulled image does not match the verified platform, manifest and lock")


def pull_image(config_digest, media_type):
    existing = run(["docker", "image", "ls", "--no-trunc", "--digests", "--format", "{{.Digest}}"],
                   text=True, capture_output=True).stdout.splitlines()
    if DIGEST in existing:
        raise ValueError("Exact image is already present on the cold proof runner")
    timed("Cold image pull", ["docker", "pull", "--platform", PLATFORM, IMAGE], timeout=300)
    validate_image(config_digest, media_type)


def install_tools(checkout, temp):
    # Copy from a stopped container and recreate the venv at its new path on Ubuntu.
    container = temp.name
    created = False
    with TemporaryDirectory(prefix=".toolchain-copy-", dir=checkout) as staging:
        try:
            timed("Create stopped container", ["docker", "create", "--name", container, "--pull=never", "--platform",
                  PLATFORM, "--network", "none", IMAGE, "/bin/false"], capture_output=True)
            created = True
            timed("Copy Python runtime", ["docker", "cp", f"{container}:/opt/ci/python", temp])
            node = temp / "node"
            node.mkdir()
            timed("Copy Node runtime", ["docker", "cp", f"{container}:/opt/ci/node/bin", node])
            pins = json.loads((checkout / "requirements/ci-runtimes.json").read_bytes())
            with measure("Verify extracted runtimes"):
                for tool in ("python", "node"):
                    for path, digest in pins[tool]["files"].items():
                        if checksum(temp / tool / path) != digest:
                            raise ValueError(f"Extracted {tool} runtime differs from its hash lock")
            venv = temp / "venv"
            timed("Create host venv", [temp / "python/bin/python3", "-I", "-m", "venv", "--without-pip", venv], cwd=temp)
            lib = "lib/python" + pins["python"]["version"].rsplit(".", 1)[0]
            timed("Copy Python packages", ["docker", "cp", f"{container}:/opt/ci/venv/{lib}/site-packages/.",
                  venv / lib / "site-packages"])
            timed("Copy Ruff", ["docker", "cp", f"{container}:/opt/ci/venv/bin/ruff", venv / "bin"])
            timed("Copy Node packages", ["docker", "cp", f"{container}:/opt/ci/node_modules", staging])
        finally:
            # A timed-out create can reach the daemon before the client receives its reply.
            if created or timed("Find stopped container", ["docker", "container", "ls", "--all", "--quiet", "--filter",
                                f"name=^/{container}$"], capture_output=True).stdout.strip():
                timed("Remove stopped container", ["docker", "rm", container], capture_output=True)
        (Path(staging) / "node_modules").rename(checkout / "node_modules")
    return venv / "bin", node / "bin"


def prepare(checkout, expected, token, temp):
    check_checkout(checkout, expected)
    with measure("Registry manifest probe"):
        manifest = image_manifest(REPOSITORY, DIGEST)
    if manifest is None:
        print("Confirmed missing toolchain manifest. Verified measurement is unavailable.")
        return ()
    verify_attestation(token)
    pull_image(*manifest)
    destination = Path(mkdtemp(prefix="static-toolchain-", dir=temp))
    try:
        return install_tools(checkout, destination)
    except BaseException:
        shutil.rmtree(destination)
        raise


if __name__ == "__main__":
    workspace = Path(os.environ["GITHUB_WORKSPACE"])
    if sys.argv[1:] == ["check-push"]:
        check_push(workspace, os.environ["PUSH_BEFORE"], os.environ["GITHUB_SHA"])
    elif sys.argv[1:] == ["prepare"]:
        paths = prepare(workspace, os.environ["GITHUB_SHA"], os.environ.pop("GH_TOKEN"), Path(os.environ["RUNNER_TEMP"]))
        if paths:
            with open(os.environ["GITHUB_PATH"], "a", encoding="utf-8") as output:
                output.writelines(f"{path}\n" for path in paths)
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                output.write("available=true\n")
    else:
        raise SystemExit("Expected check-push or prepare")
