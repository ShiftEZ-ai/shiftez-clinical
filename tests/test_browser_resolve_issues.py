"""Schedule › Resolve issues: one page for every issue of a draft, opened from the auto-schedule's "Resolve these first",
resolved in batches (Replace with a preview, Remove sessions with a same-button confirm) that patch the table in place,
each with one Undo; read-only for reviewers, closed to staff; desktop and phone (dark)."""
import re
from urllib.parse import urlsplit
import pytest
from playwright.sync_api import expect
from .browser_seed import seeded
from .governance_support import identity
from .test_browser import auto_setup, route_fetch, browser, live_server, sign_in, navigate, open_rota, open_scheduling, wait_held, press_escape, choose, wait_run_created  # noqa: F401
from .test_browser_qa_planner_a2 import settled, cp_server  # noqa: F401

pytestmark = pytest.mark.browser


@seeded
def conflicted(h):
    """Alex works a morning and an afternoon on 4–6 Oct (three rest breaches) and is on annual leave 5–6 Oct (four leave
    issues): a run must keep this work, so it stops with "Resolve these first"."""
    alex = h.seed['people'][0]
    proposal = h.command('coordinator', 'policy.create', {'name': 'Minimum rest', 'owner': 'Test policy owner',
        'source': 'Constructed fixture, not approved hospital policy', 'starts_on': '2020-01-01',
        'definition': {'rule': {'kind': 'min_rest', 'hours': 12}, 'scope': {}, 'severity': 'mandatory', 'exception_allowed': False}})['record']
    rule = h.command('approver', 'policy.activate', {'reason': 'Independent synthetic review'}, proposal['id'], proposal['revision'])['record']
    w = h.workspace('October issues')
    for day in (4, 5, 6):
        w = h.shift(w, f'2026-10-{day:02}T08:00:00+02:00', f'2026-10-{day:02}T12:00:00+02:00', people=[alex])['workspace']
        w = h.shift(w, f'2026-10-{day:02}T13:00:00+02:00', f'2026-10-{day:02}T17:00:00+02:00', people=[alex])['workspace']
    # Recorded after the draft exists: leave binds an existing draft live (no baseline refresh).
    h.command('coordinator', 'availability.record', {'person_id': alex, 'kind': 'recorded_leave', 'leave_type': 'Annual leave',
        'start': '2026-10-05T00:00:00+02:00', 'end': '2026-10-07T00:00:00+02:00', 'private_reason': 'Family medicine congress'})
    w = h.lifecycle(h.detail(w)['workspace'], 'validate')['workspace']
    return w, rule


@seeded
def conflicted_with_gap(h):
    from .test_leave_disclosure import setting
    w, rule = conflicted(h)
    w = h.shift(w, '2026-10-07T08:00:00+02:00', '2026-10-07T12:00:00+02:00', people=[])['workspace']
    w = h.lifecycle(w, 'validate')['workspace']
    setting(h, 'details')
    return w, rule


@seeded
def no_eligible_replacement(h):
    restriction = h.policy({'kind': 'restriction'})  # Applies to every candidate, so nobody may take the duty.
    workspace = h.shift(h.workspace('No eligible replacement'), seed_restricted=True)['workspace']
    return restriction, workspace


def issues_page(page):
    expect(page.locator('#main[data-loaded-view=schedule] .issues-head')).to_be_visible(timeout=20000)
    return page.locator('#main')


def group(main, name):
    return main.locator('tr.dt-group').filter(has_text=name)


