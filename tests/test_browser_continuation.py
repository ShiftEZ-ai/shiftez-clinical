"""The later draft check in an auto-schedule review: the review offers the drafts that read this one as their earlier
draft (and no other), checks the chosen suggestions against the one picked, says whether the later draft can still be
scheduled, drops the answer when the selection or either draft changes, and leaves Apply chosen as the way to the draft.
Coordinator, keyboard, desktop 1440 and phone 390. The preview is answered here, as the server would: the harness runs
the legacy engine, where the check is refused (its CP-SAT answers are covered by the server's own tests)."""
import json
import time

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, open_rota, open_scheduling, route_fetch, sign_in, wait_run_created  # noqa: F401
from .test_browser_cp_sat import _check_after_apply, _joins

pytestmark = pytest.mark.browser
FRAMES = "new Promise(done => requestAnimationFrame(() => requestAnimationFrame(done)))"


def answer_previews(page, revisions):
    """The preview as the server answers it: a stale revision is refused, every suggestion conflicts, fewer fit."""
    sent = []

    def preview(route):
        body = route.request.post_data_json
        sent.append(body)
        if (body['earlier_revision'], body['later_revision']) != tuple(revisions):
            route.fulfill(status=409, content_type='application/json',
                          body=json.dumps({'error': {'code': 'STALE_REVISION', 'message': 'A draft changed.'}}))
            return
        every = 'addition_indexes' not in body['proposal']
        route.fulfill(status=200, content_type='application/json', body=json.dumps({
            'status': 'requirements_conflict' if every else 'feasible', 'solver_status': 'INFEASIBLE' if every else 'OPTIMAL',
            'earlier_revision': body['earlier_revision'], 'later_revision': body['later_revision']}))
    page.route('**/api/planner/continuation-preview', preview)
    return sent


def live_changes(page):
    """A live pulse naming the given changes, once; returns when the page has read it."""
    queued = []

    def pulse(route):
        reply = route_fetch(route)
        body = reply.json()
        if queued:
            body['changes'] = queued.pop(0)
        route.fulfill(response=reply, body=json.dumps(body))
    page.route('**/api/pulse', pulse)

    def say(changes, seconds=30):
        queued.append(changes)
        deadline = time.monotonic() + seconds
        while queued and time.monotonic() < deadline:
            page.evaluate("window.dispatchEvent(new Event('online'))")
            page.evaluate(FRAMES)
        assert not queued, 'the page never read the live change'
    return say


@pytest.mark.parametrize('view', [{'width': 1440, 'height': 1000}, {'width': 390, 'height': 844}], ids=['1440', '390'])
def test_check_the_later_draft_before_applying_chosen_suggestions(browser, live_server, h, view):
    from apps.worker.main import process_one
    w = h.shift(h.workspace('Earlier draft'), people=[])['workspace']
    w = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', people=[])['workspace']
    later = h.workspace('Later draft', '2026-10-11', '2026-10-18')
    later = h.command('coordinator', 'workspace.context', {'context_draft_id': w['id'], 'reason': 'Set context draft'},
                      later['id'], later['revision'])['workspace']
    decoy = h.workspace('Unlinked draft', '2026-10-11', '2026-10-18')
    context, page = sign_in(browser, live_server, 'coordinator', viewport=view)
    revisions = [w['revision'], later['revision']]
    sent, say = answer_previews(page, revisions), live_changes(page)
    try:
        navigate(page, 'planner')
        open_scheduling(page)
        open_rota(page, w['id'])
        page.get_by_role('button', name='Run auto-schedule', exact=True).click()
        wait_run_created(page)
        process_one(h.app.state.engine)
        page.get_by_role('button', name='Review latest result', exact=True).click(timeout=15000)
        dialog = page.get_by_role('dialog', name='Auto-schedule results')
        rows = dialog.locator('.dt-card' if view['width'] < 720 else '.dt-table tbody tr')  # phone: cards
        expect(rows).to_have_count(2)
        revisions[0] = h.detail(w)['workspace']['revision']  # the earlier draft as the review reads it
        # Only the draft linked to this one is offered, and as the sole match it is already chosen.
        picker = dialog.get_by_label('Later draft')
        expect(picker).to_have_value(later['id'])
        expect(picker.locator('option')).to_have_count(1)
        assert decoy['id'] not in picker.inner_html()
        check = dialog.get_by_role('button', name='Check the later draft', exact=True)
        conflict = dialog.get_by_text('The later draft cannot be scheduled with these suggestions', exact=True)
        fits = dialog.get_by_text('The later draft can still be scheduled', exact=True)
        # Keyboard: every suggestion (none named: all, as Apply sends) conflicts with the later draft.
        check.focus()
        page.keyboard.press('Enter')
        expect(conflict).to_be_visible()
        assert 'addition_indexes' not in sent[-1]['proposal'] and sent[-1]['proposal']['job_id']
        assert (sent[-1]['earlier_revision'], sent[-1]['later_workspace_id'], sent[-1]['later_revision']) == (
            revisions[0], later['id'], later['revision'])
        # Another selection is another question: the answer goes, and the check asks about the chosen one.
        rows.nth(0).locator('input.bulk-check').uncheck()
        expect(conflict).to_have_count(0)
        check.click()
        expect(fits).to_be_visible()
        assert len(sent[-1]['proposal']['addition_indexes']) == 1
        dialog.locator('summary', has_text='Run details').click()
        expect(dialog.get_by_text('Later draft check: solver status OPTIMAL', exact=True)).to_be_visible()
        # A change to an unrelated draft keeps the answer; one to either draft it was about drops it.
        say([{'scope': 'workspace', 'id': decoy['id']}])
        say([])  # a poll starts only once the one before it is read: the decoy's change has been seen
        expect(fits).to_be_visible()
        say([{'scope': 'workspace', 'id': w['id']}])
        expect(fits).to_have_count(0)
        expect(dialog.get_by_text('Later draft check: solver status OPTIMAL', exact=True)).to_be_hidden()
        check.click()
        expect(fits).to_be_visible()
        later = h.shift(later, start='2026-10-12T08:00:00+02:00', end='2026-10-12T12:00:00+02:00', people=[])['workspace']
        revisions[1] = later['revision']
        say([{'scope': 'workspace', 'id': later['id']}])
        expect(fits).to_have_count(0)
        # The page may still hold the earlier revision: the refusal reads both drafts again and Check again sends them.
        check.click()
        again = dialog.get_by_role('button', name='Check again', exact=True)
        expect(fits.or_(again)).to_be_visible()
        if again.is_visible():
            again.click()
        expect(fits).to_be_visible()
        assert sent[-1]['later_revision'] == later['revision']
        # Advisory: Apply chosen is still the way to the draft, and the review reads as it always does after it.
        joined = _joins(page)
        dialog.get_by_role('button', name='Apply chosen (1 of 2)', exact=True).click()
        expect(page.get_by_text('Suggestions applied to the draft.')).to_be_visible()
        _check_after_apply(page, h, w['id'], joined)
        assert sum(bool(s['participants']) for s in h.detail(w)['shifts']) == 1
        expect(page.get_by_text('1 added · 0 removed', exact=True)).to_be_visible()
        assert not h.detail(later)['shifts'][0]['participants']  # the check wrote nothing to the later draft
    finally:
        context.close()
