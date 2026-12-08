#!/usr/bin/env python3
"""Run browser verification on a hosted runner or a synthetic browser seat."""
import argparse
from contextlib import ExitStack, contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import httpx
import pytest
from playwright.sync_api import sync_playwright

from packages.domain.time import pin_clock
from scripts.dev import BIND_HOST, api_origin, development_processes
from scripts.system_command import LEGACY_PREFIX
from tests.conftest import CHROMIUM_ARGS, Harness, TEST_PASSWORD, disposable_postgres_url, postgres_template
from tests.governance_support import identity
from tests.test_browser import Clocked, _wait_for_live_server
from tests.verify_journeys import JOURNEYS, MAP_PATH, THEMES, WIDTHS, VerificationError, failed_step, render_map, require, run_journey

ACCOUNTS = {"admin": "admin", "coordinator": "coordinator", "approver": "approver", "staff": "staff", "staff_peer": "staff"}
SYNTHETIC_DEPLOYMENTS = {"development", "test", "dev", "stg", "staging"}


def csrf_proof(cookies):
    """Use the same precedence and decoding as the browser transport."""
    try:
        value = cookies.get("__Host-rota_csrf")
        if value is None:
            value = cookies.get("rota_csrf")
        if not value or re.search(r"%(?![0-9a-fA-F]{2})", value):
            return None
        token = unquote(value, errors="strict")
    except (httpx.CookieConflict, UnicodeDecodeError):
        return None
    return token if re.fullmatch(r"[!-~]+", token) else None


class HttpHarness(Harness):
    """Reuse the fixture's command and read helpers over the live API."""

    def __init__(self, origin, credentials, stack, seed=None):
        self.clients = {}
        self.origin, self.credentials, self.stack = origin, credentials, stack
        self.seed = seed

    def client(self, role):
        if role not in self.clients:
            client = self.stack.enter_context(httpx.Client(base_url=self.origin, headers={"Origin": self.origin}, timeout=30,
                                                           trust_env=False))
            username, password = self.credentials[role]
            reply = client.post("/auth/login", json={"username": username, "password": password})
            require(reply.is_success, f"Sign-in for {role} failed (HTTP {reply.status_code})")
            token = csrf_proof(client.cookies)
            require(token is not None, f"Sign-in for {role} did not return a usable CSRF cookie")
            client.headers["X-CSRF-Token"] = token
            self.clients[role] = client
        return self.clients[role]


def synthetic_target(base, stack):
    url = urlsplit(base)
    secure = url.scheme == "https" or (url.scheme == "http" and url.hostname == BIND_HOST)
    require(secure and url.hostname and not (url.username or url.password or url.query or url.fragment)
            and url.path in ("", "/"), "Use an origin with HTTPS or loopback HTTP, without embedded credentials")
    origin = base.rstrip("/")
    config = httpx.get(origin + "/auth/config", timeout=10, trust_env=False)
    require(config.is_success and config.json()["deployment"] in SYNTHETIC_DEPLOYMENTS,
            "Verification requires a non-production deployment")
    credentials = {}
    for account in ACCOUNTS:
        key = "VERIFY_" + account.upper()
        login = os.environ.get(key + "_USERNAME"), os.environ.get(key + "_PASSWORD")
        require(all(login), f"Set {key}_USERNAME and {key}_PASSWORD")
        credentials[account] = login
    harness = HttpHarness(origin, credentials, stack)
    actors = {account: harness.get(account, "/api/me") for account in ACCOUNTS}
    require(all(ACCOUNTS[account] in actor["roles"] and actor["display_name"].strip().endswith("(test)")
                and actor["deployment"] in SYNTHETIC_DEPLOYMENTS for account, actor in actors.items()),
            "Each verification account must have its named role and a synthetic display name")
    require(len({actor["identity_id"] for actor in actors.values()}) == len(actors),
            "Each verification role needs a separate account")
    departments = {actor["department"]["id"] for actor in actors.values()}
    require(len(departments) == 1 and all(actor["department"]["name"].strip().endswith("(test)") for actor in actors.values()),
            "All verification accounts must use the same dedicated synthetic department")
    people = [actors[key]["person_id"] for key in ("staff", "staff_peer")]
    require(all(people) and people[0] != people[1], "Both staff accounts must link to different synthetic people")
    cat = harness.get("coordinator", "/api/catalogues")
    require(all(row["display_name"].strip().endswith("(test)") for row in cat["people"]),
            "Verification requires a synthetic directory")
    require(all(cat[key] for key in ("assignment_types", "services", "locations")),
            "Seed a duty type, clinic and location in the synthetic department")
    harness.seed = {"people": people, "type": cat["assignment_types"][0]["id"],
                    "services": [cat["services"][0]["id"]], "locations": [cat["locations"][0]["id"]]}
    return origin, harness, credentials