def test_kept_meeting_has_the_same_cause_and_actions_in_both_result_sections(browser, cp_server, h):
    from apps.worker.main import process_one

    person = h.seed['people'][0]
    rota = h.shift(h.workspace(), people=[person])['workspace']
    rota = h.shift(rota, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', people=[])['workspace']
    meeting = h.command('coordinator', 'request.create', {'person_id': person, 'kind': 'meeting',
        'start': '2026-10-04T09:00:00+02:00', 'end': '2026-10-04T10:00:00+02:00',
        'private_reason': 'Synthetic meeting'})['record']
    h.command('approver', 'request.decide', {'decision': 'approve', 'reason': 'Approve synthetic meeting'},
              meeting['id'], meeting['revision'])
    context, page = sign_in(browser, cp_server, 'coordinator', route=f"planner/{rota['id']}")
    try:
        open_scheduling(page)
        panel = page.locator('#auto-panel')
        auto_setup(panel)
        panel.get_by_label('Keep existing assignments', exact=True).check()
        panel.get_by_role('button', name='Run auto-schedule', exact=True).click()
        wait_run_created(page)
        process_one(h.app.state.engine)

        source = panel.get_by_role('region', name='Resolve these first').locator('.issue-card').filter(
            has=page.get_by_role('button', name=re.compile(r'^Pick someone else instead of ')))
        expect(source).to_be_visible(timeout=15000)
        still = panel.get_by_role('region', name='In the saved draft')  # the run kept it there: what to do is the draft's
        expect(still.locator('.issue-card strong')).to_have_text(source.locator('strong').inner_text())
        for name in (r'^Pick someone else instead of ', r'^Remove .* from this session$'):
            expect(still.get_by_role('button', name=re.compile(name))).to_be_visible()
        expect(still.get_by_role('button', name='Change the rule')).to_have_count(0)
        panel.get_by_role('button', name='Review latest result', exact=True).click()
        dialog = page.get_by_role('dialog', name='Auto-schedule results')
        expect(dialog).to_be_visible()
        expect(dialog.get_by_role('button', name=re.compile(r'^(Pick someone else|Remove .* from this session)'))).to_have_count(0)
    finally:
        context.close()


def test_two_sessions_too_many_at_one_place_are_one_entry_and_show_marks_their_whole_cell(browser, cp_server, h):
    """G12: the two entries read word for word the same, and "Show on schedule" gave only a thin ring on one small pill."""
    from apps.worker.main import process_one

    kind = h.get('admin', '/api/catalogues')['location_types'][0]['id']
    room = h.configure('locations', {'name': 'Synthetic single room', 'starts_on': '2020-01-01', 'capacity': 1,
                                     'location_type_id': kind})['record']['id']
    rota = h.workspace('One room twice')
    h.seed['locations'].append(room)
    for _ in range(2):
        rota = h.shift(rota, people=[], location=len(h.seed['locations']) - 1)['workspace']
    context, page = sign_in(browser, cp_server, 'coordinator', route=f"planner/{rota['id']}")
    try:
        open_scheduling(page)
        panel = page.locator('#auto-panel')
        panel.get_by_role('button', name='Run auto-schedule', exact=True).click()
        wait_run_created(page)
        process_one(h.app.state.engine)
        cards = panel.get_by_role('region', name='Resolve these first').locator('.issue-card')
        expect(cards).to_have_count(1, timeout=15000)
        expect(cards.locator('strong').first).to_have_text(re.compile(r' · 2 sessions$'))
        cards.get_by_role('button', name='Show on schedule', exact=True).click()
        cell = page.locator('#main .wk-cell:has(.issue-spot)')
        expect(cell).to_have_count(1)
        assert cell.evaluate("n => getComputedStyle(n).animationName") == 'issue-cell'
    finally:
        context.close()


def test_resolve_from_auto_schedule_replace_with_preview_undo_and_remove(browser, cp_server, h):
    from sqlalchemy import select
    from apps.api import models as m
    from apps.api.db import transaction
    from apps.worker.main import process_one
    w, rule = conflicted(h)
    context, page = sign_in(browser, cp_server, 'coordinator', route='planner')
    try:
        settled(page)
        open_scheduling(page)
        auto_setup(page.locator('#auto-panel'))
        page.get_by_label('Keep existing assignments', exact=True).check()  # keep every assignment
        page.get_by_role('button', name='Run auto-schedule', exact=True).click()
        expect(page.locator('#auto-panel').get_by_role('progressbar')).to_be_visible()  # drawn as soon as Run is pressed
        wait_run_created(page)  # the worker can only take the run once job.create has answered
        process_one(h.app.state.engine)
        found = page.locator('#auto-panel').get_by_role('region', name='Resolve these first')
        expect(found).to_be_visible(timeout=15000)
        found.get_by_role('button', name='Open Fix list', exact=True).click()
        # The Fix list first, beside this rota on a desk (openIssues, d413c4189); its All checks view is the table.
        expect(page.get_by_role('region', name='Fix list', exact=True)).to_be_visible()
        assert 'edit=' + w['id'] in page.url
        navigate(page, f'schedule/issues?draft={w["id"]}&view=checks')

        main = issues_page(page)
        expect(main.get_by_role('heading', name='All checks · October', exact=True)).to_be_visible()
        # The Fix list's level words, never "issue" or "Mandatory" (#2270): the search, the count and the saved views.
        expect(main.get_by_role('searchbox', name='Search checks', exact=True)).to_be_visible()
        expect(page.locator('.dt-count').filter(has_text=re.compile(r'must fix|could improve')).first).to_be_attached()
        expect(page.locator('.dt-count').filter(has_text='issue')).to_have_count(0)
        main.locator('button.dt-saved').click()
        for name in ('All', 'Must fix', 'Could improve'):
            expect(page.get_by_role('menuitemradio', name=re.compile(f'^{name}'))).to_have_count(1)
        page.keyboard.press('Escape')
        # A view saved before the level words (filter "Mandatory") still matches: it reads as Must fix (#2270).
        page.evaluate("""() => {const k = Object.keys(localStorage).find(k => k.startsWith('rota.table.') && k.endsWith('resolve-issues'));
            const v = JSON.parse(localStorage.getItem(k)); v.filters = {severity: ['Mandatory']}; localStorage.setItem(k, JSON.stringify(v));}""")
        page.reload()
        main = issues_page(page)
        expect(page.get_by_role('button', name=re.compile(r'^Saved views: Must fix'))).to_be_visible()
        expect(main.locator('tbody tr[data-row]').first).to_be_visible()
        main.locator('button.dt-saved').click()
        page.get_by_role('menuitemradio', name=re.compile('^All')).click()
        expect(main.locator('.issues-counts')).to_contain_text(re.compile(r'^\d+ open · 0 resolved$'))
        expect(main.get_by_role('list', name='Open issues by reason')).to_have_count(0)  # the groups say the reasons, once
        leave = group(main, 'On leave or away')
        expect(leave).to_be_visible()
        expect(main.locator('tbody tr[data-row]').filter(has_text='Annual').first).to_contain_text('5–6 Oct')
        page.evaluate("document.querySelector('.issues-head').dataset.mark = 'kept'")  # a reload would drop this

        # Select the whole leave group, preview the replacements, apply them as one batch.
        leave.get_by_role('checkbox', name='Select all On leave or away', exact=True).check()
        bar = page.get_by_role('toolbar', name='Bulk actions')
        expect(bar).to_contain_text('4 issues selected')
        bar.get_by_role('button', name='Replace…').click()
        banner = main.locator('.issues-preview')
        expect(banner).to_contain_text(re.compile(r'Replace with best available · \d of 4 have someone free who no rule stops'))
        expect(main.locator('td[data-col=fix]').filter(has_text=re.compile('^→ (Staff 02\\(test\\)|Staff 03\\(test\\))$')).first).to_be_visible()
        banner.get_by_role('button', name=re.compile(r'^Apply \d replacements?$')).click()
        # The run above left its proposal waiting: a draft edit asks first, as every draft edit does then.
        guard = page.get_by_role('dialog', name='Edit the draft now?')
        expect(guard).to_contain_text('checked again before you apply it')
        guard.get_by_role('button', name='Edit anyway', exact=True).click()
        expect(main.locator('.issues-counts')).to_contain_text(re.compile(r'[1-9]\d* resolved'))
        expect(main.locator('td[data-col=fix]').filter(has_text='Replaced by').first).to_be_visible()
        expect(group(main, 'Resolved')).to_be_visible()
        assert page.evaluate("document.querySelector('.issues-head').dataset.mark") == 'kept', 'patched in place, not reloaded'
        assert not any(p['person_id'] == h.seed['people'][0] for s in h.detail(w)['shifts'] if s['start'].startswith('2026-10-05')
                       for p in s['participants'])

        # One Undo puts the whole batch back. The run above made the worker live (its heartbeat), so this assignment-only
        # Undo answers before its complete check and queues that check for the worker (issue 3276): until the worker runs
        # it, the counts are the reply's own and say so. Then the page is drawn from the checked rota (issue 3334).
        page.locator('.toast').last.get_by_role('button', name='Undo').click()
        main = issues_page(page)
        expect(page.locator('.toast').filter(has_text='Undone')).to_contain_text('Checking the rota…')
        expect(main.locator('.issues-counts')).to_contain_text(' · Checking…')
        with transaction(h.app.state.engine) as db:
            assert db.scalar(select(m.Job.id).where(m.Job.kind == 'validation', m.Job.status == 'queued')), \
                'the complete check waits for the worker'
        for _ in range(5):  # the worker runs what the Undo queued
            if not process_one(h.app.state.engine):
                break
        expect(main.locator('.issues-counts')).to_contain_text(' · 0 resolved', timeout=15000)

        # Remove a session: it acts at once (Undo in the draft, D42).
        rest = group(main, rule['name'])
        rest.get_by_role('checkbox', name=f'Select all {rule["name"]}', exact=True).check()
        remove = page.get_by_role('toolbar', name='Bulk actions').get_by_role('button', name='Remove sessions')
        before = len(h.detail(w)['shifts'])
        remove.click()
        expect(main.locator('td[data-col=fix]').filter(has_text='Session removed').first).to_be_visible()
        assert len(h.detail(w)['shifts']) < before
    finally:
        context.close()


def test_undo_applies_in_place_with_one_request_keeping_scroll_selection_and_focus(browser, live_server, h):
    """Undo patches the table from its reply as the batch did: no page, session or list reload (one request: the undo
    itself), the main pane keeps its scroll, the selection stays and focus stays on the checkbox it was on. Resolved rows
    cannot be selected: no checkbox, and select-all and group boxes leave them out."""
    w, rule = conflicted(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 600},
                            route=f'schedule/issues?draft={w["id"]}&view=checks')
    try:
        main = issues_page(page)
        counts = main.locator('.issues-counts')
        total = int(re.match(r'(\d+) open', counts.inner_text()).group(1))
        bar = page.get_by_role('toolbar', name='Bulk actions')
        group(main, 'On leave or away').get_by_role('checkbox', name='Select all On leave or away', exact=True).check()
        bar.get_by_role('button', name='Unassign').click()
        expect(counts).not_to_contain_text(' · 0 resolved')
        left = int(re.match(r'(\d+) open', counts.inner_text()).group(1))
        assert left < total

        # Resolved rows have no checkbox; select-all takes only the open ones (the counts agree).
        resolved = group(main, 'Resolved')
        expect(resolved).to_be_visible()
        expect(resolved.get_by_role('checkbox')).to_have_count(0)
        expect(main.locator('tbody tr[data-row]').filter(has=page.locator('td[data-col=fix] .muted')).get_by_role('checkbox')).to_have_count(0)
        main.get_by_role('checkbox', name='Select all checks shown', exact=True).check()
        expect(bar).to_contain_text(f'{left} issues selected')
        bar.get_by_role('button', name='Clear selection').click()

        # One open row selected and focused, the main pane scrolled: Undo keeps all three.
        page.evaluate("document.querySelector('.issues-head').dataset.mark = 'kept'")
        box = group(main, rule['name']).locator('xpath=following-sibling::tr[@data-row][1]').get_by_role('checkbox')
        name = box.get_attribute('aria-label')
        box.check()
        box.focus()
        scroll = main.locator('.dt-body > .table-scroll')
        scroll.evaluate('n => { n.scrollTop = 200; }')
        scrolled = scroll.evaluate('n => n.scrollTop')
        assert scrolled > 0
        sent = []
        # The navigation counts (app.ts BADGE_SOURCES: the Schedule's rota list, the waiting requests) follow the live
        # stream after any rota change, the batch's or the Undo's, whenever its pulse lands: before or after this check
        # on a loaded runner. They are not the Undo reading the page again; the page mark below proves no reload.
        nav_counts = ('/api/workspaces?limit=50&offset=0', '/api/requests/all?status=waiting&limit=1')
        page.on('request', lambda r: sent.append(r.url) if '/api/' in r.url and not re.search(r'/api/(pulse|events)', r.url)
                and not r.url.endswith(nav_counts) else None)
        page.locator('.toast').filter(has_text='issues resolved').get_by_role('button', name='Undo').dispatch_event('click')
        expect(page.locator('.toast').filter(has_text='Undone')).to_be_visible()
        expect(counts).to_contain_text(f'{total} open · 0 resolved')
        expect(group(main, 'Resolved')).to_have_count(0)
        assert len(sent) <= 1, sent
        assert page.evaluate("document.querySelector('.issues-head').dataset.mark") == 'kept', 'patched in place, not reloaded'
        again = main.get_by_role('checkbox', name=name, exact=True)
        expect(again).to_be_checked()
        expect(again).to_be_focused()
        expect(bar).to_contain_text('1 issue selected')
        # Undo removes the batch's new issues and the Resolved group, so the page gets shorter and the browser clamps the
        # scroll to the new end: kept means as far as the page still goes, never back to the top.
        end = scroll.evaluate('n => n.scrollHeight - n.clientHeight')
        assert end > 0 and scroll.evaluate('n => n.scrollTop') == min(scrolled, end)
    finally:
        context.close()


