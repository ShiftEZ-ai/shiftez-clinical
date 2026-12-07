"""Check the job container image and hosted runner admission policy."""
from pathlib import Path
import sys

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/scripts"))
from workflow_privacy import HOSTED_STEP, check

IMAGE_REPOSITORY = "ghcr.io/shiftez-ai/shiftez-clinical-public"
DIGEST = "0123456789abcdef" * 4
IMAGE = f"{IMAGE_REPOSITORY}@sha256:{DIGEST}"


@pytest.fixture
def job():
    return {"runs-on": "ubuntu-24.04", "steps": [HOSTED_STEP]}


def check_job(job):
    return check(yaml.safe_dump({"jobs": {"guard": job}}))["jobs"]["guard"]


@pytest.mark.parametrize("container", [IMAGE, {"image": IMAGE}], ids=["string", "mapping"])
def test_accepts_digest_pinned_container_image(job, container):
    job["container"] = container
    assert check_job(job)["container"] == container


@pytest.mark.parametrize("image", [
    pytest.param(f"{IMAGE_REPOSITORY}:latest", id="latest-tag"),
    pytest.param(f"{IMAGE_REPOSITORY}:ci-core-example", id="core-tag"),
    pytest.param(IMAGE_REPOSITORY, id="implicit-tag"),
    pytest.param(f"{IMAGE_REPOSITORY}@sha256:{DIGEST[:-1]}", id="short-digest"),
    pytest.param(f"{IMAGE_REPOSITORY}@sha256:{DIGEST.upper()}", id="uppercase-digest"),
    pytest.param(f"registry.example/example/image@sha256:{DIGEST}", id="third-party-registry"),
    pytest.param(f"ghcr.io/example/image@sha256:{DIGEST}", id="other-repository"),
    pytest.param("${{ vars.CI_IMAGE }}", id="expression"),
    pytest.param(f"{IMAGE} ", id="trailing-space"),
])
@pytest.mark.parametrize("as_mapping", [False, True], ids=["string", "mapping"])
def test_rejects_unapproved_container_image(job, image, as_mapping):
    job["container"] = {"image": image} if as_mapping else image
    with pytest.raises(ValueError, match="container.*digest-pinned"):
        check_job(job)


@pytest.mark.parametrize("key", ["options", "credentials", "volumes", "ports", "env"])
def test_rejects_extra_container_keys(job, key):
    job["container"] = {"image": IMAGE, key: ""}
    with pytest.raises(ValueError, match="container.*digest-pinned"):
        check_job(job)


@pytest.mark.parametrize("container", [
    pytest.param([IMAGE], id="list"),
    pytest.param(42, id="number"),
    pytest.param(None, id="null"),
    pytest.param({}, id="missing-image"),
    pytest.param({"image": [IMAGE]}, id="non-string-image"),
])
def test_rejects_malformed_container(job, container):
    job["container"] = container
    with pytest.raises(ValueError, match="container.*digest-pinned"):
        check_job(job)


def test_container_job_still_requires_the_hosted_runner_label(job):
    job["container"] = IMAGE
    del job["runs-on"]
    with pytest.raises(ValueError, match="Runnable job needs reviewed hosted label"):
        check_job(job)


def test_container_job_still_requires_the_hosted_runner_step(job):
    job["container"] = {"image": IMAGE}
    job["steps"] = [{"run": "true"}]
    with pytest.raises(ValueError, match="First step must assert runner.environment"):
        check_job(job)
