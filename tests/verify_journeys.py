"""Browser journeys and the persisted outputs they prove."""
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, time, timedelta
import json
from pathlib import Path
import re
from time import perf_counter
from typing import Callable
from urllib.parse import urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

from playwright.sync_api import Error as PlaywrightError, expect

from packages.contracts.schemas import ROLE_LABELS, ROLE_NAMES, RoleName
from packages.domain.time import aware, now
from .test_announcement_receipts import receipts
from .test_browser import decide, expect_loaded, navigate, open_rota, open_scheduling, save_dialog, sign_in
from .test_browser_fairness_dashboard import section
from .test_browser_operator_governance_actions import command_response
from .test_browser_person_card import open_card
from .test_browser_planner_why import open_why
from .test_browser_requests import new_request
from .test_contact_configuration import contact_type, set_value
from .test_planner_why import why

WIDTHS = (1440, 390)
THEMES = ("light", "dark")
MAP_PATH = Path(__file__).with_name("verify_feature_map.json")
CALENDAR_LINK = "Your private calendar link"
REASON = "Synthetic journey verification"


class VerificationError(Exception):
    """A message safe to write to a verification report."""


def require(condition, message):
    if not condition:
        raise VerificationError(message)


@dataclass(frozen=True)
class Step:
    name: str
    output: str
    action: Callable
    role: RoleName | None = None


@dataclass(frozen=True)
class Journey:
    id: str
    role: RoleName
    jobs: tuple[str, ...]
    steps: tuple[Step, ...]


class Run:
    def __init__(self, browser, origin, harness, width, theme, stack, credentials):
        self.browser, self.origin, self.h = browser, origin, harness
        self.viewport = {"width": width, "height": 844 if width == 390 else 1000}
        self.theme, self.stack, self.credentials = theme, stack, credentials
        self.pages = {}
        self.role = None
        self.token = uuid4().hex[:10]

    @property
    def page(self):
        return self.page_for(self.role)

    def page_for(self, role):
        if role not in self.pages:
            context, page = sign_in(self.browser, self.origin, role, self.viewport,
                                    credentials=self.credentials.get(role), color_scheme=self.theme, phone_notice=role == "staff")
            self.stack.callback(context.close)
            self.pages[role] = page
        return self.pages[role]

    def me(self, role):
        return self.h.get(role, "/api/me")

    def day(self, offset):
        zone = ZoneInfo(self.me("coordinator")["organisation"]["timezone"])
        return now().astimezone(zone).date() + timedelta(days=offset)

    def shift(self, workspace, day, people):
        zone = ZoneInfo(self.me("coordinator")["organisation"]["timezone"])
        start, end = (datetime.combine(day, time(hour), zone).isoformat() for hour in (8, 12))
        return self.h.shift(workspace, start, end, people=people)["workspace"]

    def commit(self, kind, act):
        with self.page.expect_response(command_response(kind)) as captured:
            act()
        reply = captured.value
        require(reply.ok, f"{kind} returned HTTP {reply.status}")
        return reply.json()


def seed_publication(run, offset):
    h = run.h
    run.duty_day = run.day(offset)
    run.staff, run.peer = h.seed["people"][:2]
    run.catalogues = h.get("coordinator", "/api/catalogues")
    run.duty_type = next(row for row in run.catalogues["assignment_types"] if row["id"] == h.seed["type"])
    second_day = run.duty_day + timedelta(days=1)
    workspace = h.workspace("Verification rota " + run.token, str(run.duty_day), str(second_day + timedelta(days=1)))
    workspace = run.shift(workspace, run.duty_day, [run.staff])
    workspace = run.shift(workspace, second_day, [run.peer])
    run.publication = h.publish(workspace)["publication_id"]


