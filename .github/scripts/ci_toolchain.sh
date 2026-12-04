#!/usr/bin/env bash
set -euo pipefail

recipe=infra/ci-toolchain.Dockerfile
manifest=requirements/ci-toolchain.lock.json
base=$(jq -er '.base' "$manifest")
[[ "$base" =~ ^python:[a-z0-9.-]+@sha256:[0-9a-f]{64}$ ]]
[[ "$(jq -er '.schema' "$manifest")" == 1 ]]
[[ "$(sha256sum "$recipe" | cut -d' ' -f1)" == "$(jq -er '.recipe_sha256' "$manifest")" ]]

locks=(ci-runtimes.json build.lock test.lock postgres.lock runtime.lock policy.lock hosted-lint.lock ci-toolchain.lock.json)
context_files=(package.json package-lock.json .github/scripts/hosted_ci.py)
build_files=(.github/scripts/ci_toolchain.sh .github/workflows/ci-toolchain.yml)
context=$(mktemp -d "$RUNNER_TEMP/ci-toolchain.XXXXXX")
trap 'rm -rf -- "$context"' EXIT
mkdir "$context/requirements"
cp "${context_files[@]}" "$context/"
for lock in "${locks[@]}"; do cp "requirements/$lock" "$context/requirements/"; done
lock_digest=$(sha256sum -- "$recipe" "${build_files[@]}" "${context_files[@]}" "${locks[@]/#/requirements/}" | sha256sum | cut -d' ' -f1)

docker buildx build --load --platform linux/amd64 --provenance=false --file "$recipe" \
    --build-arg "BASE_IMAGE=$base" --label "org.opencontainers.image.source=$GITHUB_SERVER_URL/$GITHUB_REPOSITORY" \
    --label "ci.toolchain.lock=$lock_digest" --tag ci-toolchain:verified "$context"

docker run --rm --network none ci-toolchain:verified python -m pip check
docker run --rm --network none ci-toolchain:verified node node_modules/typescript/bin/tsc --version
docker run --rm --network none ci-toolchain:verified python -c '
from playwright.sync_api import sync_playwright
with sync_playwright() as driver:
    browser = driver.chromium.launch(channel="chromium", args=["--no-sandbox"])
    assert browser.new_page().evaluate("1 + 1") == 2
    browser.close()
'
printf 'lock_digest=%s\n' "$lock_digest" >> "$GITHUB_OUTPUT"