def test_undo_of_a_batch_that_brought_new_issues_patches_the_page_to_what_a_reload_shows(browser, live_server, h):
    """A batch can change issues it did not select: replacing Alex's leave puts Jordan or Taylor over an advisory weekly
    hours rule (a new issue, named after the replacement). Undo takes that issue away again: the patched page (counts,
    reasons, rows and their state) equals a fresh load, with no stray "Resolved" row (seen on dev in rc.10)."""
    w, _ = conflicted(h)
    h.policy({'kind': 'max_hours', 'hours': 2, 'window': 'week'}, severity='advisory')
    w = h.refresh_draft_baseline(h.detail(w)['workspace'])  # the rule is newer than the draft's baseline
    w = h.lifecycle(w, 'validate')['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', route=f'schedule/issues?draft={w["id"]}&view=checks')

    def view(main):
        rows = main.locator('tbody tr[data-row]')
        return (main.locator('.issues-counts').inner_text(),
                sorted(zip(rows.evaluate_all('rs => rs.map(r => r.dataset.row)'), rows.locator('td[data-col=fix]').all_inner_texts())))
    try:
        main = issues_page(page)
        fresh = view(main)
        main.get_by_role('checkbox', name='Select all On leave or away', exact=True).check()
        page.get_by_role('toolbar', name='Bulk actions').get_by_role('button', name='Replace…').click()
        main.locator('.issues-preview').get_by_role('button', name=re.compile(r'^Apply \d replacements?$')).click()
        expect(page.locator('.toast').filter(has_text=re.compile(r'issues? resolved · \d+ new issues?'))).to_be_visible()
        page.get_by_role('button', name='Undo last batch', exact=True).click()
        expect(page.locator('.toast').filter(has_text='Undone')).to_be_visible()
        expect(main.locator('.issues-counts')).to_contain_text(' · 0 resolved')
        patched = view(main)
        page.reload()
        assert patched == view(issues_page(page)) == fresh
    finally:
        context.close()