def open_schedule(run):
    seed_publication(run, 2)
    page = run.page
    navigate(page, f"schedule/week/{run.duty_day}")
    page.reload()
    expect_loaded(page, "schedule")
    duty = page.get_by_role("main").get_by_role("button", name=re.compile(re.escape(run.duty_type["name"])))
    run.own_duty = duty.and_(page.locator(f'[data-person~="{run.staff}"]'))
    expect(run.own_duty).to_be_visible()
    published = run.h.get("staff", "/api/publications/" + run.publication)["snapshot"]
    require(any(p["person_id"] == run.staff for shift in published["shifts"] for p in shift["participants"]),
            "The published rota is missing the signed-in employee's assignment")


def open_duty(run):
    run.own_duty.click()
    panel = run.page.locator(".dock-panel").filter(has_text=run.duty_type["name"])
    expect(panel).to_be_visible()
    expect(panel).to_contain_text("08:00")
    expect(panel).to_contain_text("12:00")
    expect(panel.get_by_role("button", name=re.compile("^(Edit session|Add participant)$"))).to_have_count(0)


def open_colleague(run):
    name = next(row["display_name"] for row in run.catalogues["people"] if row["id"] == run.peer)
    visible = contact_type(run.h, name="Verification work phone " + run.token, one_tap=True,
                           visibility={"mode": "roles", "roles": ["staff", "admin"]})
    hidden = contact_type(run.h, name="Verification private phone " + run.token,
                          visibility={"mode": "self_and_admins"})
    set_value(run.h, visible, "5550101", person=run.peer)
    set_value(run.h, hidden, "5550102", person=run.peer)
    card = open_card(run.page, name)
    expect(card.get_by_role("link", name=re.compile("^Call .*5550101"))).to_be_visible()
    expect(card).to_contain_text("5550101")
    expect(card).not_to_contain_text("5550102")
    data = run.h.get("staff", f"/api/people/{run.peer}/card")
    values = {entry["value"] for entry in data["contacts"]}
    require("5550101" in values and "5550102" not in values, "Staff contact visibility differs from its policy")


def subscribe(run):
    page = run.page
    feed_path = "/api/calendar-feed"
    feed_status = None
    stage = "open Home"

    def observe_feed(response):
        nonlocal feed_status
        if response.request.method == "GET" and urlsplit(response.url).path == feed_path:
            feed_status = response.status

    def click_subscribe():
        nonlocal stage
        page.get_by_role("button", name="Subscribe in my calendar", exact=True).click()
        stage = "receive the subscription create response"

    page.on("response", observe_feed)
    try:
        navigate(page, "home")
        stage = "click Add to calendar"
        page.get_by_role("button", name="Add to calendar", exact=True).click()
        stage = "click Subscribe in my calendar"
        run.commit("calendar_feed.create", click_subscribe)
        stage = "show the private calendar link"
        link = page.get_by_label(CALENDAR_LINK, exact=True)
        expect(link).to_be_visible()
        stage = "check the private calendar link format"
        page.wait_for_function(r"""() => /\/calendar\/[\w-]+\.ics$/.test(document.querySelector('.feed-url')?.value || '')""")
        stage = "read the saved subscription"
        require(run.h.get("staff", feed_path)["active"], "Calendar subscription did not persist")
    except (PlaywrightError, AssertionError) as exc:
        read = f"HTTP {feed_status}" if feed_status is not None else "no response observed"
        raise VerificationError(f"Calendar subscription failed at {stage} ({type(exc).__name__}). Feed read: {read}.") from None
    finally:
        page.remove_listener("response", observe_feed)


def send_request(run):
    page = run.page
    navigate(page, "requests")
    form = new_request(page, "Leave")
    form.get_by_label("All day").check()
    day = run.day(12)
    for name in ("First day", "Last day"):
        form.get_by_label(name, exact=True).fill(str(day))
    form.get_by_label("Type", exact=True).select_option(label="Annual")
    form.get_by_label("Reason", exact=True).fill(REASON)
    saved = run.commit("request.create", lambda: save_dialog(form, "Send request"))["record"]
    row = run.h.get("staff", "/api/requests/all?id=" + saved["id"])["item"]
    actor = run.me("staff")
    saved_day = aware(row["start"]).astimezone(ZoneInfo(actor["organisation"]["timezone"])).date()
    require(row["stage"] == "waiting" and row["kind"] == "leave" and row["person_id"] == actor["person_id"]
            and saved_day == day, "Submitted leave did not persist for the employee and day selected")


