"""Check whether an immutable CI toolchain manifest exists in the public registry."""

from hashlib import sha256
import json
import re
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener


REGISTRY = "ghcr.io"
MANIFEST_TYPES = (
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)
# Negotiate index responses so an unsupported media type cannot look like absence.
ACCEPTED_TYPES = (*MANIFEST_TYPES, "application/vnd.oci.image.index.v1+json",
                  "application/vnd.docker.distribution.manifest.list.v2+json")
SHA256 = re.compile(r"sha256:[a-f0-9]{64}")
MAX_RESPONSE_BYTES = 1024 * 1024


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        return None


def json_object(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate registry response field")
    return result


def read_response(response):
    data = response.read(MAX_RESPONSE_BYTES + 1)
    if len(data) > MAX_RESPONSE_BYTES:
        raise ValueError("Registry response is too large")
    lengths = response.headers.get_all("Content-Length", [])
    if lengths and lengths != [str(len(data))]:
        raise ValueError("Registry response has an unexpected length")
    return data


def image_manifest(repository, digest):
    """Return the pinned manifest's config digest and media type, or None for a confirmed absence."""
    repository = repository.lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*", repository):
        raise ValueError("Expected a GitHub owner and repository")
    if not SHA256.fullmatch(digest):
        raise ValueError("Expected an immutable SHA-256 image digest")

    package = repository + "-public"
    registry = f"https://{REGISTRY}"
    query = urlencode({"service": REGISTRY, "scope": f"repository:{package}:pull"})
    opener = build_opener(NoRedirects())
    with opener.open(f"{registry}/token?{query}", timeout=10) as response:
        if response.status != 200 or response.headers.get_content_type() != "application/json":
            raise ValueError("Unexpected registry token response")
        token = json.loads(read_response(response), object_pairs_hook=json_object)["token"]
    if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~+/=-]+", token):
        raise ValueError("Invalid registry pull token")

    request = Request(f"{registry}/v2/{package}/manifests/{digest}", headers={
        "Accept": ", ".join(ACCEPTED_TYPES),
        "Authorization": f"Bearer {token}",
    })
    try:
        response = opener.open(request, timeout=10)
    except HTTPError as error:
        with error:
            if error.code == 404 and error.headers.get_content_type() == "application/json":
                body = json.loads(read_response(error), object_pairs_hook=json_object)
                errors = body.get("errors") if isinstance(body, dict) else None
                if errors == [{"code": "MANIFEST_UNKNOWN", "message": "manifest unknown"}]:
                    return None
        raise

    with response:
        media_type = response.headers.get_content_type()
        if (response.status != 200 or media_type not in MANIFEST_TYPES
                or response.headers.get_all("Docker-Content-Digest") != [digest]):
            raise ValueError("Unexpected registry manifest response")
        data = read_response(response)
    if "sha256:" + sha256(data).hexdigest() != digest:
        raise ValueError("Registry manifest differs from the pinned digest")
    manifest = json.loads(data, object_pairs_hook=json_object)
    config = manifest["config"]
    config_type = {
        MANIFEST_TYPES[0]: "application/vnd.oci.image.config.v1+json",
        MANIFEST_TYPES[1]: "application/vnd.docker.container.image.v1+json",
    }[media_type]
    if (manifest.get("schemaVersion") != 2 or manifest.get("mediaType") != media_type
            or config.get("mediaType") != config_type or not SHA256.fullmatch(config["digest"])):
        raise ValueError("Invalid registry image manifest")
    return config["digest"], media_type
