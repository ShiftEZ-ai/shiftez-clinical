"""Issue 422: a run whose worker stops says so (panel and footer strip), with Cancel as the safe way out, and says so no
more once the worker answers again; a run restarted after a lost worker says which attempt it is on. The job list and
the rota summary are the real API's, with the running job's marks and the worker's liveness written in by the test
(the server's side is tested in tests/test_job_search_control_record.py and the worker's own tests)."""
import re
from datetime import timedelta

import pytest
from playwright.sync_api import expect

from packages.domain.time import now as clock_now
from .test_browser import browser, live_server, open_rota, route_fetch, sign_in  # noqa: F401
from .test_browser_cp_sat import cp_server  # noqa: F401
from .test_browser_autoschedule_live import Stream, rota

pytestmark = pytest.mark.browser
DESKTOP = {'width': 1440, 'height': 900}


class Worker:
    """The rota summary's worker liveness as the test sets it; counts the summary reads the page makes."""
    def __init__(self, page, origin, workspace_id):
        self.liveness = {'worker_liveness': 'running', 'worker_heartbeat_max_age_seconds': 60}
        self.reads = 0
        page.route(re.compile(re.escape(origin + '/api/workspaces/' + workspace_id + '/summary') + r'(\?.*)?$'), self.answer)

    def answer(self, route):
        self.reads += 1
        response = route_fetch(route)
        body = response.json()
        route.fulfill(response=response, json={**body, **self.liveness})


def running(browser, server, h):
    w, _ = rota(h, [(4, 8, []), (5, 8, [])], name='Liveness run')
    h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'generation'}, revision=w['revision'])
    context, page = sign_in(browser, server, 'coordinator', viewport=DESKTOP)
    worker = Worker(page, server, w['id'])
    stream = Stream(page, server, w['id'])
    return context, page, stream, worker, w


def ago(seconds):
    return (clock_now() - timedelta(seconds=seconds)).isoformat()


def test_a_stopped_worker_is_said_with_cancel_and_cleared_when_it_answers_again(browser, cp_server, h):
    context, page, stream, worker, w = running(browser, cp_server, h)
    try:
        # Its last heartbeat ten minutes ago, against a 60 s limit.
        stream.extra = {'attempts': 1, 'started_at': ago(900), 'heartbeat_at': ago(600)}
        open_rota(page, w['id'])
        panel = page.locator('#auto-panel')
        expect(panel).to_be_visible()
        progress = panel.locator('.auto-progress')
        expect(progress).to_have_attribute('data-liveness', 'stalled')
        expect(progress).to_have_class(re.compile(r'\bis-stalled\b'))
        expect(panel.locator('.auto-liveness-badge')).to_have_text('Worker not responding')
        expect(panel.locator('.auto-liveness-note')).to_contain_text(
            re.compile(r'The scheduling worker stopped responding \(last update 10 min( \d+ s)? ago\)\. '
                       r'Cancelling leaves the draft unchanged'))
        expect(panel.get_by_role('button', name='Cancel auto-schedule', exact=True)).to_be_visible()
        # "You can keep working" is not said of a run nobody is working on, and no "up to … left" countdown.
        expect(panel.locator('.auto-keep-working')).to_have_count(0)
        expect(progress.locator('.auto-time')).not_to_contain_text('left')
        expect(progress.get_by_role('progressbar', name='Auto-schedule progress')).to_have_attribute(
            'aria-valuetext', re.compile(r', Worker not responding$'))
        strip = page.locator('.app-footer .asl-strip')
        expect(strip).to_have_class(re.compile(r'\bis-stalled\b'))
        expect(strip.locator('.asl-liveness')).to_contain_text('Worker not responding')

        # The worker beats again: the warning goes from the panel and the footer.
        stream.extra = {'attempts': 1, 'started_at': ago(900), 'heartbeat_at': clock_now().isoformat()}
        expect(progress).to_have_attribute('data-liveness', 'active', timeout=30_000)
        expect(panel.locator('.auto-liveness-badge')).to_have_count(0)
        expect(panel.locator('.auto-liveness-note')).to_have_count(0)
        expect(panel.locator('.auto-keep-working')).to_be_visible()
        expect(strip).not_to_have_class(re.compile(r'\bis-stalled\b'))
        expect(strip.locator('.asl-liveness')).to_be_hidden()
    finally:
        context.close()


def test_a_worker_the_summary_says_is_down_stalls_the_run_even_with_a_recent_heartbeat(browser, cp_server, h):
    context, page, stream, worker, w = running(browser, cp_server, h)
    try:
        worker.liveness = {'worker_liveness': 'not_responding', 'worker_heartbeat_max_age_seconds': 60}
        stream.extra = {'attempts': 1, 'started_at': ago(30), 'heartbeat_at': ago(5)}
        open_rota(page, w['id'])
        panel = page.locator('#auto-panel')
        expect(panel.locator('.auto-progress')).to_have_attribute('data-liveness', 'stalled')
        expect(panel.locator('.auto-liveness-badge')).to_have_text('Worker not responding')
        expect(panel.locator('.auto-head')).to_contain_text('worker not responding')
    finally:
        context.close()