@pytest.mark.parametrize('viewport', [{'width': 1440, 'height': 900}, {'width': 390, 'height': 844}], ids=['desktop', 'phone'])
def test_the_last_batch_keeps_its_undo_after_the_message_goes(browser, live_server, h, viewport):
    """A batch's message waits while the pointer is on it (WCAG 2.2.1) and then goes; "Undo last batch" stays in the
    header until it is used (or the next batch, or leaving the page)."""
    w, rule = conflicted(h)
    phone = viewport['width'] < 720
    context, page = sign_in(browser, live_server, 'coordinator', viewport,
                            route=f'schedule/issues?draft={w["id"]}&view=checks',
                            **({'color_scheme': 'dark'} if phone else {}))
    try:
        main = issues_page(page)
        counts = main.locator('.issues-counts')
        total = int(re.match(r'(\d+) open', counts.inner_text()).group(1))
        undo_batch = page.get_by_role('button', name='Undo last batch', exact=True)
        expect(undo_batch).to_have_count(0)
        main.get_by_role('checkbox', name='Select all On leave or away', exact=True).check()
        bar = page.get_by_role('toolbar', name='Bulk actions')
        if phone:  # secondary actions fold into ⋯ More on a phone
            bar.get_by_role('button', name='More actions').click()
            page.get_by_role('menu', name='More actions').get_by_role('menuitem', name='Unassign').click()
        else:
            bar.get_by_role('button', name='Unassign').click()
        toast = page.locator('.toast').filter(has_text='issues resolved')
        expect(toast).to_be_visible()
        expect(undo_batch).to_be_visible()
        toast.hover()
        page.clock.run_for(20000)  # held while pointed at
        expect(toast).to_be_visible()
        page.mouse.move(1, 1)
        page.clock.run_for(20000)
        expect(toast).to_have_count(0)
        expect(undo_batch).to_be_visible()  # the Undo outlives its message
        undo_batch.click()
        expect(counts).to_contain_text(f'{total} open · 0 resolved')
        expect(undo_batch).to_have_count(0)
    finally:
        context.close()


def test_the_last_batch_keeps_its_undo_when_the_page_redraws(browser, live_server, h):
    """Issue 2204: a redraw of the same rota's page (here the reconnect's full refresh; in CI the 10 s live check after
    the batch) draws the header anew, and "Undo last batch" is drawn with it, still undoing that batch."""
    w, _ = conflicted(h)
    context, page = sign_in(browser, live_server, 'coordinator', route=f'schedule/issues?draft={w["id"]}&view=checks')
    try:
        main = issues_page(page)
        counts = main.locator('.issues-counts')
        total = int(re.match(r'(\d+) open', counts.inner_text()).group(1))
        undo_batch = page.get_by_role('button', name='Undo last batch', exact=True)
        main.get_by_role('checkbox', name='Select all On leave or away', exact=True).check()
        page.get_by_role('toolbar', name='Bulk actions').get_by_role('button', name='Unassign').click()
        expect(page.locator('.toast').filter(has_text='issues resolved')).to_be_visible()
        expect(undo_batch).to_be_visible()
        main.locator('.issues-head').evaluate("head => head.setAttribute('data-drawn-before', '')")
        connection = page.locator('#connection')
        context.set_offline(True)
        page.evaluate("window.dispatchEvent(new Event('offline'))")
        expect(connection).to_have_attribute('aria-label', 'Offline · retrying')
        context.set_offline(False)
        page.evaluate("window.dispatchEvent(new Event('online'))")  # the reconnect owes a full redraw of the page
        expect(connection).to_have_attribute('aria-label', 'Connected', timeout=20000)
        expect(main.locator('.issues-head[data-drawn-before]')).to_have_count(0, timeout=20000)
        issues_page(page)
        expect(undo_batch).to_be_visible()
        undo_batch.click()
        expect(counts).to_contain_text(f'{total} open · 0 resolved')
        expect(undo_batch).to_have_count(0)
    finally:
        context.close()


def test_phone_dark_cards_select_a_group(browser, live_server, h):
    w, _ = conflicted(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 390, 'height': 844},
                            color_scheme='dark', route=f'schedule/issues?draft={w["id"]}&view=checks')
    try:
        main = issues_page(page)
        expect(main.locator('.dt-card').first).to_be_visible()  # cards on a phone
        main.get_by_role('checkbox', name='Select all On leave or away', exact=True).check()
        bar = page.get_by_role('toolbar', name='Bulk actions')
        expect(bar).to_contain_text('4 issues selected')
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1'), 'no sideways scroll'
        # The bar fits its list without scrolling sideways: secondary actions fold into ⋯ More, still one tap away.
        assert bar.evaluate('b => b.scrollWidth <= b.clientWidth + 1'), 'every action in the bar is visible'
        expect(bar.get_by_role('button', name='Replace…')).to_be_visible()
        expect(bar.get_by_role('button', name='Remove sessions')).to_be_visible()
        bar.get_by_role('button', name='More actions').click()
        expect(page.get_by_role('menu', name='More actions').get_by_role('menuitem', name='Unassign')).to_be_visible()
    finally:
        context.close()


