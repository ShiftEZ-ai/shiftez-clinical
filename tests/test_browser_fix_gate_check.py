"""Browser verification for the Fix list gate check status across both the full Fix list page and the
Schedule Fix panel: spinner only while genuinely waiting/running, clear warning without a spinner when
unstarted or stopped, shared Check again action for draft coordinators (disabled while running), and
no Check again offered to non-coordinators, non-drafts or archived drafts."""
import re

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from .test_be18_command_latency import edit
from .test_browser import browser, holding, live_server, navigate, open_rota, sign_in, wait_held  # noqa: F401
from .test_browser_be18_check import COMMANDS, bound_ms, unserved_check, watch_takeover

pytestmark = pytest.mark.browser
DESKTOP = {'width': 1440, 'height': 900}


def open_fix_panel(page):
    """Open the docked Fix list panel from the Schedule Rota tools menu."""
    page.locator('.topbar').get_by_role('button', name='Rota tools').click()
    page.get_by_role('menuitem', name=re.compile(r'^Fix list')).click()
    panel = page.locator('.dock-panel.fix-side')
    expect(panel).to_be_visible()
    return panel


def open_both_gates(page, workspace_id, *, check_panel, check_page):
    """Run the same assertions on the Schedule Fix panel and the full Fix list page."""
    open_rota(page, workspace_id)
    panel = open_fix_panel(page)
    check_panel(panel.locator('.fix-gate'))
    navigate(page, f'schedule/issues?draft={workspace_id}')
    check_page(page.locator('#main .fix-page .fix-gate'))


def test_waiting_and_running_checks_show_spinner_on_both_panel_and_page(h, browser, live_server):
    """A genuinely queued or running validation job shows a spinner and status words on both the
    Schedule Fix panel and the full Fix list page, with no warning and no Check again button."""
    w, job = unserved_check(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport=DESKTOP)
    try:
        def expect_waiting(gate):
            expect(gate.locator('.fix-checking')).to_contain_text('Waiting to check')
            expect(gate.locator('.spinner')).to_have_count(1)
            expect(gate.locator('.fix-check-warn')).to_have_count(0)
            expect(gate.get_by_role('button', name='Check again', exact=True)).to_have_count(0)

        open_both_gates(page, w['id'], check_panel=expect_waiting, check_page=expect_waiting)

        with transaction(h.app.state.engine, write=True) as db:
            row = db.get(m.Job, job['id'])
            row.status = 'running'
            row.started_at = m.now()
            row.revision += 1

        def expect_running(gate):
            expect(gate.locator('.fix-checking')).to_contain_text('Checking the rota')
            expect(gate.locator('.spinner')).to_have_count(1)
            expect(gate.locator('.fix-check-warn')).to_have_count(0)
            expect(gate.get_by_role('button', name='Check again', exact=True)).to_have_count(0)

        navigate(page, f'schedule/issues?draft={w["id"]}')
        expect_running(page.locator('#main .fix-page .fix-gate'))
        open_rota(page, w['id'])
        panel = open_fix_panel(page)
        expect_running(panel.locator('.fix-gate'))
    finally:
        context.close()