def send_swap(run):
    seed_publication(run, 5)
    page = run.page
    page.reload()
    expect_loaded(page, "requests")
    form = new_request(page, "Swap a duty")
    options = run.h.get("staff", "/api/swaps/options")["assignments"]
    assignment = next(row for row in options if row["publication_id"] == run.publication)
    form.get_by_label("Your duty to swap", exact=True).select_option(assignment["assignment_id"])
    form.get_by_label("Swap with", exact=True).select_option(run.peer)
    saved = run.commit("swap.offer", lambda: save_dialog(form, "Send offer"))["swap"]
    row = next(item for item in run.h.get("staff", "/api/swaps")["swaps"] if item["id"] == saved["id"])
    require(row["status"] == "offered" and row["recipient_person_id"] == run.peer
            and row["first_assignment_id"] == assignment["assignment_id"], "Swap offer differs from the duty or colleague selected")


def save_wish(run):
    page = run.page
    navigate(page, "requests")
    form = new_request(page, "Wish")
    day = run.day(30)
    form.get_by_label("I would like", exact=True).select_option("prefer_off")
    form.get_by_label("From", exact=True).fill(str(day))
    form.get_by_label("To (included)", exact=True).fill(str(day))
    points = int(form.get_by_label("Points", exact=True).input_value())
    saved = run.commit("wish.create", lambda: save_dialog(form, "Add wish"))["wish"]
    wishes = run.h.get("staff", f"/api/wishes?start={day}&end={day + timedelta(days=1)}")["wishes"]
    person_id = run.me("staff")["person_id"]
    require(any(row["id"] == saved["id"] and row["kind"] == "prefer_off" and row["status"] == "open"
                and row["person_id"] == person_id and row["points"] == points
                and row["first_day"] == row["last_day"] == str(day) for row in wishes),
            "The employee's saved wish differs from the selected day or points")


def add_person(run):
    name = f"{ROLE_LABELS['staff']} {run.token} (test)"
    page = run.page
    navigate(page, "people")
    page.get_by_role("button", name="New person", exact=True).click()
    form = page.get_by_role("dialog", name="New person", exact=True)
    form.get_by_label("Display name", exact=True).fill(name)
    form.get_by_label("Change reason", exact=True).fill(REASON)
    save_dialog(form)
    profile = page.get_by_role("region", name=name, exact=True)
    expect(profile).to_be_visible()
    profile.get_by_role("button", name="Close panel", exact=True).click()
    expect(profile).to_be_hidden()
    page.reload()
    expect_loaded(page, "people")
    page.get_by_label("Search people", exact=True).fill(name)
    expect(page.get_by_role("main").get_by_text(name, exact=True)).to_be_visible()


def grant_and_undo(run):
    h, page = run.h, run.page
    staff_id = run.me("staff")["identity_id"]
    target = next(i for i in h.get("admin", "/api/access")["identities"] if i["id"] == staff_id)
    name = target["display_name"]
    navigate(page, "access/people")
    page.get_by_role("button", name=f"More actions for {name}", exact=True).click()
    page.get_by_role("menuitem", name="Give a role", exact=True).click()
    form = page.get_by_role("dialog", name="Give a role to " + name)
    form.get_by_label("Role", exact=True).select_option("credentialer")
    form.get_by_label("Reason", exact=True).fill(REASON)
    record = run.commit("role.grant", lambda: save_dialog(form, "Give role"))["record"]

    def binding():
        return next(b for b in h.get("admin", "/api/access")["bindings"] if b["id"] == record["id"])

    toast = page.locator(".toast", has_text=f"{ROLE_LABELS['credentialer']} role given to {name}.")
    try:
        saved = binding()
        require(saved["identity_id"] == staff_id and saved["role"] == "credentialer" and not saved["revoked"],
                "The expected role grant did not persist")
    finally:
        run.commit("role.revoke", lambda: toast.get_by_role("button", name="Undo", exact=True).click())
    require(binding()["revoked"], "Undo did not revoke the persisted role grant")


