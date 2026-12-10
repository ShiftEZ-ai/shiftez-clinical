"""One panel slot per page (side_panel.ts): a docked panel opened from another panel takes its place at its width with
"‹ Back to …" (Edit session from session details from the Schedule's session panel), the unsaved-changes guard runs
before going back, × closes them all, and a page panel opened while a docked one is open replaces it."""
import re

import pytest
from playwright.sync_api import expect
from .test_browser import browser, live_server, sign_in, navigate, open_rota, pick_view  # noqa: F401

pytestmark = pytest.mark.browser


def visible_panels(page):
    return page.locator('.side-panel:visible')


def open_session_panel(page, w):
    navigate(page, 'planner')
    open_rota(page, w['id'])
    expect(page.locator('.health-pill.checking')).to_have_count(0, timeout=20000)
    pick_view(page, 'Week')
    page.locator('button.pchip').first.click()
    panel = page.locator('.wk-panel')
    expect(panel).to_be_visible()
    return panel


def test_panels_opened_from_a_panel_take_its_place_and_go_back(browser, live_server, h):
    w = h.shift(h.workspace('One slot rota'), people=h.seed['people'][:1])['workspace']
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        session = open_session_panel(page, w)
        title = session.locator('h2').inner_text()
        width = session.bounding_box()['width']
        # One session panel (S-09): the whole session is a mode of the same panel, in the same place.
        session.get_by_role('button', name='Whole session').click()
        session = page.locator('.wk-panel')
        expect(session.get_by_role('heading', name='People', exact=True)).to_be_visible()
        expect(visible_panels(page)).to_have_count(1)
        assert abs(session.bounding_box()['width'] - width) <= 2

        # Edit session from the session panel: a docked editor in the same slot, back to the session.
        session.get_by_role('button', name='Edit session', exact=True).click()
        editor = page.locator('.dock-panel')
        expect(editor.get_by_role('heading', name='Edit session and participants')).to_be_visible()
        expect(visible_panels(page)).to_have_count(1)  # never side by side
        assert abs(editor.bounding_box()['width'] - width) <= 2, 'the same slot, the same width'
        back = editor.get_by_role('button', name=re.compile('^Back to '))
        expect(back).to_be_visible()

        # Unsaved changes: Back asks first; Discard goes back to the session panel, as it was.
        editor.locator('form input[type=text]:visible, form textarea:visible').first.fill('Typed, not saved')
        back.click()
        expect(editor.get_by_role('alert')).to_contain_text('Not saved.')
        editor.get_by_role('button', name='Discard changes').click()
        expect(page.locator('.dock-panel')).to_have_count(0)
        expect(page.locator('.wk-panel').get_by_role('button', name='Edit session', exact=True)).to_be_visible()
        expect(visible_panels(page)).to_have_count(1)

        # × closes every panel in the slot.
        page.locator('.wk-panel').get_by_role('button', name='Edit session', exact=True).click()
        page.locator('.dock-panel').get_by_role('button', name='Close panel').click()
        expect(page.locator('.dock-panel')).to_have_count(0)
        expect(visible_panels(page)).to_have_count(0)
    finally:
        context.close()


def test_a_page_panel_replaces_an_open_docked_panel_after_its_guard(browser, live_server, h):
    w = h.shift(h.workspace('Slot replace rota'), people=h.seed['people'][:1])['workspace']
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'planner')
        open_rota(page, w['id'])
        pick_view(page, 'Week')
        page.locator('#main').get_by_role('button', name='Add session', exact=True).click()
        editor = page.locator('.dock-panel')
        expect(editor.get_by_role('heading', name='Add session')).to_be_visible()
        expect(editor.get_by_role('button', name=re.compile('^Back to'))).to_have_count(0)  # not opened from a panel
        editor.locator('input:not([type=hidden]):not([type=checkbox]):not([type=radio]):visible, textarea:visible').first.fill('Typed')  # Clinics' ticks come first (SR-12)

        # A session opened on the schedule wants the slot: the editor asks first, the session panel waits.
        page.locator('button.pchip').first.click()
        expect(editor.get_by_role('alert')).to_contain_text('Not saved.')
        expect(page.locator('.wk-panel')).to_be_hidden()
        editor.get_by_role('button', name='Discard changes').click()
        expect(page.locator('.dock-panel')).to_have_count(0)
        expect(page.locator('.wk-panel')).to_be_visible()
        expect(visible_panels(page)).to_have_count(1)
    finally:
        context.close()


