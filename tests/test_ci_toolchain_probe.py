from email.message import Message
from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
from io import BytesIO
import json
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

import pytest


SPEC = spec_from_file_location("ci_toolchain_probe", Path(__file__).resolve().parents[1]
                               / ".github/scripts/ci_toolchain_probe.py")
probe = module_from_spec(SPEC)
SPEC.loader.exec_module(probe)
REPOSITORY = "Example/Tools"
CONFIG = "sha256:" + "a" * 64
MANIFEST = json.dumps({"schemaVersion": 2, "mediaType": probe.MANIFEST_TYPES[0],
                       "config": {"mediaType": "application/vnd.oci.image.config.v1+json", "digest": CONFIG}}).encode()
DIGEST = "sha256:" + sha256(MANIFEST).hexdigest()
ABSENT = b'{"errors":[{"code":"MANIFEST_UNKNOWN","message":"manifest unknown"}]}'


def headers(content_type="application/json", **fields):
    result = Message()
    result["Content-Type"] = content_type
    for key, value in fields.items():
        result[key] = value
    return result


def response(body, response_headers=None):
    stream = BytesIO(body)
    stream.status = 200
    stream.headers = response_headers or headers()
    return stream


def manifest_response(body=MANIFEST):
    return response(body, headers(probe.MANIFEST_TYPES[0], **{"Docker-Content-Digest": DIGEST}))


def http_error(code, body=ABSENT, response_headers=None):
    return HTTPError("https://ghcr.io/", code, "registry error", response_headers or headers(), BytesIO(body))


@pytest.fixture
def registry(monkeypatch):
    class Registry:
        replies = []
        requests = []

        def open(self, request, *, timeout):
            self.requests.append(request)
            assert timeout > 0
            reply = self.replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply

    registry = Registry()

    def opener(redirects):
        assert isinstance(redirects, probe.NoRedirects)
        assert redirects.redirect_request(None, None, 302, "", {}, "https://example.test/") is None
        return registry

    monkeypatch.setattr(probe, "build_opener", opener)
    return registry


def test_probe_requests_anonymous_pull_and_exact_digest(registry):
    registry.replies = [response(b'{"token":"synthetic-token"}'), manifest_response()]

    assert probe.image_manifest(REPOSITORY, DIGEST) == (CONFIG, probe.MANIFEST_TYPES[0])
    token_url, manifest = registry.requests
    token_request = urlsplit(token_url)
    assert (token_request.scheme, token_request.netloc, token_request.path) == ("https", "ghcr.io", "/token")
    assert parse_qs(token_request.query) == {"service": ["ghcr.io"], "scope": ["repository:example/tools-public:pull"]}
    assert manifest.full_url == f"https://ghcr.io/v2/example/tools-public/manifests/{DIGEST}"
    assert manifest.get_header("Authorization") == "Bearer synthetic-token"
    assert "application/vnd.oci.image.index.v1+json" in manifest.get_header("Accept")
    assert "application/vnd.docker.distribution.manifest.list.v2+json" in manifest.get_header("Accept")


def test_probe_only_confirms_absence_at_the_authenticated_manifest_endpoint(registry):
    registry.replies = [response(b'{"token":"synthetic-token"}'), http_error(404)]

    assert probe.image_manifest(REPOSITORY, DIGEST) is None


@pytest.mark.parametrize("reply", [
    lambda: http_error(302),
    lambda: http_error(401),
    lambda: http_error(403),
    lambda: http_error(404, b'{"errors":[{"code":"NAME_UNKNOWN"}]}'),
    lambda: http_error(404, b'{"errors":[{"code":"MANIFEST_UNKNOWN","message":"unsupported archive"}]}'),
    lambda: http_error(404, ABSENT.replace(b'[{', b'[{"code":"DENIED"},{')),
    lambda: http_error(404, ABSENT.replace(b'{"errors"', b'{"errors":[],"errors"')),
    lambda: http_error(404, b"not JSON"),
    lambda: http_error(404, response_headers=headers("text/html")),
    lambda: http_error(404, response_headers=headers(**{"Content-Length": str(len(ABSENT) + 1)})),
    lambda: http_error(429),
    lambda: http_error(503),
    lambda: URLError("transport error"),
    lambda: TimeoutError("timed out"),
    lambda: manifest_response(b"different bytes"),
    lambda: response(MANIFEST, headers(probe.MANIFEST_TYPES[0])),
    lambda: response(MANIFEST, headers(probe.ACCEPTED_TYPES[2], **{"Docker-Content-Digest": DIGEST})),
    lambda: response(MANIFEST, headers(probe.MANIFEST_TYPES[1], **{"Docker-Content-Digest": DIGEST})),
])
def test_probe_refuses_ambiguous_or_invalid_manifest_responses(registry, reply):
    registry.replies = [response(b'{"token":"synthetic-token"}'), reply()]

    with pytest.raises((HTTPError, URLError, TimeoutError, ValueError)):
        probe.image_manifest(REPOSITORY, DIGEST)


@pytest.mark.parametrize("reply, error", [
    (lambda: http_error(404), HTTPError),
    (lambda: response(b'{"token":"synthetic token"}'), ValueError),
    (lambda: response(b"not JSON"), ValueError),
])
def test_probe_refuses_token_errors_before_fetching_the_manifest(registry, reply, error):
    registry.replies = [reply()]

    with pytest.raises(error):
        probe.image_manifest(REPOSITORY, DIGEST)
    assert len(registry.requests) == 1


def test_probe_refuses_non_image_config_even_with_a_valid_manifest_digest(registry):
    body = MANIFEST.replace(b"application/vnd.oci.image.config.v1+json", b"application/example")
    digest = "sha256:" + sha256(body).hexdigest()
    registry.replies = [response(b'{"token":"synthetic-token"}'),
                        response(body, headers(probe.MANIFEST_TYPES[0], **{"Docker-Content-Digest": digest}))]

    with pytest.raises(ValueError, match="Invalid registry image manifest"):
        probe.image_manifest(REPOSITORY, digest)


@pytest.mark.parametrize("repository, digest", [("../tools", DIGEST), (REPOSITORY, "latest")])
def test_probe_refuses_unpinned_or_invalid_input(registry, repository, digest):
    with pytest.raises(ValueError):
        probe.image_manifest(repository, digest)
    assert registry.requests == []