def approve_request(run):
    day = run.day(16)
    zone = ZoneInfo(run.me("staff")["organisation"]["timezone"])
    start, end = (datetime.combine(day, time(hour), zone).isoformat() for hour in (8, 12))
    annual = next(row["id"] for row in run.h.get("staff", "/api/leave-types")["leave_types"] if row["name"] == "Annual")
    saved = run.h.command("staff", "request.create", {"person_id": run.me("staff")["person_id"],
                          "kind": "leave", "leave_type_id": annual, "start": start, "end": end, "private_reason": REASON})["record"]
    page = run.page
    navigate(page, "requests?open=" + saved["id"])
    page.get_by_role("region", name="Annual", exact=True).get_by_role("button", name="Approve", exact=True).click()
    form = page.get_by_role("dialog", name="Approve leave", exact=True)
    run.commit("request.decide", lambda: save_dialog(form, "Approve"))
    item = run.h.get("staff", "/api/requests/all?id=" + saved["id"])["item"]
    require(item["stage"] == "approved", "The employee cannot read the approved request")


def propose_rule(run):
    run.rule_name = "Verification consecutive days " + run.token
    page = run.page
    navigate(page, "rules")
    page.get_by_role("button", name="Add rule", exact=True).click()
    form = page.get_by_role("dialog")
    form.get_by_label("Rule title", exact=True).fill(run.rule_name)
    form.get_by_label("Source or departmental decision", exact=True).fill(REASON)
    form.get_by_role("radio", name="Days in a row", exact=True).check()
    run.rule_id = run.commit("policy.create", lambda: save_dialog(form, "Propose rule"))["record"]["id"]
    proposed = run.h.get("coordinator", "/api/policies?status=proposed")["policies"]
    require(any(row["id"] == run.rule_id and row["name"] == run.rule_name for row in proposed),
            "The named rule was not saved as proposed")


def activate_rule(run):
    require(run.me("coordinator")["identity_id"] != run.me("approver")["identity_id"],
            "The author and approver must be different accounts")
    page = run.page
    navigate(page, "rules")
    row = page.locator(".rule-item").filter(has_text=run.rule_name)
    row.get_by_role("button", name=re.compile("^Review")).click()
    form = page.get_by_role("dialog", name="Review " + run.rule_name, exact=True)
    form.get_by_label("Reason", exact=True).fill(REASON)
    run.commit("policy.activate", lambda: form.get_by_role("button", name="Activate", exact=True).click())
    active = run.h.get("approver", "/api/policies?status=active")["policies"]
    require(any(row["id"] == run.rule_id for row in active), "Independent approval did not activate the proposed rule")


def post_announcement(run):
    run.title = "Verification notice " + run.token
    navigate(run.page_for("staff"), "inbox")
    page = run.page
    navigate(page, "inbox")
    page.get_by_role("button", name="New announcement", exact=True).click()
    form = page.get_by_role("dialog")
    for label, value in (("Title", run.title), ("Message", REASON), ("Change reason", REASON)):
        form.get_by_label(label, exact=True).fill(value)
    run.notice_id = run.commit("catalogue.create", lambda: form.locator('button[type="submit"]').click())["record"]["id"]
    notices = run.h.get("coordinator", "/api/content?page_size=50")["items"]
    require(any(row["id"] == run.notice_id and row["name"] == run.title and row["description"] == REASON
                for row in notices), "The saved announcement differs from the submitted title or message")


def read_announcement(run):
    page = run.page
    page.reload()
    expect_loaded(page, "inbox")
    with page.expect_response(command_response("department_content.seen")) as recorded:
        navigate(page, "home")
        expect(page.locator(f'[data-notice-id="{run.notice_id}"]')).to_contain_text(run.title)
    require(recorded.value.ok, "The server refused the read receipt")
    reader = run.me("staff")["identity_id"]
    require(any(row["identity_id"] == reader and row["read_at"] for row in receipts(run.h, run.notice_id)["receipts"]),
            "The announcement has no read receipt for the employee")