def test_a_run_restarted_after_a_lost_worker_says_its_attempt(browser, cp_server, h):
    context, page, stream, worker, w = running(browser, cp_server, h)
    try:
        lost = {'attempts': 2, 'error_code': 'WORKER_LEASE_EXPIRED'}
        stream.extra = {**lost, 'started_at': ago(20), 'heartbeat_at': ago(2)}
        open_rota(page, w['id'])
        panel = page.locator('#auto-panel')
        progress = panel.locator('.auto-progress')
        expect(progress).to_have_attribute('data-liveness', 'active')
        expect(panel.locator('.auto-head')).to_contain_text('running · attempt 2')
        expect(progress.locator('.auto-liveness')).to_contain_text('Restarted · attempt 2')
        expect(progress.locator('.auto-liveness')).to_contain_text('Recovered after previous worker stopped responding')
        expect(page.locator('.app-footer .asl-strip .asl-liveness')).to_contain_text('Restarted · attempt 2')

        # Requeued again after its second worker was lost: waiting to restart as attempt 3, Cancel still safe.
        stream.extra = {**lost, 'status': 'queued', 'started_at': None, 'heartbeat_at': None, 'progress': None}
        expect(panel.locator('.auto-head')).to_contain_text('restarting · attempt 3', timeout=30_000)
        expect(panel.locator('.auto-liveness-note')).to_contain_text(
            'Previous attempt stopped responding. Queued to restart as attempt 3. Cancelling leaves the draft unchanged.')
        expect(panel.locator('.auto-stage')).to_contain_text('Waiting for the scheduler to restart')
        expect(panel.get_by_role('button', name='Cancel auto-schedule', exact=True)).to_be_visible()
    finally:
        context.close()


def test_a_healthy_run_reads_the_worker_summary_far_less_often_than_the_job(browser, cp_server, h):
    """The liveness read is throttled (20 s while healthy), not one rota summary per job poll."""
    context, page, stream, worker, w = running(browser, cp_server, h)
    try:
        stream.extra = {'attempts': 1, 'started_at': ago(5), 'heartbeat_at': ago(1)}
        open_rota(page, w['id'])
        expect(page.locator('#auto-panel .auto-progress')).to_have_attribute('data-liveness', 'active')
        before_jobs, before_summary = stream.reads, worker.reads
        stream.wait_reads(page, 8)
        assert stream.reads - before_jobs >= 8
        assert worker.reads - before_summary <= 2, (stream.reads - before_jobs, worker.reads - before_summary)
    finally:
        context.close()


def test_skewed_browser_clock_keeps_healthy_run_active_and_strip_status_clears_on_recovery(browser, cp_server, h):
    """A browser clock well ahead of the server does not falsely stall a live run, and strip status text clears on recovery."""
    context, page, stream, worker, w = running(browser, cp_server, h)
    try:
        # Browser wall clock already 10 min ahead of the server on initial load (without disturbing timers).
        page.clock.set_system_time(clock_now() + timedelta(minutes=10))
        stream.extra = {'attempts': 1, 'started_at': ago(5), 'heartbeat_at': ago(1)}
        open_rota(page, w['id'])
        panel = page.locator('#auto-panel')
        progress = panel.locator('.auto-progress')
        strip = page.locator('.app-footer .asl-strip')
        expect(progress).to_have_attribute('data-liveness', 'active')
        expect(strip.get_by_role('status')).to_have_text('Step 2 of 5: Preparing')

        # Shift the browser wall clock another 20 min ahead mid-run while the job keeps reporting a fresh server heartbeat.
        page.clock.set_system_time(clock_now() + timedelta(minutes=30))
        stream.extra = {'attempts': 1, 'started_at': ago(10), 'heartbeat_at': ago(1)}
        stream.wait_reads(page, 2)
        expect(progress).to_have_attribute('data-liveness', 'active')
        expect(panel.locator('.auto-liveness-badge')).to_have_count(0)
        expect(strip).not_to_have_class(re.compile(r'\bis-stalled\b'))
        expect(strip.get_by_role('status')).to_have_text('Step 2 of 5: Preparing')

        # A genuine stall surfaces in strip status, and recovery on the same step clears it back cleanly.
        stream.extra = {'attempts': 1, 'started_at': ago(900), 'heartbeat_at': ago(600)}
        expect(strip.get_by_role('status')).to_have_text('Step 2 of 5: Preparing. Worker not responding', timeout=30_000)
        stream.extra = {'attempts': 1, 'started_at': ago(900), 'heartbeat_at': clock_now().isoformat()}
        expect(strip.get_by_role('status')).to_have_text('Step 2 of 5: Preparing', timeout=30_000)
    finally:
        context.close()
