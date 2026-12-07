"""Measure the same protected Static checks on each toolchain proof runner."""

import json
import os
from pathlib import Path
import subprocess
import sys
from time import monotonic

import yaml


def check(stage, script, env, *, expected=0):
    start = monotonic()
    result = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", script], env=env)
    print(f"{stage}: {monotonic() - start:.2f} s, exit {result.returncode}", flush=True)
    if result.returncode != expected:
        raise SystemExit(f"{stage}: expected exit {expected}, got {result.returncode}")


def main(setup):
    if setup not in {"normal", "verified"}:
        raise ValueError("Expected the normal or verified setup")
    env = {key: os.environ[key] for key in ("PATH", "HOME", "LANG", "RUNNER_TEMP") if key in os.environ}
    env["AFFECTED_UNIT_FILES"] = ""
    result = subprocess.run(["git", "rev-parse", "HEAD"], check=True, capture_output=True, text=True, env=env)
    if result.stdout.strip() != os.environ["GITHUB_SHA"]:
        raise ValueError("Unexpected protected proof checkout before checks")
    workflow = yaml.load(Path(".github/workflows/ci.yml").read_text(encoding="utf-8"), Loader=yaml.BaseLoader)
    scripts = {step.get("name"): step["run"] for step in workflow["jobs"]["static"]["steps"] if "run" in step}
    typecheck = scripts["Typecheck"]
    if setup == "verified":
        if typecheck != "npm run typecheck":
            raise ValueError("Static checks changed the entry point for TypeScript")
        # The published image has Node without npm. Run the same locked package script through its shell.
        typecheck = json.loads(Path("package.json").read_bytes())["scripts"]["typecheck"]

    check("Lint", scripts["Lint"], env)
    check("Typecheck", typecheck, env)
    check("Generated contracts", scripts["Generated contracts"], env)
    check("Require exactly one migration head", scripts["Require exactly one migration head"], env)
    generated = Path("apps/web/src/generated.ts")
    original = generated.read_bytes()
    try:
        generated.write_bytes(original + b"\nconst toolchainProofSynthetic: string = 123;\n")
        check("Typecheck with planted type error", typecheck, env, expected=2)
        check("Generated contracts with planted drift", scripts["Generated contracts"], env, expected=1)
        check("Regenerate contracts for the author", scripts["Regenerate contracts for the author"], env)
        check("Check recovered contracts", scripts["Generated contracts"], env)
        check("Compare recovered artifacts", "git diff --exit-code -- apps/web/src/generated.ts packages/contracts/public-schemas.json", env)
    finally:
        generated.write_bytes(original)
    check("Pipeline tests under the merge-group event", scripts["Pipeline tests under the merge-group event"], env)


if __name__ == "__main__":
    main(sys.argv[1])
