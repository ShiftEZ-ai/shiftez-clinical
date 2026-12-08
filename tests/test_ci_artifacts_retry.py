import errno
from email.message import Message
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import sys
from unittest.mock import Mock
from urllib.error import HTTPError
from urllib.response import addinfourl
from zipfile import ZipFile

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".github/scripts"))
import ci_artifacts
from cut_root_measurements import unpack


ACTIONS_URL = "https://api.github.com/repos/example/project/actions/"
LIST_URL = ACTIONS_URL + "runs/10/artifacts?per_page=100"
ARCHIVE_URL = ACTIONS_URL + "artifacts/1/zip"
ARTIFACT_NAME = "ci-plan-1"


def response(url, body, length=None):
    headers = Message()
    if length is not None:
        headers["Content-Length"] = str(length)
    return addinfourl(BytesIO(body), headers, url, 200)


class Clock:
    elapsed = 0

    def now(self):
        return self.elapsed

    def advance(self, seconds):
        self.elapsed += seconds


@pytest.fixture
def transfer(monkeypatch, tmp_path):
    clock = Clock()
    pause = Mock(side_effect=clock.advance)
    monkeypatch.setattr(ci_artifacts, "monotonic", clock.now)
    monkeypatch.setattr(ci_artifacts, "sleep", pause)
    monkeypatch.setenv("GH_TOKEN", "synthetic-token")
    monkeypatch.delenv("GITHUB_API_URL", raising=False)

    body = BytesIO()
    with ZipFile(body, "w") as archive:
        archive.writestr("plan.json", b"{}")
    archive_bytes = body.getvalue()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    target = tmp_path / ARTIFACT_NAME

    def download(archive_attempts, *, size=len(archive_bytes), listing_errors=()):
        listing = json.dumps({"artifacts": [{
            "id": 1, "name": ARTIFACT_NAME, "expired": False, "size_in_bytes": size,
            "digest": "sha256:" + sha256(archive_bytes).hexdigest(),
        }]}).encode()
        list_attempts = Mock(side_effect=[*listing_errors, response(LIST_URL, listing)])

        def open_request(req, *, timeout):
            if req.full_url == LIST_URL:
                return list_attempts(req, timeout=timeout)
            assert req.full_url == ARCHIVE_URL
            return archive_attempts(req, timeout=timeout)

        monkeypatch.setattr(ci_artifacts.request, "build_opener", lambda handler: Mock(open=open_request))
        names = ci_artifacts.download("example/project", "10", {ARTIFACT_NAME: target}, None,
                                      "1", scratch, unpack)
        assert names == [ARTIFACT_NAME]
        assert (target / "plan.json").read_bytes() == b"{}"
        return list_attempts

    return download, archive_bytes, target, clock, pause


@pytest.mark.parametrize("header", ["absent", "matching-short", "claims-full-size"])
def test_truncated_archive_retries_with_remaining_budget(transfer, header):
    download, body, _, clock, pause = transfer
    short = body[:8]
    length = {"absent": None, "matching-short": len(short), "claims-full-size": len(body)}[header]

    def fetch(req, *, timeout):
        if archive_attempts.call_count == 1:
            clock.advance(10)
            return response(ARCHIVE_URL, short, length)
        return response(ARCHIVE_URL, body, len(body))

    archive_attempts = Mock(side_effect=fetch)
    download(archive_attempts)

    assert [call.kwargs["timeout"] for call in archive_attempts.call_args_list] == [60, 49.75]
    assert [call.args[0].deadline for call in archive_attempts.call_args_list] == [60, 60]
    pause.assert_called_once_with(0.25)