def edit_draft(run):
    h = run.h
    page = run.page
    page.wait_for_function("""() => {
        if (window.verificationWorkerReady === undefined) {
            window.verificationWorkerReady = false;
            fetch('/health/service', {cache: 'no-store'}).then(
                response => { window.verificationWorkerReady = response.ok || undefined; },
                () => { delete window.verificationWorkerReady; });
        }
        return window.verificationWorkerReady === true;
    }""", polling=250)
    day = run.day(20)
    following = day + timedelta(days=1)
    workspace = h.workspace("Verification draft " + run.token, str(day), str(day + timedelta(days=3)))
    run.workspace = run.shift(workspace, day, [])
    run.open_shift = h.detail(run.workspace)["shifts"][0]["id"]
    run.manual_person = h.seed["people"][0]
    open_rota(page, run.workspace["id"])
    page.get_by_role("main").get_by_role("button", name="Add session", exact=True).click()
    form = page.get_by_role("region", name="Add session", exact=True)
    form.get_by_label("Duty type", exact=True).select_option(h.seed["type"])
    form.get_by_label("Location", exact=True).select_option(h.seed["locations"][0])
    cat = h.get("coordinator", "/api/catalogues")
    clinic = next(row["name"] for row in cat["services"] if row["id"] == h.seed["services"][0])
    form.get_by_label(clinic, exact=True).check()
    form.get_by_label("Session start", exact=True).fill(f"{following}T08:00")
    form.get_by_label("Session end", exact=True).fill(f"{following}T12:00")
    form.get_by_role("button", name="Add participant", exact=True).click()
    form.get_by_label("Participant", exact=True).select_option(run.manual_person)
    run.commit("shift.create", lambda: save_dialog(form, "Save draft session"))
    shifts = h.detail(run.workspace)["shifts"]
    manual = [row for row in shifts if row["id"] != run.open_shift]
    require(len(manual) == 1 and {p["person_id"] for p in manual[0]["participants"]} == {run.manual_person},
            "The manually assigned session was not saved in the draft")
    run.manual_shift = manual[0]["id"]


def review_open_session(run):
    page = run.page
    workspace = run.h.detail(run.workspace)["workspace"]
    panel = open_why(page, workspace, phone=run.viewport["width"] == WIDTHS[1])
    explanation, = why(run.h, workspace, [run.open_shift])["sessions"]
    available = [row for row in explanation["rows"] if row["group"] == "free"]
    require(available, "The open session has no available candidate in its saved draft")
    expect(panel.get_by_role("region", name=f"Could work here ({len(available)})")).to_contain_text(
        available[0]["display_name"])
    panel.get_by_role("button", name="Close panel", exact=True).click()
    expect(panel).to_be_hidden()


def generate(run):
    page = run.page
    open_scheduling(page)
    panel = page.locator("#auto-panel")
    reply = run.commit("job.create", panel.get_by_role("button", name="Run auto-schedule", exact=True).click)
    run.job_id = reply["job"]["id"]
    panel.get_by_role("button", name="Review latest result", exact=True).click()
    results = page.get_by_role("dialog", name="Auto-schedule results", exact=True)
    expect(results.get_by_text(re.compile(r"^Solver status: (OPTIMAL|FEASIBLE)\b"))).to_be_visible()
    job = run.h.get("coordinator", "/api/jobs/" + run.job_id)["job"]
    additions = job["result"]["additions"]
    require(job["status"] == "succeeded" and len(additions) == 1 and additions[0]["shift_id"] == run.open_shift
            and not job["result"]["removals"], "The completed run did not propose filling only the open session")
    run.generated_person = additions[0].get("person_id") or additions[0]["participant"]["person_id"]