def test_unstarted_check_shows_warning_without_spinner_and_rechecks_from_panel_and_page(h, browser, live_server):
    """An unstarted check shows a clear warning without a spinner and offers Check again on both
    the Schedule Fix panel and the full Fix list page; clicking Check again disables while running
    and completes the check using the same workspace.validate command as the footer."""
    w, job = unserved_check(h)
    bound = bound_ms(h, w)
    context, page = sign_in(browser, live_server, 'coordinator', viewport=DESKTOP)
    try:
        page.clock.install()
        watch_takeover(page, lambda route: route.fulfill(
            status=500, content_type='application/json',
            body='{"error":{"code":"INTERNAL","message":"Check unavailable."}}',
        ))
        with holding(page) as held:
            summary_url = live_server + '/api/workspaces/' + w['id'] + '/summary'
            status_url = live_server + '/api/jobs/' + job['id'] + '/status'
            held.hold(summary_url)
            held.hold(status_url)
            navigate(page, f'schedule/week/2026-10-04?edit={w["id"]}')
            wait_held(page, held[summary_url])
            with page.expect_response(lambda r: r.url == summary_url):
                held.release(summary_url)
            page.clock.run_for(1_000)
            wait_held(page, held[status_url])
            with page.expect_response(lambda r: r.url == status_url):
                held.release(status_url)
            page.clock.run_for(bound)
            expect(page.locator('.app-footer').get_by_role('button', name="Check hasn't started · Check again")).to_be_visible()

        def expect_unstarted(gate):
            expect(gate.locator('.fix-check-warn')).to_contain_text("Check hasn't started")
            expect(gate.locator('.spinner')).to_have_count(0)
            expect(gate.get_by_role('button', name='Check again', exact=True)).to_be_visible()

        panel = open_fix_panel(page)
        expect_unstarted(panel.locator('.fix-gate'))
        navigate(page, f'schedule/issues?draft={w["id"]}')
        page_gate = page.locator('#main .fix-page .fix-gate')
        expect_unstarted(page_gate)

        # Hold workspace.validate to verify Check again disables while running, then settles cleanly.
        page.unroute(COMMANDS)
        held_validate = []
        sent_kinds = []

        def hold_validate(route):
            body = route.request.post_data_json or {}
            if body.get('kind') == 'workspace.validate':
                sent_kinds.append(body.get('kind'))
                held_validate.append(route)
                return
            route.continue_()

        page.route(COMMANDS, hold_validate)
        again = page_gate.get_by_role('button', name='Check again', exact=True)
        again.click()
        wait_held(page, held_validate)
        expect(again).to_be_disabled()
        expect(again).to_have_attribute('aria-busy', 'true')
        held_validate.pop(0).continue_()
        expect(page.locator('.toast').filter(has_text='Checked')).to_be_visible()
        expect(page_gate.locator('.fix-check-warn')).to_have_count(0)
        expect(page_gate.locator('.spinner')).to_have_count(0)
        expect(page_gate.get_by_role('button', name='Check again', exact=True)).to_have_count(0)
        assert sent_kinds == ['workspace.validate']
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_stopped_check_shows_warning_without_spinner_and_rechecks_from_panel_and_page(h, browser, live_server):
    """A failed check job shows Check stopped without a spinner and offers Check again on both the
    Fix list page and the Schedule Fix panel, and Check again restores a current check."""
    w, job = unserved_check(h)
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Job, job['id'])
        row.status = 'failed'
        row.error_code = 'WORKER_LEASE_EXPIRED'
        row.completed_at = m.now()
        row.revision += 1
        # Keep the workspace not current so the failed job reflects an unfinished check.
        ws = db.get(m.Workspace, w['id'])
        ws.validation = {**(ws.validation or {}), 'fingerprint': 'outdated-fingerprint', 'scope': None}

    context, page = sign_in(browser, live_server, 'coordinator', viewport=DESKTOP)
    try:
        # Check on full Fix list page first (cold load without prior Schedule visit).
        navigate(page, f'schedule/issues?draft={w["id"]}')
        page_gate = page.locator('#main .fix-page .fix-gate')
        expect(page_gate.locator('.fix-check-warn')).to_contain_text('Check stopped')
        expect(page_gate.locator('.spinner')).to_have_count(0)
        expect(page_gate.get_by_role('button', name='Check again', exact=True)).to_be_visible()

        # Check on Schedule Fix panel with auto-check held as stopped.
        page.route(COMMANDS, lambda route: route.fulfill(
            status=500, content_type='application/json',
            body='{"error":{"code":"INTERNAL","message":"Check failed"}}',
        ) if (route.request.post_data_json or {}).get('kind') in ('job.create', 'workspace.validate') else route.continue_())
        open_rota(page, w['id'])
        panel = open_fix_panel(page)
        panel_gate = panel.locator('.fix-gate')
        expect(panel_gate.locator('.fix-check-warn')).to_contain_text('Check stopped')
        expect(panel_gate.locator('.spinner')).to_have_count(0)
        expect(panel_gate.get_by_role('button', name='Check again', exact=True)).to_be_visible()

        # Re-enable commands and re-check from the Fix panel.
        page.unroute(COMMANDS)
        panel_gate.get_by_role('button', name='Check again', exact=True).click()
        expect(page.locator('.toast').filter(has_text='Checked')).to_be_visible()
        expect(panel_gate.locator('.fix-check-warn')).to_have_count(0)
        expect(panel_gate.locator('.spinner')).to_have_count(0)
        expect(panel_gate.get_by_role('button', name='Check again', exact=True)).to_have_count(0)
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()


