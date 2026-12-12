"""Home must retain a child calendar result that arrives before the page is mounted."""
from datetime import timedelta

import pytest
from playwright.sync_api import expect

from .test_browser import route_fetch, browser, live_server, sign_in, wait_held, wait_until  # noqa: F401
from .test_browser_home import calendar_query, local_today

pytestmark = pytest.mark.browser


@pytest.mark.parametrize("calendar_fails", [False, True], ids=["duties", "retry"])
def test_home_retains_calendar_answer_before_mount(browser, live_server, h, calendar_fails):
    day = local_today() + timedelta(days=1)
    workspace = h.workspace("Home loading audit", day.isoformat(), (day + timedelta(days=7)).isoformat())
    workspace = h.shift(workspace, start=f"{day.isoformat()}T08:00:00+02:00",
                        end=f"{day.isoformat()}T12:00:00+02:00")["workspace"]
    h.publish(workspace)
    assert h.get("staff", "/api/me")["staff_swap_access"]
    assert h.get("staff", "/api/swaps/options")["recipients"] == []
    context, page = sign_in(browser, live_server, "staff", route="requests")
    calendar = []
    try:
        # Python's pause_at numeric argument uses seconds; an ISO instant preserves the pinned test calendar.
        page.clock.pause_at(page.evaluate("new Date(Date.now()+1000).toISOString()"))

        # Home builds synchronously on the paused clock. Put its page skeleton in the state of a slow render that
        # has just shown it, and capture Coming up on its first write so we can observe the detached result.
        min_shown = page.evaluate("""async () => {
            const {SHOW_AFTER, MIN_SHOWN} = await window.importBundle('loading.js');
            const replace = Element.prototype.replaceChildren;
            Element.prototype.replaceChildren = function (...children) {
                replace.apply(this, children);
                if (this.matches('.home-duties .home-body')) {
                    const skeleton = document.querySelector('#main .page-sk');
                    skeleton.dataset.born = String(performance.now() - SHOW_AFTER);
                    skeleton.classList.remove('sk-wait');
                    window.comingUpBody = this;
                    Element.prototype.replaceChildren = replace;
                }
            };
            return MIN_SHOWN;
        }""")

        def hold_first_calendar(route):
            if calendar_query(route.request.url).get("start") == [(day - timedelta(days=1)).isoformat()]:
                calendar.append((route, route_fetch(route)))
            else:
                route.continue_()

        page.route("**/api/calendar?**", hold_first_calendar)
        page.evaluate("location.hash='home'")
        wait_held(page, calendar)
        expect(page.locator("#main .page-sk:not(.sk-wait)")).to_be_visible()
        assert page.locator(".home-hero:not([hidden])").count() == 0, "The child is still off-screen during page settle"
        route, response = calendar.pop()
        if calendar_fails:
            route.fulfill(status=503, json={"error": {"code": "SERVER_ERROR", "message": "Calendar temporarily unavailable"}})
        else:
            route.fulfill(response=response)
        calendar_result = "Couldn’t load coming up." if calendar_fails else "No other duties found."
        wait_until(
            page,
            lambda: page.evaluate("text => window.comingUpBody?.textContent.includes(text)", calendar_result),
            "Coming up never applied the calendar result before mount",
        )
        assert page.evaluate("!window.comingUpBody.isConnected"), "Coming up mounted before the clock advanced"
        page.clock.run_for(min_shown)
        expect(page.locator("#main")).to_have_attribute("data-loaded-view", "home")
        panel = page.get_by_role("region", name="Coming up")
        expect(panel.locator(".loading")).to_have_count(0)
        hero = page.locator(".home-hero")
        page.clock.resume()
        if calendar_fails:
            expect(panel).to_contain_text(calendar_result)
            expect(hero).to_be_hidden()
            panel.get_by_role("button", name="Retry loading coming up").click()
            wait_held(page, calendar)
            route, response = calendar.pop()
            route.fulfill(response=response)
        # The one duty is the hero; nothing else is coming up.
        expect(hero).to_contain_text("Next duty · tomorrow")
        expect(panel).to_contain_text("No other duties found.")
        # Home offers the action for a future duty. The form explains when nobody can receive it.
        offer = hero.get_by_role("button", name="Offer swap", exact=True)
        expect(offer).to_have_count(1)
        offer.click()
        dialog = page.get_by_role("dialog", name="New request")
        expect(dialog).to_contain_text("No colleague can receive a swap offer yet")
        expect(dialog.get_by_role("button", name="Send offer", exact=True)).to_be_disabled()
    finally:
        for route, _ in calendar:
            route.abort()
        context.close()