def check_assignments(run, shifts):
    assignments = {row["id"]: {p["person_id"] for p in row["participants"]} for row in shifts}
    require(assignments == {run.open_shift: {run.generated_person}, run.manual_shift: {run.manual_person}},
            "The manual and generated assignments differ from the saved choices")


def apply_schedule(run):
    results = run.page.get_by_role("dialog", name="Auto-schedule results", exact=True)
    run.commit("generation.apply", results.get_by_role("button", name="Apply the change", exact=True).click)
    expect(results).not_to_be_visible()
    check_assignments(run, run.h.detail(run.workspace)["shifts"])


def submit_draft(run):
    page = run.page
    page.reload()
    expect_loaded(page, "schedule")
    run.commit("workspace.submit", lambda: decide(page, "Submit for review"))
    require(run.h.detail(run.workspace)["workspace"]["status"] == "submitted", "The draft did not enter review")


def approve_draft(run):
    page = run.page
    open_rota(page, run.workspace["id"])
    run.commit("workspace.approve", lambda: decide(page, "Approve rota"))
    require(run.h.detail(run.workspace)["workspace"]["status"] == "approved", "The independent approval was not saved")


def publish_draft(run):
    page = run.page
    page.reload()
    expect_loaded(page, "schedule")
    saved = run.commit("workspace.publish", lambda: decide(page, "Publish rota"))
    snapshot = run.h.get("coordinator", "/api/publications/" + saved["publication_id"])["snapshot"]
    check_assignments(run, snapshot["shifts"])


def read_fairness(run):
    seed_publication(run, 27)
    page = run.page
    navigate(page, "insights/fairness")
    page.get_by_label("Period", exact=True).select_option("custom")
    last_day = run.duty_day + timedelta(days=1)
    end = page.get_by_label("Until (included)", exact=True)
    page.get_by_label("From", exact=True).fill(str(run.duty_day))
    end.fill(str(last_day))
    end.blur()
    page.get_by_label("Measure", exact=True).select_option("duties")
    name = next(row["display_name"] for row in run.catalogues["people"] if row["id"] == run.staff)
    distribution = section(page, "distribution")
    with page.expect_response(lambda response: "/api/fairness/sessions?" in response.url) as captured:
        distribution.get_by_role("button", name=re.compile(rf"^{re.escape(name)}: 1 duty\b")).click()
    reply = captured.value
    require(reply.ok, "The Fairness drill-down read failed")
    result = reply.json()
    expected = run.h.get("coordinator", "/api/publications/" + run.publication)["snapshot"]["shifts"]
    assigned = {shift["id"] for shift in expected if any(p["person_id"] == run.staff for p in shift["participants"])}
    counted = {row["shift_id"] for period in result["publications"] for row in period["sessions"]}
    require(result["person"]["id"] == run.staff and result["starts_on"] == str(run.duty_day)
            and result["ends_on"] == str(last_day + timedelta(days=1)) and result["total"] == len(assigned) == 1
            and counted == assigned, "Fairness counted a different duty or period than the published rota")
    drill = page.get_by_role("region", name=f"Duties · {name}", exact=True)
    expect(drill.locator("tbody tr")).to_have_count(1)


