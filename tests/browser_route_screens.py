"""Nightly design captures, selected by explicit path outside the regular shards."""
from dataclasses import dataclass, replace
from functools import cache
import os
import re
import secrets
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import Error, expect

from apps.api.main import create_app
from packages.contracts.schemas import ROLE_NAMES
from .browser_acceptance_support import shot
from .governance_support import identity
from .test_accounts import anonymous, token_of
from .test_browser import (  # noqa: F401 -- browser and live_server are fixtures
    IMPORT_BUNDLE, PAGE_LOAD_MS, browser, expect_loaded, live_server, new_context, sign_in,
)
from .test_browser_accounts import users_file  # noqa: F401
from .test_route_names import SRC, _table
from .test_score_check_gate import setting


pytestmark = [
    pytest.mark.browser,
    pytest.mark.parametrize("h", [pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True),
]
REVIEWER = "route-review"


@dataclass(frozen=True)
class Visit:
    name: str
    address: str
    ready: str = "#main"
    role: str = REVIEWER


@cache
def app_routes():
    # app.ts owns these registries but does not export them from the served module.
    app = (SRC / "app.ts").read_text(encoding="utf-8")
    pages = re.findall(r"(?:^|,)\s*(\w+):\s*\{title:", _table(app, "paths"), re.M)
    programmes = re.search(r"const PROGRAMME_KINDS\s*=\s*\[([^]]+)\]", app)
    subpages = re.search(r"const schedSubPage\s*=.*?=>\s*([^;]+);", app)
    assert pages and programmes and subpages, "Could not read the application route registries"
    programme_tabs = re.findall(r"'([^']+)'", programmes[1])
    schedule_subpages = re.findall(r"parts\[0\]\s*===\s*'([^']+)'", subpages[1])
    assert programme_tabs and schedule_subpages, "Empty application route registry"
    return pages, programme_tabs, schedule_subpages


def discover_routes(page, draft, publication):
    tables = page.evaluate(f"""(async load => {{
        const [routes, config, schedule] = await Promise.all(
            ['routes.js', 'config_kinds.js', 'schedule.js'].map(load));
        return {{
            tabs: Object.fromEntries(Object.entries(routes.PAGE_TABS)
                .map(([key, tabs]) => [key, tabs.map(tab => tab.key)])),
            groups: config.CONFIG_GROUPS.flatMap(([, kinds]) => kinds),
            addresses: Object.fromEntries(Object.keys(config.CONFIG_KINDS)
                .map(kind => [kind, config.addressOf(kind)])),
            views: schedule.SCHED_VIEWS.map(view => view.key),
        }};
    }})({IMPORT_BUNDLE})""")
    pages, programme_tabs, schedule_subpages = app_routes()
    tabs = tables["tabs"]
    assert tabs and set(tabs) <= set(pages) and tables["groups"] and tables["views"]
    address = tables["addresses"]
    tabs.setdefault("configuration", []).extend(address[kind] for kind in tables["groups"])
    tabs.setdefault("programmes", []).extend(address.get(kind, kind) for kind in programme_tabs)
    tabs.setdefault("schedule", []).extend([*tables["views"], *schedule_subpages])
    for root in pages:
        yield Visit(root, "/#" + root)
        for tab in tabs.get(root, ()):
            route = f"{root}/{tab}"
            name = route.replace("/", "-").replace("_", "-")
            if root == "schedule":
                if tab == "issues":
                    route += f"?draft={draft}"
                elif tab in tables["views"]:
                    route += f"?source={publication}"
            # For a department admin the branding editor lives inside Department settings.
            role = "operator" if route == "configuration/name-and-logo" else REVIEWER
            yield Visit(name, "/#" + route, role=role)


def seed_visits(h, users_file):
    h.app.state.engine.dispose()
    h.settings = replace(h.settings, identity_users_file=str(users_file))
    h.app = create_app(h.settings)

    person, reviewer, reset_person = h.seed["people"]
    identity(h, REVIEWER, list(ROLE_NAMES), person=reviewer)
    setting(h, True, role=REVIEWER)
    people = {row["id"]: row["display_name"] for row in h.get("admin", "/api/catalogues")["people"]}
    programme = h.configure("programmes", {"name": "Route review programme", "starts_on": "2026-01-01"})["record"]
    request = h.command("staff", "request.create", {
        "person_id": person, "start": "2026-10-19T08:00:00+03:00", "end": "2026-10-19T17:00:00+03:00",
        "private_reason": "Synthetic request for design review",
    })["record"]
    published = h.shift(h.workspace("Published review rota"))["workspace"]
    publication = h.publish(published)["publication_id"]

    def invite(person_id, username):
        return h.command("admin", "account.invite", {
            "display_name": people[person_id], "email": username + "@example.test",
            "username": username, "roles": ["staff"], "reason": "Synthetic account for design review",
        })

    pending = invite(reviewer, "route-invite")
    accepted = invite(reset_person, "route-reset")
    with anonymous(h) as client:
        reply = client.post(f"/api/account-links/{token_of(accepted)}", json={"password": secrets.token_urlsafe(24)})
        assert reply.status_code == 200, "Could not prepare a managed account for password reset"
    reset = h.command("admin", "account.reset_link", {"reason": "Synthetic reset for design review"}, accepted["record"]["id"])
    draft = h.workspace("Draft review rota", start="2026-10-11", end="2026-10-18")
    draft = h.shift(draft, start="2026-10-11T08:00:00+03:00", end="2026-10-11T12:00:00+03:00")["workspace"]
    h.lifecycle(draft, "validate")
    return draft["id"], publication, [
        Visit("people-person", f"/#people?open={person}", ".person-panel"),
        Visit("programmes-programme", f"/#programmes/programmes?open={programme['id']}", "dialog[open]"),
        Visit("requests-decide", f"/#requests?open={request['id']}", ".request-panel button:text-is('Approve')"),
        Visit("schedule-draft", f"/#schedule/week?edit={draft['id']}", "#schedule-view"),
        Visit("schedule-print", f"/api/reports/{publication}?format=print", ".print-table tbody tr"),
        Visit("invite", urlsplit(pending["one_time_link"]).path, ".login-form form", "guest"),
        Visit("password-reset", urlsplit(reset["one_time_link"]).path, ".login-form form", "guest"),
    ]


def capture(context, origin, visit, filename):
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("console", lambda message: errors.append(message.text) if message.type == "error" else None)
    try:
        response = page.goto(origin + visit.address, wait_until="domcontentloaded")
        assert response is not None and response.ok, f"Document returned {response.status if response else 'no response'}"
        if visit.address.startswith("/#"):
            route = visit.address[2:]
            expect_loaded(page, route)
            tab = route.split("?", 1)[0].split("/")[1:2]
            if tab and route.startswith("schedule/"):
                expect(page.locator("#main")).to_have_attribute("data-loaded-tab", tab[0], timeout=PAGE_LOAD_MS)
        expect(page.locator(visit.ready).first).to_be_visible(timeout=PAGE_LOAD_MS)
        expect(page.locator(".loading[aria-busy=true]:visible")).to_have_count(0, timeout=PAGE_LOAD_MS)
        expect(page.locator(".read-failed:visible, [role=alert].error:visible")).to_have_count(0)
        page.wait_for_function("document.fonts.status === 'loaded'", timeout=PAGE_LOAD_MS)
        shot(page, filename)
    except (AssertionError, Error) as error:
        errors.append(str(error))
    finally:
        page.close()
    if visit.role == "guest":
        token = visit.address.rsplit("/", 1)[-1]
        errors = [error.replace(token, "[redacted]") for error in errors]
    return errors


@pytest.mark.parametrize("width,height", [(1440, 900), (390, 844)])
@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_route_screens(users_file, browser, live_server, h, width, height, scheme):
    assert os.environ.get("RC_SHOTS"), "Set the route screenshot output directory"
    draft, publication, records = seed_visits(h, users_file)
    viewport = {"width": width, "height": height}
    contexts = {}
    try:
        contexts[REVIEWER], page = sign_in(browser, live_server, REVIEWER, viewport, color_scheme=scheme)
        visits = [*discover_routes(page, draft, publication), *records]
        page.close()
        names = [visit.name for visit in visits]
        assert len(names) == len(set(names)), "Duplicate screenshot names"
        failures = []
        for visit in visits:
            if visit.role not in contexts:
                if visit.role == "guest":
                    contexts[visit.role] = new_context(browser, viewport, color_scheme=scheme)
                else:
                    contexts[visit.role], page = sign_in(browser, live_server, visit.role, viewport, color_scheme=scheme)
                    page.close()
            filename = f"{visit.name}__{width}__{scheme}"
            failures.extend(f"{filename}: {error}" for error in capture(contexts[visit.role], live_server, visit, filename))
        if failures:
            pytest.fail("\n".join(failures), pytrace=False)
    finally:
        for context in contexts.values():
            context.close()
