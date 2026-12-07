#!/usr/bin/env bash
set -euo pipefail

target=${1-browser}
if (( $# > 1 )) || [[ "$target" != browser && "$target" != core ]]; then
    printf 'Usage: %s [browser|core]\n' "$0" >&2
    exit 2
fi

image_tag=ci-toolchain:verified
target_args=()
if [[ "$target" == core ]]; then
    image_tag=ci-toolchain-core:verified
    target_args=(--target core)
fi

recipe=infra/ci-toolchain.Dockerfile
manifest=requirements/ci-toolchain.lock.json
base=$(jq -er '.base' "$manifest")
[[ "$base" =~ ^python:[a-z0-9.-]+@sha256:[0-9a-f]{64}$ ]]
[[ "$(jq -er '.schema' "$manifest")" == 1 ]]
[[ "$(sha256sum "$recipe" | cut -d' ' -f1)" == "$(jq -er '.recipe_sha256' "$manifest")" ]]

locks=(ci-runtimes.json build.lock test.lock postgres.lock runtime.lock policy.lock hosted-lint.lock ci-toolchain.lock.json)
context_files=(package.json package-lock.json .github/scripts/hosted_ci.py .github/scripts/ci_toolchain_inputs.py)
build_files=(.github/scripts/ci_toolchain.sh .github/workflows/ci-toolchain.yml .github/ci-toolchain-trivy-ignore.yaml)
context=$(mktemp -d "$RUNNER_TEMP/ci-toolchain.XXXXXX")
trap 'rm -rf -- "$context"' EXIT
mkdir "$context/requirements"
cp "${context_files[@]}" "$context/"
for lock in "${locks[@]}"; do cp "requirements/$lock" "$context/requirements/"; done
lock_digest=$(sha256sum -- "$recipe" "${build_files[@]}" "${context_files[@]}" "${locks[@]/#/requirements/}" | sha256sum | cut -d' ' -f1)

docker buildx build --load --platform linux/amd64 --provenance=false --file "$recipe" \
    --build-arg "BASE_IMAGE=$base" --label "org.opencontainers.image.source=$GITHUB_SERVER_URL/$GITHUB_REPOSITORY" \
    --label "ci.toolchain.lock=$lock_digest" "${target_args[@]}" --tag "$image_tag" "$context"

if [[ "$target" == core ]]; then
    docker run --rm --network none "$image_tag" sh -eu -c '
        test -z "$(command -v npm || true)"
        test ! -e /opt/ci/chromium
        test -z "${PLAYWRIGHT_BROWSERS_PATH:-}"
        python -I -c "import pytest, yaml; from setuptools.config.pyprojecttoml import read_configuration; from importlib.util import find_spec; assert find_spec(\"pip\") is None"
        /opt/ci/python/bin/python3 -I -c "from importlib.util import find_spec; assert find_spec(\"pip\") is None and find_spec(\"setuptools\") is None"
        ruff --version
        git --version
    '
else
    docker run --rm --network none "$image_tag" sh -eu -c '
        test -z "$(command -v npm || true)"
        python -I -c "import pytest; from importlib.util import find_spec; assert find_spec(\"pip\") is None"
    '
fi
docker run --rm --network none "$image_tag" node node_modules/typescript/bin/tsc --version
if [[ "$target" == browser ]]; then
    docker run --rm --network none "$image_tag" python -c '
from playwright.sync_api import sync_playwright
with sync_playwright() as driver:
    browser = driver.chromium.launch(channel="chromium", args=["--no-sandbox"])
    assert browser.new_page().evaluate("1 + 1") == 2
    browser.close()
'
fi

scanner_url=$(jq -er '.scanner.url | strings' "$manifest")
scanner_sha=$(jq -er '.scanner.sha256 | strings' "$manifest")
[[ "$scanner_sha" =~ ^[a-f0-9]{64}$ ]]
curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
    --connect-timeout 10 --max-time 90 --output "$context/scanner.tar.gz" "$scanner_url"
printf '%s  %s\n' "$scanner_sha" "$context/scanner.tar.gz" | sha256sum --check --strict
tar -xzf "$context/scanner.tar.gz" -C "$context" trivy

image_tag=${image_tag:-ci-toolchain:verified}
image_id=$(docker image inspect --format '{{.Id}}' "$image_tag")
[[ "$image_id" =~ ^sha256:[a-f0-9]{64}$ ]]
"$context/trivy" image --image-src docker --scanners vuln --severity HIGH,CRITICAL --ignore-unfixed \
    --ignorefile .github/ci-toolchain-trivy-ignore.yaml --exit-code 1 --timeout 3m "$image_tag"
test "$image_id" = "$(docker image inspect --format '{{.Id}}' "$image_tag")"
printf 'lock_digest=%s\nimage_id=%s\n' "$lock_digest" "$image_id" >> "$GITHUB_OUTPUT"