@pytest.mark.parametrize('width', [1440, 390], ids=['desktop', 'phone'])
def test_reason_groups_and_session_cards_keep_the_reason_in_its_group(browser, live_server, h, width):
    from apps.api.services.issues import issue_key
    w, rule = conflicted_with_gap(h)
    gap = next(f for f in w['validation']['findings'] if f['code'] == 'COVERAGE_GAP' and f['start'].startswith('2026-10-07'))
    shift = next(s for s in h.detail(w)['shifts'] if s['id'] == gap['shift_id'])
    clinic = next(s['name'] for s in h.get('coordinator', '/api/catalogues')['services'] if s['id'] == shift['service_ids'][0])
    explanation = f'{clinic} places are free but not assigned: Needs 1; 3 possible, 0 assigned'
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': width, 'height': 844},
                            route=f'schedule/issues?draft={w["id"]}&view=checks',
                            **({'color_scheme': 'dark'} if width == 390 else {}))
    try:
        main = issues_page(page)
        expect(main.get_by_role('heading', name='All checks · October', exact=True)).to_be_visible()
        # The reasons are the groups (no second row of reason pills above them, cut off on a phone).
        expect(main.get_by_role('list', name='Open issues by reason')).to_have_count(0)
        expect(main.get_by_role('checkbox', name='Select all Minimum rest', exact=True)).to_be_visible()
        reason = 'Fewer people than the minimum — this session still needs someone'

        if width == 1440:
            main.get_by_role('button', name='View settings', exact=True).click()
            page.get_by_role('dialog', name='View settings', exact=True).get_by_role('radio', name='Cards', exact=True).click()
            page.keyboard.press('Escape')
        card = main.locator(f'.dt-card[data-row="{issue_key(gap)}"]')
        # With the server's cause groups the page opens grouped by cause, whose heading names the reason too: the card
        # does not repeat it.
        more = main.get_by_role('button', name=re.compile(r'^Show \d+ more in .*Fewer people than the minimum'))
        if more.count():
            more.click()
        expect(card.locator('.dt-card-line')).to_contain_text(explanation)
        expect(card).not_to_contain_text(reason)
        # Grouped by Reason, each card leaves its reason to the group heading as well.
        choose(main, 'Group', 'Group by', 'Reason')
        more = main.get_by_role('button', name=re.compile(r'^Show \d+ more in Fewer people than the minimum'))
        if more.count():
            more.click()
        expect(card.locator('.dt-card-title')).to_have_text(f'{shift["type_snapshot"]["name"]} · {clinic} · Wed 7 Oct 2026 · 08:00–12:00')
        expect(card).not_to_contain_text(reason)
        expect(card.locator('.dt-card-line')).to_contain_text(explanation)
        rest = main.locator('.dt-card').filter(has_text='1 h rest (needs 12 h)').first
        expect(rest.locator('.dt-card-line')).to_contain_text('Staff 01(test) · Minimum rest not met · 1 h rest (needs 12 h)')
        assert rest.locator('.dt-card-line').inner_text().count('Minimum rest not met') == 1
        leave = main.locator('.dt-card').filter(has_text='Annual').first
        expect(leave.locator('.dt-card-line')).to_contain_text('Staff 01(test) Annual · 5–6 Oct · Family medicine congress')

        # Changing the saved collection grouping must retain the explanation on each card.
        main.get_by_role('button', name='Group: Reason', exact=True).click()
        page.get_by_role('dialog', name='Group', exact=True).get_by_role('button', name='Remove grouping', exact=True).click()
        page.keyboard.press('Escape')
        expect(card.locator('.dt-card-title')).not_to_contain_text(reason)
        expect(card.locator('.dt-card-line')).to_contain_text(reason)
        expect(card.locator('.dt-card-line')).to_contain_text(explanation)
        expect(rest.locator('.dt-card-line')).to_contain_text('Staff 01(test) · Minimum rest · Minimum rest not met · 1 h rest (needs 12 h)')

        main.get_by_role('button', name='Group', exact=True).click()
        page.get_by_role('menu', name='Group by', exact=True).get_by_role('menuitemradio', name='Person', exact=True).click()
        editor = page.get_by_role('dialog', name='Group', exact=True)
        editor.get_by_role('button', name='+ Add subgroup', exact=True).click()
        editor.get_by_label('Then by', exact=True).select_option('reason')
        page.keyboard.press('Escape')
        assert rest.locator('.dt-card-line').inner_text().count('Minimum rest not met') == 1
        main.get_by_role('button', name=re.compile(r'^View settings')).click()
        page.get_by_role('dialog', name='View settings', exact=True).get_by_role('radio', name='Board', exact=True).click()
        page.keyboard.press('Escape')
        # Boards only draw the first grouping: the cards must carry the missing second-level reason.
        expect(main.locator('.dt-lane').filter(has_text='Staff 01(test)').locator('header').first).to_contain_text('Staff 01(test)')
        expect(card.locator('.dt-card-line')).to_contain_text(reason)
        expect(card.locator('.dt-card-line')).to_contain_text(explanation)
        expect(rest.locator('.dt-card-line')).to_contain_text('Staff 01(test) · Minimum rest · Minimum rest not met · 1 h rest (needs 12 h)')
    finally:
        context.close()