def test_page_panel_mounts_after_building_and_abandoned_build_never_disturbs_dirty_dock(browser, live_server, h):
    w = h.shift(h.workspace('Mount slot rota'), people=h.seed['people'][:1])['workspace']
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'planner')
        open_rota(page, w['id'])
        pick_view(page, 'Week')
        page.locator('#main').get_by_role('button', name='Add session', exact=True).click()
        editor = page.locator('.dock-panel')
        expect(editor.get_by_role('heading', name='Add session')).to_be_visible()
        editor.locator('input:not([type=hidden]):not([type=checkbox]):not([type=radio]):visible, textarea:visible').first.fill('Unsaved draft text')

        # 1. A page panel created inside an abandoned building page is invalidated immediately and never prompts the dirty dock.
        page.evaluate("""async () => {
          const { el, buildingPage } = await window.importBundle('dom.js');
          const { sidePanel } = await window.importBundle('side_panel.js');
          const abandoned = el('div', { id: 'abandoned-page-build' });
          buildingPage(abandoned);
          const aside = sidePanel(el('aside', { id: 'abandoned-page-panel', 'aria-label': 'Abandoned panel' }, el('h2', {}, 'Abandoned panel')), { key: 'auto-schedule' });
          abandoned.append(aside);
          await Promise.resolve();
          buildingPage(null);
          aside.hidden = true;
          aside.hidden = false;
        }""")
        expect(editor.get_by_role('alert')).to_have_count(0)

        # 2. A page panel built detached inside the active building page coordinates as soon as that page mounts.
        page.evaluate("""async () => {
          const { el, buildingPage } = await window.importBundle('dom.js');
          const { sidePanel } = await window.importBundle('side_panel.js');
          const content = el('div', { id: 'mounted-page-build' });
          buildingPage(content);
          const aside = sidePanel(el('aside', { id: 'mounted-page-panel', 'aria-label': 'Mounted panel' }, el('h2', {}, 'Mounted panel')), { key: 'auto-schedule' });
          content.append(aside);
          await Promise.resolve();
          document.querySelector('#main').append(content);
          buildingPage(null);
        }""")
        expect(editor.get_by_role('alert')).to_contain_text('Not saved.')
        expect(page.locator('#mounted-page-panel')).to_be_hidden()
        editor.get_by_role('button', name='Discard changes').click()
        expect(page.locator('.dock-panel')).to_have_count(0)
        expect(page.locator('#mounted-page-panel')).to_be_visible()
    finally:
        context.close()


def test_a_redraw_begun_before_a_docked_panel_opened_never_closes_it(browser, live_server, h):
    """Issue 3296: on a private draft with Auto-schedule open, a redraw already under way when Merge into rota… is clicked
    mounts its Auto-schedule panel after the merge panel opened. The person's later choice holds the slot: the merge
    panel stays with its preview and the redraw's Auto-schedule panel gives way. Auto-schedule opened after that (the
    person's own step) still replaces the clean merge panel. The redraw is a page build held until after the click."""
    from .test_browser import open_scheduling
    from .test_browser_p2_groups import real_rota, fork, put, run_jobs
    rota, _, _ = real_rota(h)
    draft = fork(h, rota)
    draft = put(h, draft, h.detail(draft)['shifts'][0], h.seed['people'][:2])
    run_jobs(h)  # the checks the edits queued, so the merge is the job the panel waits for
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        open_rota(page, draft['id'])
        bar = page.locator('.planner-bar')
        expect(bar.locator('.rota-status')).to_have_text('Private draft')
        expect(page.locator('.health-pill.checking')).to_have_count(0, timeout=20000)
        open_scheduling(page)

        # A redraw begins while Auto-schedule is open: it builds its Auto-schedule panel; its page is not shown yet.
        page.evaluate("""async () => {
          const { el, buildingPage, whenPageMounts } = await window.importBundle('dom.js');
          const { sidePanel } = await window.importBundle('side_panel.js');
          const content = el('div', { id: 'redraw-under-way' });
          buildingPage(content);
          const aside = el('aside', { id: 'redrawn-auto-panel', 'aria-label': 'Auto-schedule' }, el('h2', {}, 'Auto-schedule'));
          content.append(sidePanel(aside, { key: 'auto-schedule', width: 420, dismiss: () => { aside.hidden = true; } }));
          window.redrawUnderWay = content;
          window.redrawLanded = 'waiting';
          whenPageMounts(aside, () => { window.redrawLanded = 'mounted'; }, () => { window.redrawLanded = 'abandoned'; });
        }""")

        # The person opens Merge into rota…: the docked panel replaces Auto-schedule.
        bar.get_by_role('button', name='Merge into rota…').click()
        panel = page.locator('.dock-panel.merge-panel')
        expect(panel).to_contain_text('Waiting to start')
        expect(page.locator('#auto-panel')).to_be_hidden()

        # The redraw lands after the click.
        landed = page.evaluate("""async () => {
          const { buildingPage } = await window.importBundle('dom.js');
          document.querySelector('#main').append(window.redrawUnderWay);
          buildingPage(null);
          return window.redrawLanded;
        }""")
        assert landed == 'mounted', 'the held redraw mounted its page (not abandoned by another draw)'
        run_jobs(h)
        expect(panel.get_by_role('button', name=re.compile(r'^Merge \d'))).to_be_visible()
        expect(page.locator('#redrawn-auto-panel')).to_be_hidden()
        expect(page.locator('#auto-panel')).to_be_hidden()
        expect(visible_panels(page)).to_have_count(1)

        # Auto-schedule opened now is the person's own later step: it replaces the clean merge panel.
        open_scheduling(page)
        expect(page.locator('.dock-panel.merge-panel')).to_have_count(0)
    finally:
        context.close()