def test_non_coordinator_non_draft_and_archived_draft_never_see_check_again(h, browser, live_server):
    """Non-coordinators, submitted non-drafts and archived drafts see the truthful warning without
    a spinner, and never receive a Check again action."""
    # 1. Non-coordinator (approver) viewing a draft with a failed check.
    w_draft, job = unserved_check(h)
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Job, job['id'])
        row.status = 'failed'
        row.error_code = 'WORKER_LEASE_EXPIRED'
        row.completed_at = m.now()
        row.revision += 1
        ws = db.get(m.Workspace, w_draft['id'])
        ws.validation = {**(ws.validation or {}), 'fingerprint': 'outdated-fingerprint', 'scope': None}

    context, page = sign_in(browser, live_server, 'approver', viewport=DESKTOP)
    try:
        navigate(page, f'schedule/issues?draft={w_draft["id"]}')
        gate = page.locator('#main .fix-page .fix-gate')
        expect(gate.locator('.fix-check-warn')).to_contain_text('Check stopped')
        expect(gate.locator('.spinner')).to_have_count(0)
        expect(gate.get_by_role('button', name='Check again', exact=True)).to_have_count(0)
    finally:
        context.close()

    # 2. Coordinator viewing a submitted (non-draft) rota with a failed check.
    w_sub = h.shift(h.workspace('Submitted non-draft gate'))['workspace']
    w_sub = h.command('coordinator', 'workspace.submit', {'reason': 'Ready for review'}, w_sub['id'], w_sub['revision'])['workspace']
    with transaction(h.app.state.engine, write=True) as db:
        ws = db.get(m.Workspace, w_sub['id'])
        ws.validation = {**(ws.validation or {}), 'fingerprint': 'outdated-fingerprint', 'scope': None}

    # 3. Coordinator viewing an archived draft with a failed check (worker is already up from step 1).
    w_arch = h.shift(h.workspace('Archived draft gate'))['workspace']
    w_arch = edit(h, w_arch, h.detail(w_arch)['shifts'][0], [])['workspace']
    arch_job = h.get('coordinator', '/api/jobs?workspace_id=' + w_arch['id'])['jobs'][0]
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Job, arch_job['id'])
        row.status = 'failed'
        row.error_code = 'WORKER_LEASE_EXPIRED'
        row.completed_at = m.now()
        row.revision += 1
        ws = db.get(m.Workspace, w_arch['id'])
        ws.validation = {**(ws.validation or {}), 'fingerprint': 'outdated-fingerprint', 'scope': None}
        ws.archived_at = m.now()

    context, page = sign_in(browser, live_server, 'coordinator', viewport=DESKTOP)
    try:
        for wid, expected_text in ((w_sub['id'], 'Needs a check'), (w_arch['id'], 'Check stopped')):
            navigate(page, f'schedule/issues?draft={wid}')
            gate = page.locator('#main .fix-page .fix-gate')
            expect(gate.locator('.fix-check-warn')).to_contain_text(expected_text)
            expect(gate.locator('.spinner')).to_have_count(0)
            expect(gate.get_by_role('button', name='Check again', exact=True)).to_have_count(0)
    finally:
        context.close()