@pytest.mark.parametrize('width', [1440, 390], ids=['desktop', 'phone'])
@pytest.mark.parametrize('catalogue', [False, True], ids=['legacy-rule', 'catalogue-rule'])
def test_missing_rule_name_uses_the_rule_type_label_without_ids(browser, live_server, h, width, catalogue):
    w, rule = conflicted(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': width, 'height': 844})
    try:
        def omit_name(route):
            response = route_fetch(route)
            data = response.json()
            if 'policies' not in data:  # the lean boot read: the rules arrive with the deferred lists
                return route.fulfill(response=response)
            policy = next(p for p in data['policies'] if p['id'] == rule['id'])
            policy.pop('name')
            if catalogue:
                policy['definition']['rule'] = {'kind': 'catalogue', 'id': 'rest_between_duties'}
            route.fulfill(response=response, json=data)
        page.route(re.compile(r'/api/catalogues(\?|$)'), omit_name)
        page.reload(wait_until='domcontentloaded')
        navigate(page, f'schedule/issues?draft={w["id"]}&view=checks')
        main = issues_page(page)
        label = 'Rest between duties' if catalogue else 'Minimum rest'
        expect(main.get_by_role('checkbox', name='Select all ' + label, exact=True)).to_be_visible()
        expect(main).not_to_contain_text(rule['id'])
        if width == 1440:
            expect(main.locator('td[data-col=rule]').filter(has_text=label).first).to_be_visible()
    finally:
        context.close()


@pytest.mark.parametrize('role', ['approver', 'auditor'])
def test_reviewers_read_the_issues_without_changing_them(browser, live_server, h, role):
    w, _ = conflicted(h)
    context, page = sign_in(browser, live_server, role, route=f'schedule/issues?draft={w["id"]}&view=checks')
    try:
        main = issues_page(page)
        expect(main.locator('.issues-counts')).to_contain_text('read only')
        expect(main.locator('tbody tr[data-row]').first).to_be_visible()
        expect(main.get_by_role('checkbox')).to_have_count(0)
        expect(page.get_by_role('toolbar', name='Bulk actions')).to_have_count(0)
    finally:
        context.close()


def test_a_programme_lead_reads_issues_and_why_without_deciding_or_private_details(browser, live_server, h):
    """Issue 2263: a programme lead reads a checked draft. Every reply the page gets is searched, not only what it draws."""
    from .test_leave_disclosure import setting
    alex = h.seed['people'][0]
    record = next(p for p in h.get('admin', '/api/catalogues')['people'] if p['id'] == alex)
    # Letters that no id, hash, time or number holds: digits alone occur in them by chance.
    hidden = {'work_email': 'synthetic.private@example.org', 'work_extension': 'zqx-extension', 'staff_number': 'zqx-staff-number'}
    directory = {'work_phone': 'zqx-phone', 'pager': 'zqx-pager'}  # Everyone may read these, but only there.
    h.configure('people', {'display_name': record['display_name'], **hidden, **directory}, alex, record['revision'])
    w, _ = conflicted_with_gap(h)
    setting(h, 'type')  # the default: planners read the leave's type and dates, not its note
    identity(h, 'lead', ['programme_lead'])
    private = [*hidden.values(), 'Family medicine congress']
    decide = re.compile(r'^(Apply|Accept|Fix(?! list)|Undo|Replace|Remove|Assign|Allow once|Approve|Submit)\b')
    context, page = sign_in(browser, live_server, 'lead')
    replies = []

    def keep(route):  # before the page gets it: the browser drops an answer that the page stops waiting for
        replies.append(reply := [urlsplit(route.request.url).path, None])
        answer = route_fetch(route)
        reply[1] = answer.text()
        route.fulfill(response=answer)
    page.route(re.compile(r'/api/(?!events)'), keep)
    try:
        page.reload(wait_until='domcontentloaded')  # so every answer is kept, from the first one on
        navigate(page, f'schedule/issues?draft={w["id"]}&view=checks')
        main = issues_page(page)
        expect(main.locator('tbody tr[data-row]').first).to_be_visible()
        expect(group(main, 'On leave or away')).to_be_visible()
        expect(main.get_by_role('checkbox')).to_have_count(0)
        expect(main.get_by_role('cell').get_by_role('button', name=decide)).to_have_count(0)  # not the "Fix" column's heading
        expect(page.get_by_role('toolbar', name='Bulk actions')).to_have_count(0)

        open_rota(page, w['id'])
        page.get_by_role('button', name=re.compile(r'^1 open place on .*\b7 Oct 2026')).click()
        page.get_by_role('tab', name='Why', exact=True).click()
        expect(page.get_by_role('region', name=re.compile(r'^Could work here'))).to_be_visible()
        expect(page.get_by_role('button', name=decide)).to_have_count(0)
        for text in private:
            expect(page.get_by_text(text)).to_have_count(0)
        page.unroute_all(behavior='wait')
        assert '/api/planner/why' in [path for path, _ in replies], replies
        assert not [path for path, body in replies if body is None], 'every answer must be read'
        assert any(path.endswith('/parts') for path, _ in replies), [path for path, _ in replies]
        found = [(path, text, body[max(0, body.index(text) - 40):body.index(text) + len(text) + 40])
                 for path, body in replies for text in (*private, *directory.values()) if text in body
                 and not (text in directory.values() and path in ('/api/directory', '/api/catalogues'))]
        assert not found, found
    finally:
        context.close()
    current = h.detail(w)['workspace']
    for kind in ('workspace.submit', 'workspace.publish'):
        h.command('lead', kind, {'reason': 'Not a programme lead decision'}, w['id'], current['revision'], status=403)
    # A lead can hold a review step, so approving is refused by the step: tried where it could count, on a submitted rota.
    ready = h.shift(h.workspace('Submitted rota', '2026-11-01', '2026-11-08'), '2026-11-01T08:00:00+02:00', '2026-11-01T12:00:00+02:00')
    ready = h.lifecycle(ready['workspace'], 'submit')['workspace']
    refused = h.command('lead', 'workspace.approve', {'reason': 'Not a programme lead decision'}, ready['id'], ready['revision'], status=403)
    assert refused['error']['code'] == 'REVIEW_STEP_ROLE' and h.detail(ready)['workspace']['status'] == 'submitted'
    h.command('lead', 'job.create', {'workspace_id': w['id'], 'kind': 'generation'}, revision=current['revision'], status=403)
    assert h.detail(w)['workspace']['revision'] == current['revision']


def test_staff_cannot_open_rota_issues(browser, live_server, h):
    w, _ = conflicted(h)
    context, page = sign_in(browser, live_server, 'staff')
    try:
        page.evaluate("key => { location.hash = '#' + key; }", f'schedule/issues?draft={w["id"]}&view=checks')
        expect(page.locator('#main[data-loaded-view=restricted]')).to_contain_text('Restricted page')  # the shared page (SW3-C-12)
    finally:
        context.close()


def test_the_issues_list_scrolls_with_the_window_on_a_desktop(browser, live_server, h):
    """The Schedule page is a fixed-height planner; Resolve issues is a list, so the window scrolls it (a mouse wheel
    reaches the last issue)."""
    w, _ = conflicted(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 520},
                            route=f'schedule/issues?draft={w["id"]}&view=checks')
    try:
        main = issues_page(page)
        last = main.locator('tbody tr[data-row]').last
        expect(last).not_to_be_in_viewport()
        page.mouse.move(700, 400)
        for _ in range(10):
            page.mouse.wheel(0, 600)
        expect(last).to_be_in_viewport()
    finally:
        context.close()


def test_a_restricted_schedule_is_not_stretched_to_the_window(browser, live_server):
    """Anything on the Schedule page that is not the planner (Restricted page, an error) keeps its natural height."""
    context, page = sign_in(browser, live_server, 'credentialer')
    try:
        page.evaluate("location.hash = 'schedule'")
        restricted = page.locator('#main .empty-state').filter(has=page.get_by_role('heading', name='Restricted page'))
        expect(restricted).to_be_visible()
        assert restricted.bounding_box()['height'] < 300, 'the message and its button stay together'
    finally:
        context.close()