def test_truncation_exhausts_size_based_deadline(transfer, capsys):
    download, _, target, clock, pause = transfer
    size = 211_079_956
    partial = b"short"

    def fetch(req, *, timeout):
        if archive_attempts.call_count == 1:
            clock.advance(50)
            return response(ARCHIVE_URL, partial)
        slow = response(ARCHIVE_URL, partial)
        read = slow.read1

        def read_until_deadline(count):
            block = read(count)
            if not block:
                clock.advance(55.75)
            return block

        slow.read1 = read_until_deadline
        return slow

    archive_attempts = Mock(side_effect=fetch)
    with pytest.raises(SystemExit, match=r"^Run artifact 1 download timed out after 106s$"):
        download(archive_attempts, size=size)

    assert [call.kwargs["timeout"] for call in archive_attempts.call_args_list] == [106, 55.75]
    assert [call.args[0].deadline for call in archive_attempts.call_args_list] == [106, 106]
    pause.assert_called_once_with(0.25)
    assert capsys.readouterr().out == f"{ARTIFACT_NAME} download: 5 of {size} bytes in 106.00s (limit 106s)\n"
    assert not target.exists()


def test_truncation_exhausts_attempts(transfer):
    download, body, target, _, pause = transfer
    archive_attempts = Mock(side_effect=[response(ARCHIVE_URL, b"short") for _ in range(3)])

    with pytest.raises(SystemExit, match=rf"^Run artifact 1 download incomplete \(5 of {len(body)} bytes\)$"):
        download(archive_attempts)

    assert archive_attempts.call_count == 3
    assert [call.args[0] for call in pause.call_args_list] == [0.25, 0.5]
    assert not target.exists()


def test_archive_retry_delay_must_fit_the_budget(transfer):
    download, _, target, clock, pause = transfer
    headers = Message()
    headers["Retry-After"] = "5"

    def fetch(req, *, timeout):
        clock.advance(57)
        raise HTTPError(ARCHIVE_URL, 502, "", headers, None)

    archive_attempts = Mock(side_effect=fetch)
    with pytest.raises(SystemExit, match=r"HTTP 502\); retry would exceed the 60s download budget$"):
        download(archive_attempts)

    archive_attempts.assert_called_once()
    pause.assert_not_called()
    assert not target.exists()


def test_listing_timeout_and_gateway_errors_still_retry(transfer):
    download, body, _, _, pause = transfer
    archive_attempts = Mock(side_effect=[HTTPError(ARCHIVE_URL, 502, "", None, None),
                                         response(ARCHIVE_URL, body)])
    listing = download(archive_attempts, listing_errors=[TimeoutError(), HTTPError(LIST_URL, 502, "", None, None)])

    assert [call.kwargs["timeout"] for call in listing.call_args_list] == [30, 30, 30]
    assert [call.kwargs["timeout"] for call in archive_attempts.call_args_list] == [60, 59.75]
    assert [call.args[0] for call in pause.call_args_list] == [0.25, 0.5, 0.25]


def test_artifact_moves_across_container_mounts(transfer, monkeypatch):
    download, body, target, _, _ = transfer
    attempts = []

    def cross_device(source, destination):
        attempts.append((Path(source).name, Path(destination)))
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    monkeypatch.setattr(os, "rename", cross_device)
    download(Mock(return_value=response(ARCHIVE_URL, body, len(body))))

    assert attempts == [("1", target)]
    assert sorted(path.name for path in target.iterdir()) == ["plan.json"]
    assert not (target.parent / "scratch" / "1").exists()


def test_artifact_move_refuses_a_destination_that_appeared(transfer, monkeypatch):
    download, body, target, _, _ = transfer
    checked = type(target).exists
    seen = []

    def appears_after_check(path):
        if path != target:
            return checked(path)
        seen.append(path)
        return len(seen) > 1

    monkeypatch.setattr(type(target), "exists", appears_after_check)
    with pytest.raises(SystemExit, match="^Empty run artifact or unsafe extraction destination$"):
        download(Mock(return_value=response(ARCHIVE_URL, body, len(body))))

    assert len(seen) == 2
    assert not os.path.lexists(target)
    assert (target.parent / "scratch" / "1" / "plan.json").is_file()
