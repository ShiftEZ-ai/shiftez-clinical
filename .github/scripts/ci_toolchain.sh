#!/usr/bin/env bash
set -euo pipefail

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
    --label "ci.toolchain.lock=$lock_digest" --tag ci-toolchain:verified "$context"

docker run --rm --network none ci-toolchain:verified sh -eu -c '
    test -z "$(command -v npm || true)"
    python -I -c "import pytest; from importlib.util import find_spec; assert find_spec(\"pip\") is None"
'
docker run --rm --network none ci-toolchain:verified node node_modules/typescript/bin/tsc --version
docker run --rm --network none ci-toolchain:verified python -c '
from playwright.sync_api import sync_playwright
with sync_playwright() as driver:
    browser = driver.chromium.launch(channel="chromium", args=["--no-sandbox"])
    assert browser.new_page().evaluate("1 + 1") == 2
    browser.close()
'

scanner_url=$(jq -er '.scanner.url | strings' "$manifest")
scanner_sha=$(jq -er '.scanner.sha256 | strings' "$manifest")
[[ "$scanner_sha" =~ ^[a-f0-9]{64}$ ]]
curl --fail --silent --show-error --location --proto '=https' --proto-redir '=https' \
    --connect-timeout 10 --max-time 90 --output "$context/scanner.tar.gz" "$scanner_url"
printf '%s  %s\n' "$scanner_sha" "$context/scanner.tar.gz" | sha256sum --check --strict
tar -xzf "$context/scanner.tar.gz" -C "$context" trivy

image_id=$(docker image inspect --format '{{.Id}}' ci-toolchain:verified)
[[ "$image_id" =~ ^sha256:[a-f0-9]{64}$ ]]
"$context/trivy" image --image-src docker --scanners vuln --severity HIGH,CRITICAL --ignore-unfixed \
    --ignorefile .github/ci-toolchain-trivy-ignore.yaml --exit-code 1 --timeout 3m ci-toolchain:verified
test "$image_id" = "$(docker image inspect --format '{{.Id}}' ci-toolchain:verified)"
printf 'lock_digest=%s\nimage_id=%s\n' "$lock_digest" "$image_id" >> "$GITHUB_OUTPUT"