@contextmanager
def disposable_target():
    require(os.environ.get("ROTA_ALLOW_TEST_ROLES") == "yes", "Set ROTA_ALLOW_TEST_ROLES=yes for the disposable database")
    require((ROOT / "apps/web/dist/index.html").is_file(), "Build the web client on the hosted runner before verification")
    with postgres_template(disposable_postgres_url()) as (database_url, seed), TemporaryDirectory() as temp, ExitStack() as stack:
        bootstrap = Harness(database_url, seed)
        try:
            identity(bootstrap, "staff_peer", ["staff"], seed["people"][1])
        finally:
            bootstrap.app.state.engine.dispose()
        with socket.socket() as sock:
            sock.bind((BIND_HOST, 0))
            port = sock.getsockname()[1]
        origin = api_origin(port)
        legacy_env = LEGACY_PREFIX.upper()
        env = {**os.environ}
        env.update(ROTA_ENV="test", ROTA_DEPLOYMENT="test", ROTA_ALLOW_TEST_ROLES="yes", DATABASE_URL=database_url,
                   PUBLIC_ORIGIN=origin, ROTA_GENERATION_ENGINE="cp_sat", WEB_CONCURRENCY="1",
                   **{f"{legacy_env}_DATA_KEY": secrets.token_hex(32), f"{legacy_env}_STATUS_DIRECTORY": temp})
        processes = stack.enter_context(development_processes(port, env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        _wait_for_live_server(origin, lambda: all(child.poll() is None for child in processes), Path(temp) / "startup.log")
        harness = HttpHarness(origin, {role: (role, TEST_PASSWORD) for role in ACCOUNTS}, stack, seed)
        yield origin, harness, {}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--journey", choices=("all", *(journey.id for journey in JOURNEYS)), default="all")
    parser.add_argument("--width", type=int, choices=WIDTHS, default=WIDTHS[0])
    parser.add_argument("--theme", choices=THEMES, default=THEMES[0])
    parser.add_argument("--out", type=Path)
    parser.add_argument("--base-url")
    parser.add_argument("--write-map", action="store_true",
                        help=f"Regenerate the JSON feature map at {MAP_PATH.relative_to(ROOT).as_posix()}")
    args = parser.parse_args(argv)
    if args.write_map:
        MAP_PATH.write_text(render_map(), encoding="utf-8", newline="\n")
        return 0
    if args.out is None:
        parser.error("--out is required when running journeys")

    selected = [journey for journey in JOURNEYS if args.journey in ("all", journey.id)]
    report = {"journey": args.journey, "width": args.width, "theme": args.theme, "journeys": []}
    # The browser helpers import the pytest clock. A standalone run follows the live service's real clock.
    pin_clock(datetime.now(timezone.utc))
    try:
        with ExitStack() as stack:
            origin, harness, credentials = (synthetic_target(args.base_url, stack) if args.base_url
                                             else stack.enter_context(disposable_target()))
            playwright = stack.enter_context(sync_playwright())
            executable = os.getenv("CHROMIUM_EXECUTABLE") or None
            raw = playwright.chromium.launch(executable_path=executable, channel=None if executable else "chromium",
                                             headless=True, args=CHROMIUM_ARGS)
            stack.callback(raw.close)
            browser = Clocked(raw)
            for journey in selected:
                steps = run_journey(journey, browser, origin, harness, args.width, args.theme, args.out,
                                    credentials=credentials)
                report["journeys"].append({"id": journey.id, "steps": steps})
    except (VerificationError, pytest.fail.Exception) as exc:
        report["journeys"].append({"id": None, "steps": [failed_step("Set up verification", str(exc))]})
    except Exception as exc:
        report["journeys"].append({"id": None, "steps": [failed_step("Set up verification", type(exc).__name__)]})
    print(json.dumps(report))
    return int(any(step["status"] == "fail" for journey in report["journeys"] for step in journey["steps"]))


if __name__ == "__main__":
    raise SystemExit(main())
