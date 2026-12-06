"""Browser tests checking that failed secondary web reads show an unavailable state instead of an empty state."""
import re
from datetime import date, timedelta
from zoneinfo import ZoneInfo

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from packages.domain.time import now as clock_now
from .governance_support import developer
from .test_browser import browser, live_server, navigate, planner_tool, sign_in  # noqa: F401
from .test_browser_published_changes import published
from .test_browser_rule_line_relation import world as rule_world
from .test_browser_schedule import checked, settled, show

pytestmark = pytest.mark.browser


def _fail_500(route):
    route.fulfill(status=500, json={'error': {'code': 'INTERNAL_ERROR', 'message': 'Temporary read error.'}})


def _today_iso():
    return clock_now().astimezone(ZoneInfo('Etc/GMT-2')).date().isoformat()


def test_saved_views_read_failure_preserves_selection_and_shows_unavailable(browser, live_server, h):
    """Failed /api/table-views read shows unavailable state in toolbar and menu without clearing selection."""
    view = h.command('coordinator', 'table_view.create', {
        'table_key': 'planner',
        'name': 'Saved schedule view',
        'definition': {'planner': {'mode': 'week'}, 'conditions': None},
    })['view']
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    try:
        navigate(page, 'schedule')
        saved_btn = page.locator('.planner-toolbar .dt-saved')
        saved_btn.click()
        page.locator('.popover').get_by_role('menuitemradio', name=re.compile(r'Saved schedule view')).click()
        expect(saved_btn).to_contain_text('Saved schedule view')

        # Now fail /api/table-views on reload: toolbar keeps the remembered view id and reports unavailable with Retry.
        page.route('**/api/table-views*', _fail_500)
        page.reload()
        expect(saved_btn).to_be_visible()
        expect(saved_btn).to_contain_text('Saved views unavailable')
        saved_btn.click()
        pop = page.locator('.popover .dt-views-status .read-unavailable')
        expect(pop).to_be_visible()
        expect(pop).to_contain_text('Couldn’t load saved views.')

        # Unroute and retry from inside the menu: unavailable clears and remembered view selection is restored.
        page.unroute('**/api/table-views*')
        with page.expect_response(lambda r: '/api/table-views' in r.url and r.status == 200):
            pop.get_by_role('button', name='Retry loading saved views', exact=True).click()
        expect(saved_btn).not_to_contain_text('Saved views unavailable')
        expect(saved_btn).to_contain_text('Saved schedule view')
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_wish_budget_read_failure_shows_unavailable_without_hiding_submit(browser, live_server, h):
    """Failed /api/wishes date-range reread shows unavailable notice and keeps submit enabled."""
    context, page = sign_in(browser, live_server, 'staff', viewport={'width': 1440, 'height': 900})
    try:
        navigate(page, 'requests')
        page.get_by_role('button', name='Wish calendar', exact=True).click()
        panel = page.get_by_role('region', name='Wishes')
        panel.get_by_role('button', name='Add a wish', exact=True).click()
        dialog = page.get_by_role('dialog', name='Add a wish', exact=True)
        expect(dialog).to_be_visible()

        page.route('**/api/wishes*', _fail_500)
        next_day = (date.fromisoformat(_today_iso()) + timedelta(days=50)).isoformat()
        # Change the wish start date through the shared date input to trigger reread().
        date_text = dialog.get_by_label('From', exact=True)
        date_text.fill(next_day)
        date_text.press('Tab')

        unavailable = dialog.locator('#wish-closed .read-unavailable')
        expect(unavailable).to_be_visible()
        expect(unavailable).to_contain_text('Couldn’t load wish budget and closed days.')
        submit = dialog.get_by_role('button', name='Add wish', exact=True)
        expect(submit).to_be_enabled()

        # Unroute and retry: unavailable clears.
        page.unroute('**/api/wishes*')
        with page.expect_response(lambda r: '/api/wishes' in r.url and r.status == 200):
            unavailable.get_by_role('button', name='Retry loading wish budget and closed days', exact=True).click()
        expect(dialog.locator('#wish-closed .read-unavailable')).to_have_count(0)
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_published_changes_read_failure_never_claims_no_changes(browser, live_server, h):
    """Failed /pending-changes read shows unavailable state and never claims 'No changes.'."""
    day, _ = published(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    try:
        page.route('**/api/publications/*/pending-changes', _fail_500)
        show(page, f'schedule/week/{day.isoformat()}')
        chip = page.locator('.pc-chip')
        expect(chip).to_be_visible()
        expect(chip).to_contain_text('Changes unavailable')
        chip.click()

        panel = page.locator('.dock-panel.pc-panel')
        expect(panel).to_be_visible()
        note = panel.locator('.read-unavailable')
        expect(note).to_be_visible()
        expect(note).to_contain_text('Couldn’t load published changes.')
        expect(panel).not_to_contain_text('No changes.')

        page.unroute('**/api/publications/*/pending-changes')
        with page.expect_response(lambda r: '/pending-changes' in r.url and r.status == 200):
            note.get_by_role('button', name='Retry loading published changes', exact=True).click()
        expect(panel.locator('.read-unavailable')).to_have_count(0)
        expect(panel).to_contain_text('No changes.')
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_staff_published_duty_leave_read_failure_marks_leave_unknown(browser, live_server, h):
    """Failed /api/availability for staff viewing published duties shows leave status unknown."""
    day, _ = published(h)
    context, page = sign_in(browser, live_server, 'staff', viewport={'width': 390, 'height': 844})
    try:
        page.route('**/api/availability', _fail_500)
        show(page, f'schedule/week/{day.isoformat()}')
        banner = page.locator('#schedule-view .read-unavailable')
        expect(banner).to_be_visible()
        expect(banner).to_contain_text('Couldn’t load your leave status.')
        expect(page.locator('#schedule-view .ag-leave.unknown').first).to_contain_text('Leave status unavailable')

        page.unroute('**/api/availability')
        with page.expect_response(lambda r: r.url.endswith('/api/availability') and r.status == 200):
            banner.get_by_role('button', name='Retry loading your leave status', exact=True).click()
        expect(page.locator('#schedule-view .read-unavailable')).to_have_count(0)
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_data_health_duplicate_code_read_failure_never_claims_healthy(browser, live_server, h):
    """Failed /api/catalogues/categories/duplicate-codes shows unavailable in Data health."""
    context, page = sign_in(browser, live_server, 'admin', viewport={'width': 1440, 'height': 900})
    try:
        page.route('**/api/catalogues/categories/duplicate-codes', _fail_500)
        navigate(page, 'configuration/setup', alert=True)
        health = page.locator('.setup-health')
        expect(health).to_be_visible()
        note = health.locator('.read-unavailable')
        expect(note).to_be_visible()
        expect(note).to_contain_text('Couldn’t load the duplicate rank code check.')
        expect(health).not_to_contain_text('Nothing missing today')

        page.unroute('**/api/catalogues/categories/duplicate-codes')
        with page.expect_response(lambda r: '/duplicate-codes' in r.url and r.status == 200):
            note.get_by_role('button', name=re.compile(r'^Retry loading'), exact=False).click()
        expect(health.locator('.read-unavailable')).to_have_count(0)
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_rule_context_read_failure_exits_working_and_retains_scope(browser, live_server, h):
    """Failed rule-map read exits working state, shows unavailable with Retry, and keeps scope."""
    day = date.fromisoformat(_today_iso())
    w = checked(h, h.workspace('Rule context rota', day.isoformat(), (day + timedelta(days=7)).isoformat()))
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    try:
        page.route(f"**/api/workspaces/{w['id']}/rule-map", _fail_500)
        navigate(page, f"schedule/week/{day.isoformat()}?edit={w['id']}")
        settled(page)
        planner_tool(page, 'Rules in this rota')

        panel = page.locator('.rk-panel')
        expect(panel).to_be_visible()
        expect(panel).not_to_have_attribute('aria-busy', 'true')
        note = panel.locator('.read-unavailable')
        expect(note).to_be_visible()
        expect(note).to_contain_text('Couldn’t load the rules for this rota.')

        page.unroute(f"**/api/workspaces/{w['id']}/rule-map")
        with page.expect_response(lambda r: '/rule-map' in r.url and r.status == 200):
            note.get_by_role('button', name='Retry loading rules for this rota', exact=True).click()
        expect(panel.locator('.read-unavailable')).to_have_count(0)
        expect(panel.locator('.rk-list')).to_be_visible()
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_provider_activity_first_load_and_refresh_failure_preserves_last_list(browser, live_server, h):
    """Failed /api/ai-providers/calls shows unavailable on first load, and keeps last list with freshness on refresh failure."""
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed['department_id']).score_check_enabled = True
    developer(h)
    context, page = sign_in(browser, live_server, 'developer', viewport={'width': 1440, 'height': 900})
    try:
        page.route('**/api/ai-providers/calls', _fail_500)
        navigate(page, 'configuration/ai-provider', alert=True)
        note = page.locator('.ai-provider .read-unavailable')
        expect(note).to_be_visible()
        expect(note).to_contain_text('Couldn’t load recent AI calls.')

        # Return one sample call on Retry, then fail again on refresh: table stays with stale timestamp notice.
        sample_call = {'calls': [{
            'id': 'c1', 'profile_id': None, 'kind': 'provider_call', 'model': 'sample-model',
            'result': 'valid', 'input_tokens': 12, 'output_tokens': 5, 'duration_ms': 42,
            'created_at': clock_now().isoformat(),
        }]}
        page.unroute('**/api/ai-providers/calls')
        page.route('**/api/ai-providers/calls', lambda route: route.fulfill(json=sample_call))
        with page.expect_response(lambda r: '/api/ai-providers/calls' in r.url and r.status == 200):
            note.get_by_role('button', name='Retry loading recent AI calls', exact=True).click()
        expect(page.locator('.ai-provider .read-unavailable')).to_have_count(0)
        expect(page.locator('.ai-provider')).to_contain_text('sample-model')
        expect(page.locator('.ai-provider .ai-calls-head')).to_contain_text('Updated ')

        # Trigger a refresh while /calls fails (toggle AI switch): last call stays visible with stale unavailable notice.
        page.unroute('**/api/ai-providers/calls')
        page.route('**/api/ai-providers/calls', _fail_500)
        page.locator('.ai-provider').get_by_role('switch', name='Read rota files with AI').check()
        stale = page.locator('.ai-provider .read-unavailable.is-stale')
        expect(stale).to_be_visible()
        expect(stale).to_contain_text('Showing activity from ')
        expect(page.locator('.ai-provider')).to_contain_text('sample-model')
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_rule_effect_read_failure_distinguished_from_no_effect(browser, live_server, h):
    """Failed /api/rules/catalogue/*/effect shows unavailable with Retry instead of claiming no effect."""
    _, _, mine, _, _, _, _ = rule_world(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    try:
        page.route('**/api/rules/catalogue/workload_limit/effect', _fail_500)
        navigate(page, f"rules/workload_limit/{mine['id']}")
        panel = page.locator('.rc-line-panel')
        expect(panel).to_be_visible()
        note = panel.locator('.rc-effect-status .read-unavailable')
        expect(note).to_be_visible()
        expect(note).to_contain_text('Couldn’t load the rule impact.')
        expect(panel.locator('.rc-effect')).not_to_contain_text('No draft rotas affected')

        # Unroute and retry: server effect replaces unavailable state.
        page.unroute('**/api/rules/catalogue/workload_limit/effect')
        with page.expect_response(lambda r: '/effect' in r.url and r.status == 200):
            note.get_by_role('button', name='Retry loading rule impact', exact=True).click()
        expect(panel.locator('.rc-effect-status .read-unavailable')).to_have_count(0)
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_pending_proposal_job_lookup_failure_warns_in_submit_dialog(browser, live_server, h):
    """Failed /api/jobs lookup shows unavailable state in Submit dialog instead of empty."""
    day = date.fromisoformat(_today_iso())
    w = checked(h, h.workspace('Submit job lookup rota', day.isoformat(), (day + timedelta(days=7)).isoformat()))
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    try:
        page.route(f"**/api/jobs?workspace_id={w['id']}*", _fail_500)
        navigate(page, f"schedule/week/{day.isoformat()}?edit={w['id']}")
        settled(page)
        page.get_by_role('button', name='Submit for review…', exact=True).click()
        dialog = page.get_by_role('dialog', name=re.compile(r'Submit'))
        expect(dialog).to_be_visible()
        note = dialog.locator('.read-unavailable')
        expect(note).to_be_visible()
        expect(note).to_contain_text('Couldn’t load pending auto-schedule proposals.')

        page.unroute(f"**/api/jobs?workspace_id={w['id']}*")
        with page.expect_response(lambda r: '/api/jobs' in r.url and r.status == 200):
            note.get_by_role('button', name='Retry loading pending auto-schedule proposals', exact=True).click()
        expect(dialog.locator('.read-unavailable')).to_have_count(0)
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()