@pytest.mark.parametrize('historical_exception_flag', [False, True], ids=['current-safety', 'historical-safety'])
def test_issue_words_cards_and_actions_that_do_not_apply(browser, live_server, h, historical_exception_flag):
    """Each row says its issue once (the reason says how the rule is broken, the Rule column names it; overlapping
    duties are not "-4 h rest"); a phone card shows the leave dates and note (department setting: details); actions that
    do not apply to the selection say so without asking the server; rules that keep people safe get no empty exception
    form; Esc cancels a preview; the toast counts every issue a batch resolved."""
    from .test_leave_disclosure import setting
    w, rule = conflicted(h)  # rest keeps people safe and never permits exceptions
    if historical_exception_flag:
        from apps.api import models as m
        from apps.api.db import transaction
        # Historical storage may predate the safety contract; its old flag must grant no exception.
        with transaction(h.app.state.engine, write=True) as db:
            stored = db.get(m.Policy, rule['id'])
            stored.definition = {**stored.definition, 'exception_allowed': True}
    alex = h.seed['people'][0]
    w = h.shift(w, '2026-10-07T08:00:00+02:00', '2026-10-07T12:00:00+02:00', people=[alex])['workspace']
    w = h.shift(w, '2026-10-07T10:00:00+02:00', '2026-10-07T14:00:00+02:00', people=[alex])['workspace']
    w = h.lifecycle(h.detail(w)['workspace'], 'validate')['workspace']
    setting(h, 'details')
    # A phone card shows the leave's dates and note.
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 390, 'height': 844},
                            route=f'schedule/issues?draft={w["id"]}&view=checks')
    try:
        main = issues_page(page)
        card = main.locator('.dt-card').filter(has_text='Annual').first
        expect(card).to_contain_text('5–6 Oct · Family medicine congress')
    finally:
        context.close()
    context, page = sign_in(browser, live_server, 'coordinator', route=f'schedule/issues?draft={w["id"]}&view=checks')
    try:
        main = issues_page(page)
        rest = main.locator('tbody tr[data-row]').filter(has_text=rule['name'])
        reason = rest.first.locator('td[data-col=reason] .issue-reason')
        expect(reason.locator(':scope > span')).to_have_text('Minimum rest not met')
        expect(reason.locator('small')).to_have_text('Mandatory · 1 h rest (needs 12 h)')
        assert reason.inner_text().count('Minimum rest') == 1
        expect(main.locator('td[data-col=reason]').filter(has_text='overlaps another duty (needs 12 h between)')).not_to_have_count(0)
        expect(main.locator('td[data-col=reason]').filter(has_text=re.compile(r'-\d+ h rest'))).to_have_count(0)
        # Checkboxes are named by person, issue and session, not just "—" or a name shared by many rows.
        expect(main.get_by_role('checkbox', name=re.compile(r'^Select Staff 01\(test\) · On leave or away · .*Mon 5 Oct'))).not_to_have_count(0)

        posts = []
        page.on('request', lambda r: posts.append(r.url) if r.method == 'POST' else None)
        bar = page.get_by_role('toolbar', name='Bulk actions')
        # Open places have no person: they offer Find someone… (the fill panel), never a Replace or Unassign that fails.
        gaps = group(main, 'Fewer people than the minimum')
        if gaps.count():
            gaps.get_by_role('checkbox').first.check()
            expect(bar.get_by_role('button', name='Unassign')).to_have_count(0)
            expect(bar.get_by_role('button', name='Replace…')).to_have_count(0)
            expect(bar.get_by_role('button', name='Find someone…')).to_be_visible()
            bar.get_by_role('button', name='Clear selection').click()
        # A rest rule keeps people safe: no exception form with nothing in it.
        group(main, rule['name']).get_by_role('checkbox', name=f'Select all {rule["name"]}', exact=True).check()
        before_exception = h.snapshot(w)
        # A stored historical flag on a safety rule grants nothing: Exception… is not offered, as for a current safety rule (G-36).
        expect(bar.get_by_role('button', name='Exception…')).to_have_count(0)
        expect(page.get_by_role('dialog')).to_have_count(0)
        assert not [u for u in posts if '/api/commands' in u], posts
        assert h.snapshot(w) == before_exception

        # Esc cancels a preview; the toast counts every issue the batch resolved (the rest issue went with the leave).
        bar.get_by_role('button', name='Clear selection').click()
        group(main, 'On leave or away').get_by_role('checkbox', name='Select all On leave or away', exact=True).check()
        bar.get_by_role('button', name='Replace…').click()
        banner = main.locator('.issues-preview')
        expect(banner).to_be_visible()
        press_escape(page)
        expect(banner).to_be_hidden()
        bar.get_by_role('button', name='Unassign').click()
        expect(main.locator('.issues-counts')).not_to_contain_text(' · 0 resolved')
        resolved = int(re.search(r'(\d+) resolved', main.locator('.issues-counts').inner_text()).group(1))
        assert resolved > 4, 'the leave rows and the rest issues that went with them'
        expect(page.locator('.toast').filter(has_text='issues resolved').first).to_contain_text(f'{resolved} issues resolved')
    finally:
        context.close()


@pytest.mark.parametrize('width,scheme', [(1440, 'light'), (390, 'dark')])
def test_zero_candidate_replace_focuses_cancel_and_escape_keeps_selection_without_writes(browser, live_server, h, width, scheme):
    from .test_browser_rule_catalogue import bar_action
    restriction, workspace = no_eligible_replacement(h)
    finding = next(f for f in workspace['validation']['findings'] if f['code'] == 'RESTRICTION' and f['rule_id'] == restriction['id'])
    key = '|'.join(str(finding.get(k) or '') for k in ('code', 'rule_id', 'shift_id', 'person_id', 'start'))
    before = h.snapshot(workspace)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': width, 'height': 900},
                            color_scheme=scheme, route=f'schedule/issues?draft={workspace["id"]}&view=checks')
    commands = []
    page.on('request', lambda request: commands.append(request.post_data_json)
            if request.method == 'POST' and request.url.endswith('/api/commands') else None)
    try:
        main = issues_page(page)
        record = main.locator(f'[data-row="{key}"]')
        record.get_by_role('checkbox').check()
        bar = page.get_by_role('toolbar', name='Bulk actions')
        expect(bar).to_contain_text('1 issue selected')
        with page.expect_response(lambda response: response.url.endswith('/api/planner/issues/replace-preview')) as preview:
            bar_action(page, 'Replace…')
        assert preview.value.status == 200
        assert preview.value.json()['replaceable'] == 0
        banner = main.locator('.issues-preview')
        expect(banner).to_be_visible()
        expect(banner.get_by_role('button', name='Apply 0 replacements', exact=True)).to_be_disabled()
        cancel = banner.get_by_role('button', name='Cancel', exact=True)
        expect(cancel).to_be_focused()
        press_escape(page)  # focus is on Cancel
        expect(banner).to_be_hidden()
        expect(record.get_by_role('checkbox')).to_be_checked()
        expect(bar).to_contain_text('1 issue selected')
        assert not commands
        assert h.snapshot(workspace) == before
    finally:
        context.close()


def test_accepted_advisory_issues_leave_the_footer_warnings(browser, live_server, h):
    from apps.api.services.issues import issue_key
    from .test_resolve_issues import leave_rota, issues, resolve
    from .test_browser import open_rota
    h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, severity='advisory')
    w = leave_rota(h)
    advisory = [issue_key(f) for f in issues(h, w) if f['severity'] != 'error']
    assert advisory
    resolve(h, w, 'accept', advisory)
    context, page = sign_in(browser, live_server, 'coordinator', route=f"planner/{w['id']}")
    try:
        expect(page.locator('.app-footer .health-pill.err:not(.score-pill)')).to_be_visible()
        expect(page.locator('.app-footer .health-pill.info')).to_have_count(0)  # every warning was accepted
    finally:
        context.close()