JOURNEYS = (
    Journey("staff-phone", "staff", ("J4", "J8", "J11"), (
        Step("Open my published schedule", "After reload, my scheduled duty is visible and the publication contains my assignment.", open_schedule),
        Step("Open duty details", "The duty panel shows the session time and offers no editing.", open_duty),
        Step("Open colleague contact card", "The role-visible phone is callable and the private phone is absent from the card and API.", open_colleague),
        Step("Subscribe to calendar", "A private link is present and an API read confirms the subscription is active.", subscribe),
    )),
    Journey("requests", "staff", ("J2", "J10"), (
        Step("Send leave request", "The employee's request is saved as waiting for the chosen day.", send_request),
        Step("Send swap offer", "The saved offer matches the published duty and intended colleague.", send_swap),
        Step("Save a day-off wish", "The employee reads back the open wish with the chosen day and points.", save_wish),
    )),
    Journey("people-access", "admin", ("J1", "J11"), (
        Step("Add person", "After reload, the newly added person is searchable by display name.", add_person),
        Step("Give and undo a role", "The access API confirms the role grant and its later revocation.", grant_and_undo),
    )),
    Journey("request-approval", "approver", ("J2", "J7"), (
        Step("Approve a leave request", "The employee's API read returns the request as approved.", approve_request),
    )),
    Journey("rule-change", "coordinator", ("J3", "J7"), (
        Step("Propose a rule", "The rules API lists the named proposal.", propose_rule),
        Step("Approve and activate the rule", "A different account activates the same proposal and the rules API lists it as active.", activate_rule, "approver"),
    )),
    Journey("announcements", "coordinator", (), (
        Step("Post an announcement", "The content API returns the saved title and message.", post_announcement),
        Step("Read the announcement", "The employee sees the announcement and the receipts API records their read.", read_announcement, "staff"),
    )),
    Journey("schedule-publish", "coordinator", ("J4", "J5", "J6", "J7", "J8"), (
        Step("Save a manual draft assignment", "The saved draft contains the assigned person on the new session.", edit_draft),
        Step("Review the open session", "Why shows the available count and a named candidate from the explanation API.", review_open_session),
        Step("Run auto-schedule", "A feasible or optimal run proposes filling the open session with no removals.", generate),
        Step("Apply the proposal", "The saved draft contains the generated assignment and keeps the manual assignment.", apply_schedule),
        Step("Submit the draft", "The draft's saved state is submitted.", submit_draft),
        Step("Approve the draft", "The draft's saved state is approved after independent review.", approve_draft, "approver"),
        Step("Publish the rota", "The published snapshot contains the manual and generated assignments.", publish_draft),
    )),
    Journey("fairness", "coordinator", ("J9",), (
        Step("Read the duties behind a Fairness total", "The selected period counts exactly the person's published duty in the drill-down.", read_fairness),
    )),
)


def render_map():
    journeys = []
    for journey in JOURNEYS:
        steps = [{"name": step.name, "role": step.role or journey.role, "output": step.output} for step in journey.steps]
        journeys.append({
            "id": journey.id,
            "roles": list(dict.fromkeys(step["role"] for step in steps)),
            "widths": WIDTHS,
            "jobs": journey.jobs,
            "steps": steps,
        })
    return json.dumps({"journeys": journeys}, indent=2) + "\n"


def failed_step(name, error, ms=0, screenshot=None):
    return {"name": name, "status": "fail", "ms": ms, "screenshot": screenshot, "error": error}


def run_journey(journey, browser, origin, harness, width, theme, out, *, credentials=None):
    require(journey.role in ROLE_NAMES and all(step.role is None or step.role in ROLE_NAMES for step in journey.steps),
            "Unknown journey role")
    results = []
    with ExitStack() as stack:
        run = Run(browser, origin, harness, width, theme, stack, credentials or {})
        for index, step in enumerate(journey.steps, 1):
            run.role = step.role or journey.role
            started = perf_counter()
            error = None
            try:
                step.action(run)
            except VerificationError as exc:
                error = str(exc)
            except Exception as exc:
                error = f"{type(exc).__name__} while checking: {step.output}"
            ms = round((perf_counter() - started) * 1000)
            screenshot = None
            page = run.pages.get(run.role)
            if page:
                try:
                    path = out / f"{journey.id}-{width}-{theme}-{index:02}.png"
                    path.parent.mkdir(parents=True, exist_ok=True)
                    page.screenshot(path=path, mask=[page.locator("[data-private]")],
                                    animations="disabled", timeout=5000)
                    screenshot = str(path)
                except (PlaywrightError, OSError):
                    error = (error + "; " if error else "") + "Step screenshot could not be saved"
            if error:
                results.append(failed_step(step.name, error, ms, screenshot))
                results.extend(failed_step(later.name, "An earlier step failed") for later in journey.steps[index:])
                break
            results.append({"name": step.name, "status": "pass", "ms": ms, "screenshot": screenshot, "error": None})
    return results
