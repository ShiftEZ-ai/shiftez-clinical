"""Playwright browser regression tests at 390px and 1440px in light and dark modes:
1. Phone Schedule Agenda disambiguates colliding short names across coordinator and auditor published schedules.
2. Desktop Staff Schedule docked detail panel keeps the collection toolbar on one row, omits redundant Week chip time
   prefixes while preserving non-redundant times, and renders the docked session Key clearly separated after Checks."""
import pytest
from playwright.sync_api import expect

from .legend_guard import assert_legend_matches
from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401
from .test_browser_qa_planner import clinic
from .test_browser_requests import day, published
from .test_browser_schedule_views import close_popover, view_settings

pytestmark = pytest.mark.browser
DESKTOP = {'width': 1440, 'height': 900}
PHONE = {'width': 390, 'height': 844}


def _publish_colliding_names(h):
    """Published week with two pairs of colliding short names and one unique colleague (cleared test names only)."""
    names = (
        'Dr Keiko Al Cooper',
        'Dr Kopofiku Al Cooper',
        'Dr Fictional Diego Lewis',
        'Dr Fictional Avery Lewis',
        'Dr Fictional Avery Example',
    )
    ids = []
    for n in names:
        pid = (h.configure('people', {'display_name': n}).get('record') or {})['id']
        h.command('coordinator', 'membership.create', {'person_id': pid, 'starts_on': '2020-01-01', 'category_id': h.seed['category']})
        h.command('credentialer', 'eligibility.create', {'person_id': pid, 'service_id': h.seed['services'][0], 'starts_on': '2020-01-01'})
        ids.append(pid)
    typ = clinic(h)
    w = h.workspace('Published agenda names rota', '2026-10-04', '2026-10-11')
    w = h.shift(w, '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00', people=[ids[0], ids[1]], typ=typ)['workspace']
    w = h.shift(w, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', people=[ids[2], ids[4]], typ=typ)['workspace']
    w = h.shift(w, '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00', people=[ids[3]], typ=typ)['workspace']
    h.publish(w)


@pytest.mark.parametrize('role', ['coordinator', 'auditor'])
def test_phone_agenda_disambiguates_colliding_short_names_in_light_and_dark(browser, live_server, h, role):
    """At 390px in light and dark modes, coordinator and auditor published Schedule Agendas expand colliding short names
    via distinctNames while keeping unique colleagues in short form."""
    _publish_colliding_names(h)
    context, page = sign_in(browser, live_server, role, viewport=PHONE, color_scheme='light')
    try:
        for scheme in ('light', 'dark'):
            page.emulate_media(color_scheme=scheme)
            navigate(page, 'schedule/week/2026-10-04?edit=none')
            agenda = page.locator('#schedule-view .ag')
            expect(agenda.locator('.ag-item').first).to_be_visible()
            people_texts = agenda.locator('.ag-item [data-part="people"]').all_inner_texts()
            joined = ' | '.join(people_texts)
            # Same initial + trailing word on same row expands to given + family.
            assert 'Dr Keiko Al Cooper' in joined and 'Dr Kopofiku Al Cooper' in joined, (role, scheme, people_texts)
            assert 'Dr K. Al Cooper' not in joined, (role, scheme, people_texts)
            # Same initial + given + trailing word across separate days expands to full name.
            assert 'Dr Fictional Diego Lewis' in joined and 'Dr Fictional Avery Lewis' in joined, (role, scheme, people_texts)
            assert 'Dr F. Lewis' not in joined, (role, scheme, people_texts)
            # Non-colliding colleague stays short.
            assert 'Dr F. Example' in joined, (role, scheme, people_texts)
            # No horizontal overflow and valid legend.
            assert page.evaluate('document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1')
            assert_legend_matches(page, root='#schedule-view')
    finally:
        context.close()


def _toolbar_geometry(page):
    return page.locator('.planner-toolbar').evaluate("""bar => {
      const items = [...bar.children].filter(n => !n.classList.contains('grow') && n.getBoundingClientRect().height > 0);
      const boxes = items.map(n => {
        const r = n.getBoundingClientRect();
        return {cls: n.className, left: Math.round(r.left), right: Math.round(r.right),
                mid: Math.round((r.top + r.bottom) / 2), width: Math.round(r.width)};
      });
      return {
        barRight: Math.round(bar.getBoundingClientRect().right),
        barOverflow: bar.scrollWidth > bar.clientWidth + 1,
        boxes,
      };
    }""")


def test_desktop_staff_docked_schedule_toolbar_chip_and_session_key_in_light_and_dark(browser, live_server, h):
    """At 1440px in light and dark modes with the docked duty panel open:
    - Staff Schedule toolbar stays compact on one row (both unpinned rail and pinned sidebar) with Search in place.
    - Staff Week chips avoid redundant time prefixes when the row header displays time, and restore time when hidden.
    - Docked session Key sits clearly labelled at the bottom of the panel, never floating between People and Checks."""
    published(h)
    staff_ctx, page = sign_in(browser, live_server, 'staff', viewport=DESKTOP, color_scheme='light')
    try:
        for scheme in ('light', 'dark'):
            page.emulate_media(color_scheme=scheme)
            navigate(page, f'schedule/week/{day()}')
            chip_btn = page.locator('.wk-grid .pchip:not(.gap)').first
            chip_name = chip_btn.locator('.pchip-name')
            expect(chip_name).to_be_visible()
            # Row header already shows 08:00–12:00, so chip shows location cleanly without repeating the time prefix.
            expect(page.locator('.wk-rowhead .wk-fact-time').first).to_contain_text('08:00')
            expect(chip_name).to_have_text('North consulting room')

            chip_btn.click()
            dock = page.locator('.dock-panel .wk-session')
            expect(dock).to_be_visible()

            # Check single-row toolbar geometry with docked panel open in both rail and pinned sidebar states.
            for nav_state in ('rail', 'pinned'):
                page.evaluate("s => { document.querySelector('.shell').dataset.nav = s; }", nav_state)
                page.evaluate("() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
                geom = _toolbar_geometry(page)
                assert not geom['barOverflow'], (scheme, nav_state, geom)
                mids = [b['mid'] for b in geom['boxes']]
                assert max(mids) - min(mids) <= 4, f'Toolbar wrapped unexpectedly ({scheme}, {nav_state}): {geom}'
                classes = [b['cls'] for b in sorted(geom['boxes'], key=lambda b: b['left'])]
                nav_i = next(i for i, c in enumerate(classes) if 'wk-nav' in c)
                search_i = next(i for i, c in enumerate(classes) if 'dt-search-wrap' in c)
                first_tool_i = next(i for i, c in enumerate(classes) if 'dt-tool' in c and 'dt-saved' not in c)
                assert nav_i < search_i < first_tool_i, (scheme, nav_state, classes)

            page.evaluate("() => { document.querySelector('.shell').dataset.nav = 'rail'; }")
            # Narrow docked Week chip remains readable (not truncated down to "08:00–12:00 · N…").
            expect(chip_name).to_have_text('North consulting room')
            expect(chip_name).not_to_contain_text('08:00')

            # Docked session panel Key is clearly labelled and passes the legend guard.
            expect(dock.locator('.wk-session-key > .wk-h3')).to_have_text('Key')
            assert_legend_matches(page, root='.dock-panel .wk-session')

            # Non-redundant case: hiding row details restores time on the Week chip clearly, then showing Time drops it again.
            bar = page.locator('.planner-toolbar')
            view_settings(bar, 'Properties').get_by_role('button', name='Hide all', exact=True).click()
            close_popover(page)
            expect(page.locator('.wk-rowhead .wk-fact')).to_have_count(0)
            expect(chip_name).to_contain_text('08:00')
            expect(chip_name).to_contain_text('North consulting room')
            view_settings(bar, 'Properties').get_by_role('button', name='Show Time · row detail', exact=True).click()
            close_popover(page)
            expect(page.locator('.wk-rowhead .wk-fact-time').first).to_be_visible()
            expect(chip_name).to_have_text('North consulting room')
    finally:
        staff_ctx.close()

    # Coordinator published docked session panel (both People and Checks shown): Key sits after Checks, never between them.
    coord_ctx, page = sign_in(browser, live_server, 'coordinator', viewport=DESKTOP, color_scheme='light')
    try:
        for scheme in ('light', 'dark'):
            page.emulate_media(color_scheme=scheme)
            navigate(page, f'schedule/week/{day()}?edit=none')
            page.locator('.wk-grid .pchip:not(.gap)').first.click()
            dock = page.locator('.dock-panel .wk-session')
            expect(dock).to_be_visible()
            order = dock.evaluate("""box => [...box.children]
              .filter(n => !n.hidden && getComputedStyle(n).display !== 'none')
              .map(n => ({tag: n.tagName, cls: n.className, text: n.textContent.trim(), top: Math.round(n.getBoundingClientRect().top)}))""")
            headings = [x['text'] for x in order if x['tag'] == 'H3']
            assert headings == ['People', 'Checks'], (scheme, order)
            people_i = next(i for i, x in enumerate(order) if x['cls'] == 'wk-people')
            checks_i = next(i for i, x in enumerate(order) if x['tag'] == 'H3' and x['text'] == 'Checks')
            key_i = next(i for i, x in enumerate(order) if 'wk-session-key' in x['cls'])
            assert checks_i == people_i + 1, f'Nothing may sit between People and Checks ({scheme}): {order}'
            assert key_i > checks_i and order[key_i]['top'] > order[checks_i]['top'], (scheme, order)
            expect(dock.locator('.wk-session-key > .wk-h3')).to_have_text('Key')
            assert_legend_matches(page, root='.dock-panel .wk-session')
    finally:
        coord_ctx.close()