def test_revealed_issues_clear_selection_and_undo_stay_clickable_beside_the_toast(browser, live_server, h):
    """A shown skeleton must not make the fixed selection bar scroll into an actionable toast."""
    w, _ = conflicted(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 600})
    try:
        held = []
        route_url = '**/api/workspaces/' + w['id'] + '?view=schedule'
        page.route(route_url, lambda route: held.append(route))
        page.evaluate("id=>location.hash='schedule/issues?view=checks&draft='+id", w['id'])
        wait_held(page, held)
        skeleton = page.locator('#main .loading.page-sk')
        expect(skeleton).to_be_visible()
        expect(skeleton).not_to_have_class(re.compile(r'\bsk-wait\b'))
        page.route(route_url, lambda route: route.continue_())
        for route in held:
            route.continue_()
        main = issues_page(page)
        revealed = main.locator('.issues-list.fade-in')
        expect(revealed).to_be_visible()
        counts = main.locator('.issues-counts')
        total = int(re.match(r'(\d+) open', counts.inner_text()).group(1))
        bar = page.get_by_role('toolbar', name='Bulk actions')
        group(main, 'On leave or away').get_by_role('checkbox', name='Select all On leave or away', exact=True).check()
        bar.get_by_role('button', name='Unassign', exact=True).click()
        toast = page.locator('.toast').filter(has_text='issues resolved')
        expect(toast).to_be_visible()
        main.get_by_role('checkbox', name='Select all checks shown', exact=True).check()
        clear = bar.get_by_role('button', name='Clear selection', exact=True)
        clear.scroll_into_view_if_needed()
        clear.click()
        expect(bar).to_be_hidden()
        # Expiring the message must not be what allowed the preceding real pointer click to work.
        expect(toast).to_be_visible()
        toast.get_by_role('button', name='Undo', exact=True).click()
        expect(counts).to_contain_text(f'{total} open · 0 resolved')
    finally:
        context.close()


def test_mandatory_person_row_has_replace_on_the_row(browser, live_server, h):
    """SR-20: a person breaking a mandatory rule has Replace… on the row (previewed first), not only in the bulk bar."""
    w, rule = conflicted(h)
    context, page = sign_in(browser, live_server, 'coordinator', route=f'schedule/issues?draft={w["id"]}&view=checks')
    try:
        main = issues_page(page)
        row = main.locator('tbody tr[data-row]').filter(has_text=rule['name']).first
        row.get_by_role('button', name='Replace…', exact=True).click()
        expect(main.locator('.issues-preview')).to_be_visible()
    finally:
        context.close()


def test_session_level_rows_name_their_session(browser, live_server, h):
    """LIVE-44: an issue about a session (no person) names the session where the person goes and says what is wrong in
    full, never "—" with "Breaks an advisory rule"."""
    w, _ = conflicted(h)
    w = h.shift(h.detail(w)['workspace'], '2026-10-08T08:00:00+02:00', '2026-10-08T12:00:00+02:00', people=[])['workspace']
    w = h.lifecycle(h.detail(w)['workspace'], 'validate')['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', route=f'schedule/issues?draft={w["id"]}&view=checks')
    try:
        main = issues_page(page)
        rows = main.locator('tbody tr[data-row]').filter(has=page.get_by_role('button', name='Find someone…', exact=True))
        expect(rows.first).to_be_visible()
        expect(rows.first.locator('td[data-col=person]')).not_to_have_text('—')
        expect(rows.first.locator('td[data-col=reason]')).not_to_contain_text('Breaks an')
    finally:
        context.close()


def test_all_checks_and_its_undo_say_a_queued_check_is_pending_until_it_runs(browser, live_server, h):
    """Issue 3276: with a live worker an assignment-only Undo answers before its complete check, which waits in the queue
    (DESIGN.md: eligible assignment saves can finish before some limits are checked). Until it runs, the counts are the
    reply's own: the line says "Checking…" and the Undo message never says "checked again"; once the worker runs it, the
    counts are the checked rota's."""
    from sqlalchemy import select
    from apps.api import models as m
    from apps.api.db import transaction
    from apps.worker.main import process_one
    from .test_be18_command_latency import worker_up
    w, _ = conflicted(h)
    context, page = sign_in(browser, live_server, 'coordinator', route=f'schedule/issues?draft={w["id"]}&view=checks')
    try:
        main = issues_page(page)
        counts = main.locator('.issues-counts')
        expect(counts).to_have_text(re.compile(r'^\d+ open · 0 resolved$'))
        total = int(re.match(r'(\d+) open', counts.inner_text()).group(1))
        worker_up(h)  # a recent heartbeat: the server queues complete checks for the worker
        main.get_by_role('checkbox', name='Select all On leave or away', exact=True).check()
        page.get_by_role('toolbar', name='Bulk actions').get_by_role('button', name='Unassign').click()
        expect(counts).not_to_contain_text(' · 0 resolved')

        page.get_by_role('button', name='Undo last batch', exact=True).click()
        undone = page.locator('.toast').filter(has_text='Undone')
        expect(undone).to_contain_text('Checking the rota…')
        expect(undone).not_to_contain_text('checked again')
        expect(counts).to_contain_text(' · Checking…')
        with transaction(h.app.state.engine) as db:
            assert db.scalar(select(m.Job.id).where(m.Job.kind == 'validation', m.Job.status == 'queued')), \
                'the complete check waits for the worker'

        for _ in range(5):  # the worker runs what the edits queued
            if not process_one(h.app.state.engine):
                break
        expect(counts).to_have_text(re.compile(rf'^{total} open · 0 resolved$'), timeout=15000)
    finally:
        context.close()


def test_replace_preview_says_when_the_stand_in_leads_the_team(browser, live_server, h):
    """Whoever covers a team lead takes that over too, and the preview says so before anything is saved."""
    from .test_cover_takes_over import _led
    w = _led(h)
    h.command('coordinator', 'availability.record', {
        'person_id': h.seed['people'][0], 'kind': 'recorded_leave', 'leave_type': 'Annual leave',
        'start': '2026-10-04T00:00:00+02:00', 'end': '2026-10-05T00:00:00+02:00', 'private_reason': 'Conference'})
    w = h.lifecycle(h.detail(w)['workspace'], 'validate')['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', route=f'schedule/issues?draft={w["id"]}&view=checks')
    try:
        main = issues_page(page)
        main.locator('tbody tr').get_by_role('button', name='Replace…', exact=True).first.click()
        expect(main.locator('td[data-col=fix]').filter(has_text='→').first).to_contain_text('leads the team')
    finally:
        context.close()
