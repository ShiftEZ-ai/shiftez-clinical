"""Accessibility and front-end resource regressions that are cheap to check in a real browser."""
import re
import pytest
from playwright.sync_api import expect
from .test_browser import PAGE_LOAD_MS, browser, fonts_ready, live_server, sign_in, navigate, save_dialog  # noqa: F401

pytestmark = pytest.mark.browser
CONTROLS = {'button', 'link', 'textbox', 'searchbox', 'combobox', 'checkbox', 'radio', 'switch', 'tab', 'menuitem', 'option', 'spinbutton', 'slider', 'listbox'}


def unnamed_controls(page):
    """Controls the browser's own accessibility tree gives no name (what a screen reader would announce as just "button")."""
    cdp = page.context.new_cdp_session(page)
    try:
        nodes = cdp.send('Accessibility.getFullAXTree')['nodes']
        bad = [n for n in nodes if not n.get('ignored') and (n.get('role') or {}).get('value') in CONTROLS
               and not ((n.get('name') or {}).get('value') or '').strip()]
        out = []
        for n in bad[:5]:
            node = cdp.send('DOM.resolveNode', {'backendNodeId': n['backendDOMNodeId']})['object']
            out.append(cdp.send('Runtime.callFunctionOn', {'objectId': node['objectId'], 'returnByValue': True,
                                                          'functionDeclaration': 'function(){return this.outerHTML.slice(0,200)}'})['result']['value'])
        return out
    finally:
        cdp.detach()


def test_every_control_on_key_pages_has_an_accessible_name(browser, live_server, h):
    w = h.shift(h.workspace('Named controls'), people=h.seed['people'][:2])['workspace']
    h.shift(w, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', people=[])
    pages = {'admin': ['overview', 'people', 'configuration', 'access'], 'coordinator': ['planner', 'calendar', 'availability', 'rules'], 'staff': ['published', 'swaps']}
    for role, views in pages.items():
        for viewport in ({'width': 1440, 'height': 900}, {'width': 390, 'height': 844}):
            context, page = sign_in(browser, live_server, role, viewport)
            try:
                for view in views:
                    navigate(page, view)
                    assert unnamed_controls(page) == [], f'{role} {view} {viewport["width"]}px'
            finally:
                context.close()


OBSERVERS = """
// The client's one ResizeObserver (loading.ts observeSize): the boxes it watches.
window.__resizeObservers = new Set();
window.__observed = () => [...window.__resizeObservers].flatMap(w => [...w.__targets]);
const Real = window.ResizeObserver;
window.ResizeObserver = class extends Real {
  constructor(...a) { super(...a); this.__targets = new Set(); window.__resizeObservers.add(this); }
  observe(target, ...a) { super.observe(target, ...a); this.__targets.add(target); }
  unobserve(target) { super.unobserve(target); this.__targets.delete(target); }
  disconnect() { super.disconnect(); this.__targets.clear(); }
};
"""


def test_toolbar_fitting_observers_are_released_when_pages_change(browser, live_server, h):
    h.shift(h.workspace('Observer release'))
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        page.add_init_script(OBSERVERS)
        page.reload()
        expect(page.get_by_role('button', name='Search or jump to')).to_be_visible()
        counts = []
        for _ in range(3):
            for view in ['overview', 'planner', 'people', 'rules', 'availability']:
                navigate(page, view)
                if view == 'people':
                    page.wait_for_function("() => window.__observed().some(n => n.tagName === 'TH' && n.isConnected)")
                    search = page.get_by_role('searchbox', name='Search people', exact=True)
                    search.fill('Staff 01')
                    expect(page.locator('#main tbody tr[data-row]')).to_have_count(1)
                    search.fill('')
                    expect(page.locator('#main tbody tr[data-row]')).to_have_count(len(h.seed['people']))
                # Boxes of the page left (rows, headings, scrollers, fields) leave the observer once it hears they went.
                page.wait_for_function("() => window.__observed().filter(n => n.tagName === 'TH').every(n => n.isConnected)")  # a function: an expression is eval'd under the CSP
            # Each round's observed boxes are kept (references only) for the failure message below.
            counts.append(page.evaluate('() => { const o = window.__observed(); (window.__obsRounds ||= []).push(o.slice()); return o.length; }'))
        # One observer, never growing from round to round.
        observers = page.evaluate('window.__resizeObservers.size')
        if not (observers == 1 and counts[2] <= counts[1]):
            # Diagnostic (failure only): each box still observed, its tag and class, whether it is in the page, and
            # whether it was already observed a round earlier (the leaked ones).
            leaked = page.evaluate('''() => { const [, before, last] = window.__obsRounds, earlier = new Set(before);
                const say = n => `${n.tagName.toLowerCase()}.${(n.getAttribute('class') || '').trim().replace(/\\s+/g, '.')}`
                    + `${n.isConnected ? '' : ' (detached)'}${earlier.has(n) ? ' (kept from round 2)' : ''}`
                    + ` in ${n.parentElement ? n.parentElement.tagName.toLowerCase() + '.' + (n.parentElement.getAttribute('class') || '').trim().split(/\\s+/)[0] : '-'}`;
                return last.filter(n => !n.isConnected || earlier.has(n)).map(say); }''')
            pytest.fail(f'observers={observers} counts={counts} leaked={leaked}')
    finally:
        context.close()


def test_a_page_overtaken_while_it_reads_lets_its_headings_go(browser, live_server, h):
    """A page build overtaken before it is shown never comes on the page (dom.ts buildingPage): the column headings its
    late read still draws off-page leave the size observer too (loading.ts dropOffPage). People's first visit waits for
    the person timeline check; held there, Rules overtakes it, and People then draws its list off-page."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        held = []
        page.route(re.compile(r'/api/timeline\?'), lambda route: held.append(route))
        page.add_init_script(OBSERVERS)
        # Headings observed while off the page (a heading row is observed before it is put in its table).
        page.add_init_script("""window.__offPage = []; const observe = ResizeObserver.prototype.observe;
            ResizeObserver.prototype.observe = function (target, ...a) {
              if (target.tagName === 'TH' && !target.isConnected) window.__offPage.push(target); return observe.call(this, target, ...a); };""")
        people_off_page = "() => window.__offPage.filter(n => n.closest('[data-table=people]')).length"
        page.reload()
        expect(page.locator('#main[data-loaded-view]')).to_have_count(1, timeout=PAGE_LOAD_MS)
        with page.expect_request(re.compile(r'/api/timeline\?')):
            page.evaluate("location.hash = 'people'")
        navigate(page, 'rules')
        assert held and page.evaluate(people_off_page) == 0
        held[0].continue_()
        page.wait_for_function(f'() => ({people_off_page})() > 0')  # People drew its list into the page it gave up
        page.wait_for_function("() => window.__observed().filter(n => n.tagName === 'TH').every(n => n.isConnected)")
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'rules')
    finally:
        context.close()


def test_phone_menu_is_keyboard_operable_and_hidden_when_closed(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 390, 'height': 844})
    try:
        navigate(page,'requests')
        # Closed, the off-screen menu is not in the tab order.
        expect(page.locator('#department-nav button').first).to_be_hidden()
        menu = page.get_by_role('button', name='Menu', exact=True)
        menu.focus()
        page.keyboard.press('Enter')
        current = page.locator('#department-nav [aria-current=page]')
        expect(current).to_be_focused()
        # maintenance (WCAG 4.1.2): the open drawer is a modal dialog named Menu, and only while open.
        drawer = page.get_by_role('dialog', name='Menu')
        expect(drawer).to_have_attribute('aria-modal', 'true')
        page.keyboard.press('Escape')
        expect(menu).to_be_focused()
        expect(menu).to_have_attribute('aria-expanded', 'false')
        expect(current).to_be_hidden()
        expect(drawer).to_have_count(0)
        # Its Close button gives the focus back to Menu too.
        page.keyboard.press('Enter')
        expect(current).to_be_focused()
        page.get_by_role('button', name='Close menu').click()
        expect(menu).to_be_focused()
        expect(page.get_by_role('dialog', name='Menu')).to_have_count(0)
    finally:
        context.close()


def test_planner_session_panel_takes_focus_and_gives_it_back(browser, live_server, h):
    h.shift(h.workspace('Panel focus'), people=h.seed['people'][:1])
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'planner')
        chip = page.locator('.wk-grid button.pchip:not(.gap)').first
        name = chip.get_attribute('aria-label')
        chip.focus()
        page.keyboard.press('Enter')
        expect(page.get_by_role('button', name='Close panel')).to_be_focused()
        page.keyboard.press('Escape')
        expect(page.locator('.wk-panel')).to_have_count(0)
        assert page.evaluate('document.activeElement.getAttribute("aria-label")') == name
    finally:
        context.close()


def test_group_toggle_keeps_keyboard_focus_and_phone_checkboxes_are_big_enough(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'admin', {'width': 390, 'height': 844})
    try:
        navigate(page, 'access/history')
        toggle = page.locator('.dt-group-toggle').first
        group = toggle.get_attribute('data-group')
        toggle.focus()
        page.keyboard.press('Enter')
        # The table redraws; focus stays on the same group's (new) toggle, now collapsed, and Enter opens it again.
        again = page.locator(f'.dt-group-toggle[data-group="{group}"]')
        expect(again).to_be_focused()
        expect(again).to_have_attribute('aria-expanded', 'false')
        page.keyboard.press('Enter')
        expect(again).to_be_focused()
        expect(again).to_have_attribute('aria-expanded', 'true')
        # WCAG 2.5.8: row checkboxes are at least 24 px on a phone.
        navigate(page, 'people')
        boxes = page.locator('.bulk-check:visible')
        expect(boxes.first).to_be_visible()
        assert min(min(b['width'], b['height']) for b in boxes.evaluate_all(
            'bs => bs.map(b => b.getBoundingClientRect().toJSON())')) >= 24
    finally:
        context.close()


NON_TEXT = r"""() => {
  const rgb = c => { const m = c.match(/[\d.]+/g).map(Number); return m.slice(0, 3); };
  const lum = c => { const [r, g, b] = rgb(c).map(v => { v /= 255; return v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; });
                     return 0.2126 * r + 0.7152 * g + 0.0722 * b; };
  const ratio = (a, b) => { const [x, y] = [lum(a), lum(b)].sort((p, q) => p - q); return (y + 0.05) / (x + 0.05); };
  const host = document.createElement('div'); host.className = 'field'; document.querySelector('#main').append(host);
  const make = (tag, cls, parent = host) => { const n = document.createElement(tag); if (cls) n.className = cls; parent.append(n); return n; };
  const out = {}, surfaces = {page: getComputedStyle(document.body).backgroundColor};
  const card = make('div', 'panel'); surfaces.card = getComputedStyle(card).backgroundColor;
  const input = make('input'), select = make('select'), pick = make('button', 'pick-button'), search = make('div', 'dt-search-wrap');
  const sw = make('input', 'switch'); sw.type = 'checkbox';
  for (const [name, n] of Object.entries({input, select, pick, search})) {
    for (const [where, bg] of Object.entries(surfaces)) out[`${name} border on ${where}`] = ratio(getComputedStyle(n).borderTopColor, bg);
  }
  out['switch off track'] = ratio(getComputedStyle(sw).backgroundColor, surfaces.card);
  sw.checked = true; out['switch on track'] = ratio(getComputedStyle(sw).backgroundColor, surfaces.card);
  out['focus ring'] = ratio(getComputedStyle(document.documentElement).getPropertyValue('--accent').trim().replace(/^#(..)(..)(..)$/,
    (_, r, g, b) => `rgb(${parseInt(r, 16)},${parseInt(g, 16)},${parseInt(b, 16)})`), surfaces.page);
  for (const hue of ['teal', 'sky', 'violet', 'amber', 'slate', 'coral', 'indigo', 'pink', ...Array.from({length: 12}, (_, i) => 'rank' + (i + 1))]) {
    const chip = make('span', 'duty-' + hue), dot = make('i', '', chip);
    chip.style.setProperty('background', 'var(--duty-bg)'); dot.style.setProperty('background', 'var(--duty)');
    out[hue + ' dot on its tint'] = ratio(getComputedStyle(dot).backgroundColor, getComputedStyle(chip).backgroundColor);
  }
  host.remove(); return out;
}"""


@pytest.mark.parametrize('scheme', ['light', 'dark'])
def test_control_boundaries_focus_and_duty_dots_have_3_to_1_contrast(browser, live_server, h, scheme):
    """WCAG 2.2 SC 1.4.11: what identifies a control or its state is at least 3:1 against what is next to it."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        page.emulate_media(color_scheme=scheme, reduced_motion='reduce')  # read end states, not mid-transition
        navigate(page, 'home')
        ratios = page.evaluate(NON_TEXT)
        low = {k: round(v, 2) for k, v in ratios.items() if v < 3}
        print(scheme, {k: round(v, 2) for k, v in ratios.items()})
        assert not low, low
    finally:
        context.close()


TEXT = r"""() => {
  const rgb = c => c.match(/[\d.]+/g).map(Number).slice(0, 3);
  const lum = c => { const [r, g, b] = rgb(c).map(v => { v /= 255; return v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; });
                     return 0.2126 * r + 0.7152 * g + 0.0722 * b; };
  const ratio = (a, b) => { const [x, y] = [lum(a), lum(b)].sort((p, q) => p - q); return (y + 0.05) / (x + 0.05); };
  // The colour a node is drawn on: its own background or the first ancestor's that is not transparent.
  const under = n => { for (let e = n; e; e = e.parentElement) { const c = getComputedStyle(e).backgroundColor;
                       if (!/rgba\(.*,\s*0\)$/.test(c) && c !== 'transparent') return c; } return getComputedStyle(document.body).backgroundColor; };
  const host = document.createElement('div'); host.className = 'panel'; document.querySelector('#main').append(host);
  const make = (html) => { const w = document.createElement('div'); w.innerHTML = html; host.append(w); return w.querySelector('[data-probe]'); };
  const out = {};
  // Text that was set in --faint (2.6:1): information, so WCAG 1.4.3 (4.5:1) applies.
  const probes = {
    'week summary count': '<span class="wk-none" data-probe>3 sessions</span>',
    'unstaffed session': '<span class="pchip empty" data-probe>No one yet</span>',
    'rule count': '<span class="rk-count" data-probe>12</span>',
    'unset number': '<span class="rl-num unset"><strong data-probe>—</strong></span>',
    'timeline card foot': '<div class="tl-card-foot" data-probe>2 people</div>',
    'empty coverage cell': '<div class="cov-cell none" data-probe>0</div>',
    'weekday off': '<button class="sr-day" data-probe>M</button>',
  };
  for (const tone of ['ok', 'warn', 'err', 'info', 'draft', 'neutral']) probes[`badge ${tone}`] = `<span class="badge ${tone}" data-probe>State</span>`;
  for (const [name, html] of Object.entries(probes)) { const n = make(html); out[name] = ratio(getComputedStyle(n).color, under(n)); }
  host.remove();
  const icon = document.querySelector('#save-state .icon');
  out['footer save icon'] = icon ? ratio(getComputedStyle(icon).color, under(icon)) : 0;
  return out;
}"""


@pytest.mark.parametrize('scheme', ['light', 'dark'])
def test_information_text_and_status_icons_are_not_drawn_in_the_faint_token(browser, live_server, h, scheme):
    """WCAG 1.4.3 / 1.4.11 (audit X-25, N-27): week counts, "No one yet", Auto-schedule steps, rule counts, every badge
    tone read at 4.5:1; the footer's save-state icon, the only sign of the save state, at 3:1. --faint is decoration."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        page.emulate_media(color_scheme=scheme, reduced_motion='reduce')
        navigate(page, 'home')
        # D-4: the save state shows only after the person's own save (tests/test_browser_cycle5_fixes.py): make one.
        page.evaluate("window.importBundle('api.js').then(m => m.command('table_view.create', {table_key: 'people', name: 'Contrast', definition: {}}))")
        expect(page.locator('#save-state .icon')).to_be_attached()
        ratios = page.evaluate(TEXT)
        low = {k: round(v, 2) for k, v in ratios.items() if v < (3 if k == 'footer save icon' else 4.5)}
        assert not low, low
    finally:
        context.close()


FIRST_FIELD = ("() => {const d = [...document.querySelectorAll('dialog[open]')].pop(); const a = document.activeElement;"
               " const first = [...d.querySelectorAll('.dialog-body :is(input:not([type=hidden]):not([disabled]),select:not([disabled]),textarea:not([disabled]),.pick-button)')]"
               ".find(n => n.getClientRects().length && !n.closest('[inert],[hidden]'));"
               " return {inside: d.contains(a), close: a.matches('.dialog-head .icon-button'), first: a === first, label: a.getAttribute('aria-label') || a.id}}")


@pytest.mark.parametrize('role,page_key,opener,title', [
    ('admin', 'people', 'New person', 'New person'), ('staff', 'requests', 'New request', 'New request')])
def test_every_form_dialog_opens_on_its_first_field_and_gives_focus_back(browser, live_server, h, role, page_key, opener, title):
    """X-06 / R-22 / G-16: a form dialog opens on its first field, not on the header's Close; closing gives the focus back
    to its opener, and to the opener's replacement when the page redrew it meanwhile."""
    context, page = sign_in(browser, live_server, role)
    try:
        navigate(page, page_key)
        button = page.get_by_role('button', name=opener, exact=True)
        button.click()
        dialog = page.get_by_role('dialog', name=title)
        expect(dialog).to_be_visible()
        page.wait_for_function("() => document.activeElement && !document.activeElement.matches('.dialog-head .icon-button, body')")
        focus = page.evaluate(FIRST_FIELD)
        assert focus['inside'] and not focus['close'] and focus['first'], focus
        page.keyboard.press('Escape')
        expect(dialog).to_have_count(0)
        expect(button).to_be_focused()
        # A redraw replaces the opener (e.g. a polled panel): the focus follows it to the new control.
        page.evaluate("""name => {const b = [...document.querySelectorAll('button')].find(n => n.textContent.trim() === name);
            b.replaceWith(b.cloneNode(true));}""", opener)
        expect(page.get_by_role('button', name=opener, exact=True)).to_be_focused()
    finally:
        context.close()


def test_saving_a_record_gives_the_focus_back_to_that_records_edit_not_the_first_one(browser, live_server, h):
    """Every record has an "Edit" button and saving redraws the list, so the opener is replaced: the focus goes to the
    replacement in the same record row (data-row), never to the first equally named button on the page."""
    made = [h.configure('programmes', {'name': f'Focus programme {n}', 'starts_on': '2026-01-01'})['record'] for n in (1, 2)]
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'programmes/programmes')
        second = page.locator(f'#main [data-row="{made[1]["id"]}"]')
        edit = second.get_by_role('button', name='Edit', exact=True)
        edit.focus()
        page.keyboard.press('Enter')
        dialog = page.get_by_role('dialog')
        dialog.get_by_label('Name', exact=True).fill('Focus programme 2 renamed')
        replaced = edit.element_handle()
        save_dialog(dialog)
        expect(dialog).to_have_count(0)
        page.wait_for_function('b => !b.isConnected', arg=replaced)  # the list was redrawn: the opener is a new node
        expect(second).to_contain_text('Focus programme 2 renamed')
        expect(edit).to_be_focused()
    finally:
        context.close()


TAB_STOPS = """root => [...root.querySelectorAll('button,a[href],input,select,textarea,[tabindex]')]
  .filter(n => n.tabIndex >= 0 && !n.disabled && n.getClientRects().length > 0).length"""


@pytest.mark.parametrize('layout', ['week', 'month'])
def test_the_schedule_grid_is_one_tab_stop_with_arrow_keys(browser, live_server, h, layout):
    """S-17 (APG grid, roving tabindex): the Week and Month grids are one Tab stop; arrows move between day headers, rows
    and names; Home/End go along the row; Shift+F10 opens the focused item's menu; Tab leaves the grid at once."""
    from .test_browser_schedule import october, show
    _, d = october(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        show(page, f"schedule/{layout}/2026-10-14?edit={d['id']}")
        grid = page.locator('#schedule-view .wk-grid')
        expect(grid.locator('button.pchip').first).to_be_visible()
        # roving() settles the stop on the frame after the grid last changed (a whole-rota redraw, rule marks): wait for
        # that state, then the scroller holds exactly one stop (the scroller itself is not a stop either).
        page.wait_for_function(f"() => {{ const r = document.querySelector('#schedule-view .wk-scroller'); return !!r && ({TAB_STOPS})(r) === 1; }}")
        assert page.locator('#schedule-view .wk-scroller').evaluate(TAB_STOPS) == 1
        stop = grid.locator('[tabindex="0"]')
        expect(stop).to_have_count(1)
        stop.focus()
        first = page.evaluate('document.activeElement.outerHTML')
        page.keyboard.press('ArrowRight')
        moved = page.evaluate('document.activeElement.outerHTML')
        assert moved != first and grid.evaluate('g => g.contains(document.activeElement)')
        expect(grid.locator('[tabindex="0"]')).to_have_count(1)  # the stop follows focus
        page.keyboard.press('ArrowDown')
        page.keyboard.press('Home')
        home = page.evaluate('document.activeElement.getBoundingClientRect().left')
        page.keyboard.press('End')
        assert page.evaluate('document.activeElement.getBoundingClientRect().left') >= home
        page.keyboard.press('ControlOrMeta+Home')
        assert page.evaluate('document.activeElement === document.querySelector("#schedule-view .wk-grid [tabindex=\\"0\\"]")')
        # A name's menu from the keyboard (a draft name: published names are read-only).
        grid.locator('button.pchip:not(.sd-greychip):not(.gap)').first.focus()
        page.keyboard.press('Shift+F10')
        expect(page.get_by_role('menu').first).to_be_visible()
        page.keyboard.press('Escape')
        # Tab leaves the grid in one press.
        grid.locator('button.pchip').first.focus()
        page.keyboard.press('Tab')
        assert not grid.evaluate('g => g.contains(document.activeElement)')
    finally:
        context.close()


def test_person_chip_menu_is_discoverable_without_right_click(browser, live_server, h):
    """SR-38: a name shows its ⋯ on hover and keyboard focus; clicking it opens the name's menu (Shift+F10 for keys)."""
    w = h.shift(h.workspace('Chip menu affordance'))['workspace']
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, f"schedule/week/2026-10-04?edit={w['id']}")
        chip = page.locator('.wk-grid button.pchip:not(.gap)').first
        more = chip.locator('.pchip-more')
        expect(more).to_be_hidden()
        chip.hover()
        expect(more).to_be_visible()
        more.click()
        expect(page.get_by_role('menu')).to_contain_text('Replace…')
        page.keyboard.press('Escape')
        chip.focus()
        page.keyboard.press('Shift+F10')
        expect(page.get_by_role('menu')).to_contain_text('Exchange with…')
    finally:
        context.close()


SMALL_TARGETS = r"""() => {
  // The shared small controls, built as the client builds them (FE-06, LIVE-13): each is a 24 px pointer target, or its
  // hit area (a ::before inset) reaches 24 px.
  const host = document.createElement('div'); document.querySelector('#main').append(host);
  host.innerHTML = '<div class="toast with-action"><span>Saved</span><button class="toast-action">Undo</button>'
    + '<button class="icon-button bare toast-close">x</button></div>'
    + '<button class="pill-more">+3</button><button class="chip-toggle">Show all</button>'
    + '<span class="role-chip">Lead<button class="chip-x">x</button></span>'
    + '<div class="wk-cell"><label class="wk-check-hit"><input type="checkbox" class="wk-check"></label></div>';
  host.getAnimations({subtree: true}).forEach(a => a.finish());  // measure at rest, not mid toast "pop" (scale .98)
  const out = {};
  for (const n of host.querySelectorAll('button,.wk-check-hit')) {
    const r = n.getBoundingClientRect(), before = getComputedStyle(n, '::before');
    const grow = before.content !== 'none' && before.position === 'absolute' ? -2 * (parseFloat(before.top) || 0) : 0;
    out[n.className] = Math.min(r.width, r.height) + grow;
  }
  host.remove(); return out;
}"""


def test_targets_min_24px_or_spaced(browser, live_server, h):
    """WCAG 2.5.8 Target Size (Minimum): toast Undo/close, "+N" pills, chip toggles, chip remove and session checkboxes."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'home')
        sizes = page.evaluate(SMALL_TARGETS)
        assert all(v >= 24 for v in sizes.values()), sizes
    finally:
        context.close()


PHONE = {'width': 390, 'height': 844}
TARGET_CORNERS = [(-21, -21), (21, -21), (21, 21), (-21, 21)]


def tap_corner(target, painted, offset):
    target.scroll_into_view_if_needed()
    hit, ink = target.bounding_box(), painted.bounding_box()
    assert hit and ink
    point = {'x': hit['width'] / 2 + offset[0], 'y': hit['height'] / 2 + offset[1]}
    x, y = hit['x'] + point['x'], hit['y'] + point['y']
    assert not (ink['x'] <= x < ink['x'] + ink['width'] and ink['y'] <= y < ink['y'] + ink['height'])
    target.tap(position=point)


def test_phone_labelled_checkbox_is_a_native_44px_target(browser, live_server):
    from .test_browser import new_context, open_app

    context = new_context(browser, PHONE, has_touch=True)
    try:
        page = open_app(context, live_server)
        form = page.locator('.login-form')
        form.get_by_label('Username or email').fill('staff')
        form.get_by_role('button', name='Continue', exact=True).click()
        password = form.get_by_label('Password', exact=True)
        checkbox = form.get_by_role('checkbox', name='Remember me', exact=True)
        expect(password).to_be_focused()
        page.keyboard.press('Tab')
        expect(checkbox).to_be_focused()
        page.keyboard.press('Space')
        expect(checkbox).to_be_checked()
        label = checkbox.locator('..')
        bounds = label.bounding_box()
        assert bounds and min(bounds['width'], bounds['height']) >= 44, bounds
        for index, corner in enumerate(TARGET_CORNERS):
            tap_corner(label, checkbox, corner)
            expect(checkbox).to_be_checked(checked=bool(index % 2))
            expect(form.get_by_role('button', name='Sign in', exact=True)).to_be_visible()
            expect(password).to_have_value('')
    finally:
        context.close()


def test_phone_collection_row_target_and_separate_select_all_menu(browser, live_server, h):
    from .test_browser import set_layout, whole_list
    from .test_browser_requests import day, leave

    for offset in (3, 4):
        leave(h, on=day(offset))
    context, page = sign_in(browser, live_server, 'approver', PHONE, has_touch=True)
    try:
        navigate(page, 'requests')
        whole_list(page)
        set_layout(page, 'Table')
        table = page.locator('#main .dt-table')
        boxes = table.locator('tbody td.dt-check .bulk-check')
        row, neighbour = boxes.nth(0), boxes.nth(1)
        expect(neighbour).to_be_visible()
        target = row.locator('..')
        target.scroll_into_view_if_needed()
        hit, ink = target.bounding_box(), row.bounding_box()
        assert hit and min(hit['width'], hit['height']) >= 44, hit
        assert ink and max(ink['width'], ink['height']) <= 24, ink
        for index, corner in enumerate(TARGET_CORNERS):
            tap_corner(target, row, corner)
            expect(row).to_be_checked(checked=not bool(index % 2))
            expect(neighbour).not_to_be_checked()
            expect(page.locator('.dock-panel:visible')).to_have_count(0)
        # A tap keeps its label pressed (:active, which a label lends its box) for up to 150 ms after the click. Chromium
        # clicks a checkbox on Space's keyup only while it is pressed, so a Space whose keyup lands as that press ends
        # does nothing, as for any native control. No person types that fast after a tap: the keys start after it ends.
        expect(page.locator('#main .dt-check-hit:active')).to_have_count(0)
        row.focus()
        expect(row).to_be_focused()
        page.keyboard.press('Space')
        expect(row).to_be_checked()
        expect(neighbour).not_to_be_checked()
        expect(row).to_be_focused()
        page.keyboard.press('Space')
        expect(row).not_to_be_checked()

        head = table.locator('.dt-check-head')
        checkbox = head.get_by_role('checkbox')
        menu = head.get_by_role('button', name='Selection options', exact=True)
        head.scroll_into_view_if_needed()
        check_box, menu_box = checkbox.bounding_box(), menu.bounding_box()
        assert check_box and min(check_box['width'], check_box['height']) >= 24, check_box
        assert menu_box and min(menu_box['width'], menu_box['height']) >= 24, menu_box
        assert check_box['x'] + check_box['width'] <= menu_box['x'], (check_box, menu_box)
        page.touchscreen.tap(check_box['x'] + check_box['width'] - 1, check_box['y'] + check_box['height'] / 2)
        expect(checkbox).to_be_checked()
        expect(row).to_be_checked()
        expect(neighbour).to_be_checked()
        options = page.get_by_role('menu', name='Selection options', exact=True)
        expect(options).not_to_be_visible()
        page.touchscreen.tap(menu_box['x'] + 1, menu_box['y'] + menu_box['height'] / 2)
        expect(options).to_be_visible()
        expect(checkbox).to_be_checked()
        expect(row).to_be_checked()
        expect(neighbour).to_be_checked()
    finally:
        context.close()


def test_phone_schedule_legend_overflow_has_a_44px_target_on_one_line(browser, live_server, h):
    from .test_browser_team_box import open_view

    w = h.workspace('Legend touch targets')
    for day in range(4, 8):
        duty = h.configure('assignment_types', {'name': f'Fictional duty {day} with a long title',
                                                'starts_on': '2020-01-01', 'definition': {}})['record']['id']
        w = h.shift(w, f'2026-10-0{day}T08:00:00+02:00', f'2026-10-0{day}T12:00:00+02:00',
                    people=[], typ=duty)['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', PHONE, has_touch=True)
    try:
        open_view(page, w, 'Week', 'Grid')
        legend = page.locator('#schedule-view .view-legend:visible')
        more = legend.locator('.lg-more .pill-more')
        expect(more).to_be_visible()
        mark = more.locator('.lg-more-mark')
        hit = more.bounding_box()
        assert hit and min(hit['width'], hit['height']) >= 44, hit
        assert more.evaluate('button => button.scrollWidth <= button.clientWidth + 1')
        assert legend.evaluate("""key => {
          const bounds = key.getBoundingClientRect();
          const items = [...key.children].filter(item => !item.hidden).map(item => item.getBoundingClientRect());
          return bounds.height >= 44 && key.scrollWidth <= key.clientWidth + 1
            && items.every(item => item.top < items[0].bottom && item.bottom > items[0].top)
            && items.slice(1).every((item, index) => item.left >= items[index].right);
        }""")
        panel = page.get_by_role('dialog', name=f"All {legend.get_attribute('aria-label')}", exact=True)
        for corner in TARGET_CORNERS:
            tap_corner(more, mark, corner)
            expect(panel).to_be_visible()
            page.keyboard.press('Escape')
            expect(panel).not_to_be_visible()
        more.focus()
        for key in ('Enter', 'Space'):
            page.keyboard.press(key)
            expect(panel).to_be_visible()
            page.keyboard.press('Escape')
            expect(panel).not_to_be_visible()
            expect(more).to_be_focused()
    finally:
        context.close()


DESKTOP = {'width': 1440, 'height': 900}
HIT_AREA = r"""nodes => nodes.map(n => {
  // The region that takes the pointer: the box, grown by an absolute ::before (a pseudo-element's clicks land on its
  // element); each corner of it must land on the control itself, never on a neighbour or a clipping parent.
  n.scrollIntoView({block: 'center', inline: 'center'});
  // A table's columns that stick to an edge (its first column and its actions on a phone) cover what scrolls under
  // them, so a target in another column is brought to the middle of the space between them.
  const cell = n.closest('td'), scroller = cell?.closest('.table-scroll');
  if (scroller && getComputedStyle(cell).position !== 'sticky') {
    const stuck = [...cell.parentElement.children].filter(c => getComputedStyle(c).position === 'sticky')
      .map(c => [getComputedStyle(c).left !== 'auto', c.getBoundingClientRect()]);
    const s = scroller.getBoundingClientRect(), t = n.getBoundingClientRect();
    const from = Math.max(s.left, ...stuck.filter(([l]) => l).map(([, e]) => e.right));
    const to = Math.min(s.right, ...stuck.filter(([l]) => !l).map(([, e]) => e.left));
    scroller.scrollLeft += (t.left + t.right) / 2 - (from + to) / 2;
  }
  const r = n.getBoundingClientRect(), b = getComputedStyle(n, '::before');
  const grown = b.content !== 'none' && b.position === 'absolute';
  const x = grown ? Math.max(0, -parseFloat(b.left) || 0) : 0, y = grown ? Math.max(0, -parseFloat(b.top) || 0) : 0;
  const box = {left: r.left - x, top: r.top - y, right: r.right + x, bottom: r.bottom + y};
  // A corner with a radius does not take the pointer outside its curve, so each corner is probed on the curve (45 degrees).
  const shape = grown ? b : getComputedStyle(n), side = (r => Math.min(r.right - r.left, r.bottom - r.top));
  // A radius is never more than half the box (a pill's 999px is its height's half).
  const inset = (v, s) => 1 + Math.ceil(Math.min(v.endsWith('%') ? parseFloat(v) / 100 * s : parseFloat(v) || 0, s / 2) * (1 - Math.SQRT1_2));
  const corners = [['TopLeft', box.left, box.top, 1, 1], ['TopRight', box.right, box.top, -1, 1],
    ['BottomRight', box.right, box.bottom, -1, -1], ['BottomLeft', box.left, box.bottom, 1, -1]]
    .map(([c, cx, cy, dx, dy]) => { const k = inset(shape[`border${c}Radius`], side(box)); return [c, cx + dx * k, cy + dy * k, dx, dy]; });
  // A clipping parent (a scroll box) whose own corner with a radius holds this corner shapes it the same way: the probe
  // moves onto that parent's curve when it lies further in.
  const onParentCurve = ([c, px, py, dx, dy]) => {
    const hit = document.elementFromPoint(px, py);
    if (!hit || hit === n || !hit.contains(n)) return [px, py];
    const a = hit.getBoundingClientRect(), k = inset(getComputedStyle(hit)[`border${c}Radius`], side(a));
    const qx = (dx > 0 ? a.left : a.right) + dx * k, qy = (dy > 0 ? a.top : a.bottom) + dy * k;
    return dx * (qx - px) > 0 && dy * (qy - py) > 0 ? [qx, qy] : [px, py];
  };
  // What each corner that misses lands on instead, so a failure names the neighbour or parent in the way.
  const misses = corners.map(onParentCurve)
    .map(([px, py]) => [px, py, document.elementFromPoint(px, py)]).filter(([, , hit]) => !hit || !(hit === n || n.contains(hit)))
    .map(([px, py]) => `${Math.round(px)},${Math.round(py)} ` + document.elementsFromPoint(px, py).slice(0, 3)
      .map(e => e.tagName.toLowerCase() + (e.id ? '#' + e.id : '') + [...e.classList].map(c => '.' + c).join('')).join(' < '));
  const name = n.getAttribute('aria-label') || n.querySelector('[aria-label]')?.getAttribute('aria-label') || n.textContent.trim();
  return {name, width: box.right - box.left, height: box.bottom - box.top, lands: !misses.length, misses};
})"""
# The Rules list's row and head, a line, a line panel's reach links and the legend's "+N", built as the client builds
# them (rules_tree.ts, rule_catalogue.ts, rule_line_reach.ts, dom.ts legend), in #main so the work container applies.
RULE_CONTROLS = r"""() => {
  const host = document.createElement('div'); host.id = 'probe-targets'; document.querySelector('#main').prepend(host);
  const box = label => `<label class="dt-check-hit"><input type="checkbox" class="bulk-check" aria-label="${label}"></label>`;
  host.innerHTML = '<div class="rt"><div class="rt-lhead">' + box('Select all lines shown')
    + '<button type="button" class="icon-button bare rt-toggle" aria-label="All rules">&gt;</button><span>Rule</span></div>'
    + '<ul class="rt-list"><li class="rt-item"><div class="rt-row">' + box('Select a rule')
    + '<button type="button" class="icon-button bare rt-toggle" aria-label="A rule lines">&gt;</button>'
    + '<input type="checkbox" role="switch" class="switch" aria-label="A rule on or off" checked>'
    + '<div class="rt-main"><div class="rt-title">A rule</div></div></div>'
    + '<ul class="rt-lines"><li class="rt-ln">' + box('Select line 1 of a rule')
    + '<span class="rt-n">1</span><span class="rt-ln-who">Everyone</span></li></ul></li></ul></div>'
    + '<p>Applies on <button type="button" class="rc-reach-link">line 3</button> to'
    + ' <button type="button" class="rc-reach-link">1 person</button>.</p>'
    + '<ul class="view-legend" aria-label="Key"><li>Key</li><li class="lg-more">'
    + '<button type="button" class="pill-more" aria-label="3 more"><span class="lg-more-mark" aria-hidden="true">+3</span></button></li></ul>';
}"""


@pytest.mark.parametrize('viewport', [DESKTOP, PHONE], ids=['1440', '390'])
def test_selection_boxes_switches_links_and_search_reach_the_target_size(browser, live_server, h, viewport):
    """Issue 1341 (WCAG 2.2 SC 2.5.8; 44 px on a phone, DESIGN.md Touch targets): a row's and select-all's selection box,
    a person's name in a list, the Search field, the Rules list's box, open and on/off, a line's box, the legend's "+N"
    and a line panel's reach links (a link inside a sentence: 24 px at both widths) each take the whole target."""
    from .test_browser import set_layout, whole_list
    from .test_browser_requests import day, leave

    phone = viewport == PHONE
    size = 44 if phone else 24
    for offset in (3, 4):
        leave(h, on=day(offset))
    context, page = sign_in(browser, live_server, 'approver', viewport, has_touch=phone)

    def measure(locator, at_least=size):
        expect(locator.first).to_be_attached()
        found = locator.evaluate_all(HIT_AREA)
        # Chromium lays boxes out in 1/64 px units, so a 24 px reach can measure one unit short.
        small = [t for t in found if min(t['width'], t['height']) < at_least - 1 / 64 or not t['lands']]
        assert found and not small, f"{viewport['width']}: " + '; '.join(f"{t['name']} {t['width']:.0f}x{t['height']:.0f} misses {t['misses']}" for t in small)

    try:
        navigate(page, 'requests')
        whole_list(page)
        main = page.locator('#main')
        # The Search box, its edge and padding too, takes the tap and focuses the field.
        search_box = main.locator('.dt-toolbar .dt-search-wrap:visible')
        measure(search_box)
        edge = search_box.first.bounding_box()
        assert edge
        page.mouse.click(edge['x'] + edge['width'] - 3, edge['y'] + edge['height'] / 2)
        expect(main.locator('.dt-toolbar .dt-search:visible')).to_be_focused()
        set_layout(page, 'Table')
        table = main.locator('.dt-table')
        measure(table.locator('tbody td.dt-check .dt-check-hit'))
        measure(table.locator('th .dt-check-head .dt-check-hit'))
        measure(table.locator('tbody td .link-button.person-link:not(.pchip):visible'))
        set_layout(page, 'Cards')
        cards = main.locator('.dt-card')
        measure(cards.locator('.dt-check-hit'))
        measure(cards.locator('.link-button.person-link:not(.pchip):visible'))
        page.evaluate(RULE_CONTROLS)
        probe = page.locator('#probe-targets')
        measure(probe.locator('.rt-lhead > .dt-check-hit, .rt-lhead > .rt-toggle'))
        measure(probe.locator('.rt-row > .dt-check-hit, .rt-row > .rt-toggle, .rt-row > input.switch'))
        measure(probe.locator('.rt-ln > .dt-check-hit'))
        measure(probe.locator('.view-legend .pill-more'))
        measure(probe.locator('.rc-reach-link'), 24)
        # The label still ticks its box from its edge, and the switch turns from beyond its drawn track.
        row_box = probe.locator('.rt-row > .dt-check-hit')
        hit = row_box.bounding_box()
        assert hit
        page.mouse.click(hit['x'] + 1, hit['y'] + 1)
        expect(row_box.get_by_role('checkbox')).to_be_checked()
        switch = probe.get_by_role('switch', name='A rule on or off')
        track = switch.bounding_box()
        assert track
        page.mouse.click(track['x'] + track['width'] / 2, track['y'] + track['height'] / 2 - (size / 2 - 1))
        expect(switch).not_to_be_checked()
    finally:
        context.close()


def test_disabled_primary_is_distinguishable_dark(browser, live_server, h):
    """LIVE-12: a disabled primary button (Rules › Propose with nothing to propose) keeps its disabled look under the pointer."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        page.emulate_media(color_scheme='dark', reduced_motion='reduce')
        navigate(page, 'rules')
        # Propose exists only with the rule catalogue on (off here): the shared style is checked on a disabled primary.
        page.evaluate("() => { const b = document.createElement('button'); b.className = 'button primary'; b.id = 'probe-disabled';"
                      " b.textContent = 'Propose'; b.disabled = true; document.querySelector('#main').prepend(b); }")
        propose = page.locator('#probe-disabled')
        expect(propose).to_be_visible()
        propose.hover(force=True)
        look = propose.evaluate("b => { const p = document.createElement('button'); p.className = 'button primary'; b.after(p);"
                                " const on = getComputedStyle(p).backgroundColor; p.remove(); return [getComputedStyle(b).backgroundColor, on]; }")
        assert look[0] != look[1], look
    finally:
        context.close()


def test_focus_not_obscured_by_sticky_bars(browser, live_server, h):
    """WCAG 2.4.11 (maintenance): a control tabbed to at the bottom of a long page stops above the status footer (and below the top bar)."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'home')
        page.evaluate("""() => { const m = document.querySelector('#main');
          const a = document.createElement('button'); a.id = 'probe-a'; a.textContent = 'A';
          const gap = document.createElement('div'); gap.className = 'probe-gap';
          const b = document.createElement('button'); b.id = 'probe-b'; b.textContent = 'B';
          m.append(a, gap, b); gap.style.setProperty('height', '3000px'); a.focus(); window.scrollTo(0, 0); }""")
        page.keyboard.press('Tab')
        expect(page.locator('#probe-b')).to_be_focused()
        place = page.evaluate("""() => ({b: document.querySelector('#probe-b').getBoundingClientRect().toJSON(),
          foot: document.querySelector('.app-footer').getBoundingClientRect().top,
          top: document.querySelector('.topbar').getBoundingClientRect().bottom})""")
        assert place['b']['bottom'] <= place['foot'] and place['b']['top'] >= place['top'], place
    finally:
        context.close()


def test_focusing_sticky_footer_control_does_not_scroll_long_page(browser, live_server, h):
    """Issue 3131: focusing a control in the sticky .app-footer on a long phone or desktop page (with or without a
    sticky Schedule key) keeps window scrollY stable, while tabbing to main-page controls still clears both bars."""
    from .test_browser import open_rota

    w = h.workspace('Phone footer focus scroll', '2026-10-04', '2026-11-01')
    people = h.seed['people']
    for day in range(4, 11):
        w = h.shift(w, f'2026-10-{day:02}T08:00:00+02:00', f'2026-10-{day:02}T12:00:00+02:00',
                    people=[people[0]], service=0, location=0)['workspace']
        w = h.shift(w, f'2026-10-{day:02}T13:00:00+02:00', f'2026-10-{day:02}T17:00:00+02:00',
                    people=[], service=1, location=1)['workspace']

    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 390, 'height': 844})
    try:
        # 1. Phone 390x844 on long Schedule with sticky .view-legend (--sticky-key-height > 0).
        open_rota(page, w['id'])
        expect(page.locator('.health-pill.checking')).to_have_count(0, timeout=20000)
        page.wait_for_function("""() => {
          const s = getComputedStyle(document.documentElement);
          return parseFloat(s.getPropertyValue('--status-footer-height')) > 0
            && parseFloat(s.getPropertyValue('--sticky-key-height')) > 0
            && document.documentElement.scrollHeight - innerHeight > 200;
        }""")
        page.evaluate("window.scrollTo(0, 40)")
        assert page.evaluate("window.scrollY") == 40

        footer_btn = page.locator('.app-footer .fix-pills button').first
        expect(footer_btn).to_be_visible()
        footer_btn.focus()
        expect(footer_btn).to_be_focused()
        assert page.evaluate("window.scrollY") == 40, 'programmatic focus on phone sticky footer scrolled the page'

        # Keyboard Tab from the last focusable main-page control into the sticky footer keeps scrollY stable.
        page.evaluate("""() => {
          window.scrollTo(0, 40);
          const end = document.createElement('button');
          end.id = 'probe-before-footer';
          end.type = 'button';
          end.textContent = 'Before footer';
          document.querySelector('#main').append(end);
          end.focus({preventScroll: true});
        }""")
        page.keyboard.press('Tab')
        in_footer = page.evaluate("() => ({y: window.scrollY, inFooter: !!document.activeElement?.closest('.app-footer')})")
        assert in_footer['inFooter'], in_footer
        assert in_footer['y'] == 40, f'Tab into phone sticky footer scrolled the page: {in_footer}'

        # WCAG 2.4.11: focusing a main-page schedule control below the sticky bars still scrolls it clear of both.
        page.evaluate("window.scrollTo(0, 0)")
        clear = page.evaluate("""() => {
          const key = document.querySelector('.page-planner .view-legend');
          const keyTop = key.getBoundingClientRect().top;
          const target = [...document.querySelectorAll('#schedule-view button:not(:disabled)')].find(b => {
            if (b.closest('.view-legend')) return false;
            const r = b.getBoundingClientRect();
            return r.width > 0 && r.height > 0 && r.bottom > keyTop;
          });
          if (!target) return {missing: true};
          target.focus();
          return {
            scrollY: window.scrollY,
            focused: document.activeElement === target,
            btn: target.getBoundingClientRect().toJSON(),
            key: key.getBoundingClientRect().top,
            foot: document.querySelector('.app-footer').getBoundingClientRect().top,
            top: document.querySelector('.topbar').getBoundingClientRect().bottom,
          };
        }""")
        assert clear.get('focused') and clear['scrollY'] > 0, clear
        assert clear['btn']['bottom'] <= clear['key'] + 0.5 and clear['btn']['bottom'] <= clear['foot'] + 0.5, clear
        assert clear['btn']['top'] >= clear['top'] - 0.5, clear

        # Focusing a control inside the sticky Schedule legend also keeps scrollY stable.
        legend_btn = page.evaluate("""() => {
          window.scrollTo(0, 40);
          const key = document.querySelector('.page-planner .view-legend');
          let btn = [...key.querySelectorAll('button:not(:disabled)')].find(b => {
            const r = b.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
          });
          if (!btn) {
            const li = document.createElement('li');
            btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'lg-act';
            btn.textContent = 'Key action';
            li.append(btn);
            key.append(li);
          }
          btn.focus();
          return {y: window.scrollY, focused: document.activeElement === btn};
        }""")
        assert legend_btn == {'y': 40, 'focused': True}, legend_btn

        # 2. Phone 390x844 on a long page without sticky key (--sticky-key-height == 0).
        navigate(page, 'home')
        page.evaluate("""() => {
          const gap = document.createElement('div');
          gap.style.setProperty('height', '1600px');
          document.querySelector('#main').append(gap);
          const b = document.createElement('button');
          b.id = 'probe-home-footer-btn';
          b.type = 'button';
          b.className = 'link-button';
          b.textContent = 'Footer status';
          document.querySelector('.app-footer .page-status').append(b);
          window.scrollTo(0, 40);
        }""")
        page.locator('#probe-home-footer-btn').focus()
        expect(page.locator('#probe-home-footer-btn')).to_be_focused()
        assert page.evaluate("window.scrollY") == 40

        # 3. Desktop 1440x900 on a long page keeps scrollY stable when focusing a footer control.
        page.set_viewport_size({'width': 1440, 'height': 900})
        page.evaluate("window.scrollTo(0, 40)")
        page.locator('#probe-home-footer-btn').focus()
        expect(page.locator('#probe-home-footer-btn')).to_be_focused()
        assert page.evaluate("window.scrollY") == 40
    finally:
        context.close()


FOCUS_CLEAR = """([scrollerSel, headSel, footSel]) => {
  const scroller = document.querySelector(scrollerSel);
  const active = document.activeElement;
  if (!scroller || !active) return {missing: true};
  const head = headSel ? scroller.querySelector(headSel) : null;
  const foot = footSel ? scroller.querySelector(footSel) : null;
  return {
    inside: scroller.contains(active),
    inHead: !!(head && head.contains(active)),
    inFoot: !!(foot && foot.contains(active)),
    isPanel: active.getAttribute('role') === 'tabpanel',
    scrollTop: scroller.scrollTop,
    maxScroll: scroller.scrollHeight - scroller.clientHeight,
    scroller: scroller.getBoundingClientRect().toJSON(),
    focused: active.getBoundingClientRect().toJSON(),
    head: head ? head.getBoundingClientRect().toJSON() : null,
    foot: foot ? foot.getBoundingClientRect().toJSON() : null,
    tag: active.tagName.toLowerCase(),
    label: (active.getAttribute('aria-label') || active.textContent || active.name || active.id || '').trim().slice(0, 40),
  };
}"""


def _walk_focus_clear(page, scroller_sel, *, head_sel=None, foot_sel=None, key='Tab', max_steps=60):
    """Press Tab or Shift+Tab across scrollable content inside scroller_sel and assert every newly focused control stays
    completely clear of sticky header and footer bars while the container actually scrolls in that direction."""
    start = page.evaluate(FOCUS_CLEAR, [scroller_sel, head_sel, foot_sel])
    assert not start.get('missing') and start['maxScroll'] > 40, start
    start_top = start['scrollTop']
    moved = False
    checked = 0
    for _ in range(max_steps):
        page.keyboard.press(key)
        state = page.evaluate(FOCUS_CLEAR, [scroller_sel, head_sel, foot_sel])
        if not state['inside'] or state['inHead'] or state['inFoot'] or state['isPanel']:
            break
        checked += 1
        if key in ('Tab', 'ArrowDown') and state['scrollTop'] > start_top + 1:
            moved = True
        elif key in ('Shift+Tab', 'ArrowUp') and state['scrollTop'] < start_top - 1:
            moved = True
        focused = state['focused']
        if state['head']:
            assert focused['top'] >= state['head']['bottom'], f'{key} obscured by {head_sel}: {state}'
        if state['foot']:
            assert focused['bottom'] <= state['foot']['top'], f'{key} obscured by {foot_sel}: {state}'
        if moved:
            # Keep checking a few more controls after scroll starts to catch both edges.
            if (key in ('Tab', 'ArrowDown') and state['scrollTop'] >= state['maxScroll'] - 1) or (key in ('Shift+Tab', 'ArrowUp') and state['scrollTop'] <= 1):
                break
    assert checked > 0 and moved, f'{key} did not scroll {scroller_sel}: start={start}, checked={checked}'


def _place_behind_sticky(page, scroller_sel, item_sel, sticky_sel, edge):
    """Scroll scroller_sel so item_sel sits inside the scrollport but hidden behind sticky_sel ('top' or 'bottom'),
    the exact state produced by partial user scrolling where Tab / Shift+Tab must reveal the control."""
    placed = page.evaluate("""([scrollerSel, itemSel, stickySel, edge]) => {
      const s = document.querySelector(scrollerSel);
      const item = s.querySelector(itemSel);
      const bar = s.querySelector(stickySel);
      const sr = s.getBoundingClientRect(), ir = item.getBoundingClientRect(), br = bar.getBoundingClientRect();
      if (edge === 'top') {
        // Place the item's top inside the scrollport (clear of the top edge so focus outline isn't clipped)
        // yet behind the sticky header (ir.top < bar.bottom).
        s.scrollTop += (ir.top - sr.top) - 10;
      } else {
        // Place the item's bottom inside the scrollport yet behind the sticky footer (ir.bottom > bar.top).
        s.scrollTop += (ir.bottom - sr.bottom) + 10;
      }
      const after = item.getBoundingClientRect(), barAfter = bar.getBoundingClientRect();
      return {scrollTop: s.scrollTop, item: after.toJSON(), bar: barAfter.toJSON(), scroller: s.getBoundingClientRect().toJSON()};
    }""", [scroller_sel, item_sel, sticky_sel, edge])
    if edge == 'top':
        assert placed['item']['top'] < placed['bar']['bottom'], placed
    else:
        assert placed['item']['bottom'] > placed['bar']['top'], placed
    return placed


def test_focus_not_obscured_in_scrolled_table_popover_and_dock_body(browser, live_server, h):
    """WCAG 2.2 SC 2.4.11: Tab and Shift+Tab inside a scrolled .table-scroll, a scrolled .popover with sticky head and
    foot, and a scrolled .dock-body with sticky tabs and footers keep the focused control clear of sticky bars."""
    from .test_browser import open_rota, pick_view
    from .test_browser_requests import day, leave

    for n in range(1, 16):
        h.configure('people', {'display_name': f'Synthetic scroll person {n:02d}'})
    w = h.shift(h.workspace('Dock focus scroll'), people=h.seed['people'][:1])['workspace']
    leave(h, on=day(3))

    context, page = sign_in(browser, live_server, 'admin', viewport={'width': 1440, 'height': 460})
    try:
        # 1a. Scrolled .table-scroll (.dt-table): sticky thead th must not obscure focus on ArrowUp/ArrowDown or Shift+Tab.
        navigate(page, 'people')
        table_scroll = page.locator('#main .dt-body > .table-scroll')
        expect(table_scroll.locator('tbody tr[data-row]').nth(15)).to_be_visible()
        table_scroll.evaluate('s => { s.scrollTop = 0; }')
        table_scroll.locator('tbody tr[data-row] .bulk-check').first.focus()
        _walk_focus_clear(page, '#main .dt-body > .table-scroll', head_sel='thead th', key='ArrowDown', max_steps=40)
        # Position row 4 right behind sticky thead th, focus row 5 without scrolling, and ArrowUp into row 4.
        _place_behind_sticky(page, '#main .dt-body > .table-scroll', 'tbody tr[data-row]:nth-of-type(4) .bulk-check', 'thead th', 'top')
        table_scroll.locator('tbody tr[data-row]:nth-of-type(5) .bulk-check').evaluate('n => n.focus({preventScroll: true})')
        page.keyboard.press('ArrowUp')
        state = page.evaluate(FOCUS_CLEAR, ['#main .dt-body > .table-scroll', 'thead th', None])
        assert state['inside'] and not state['inHead'], state
        assert state['focused']['top'] >= state['head']['bottom'], f'ArrowUp obscured by thead th: {state}'

        # 1b. Plain scrolled .table-scroll: Tab and Shift+Tab across focusable rows clear sticky thead th.
        page.evaluate("""() => {
          const wrap = document.createElement('div');
          wrap.id = 'probe-plain-table'; wrap.className = 'table-scroll';
          wrap.style.setProperty('max-height', '220px');
          const rows = Array.from({length: 14}, (_, i) => `<tr><td><button type="button" class="link-button" data-idx="${i}">Row ${i + 1}</button></td></tr>`).join('');
          wrap.innerHTML = `<table><thead><tr><th>Name</th></tr></thead><tbody>${rows}</tbody></table>`;
          document.querySelector('#main').prepend(wrap);
        }""")
        plain = page.locator('#probe-plain-table')
        plain.evaluate('s => { s.scrollTop = 0; }')
        plain.locator('tbody button').first.focus()
        _walk_focus_clear(page, '#probe-plain-table', head_sel='thead th', key='Tab')
        _place_behind_sticky(page, '#probe-plain-table', 'tbody button[data-idx="4"]', 'thead th', 'top')
        plain.locator('tbody button[data-idx="5"]').evaluate('n => n.focus({preventScroll: true})')
        page.keyboard.press('Shift+Tab')
        state = page.evaluate(FOCUS_CLEAR, ['#probe-plain-table', 'thead th', None])
        assert state['inside'] and not state['inHead'], state
        assert state['focused']['top'] >= state['head']['bottom'], f'Shift+Tab obscured by thead th: {state}'
        plain.evaluate('n => n.remove()')

        # 2a. Scrolled .popover with sticky .popover-head and .popover-foot.
        page.set_viewport_size({'width': 1440, 'height': 360})
        page.evaluate("""async () => {
          const {el, button, popover} = await window.importBundle('dom.js');
          const trigger = button('Open sticky popover', () => popover(trigger, panel => {
            panel.classList.add('probe-sticky-pop');
            panel.append(
              el('div', {class: 'popover-head'}, el('div', {}, el('strong', {}, 'Popover heading'), el('small', {}, 'Subtitle'))),
              el('div', {class: 'popover-section'}, ...Array.from({length: 14}, (_, i) =>
                el('button', {type: 'button', class: 'menu-item', 'data-idx': String(i)}, `Option ${i + 1}`))),
              el('div', {class: 'popover-foot'}, el('button', {type: 'button', class: 'menu-item'}, 'Footer action')),
            );
          }, {label: 'Sticky popover'}));
          trigger.id = 'probe-pop-trigger';
          document.querySelector('#main').prepend(trigger);
        }""")
        page.locator('#probe-pop-trigger').click()
        pop = page.locator('.popover.probe-sticky-pop')
        expect(pop).to_be_visible()
        pop.evaluate('p => { p.scrollTop = 0; }')
        pop.locator('.popover-section button').first.focus()
        _walk_focus_clear(page, '.popover.probe-sticky-pop', head_sel='.popover-head', foot_sel='.popover-foot', key='Tab')
        pop.evaluate('p => { p.scrollTop = p.scrollHeight; }')
        pop.locator('.popover-section button').last.focus()
        _walk_focus_clear(page, '.popover.probe-sticky-pop', head_sel='.popover-head', foot_sel='.popover-foot', key='Shift+Tab')
        page.keyboard.press('Escape')
        expect(pop).to_have_count(0)

        # 2b. Scrolled real Schedule View settings .popover.vs-pop with sticky .vs-name/.vs-back and .vs-foot.
        open_rota(page, w['id'])
        page.locator('#main .dt-tool[aria-label^="View settings"]').first.click()
        vs = page.locator('.popover.vs-pop')
        expect(vs).to_be_visible()
        expect(vs.locator('.vs-name')).to_be_visible()
        expect(vs.locator('.vs-foot')).to_be_visible()
        vs.evaluate('p => { p.scrollTop = 0; }')
        vs.locator('.vs-sec button:not(:disabled)').first.focus()
        _walk_focus_clear(page, '.popover.vs-pop', head_sel='.vs-name', foot_sel='.vs-foot', key='Tab', max_steps=120)
        vs.evaluate('p => { p.scrollTop = p.scrollHeight; }')
        vs.locator('.vs-sec button:not(:disabled)').last.evaluate('n => n.focus({preventScroll: true})')
        _walk_focus_clear(page, '.popover.vs-pop', head_sel='.vs-name', foot_sel='.vs-foot', key='Shift+Tab', max_steps=120)
        vs.get_by_role('button', name='Properties').click()
        expect(vs.locator('.vs-back')).to_be_visible()
        expect(vs.locator('.vs-foot')).to_be_visible()
        vs.evaluate('p => { p.scrollTop = 0; }')
        vs.locator('.vs-sec button:not(:disabled)').first.focus()
        _walk_focus_clear(page, '.popover.vs-pop', head_sel='.vs-back', foot_sel='.vs-foot', key='Tab', max_steps=120)
        vs.evaluate('p => { p.scrollTop = p.scrollHeight; }')
        vs.locator('.vs-sec button:not(:disabled)').last.evaluate('n => n.focus({preventScroll: true})')
        _walk_focus_clear(page, '.popover.vs-pop', head_sel='.vs-back', foot_sel='.vs-foot', key='Shift+Tab', max_steps=120)
        page.keyboard.press('Escape')
        expect(vs).to_have_count(0)

        # 2c. Scrolled .popover.dt-pop with sticky .dt-pop-foot.
        page.evaluate("""async () => {
          const {el, button, popover} = await window.importBundle('dom.js');
          const trigger = button('Open dt popover', () => popover(trigger, panel => {
            panel.classList.add('dt-pop', 'probe-dt-pop');
            panel.append(
              el('div', {class: 'dt-pop-list'}, ...Array.from({length: 14}, (_, i) =>
                el('button', {type: 'button', class: 'menu-item', 'data-idx': String(i)}, `Filter ${i + 1}`))),
              el('div', {class: 'dt-pop-foot'}, el('button', {type: 'button', class: 'button ghost small'}, 'Reset')),
            );
          }, {label: 'Table popover'}));
          trigger.id = 'probe-dt-pop-trigger';
          document.querySelector('#main').prepend(trigger);
        }""")
        page.locator('#probe-dt-pop-trigger').click()
        dt_pop = page.locator('.popover.probe-dt-pop')
        expect(dt_pop).to_be_visible()
        dt_pop.evaluate('p => { p.scrollTop = 0; }')
        dt_pop.locator('.dt-pop-list button').first.focus()
        _walk_focus_clear(page, '.popover.probe-dt-pop', foot_sel='.dt-pop-foot', key='Tab')
        page.keyboard.press('Escape')
        expect(dt_pop).to_have_count(0)

        # 3a. Scrolled .dock-body with sticky .sheet-tabs (top) and sticky .form-footer (bottom).
        page.set_viewport_size({'width': 1440, 'height': 460})
        pick_view(page, 'List')
        page.locator('tr.dt-open td strong').first.click()
        page.locator('.wk-panel').get_by_role('button', name='Edit session', exact=True).click()
        editor = page.locator('.dock-panel')
        expect(editor.locator('.sheet-tabs')).to_be_visible()
        expect(editor.locator('.form-footer')).to_be_visible()
        for _ in range(3):
            editor.get_by_role('button', name='Add participant', exact=True).click()
        dock_body = '.dock-panel .dock-body'
        tab_panel = editor.locator('[role=tabpanel]:not([hidden])')
        fields = tab_panel.locator('input:not([type=hidden]):not(:disabled), select:not(:disabled), button:not(:disabled)')
        page.locator(dock_body).evaluate('b => { b.scrollTop = 0; }')
        fields.first.focus()
        _walk_focus_clear(page, dock_body, head_sel='.sheet-tabs', foot_sel='.form-footer', key='Tab', max_steps=120)
        page.locator(dock_body).evaluate('b => { b.scrollTop = b.scrollHeight; }')
        fields.last.evaluate('n => n.focus({preventScroll: true})')
        _walk_focus_clear(page, dock_body, head_sel='.sheet-tabs', foot_sel='.form-footer', key='Shift+Tab', max_steps=120)
        editor.get_by_role('button', name='Close panel').click()
        if page.get_by_role('button', name='Discard changes').count():
            page.get_by_role('button', name='Discard changes').click()
        expect(editor).to_have_count(0)

        # 3b. Scrolled .dock-body (.person-panel) with sticky .page-tabs (top).
        navigate(page, 'people')
        page.locator('#main tr[data-row] td strong').first.click()
        person_panel = page.locator('.dock-panel.person-panel')
        expect(person_panel.locator('.page-tabs')).to_be_visible()
        expect(person_panel.locator('.loading')).to_have_count(0)
        person_panel.locator('.dock-body').evaluate("""b => {
          const panel = b.querySelector('[role=tabpanel]:not([hidden])');
          for (let i = 0; i < 16; i++) {
            const row = document.createElement('p');
            const btn = document.createElement('button');
            btn.type = 'button'; btn.className = 'button secondary probe-person-btn';
            btn.dataset.idx = String(i);
            btn.textContent = `Action ${i + 1}`;
            row.append(btn);
            panel.append(row);
          }
          b.scrollTop = b.scrollHeight;
        }""")
        person_panel.locator('.probe-person-btn').last.evaluate('n => n.focus({preventScroll: true})')
        _walk_focus_clear(page, '.dock-panel.person-panel .dock-body', head_sel='.page-tabs', key='Shift+Tab')
        _place_behind_sticky(page, '.dock-panel.person-panel .dock-body', '.probe-person-btn[data-idx="3"]', '.page-tabs', 'top')
        person_panel.locator('.probe-person-btn[data-idx="4"]').evaluate('n => n.focus({preventScroll: true})')
        page.keyboard.press('Shift+Tab')
        state = page.evaluate(FOCUS_CLEAR, ['.dock-panel.person-panel .dock-body', '.page-tabs', None])
        assert state['inside'] and not state['inHead'], state
        assert state['focused']['top'] >= state['head']['bottom'], f'Shift+Tab obscured by .page-tabs: {state}'
        person_panel.get_by_role('button', name='Close panel').click()
        expect(person_panel).to_have_count(0)

        # 3c. Scrolled .dock-body (.request-panel) with sticky .request-actions.request-foot (bottom).
        navigate(page, 'requests')
        page.locator('#main tr[data-row]').first.click()
        req_panel = page.locator('.dock-panel.request-panel')
        expect(req_panel.locator('.request-actions.request-foot')).to_be_visible()
        expect(req_panel.locator('.request-history-wait')).to_have_count(0)
        req_panel.locator('.dock-body').evaluate("""b => {
          const foot = b.querySelector('.request-actions.request-foot');
          const wrap = document.createElement('div');
          wrap.className = 'probe-req-list';
          for (let i = 0; i < 16; i++) {
            const row = document.createElement('p');
            const btn = document.createElement('button');
            btn.type = 'button'; btn.className = 'button secondary probe-req-btn';
            btn.dataset.idx = String(i);
            btn.textContent = `Detail ${i + 1}`;
            row.append(btn);
            wrap.append(row);
          }
          foot.before(wrap);
          b.scrollTop = 0;
        }""")
        req_panel.locator('.probe-req-btn').first.evaluate('n => n.focus({preventScroll: true})')
        _walk_focus_clear(page, '.dock-panel.request-panel .dock-body', foot_sel='.request-actions.request-foot', key='Tab')
        _place_behind_sticky(page, '.dock-panel.request-panel .dock-body', '.probe-req-btn[data-idx="8"]', '.request-actions.request-foot', 'bottom')
        req_panel.locator('.probe-req-btn[data-idx="7"]').evaluate('n => n.focus({preventScroll: true})')
        page.keyboard.press('Tab')
        state = page.evaluate(FOCUS_CLEAR, ['.dock-panel.request-panel .dock-body', None, '.request-actions.request-foot'])
        assert state['inside'] and not state['inFoot'], state
        assert state['focused']['bottom'] <= state['foot']['top'], f'Tab obscured by .request-foot: {state}'
    finally:
        context.close()


def test_focus_visible_in_forced_colors(browser, live_server, h):
    """maintenance: Windows High Contrast drops box-shadow rings; a focused field and picker button still draw an outline."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        page.emulate_media(forced_colors='active')
        navigate(page, 'home')
        styles = page.evaluate("""() => { const host = document.createElement('div'); host.className = 'field';
          document.querySelector('#main').append(host); const out = {};
          for (const [tag, cls] of [['input', ''], ['button', 'pick-button'], ['button', 'button']]) {
            const n = document.createElement(tag); if (cls) n.className = cls; host.append(n); n.focus({focusVisible: true});
            const s = getComputedStyle(n); out[tag + '.' + cls] = [s.outlineStyle, parseFloat(s.outlineWidth)]; }
          host.remove(); return out; }""")
        assert all(style != 'none' and width >= 2 for style, width in styles.values()), styles
    finally:
        context.close()


@pytest.mark.parametrize('scheme', ['light', 'dark'])
def test_role_chips_are_neutral(browser, live_server, h, scheme):
    """LIVE-09: access roles are one neutral slate chip whatever the role (DESIGN: colour is for duty types)."""
    context, page = sign_in(browser, live_server, 'admin', color_scheme=scheme)
    try:
        navigate(page, 'access/people')
        chips = page.locator('#main .role-chip')
        expect(chips.first).to_be_visible()
        assert chips.evaluate_all("cs => cs.every(c => c.classList.contains('duty-slate'))")
        assert len(set(chips.evaluate_all("cs => cs.map(c => getComputedStyle(c).backgroundColor)"))) == 1
    finally:
        context.close()


def test_escape_from_account_menu_folds_the_rail(browser, live_server, h):
    """LIVE-49: the account menu opened from the folded rail closes with Escape and takes the rail's overlay with it."""
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'requests')
        account = page.locator('.sidebar .account-button')
        account.focus()
        page.keyboard.press('Enter')
        expect(page.get_by_role('dialog', name='Account')).to_be_visible()
        page.keyboard.press('Escape')
        expect(page.get_by_role('dialog', name='Account')).to_have_count(0)
        expect(page.locator('.sidebar.peek')).to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize('role,page_key,opener', [
    ('coordinator', 'rules', '.dt-tool[aria-label^="Filter"]'),       # maintenance: a filter popover with a select inside
    ('admin', 'people', '.dt-tool[aria-label^="View settings"]'),       # a view-settings popover (the v1 Rules list has none)
    ('admin', 'people', 'button.dt-more'),                              # a row's menu()
])
def test_closing_a_popover_or_menu_with_escape_gives_the_focus_back_to_its_button(browser, live_server, h, role, page_key, opener):
    """maintenance (WCAG 2.4.3): Escape closes a value list first, then its popover, and the focus is on the button that opened
    it, never on a field of the closed panel. ArrowDown opens a focused select's list; on anything else it does nothing,
    so the second Escape then lands on the button, which keeps the focus."""
    context, page = sign_in(browser, live_server, role)
    try:
        navigate(page, page_key)
        button = page.locator(f'#main {opener}').first
        button.focus()
        page.keyboard.press('Enter')
        expect(button).to_have_attribute('aria-expanded', 'true')
        page.keyboard.press('ArrowDown')
        page.keyboard.press('Escape')
        page.keyboard.press('Escape')
        expect(page.locator('.popover, .picker')).to_have_count(0)
        expect(button).to_have_attribute('aria-expanded', 'false')
        expect(button).to_be_focused()
    finally:
        context.close()


TAB_STOP = """() => { const a = document.activeElement;
  const col = a.closest('#main .home-main') ? 'main' : a.closest('#main .home-side') ? 'side' : a.closest('.app-footer') ? 'footer' : 'other';
  return {col, top: a.getBoundingClientRect().top + scrollY, name: (a.getAttribute('aria-label') || a.textContent || a.tagName).trim().slice(0, 40)}; }"""


def test_home_tab_order_reads_column_by_column_and_footer_status_is_not_a_tab_stop(browser, live_server, h):
    """maintenance (WCAG 1.3.2, 2.4.3): Tab reads Home's main column top to bottom, then the side column, never back; the
    footer's connection, save state and environment badge do nothing, so they are no Tab stops (their names stay)."""
    h.shift(h.workspace('Home order'), people=h.seed['people'][:2])
    # The side column needs a control of its own to be read after the main one: a notice with a link (a coordinator
    # with no staff profile has no duties or calendar card there, and nobody is away).
    from datetime import date
    from apps.api import models as m
    from apps.api.db import transaction
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.DepartmentContent(department_id=h.seed['department_id'], name='Home order notice', starts_on=date(2020, 1, 1),
                                   url='https://example.org/home-order'))
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'home')
        expect(page.locator('#main .home-grid .home-side')).to_be_visible()
        expect(page.locator('#main .home-side').get_by_role('link', name='Open link: Home order notice')).to_be_visible()
        expect(page.locator('#main .home-months')).to_be_visible()
        expect(page.locator('#main .home-grid .loading')).to_have_count(0)
        fonts_ready(page)
        page.locator('#main').focus()
        stops = []
        for _ in range(150):  # until Tab has passed the footer
            page.keyboard.press('Tab')
            stops.append(page.evaluate(TAB_STOP))
            if stops[-1]['col'] == 'other' and any(s['col'] == 'footer' for s in stops):
                break
        cols = [s['col'] for s in stops if s['col'] in ('main', 'side')]
        assert 'main' in cols and 'side' in cols, stops
        assert cols == sorted(cols, key=['main', 'side'].index), [(s['col'], s['name']) for s in stops]
        for col in ('main', 'side'):
            tops = [s for s in stops if s['col'] == col]
            back = [(a['name'], b['name']) for a, b in zip(tops, tops[1:]) if b['top'] < a['top'] - 4]
            assert not back, back
        footer = page.locator('.app-footer')
        for status in (footer.locator('#connection'), footer.locator('#save-state'), footer.locator('.env-badge')):
            expect(status).to_have_js_property('tabIndex', -1)
    finally:
        context.close()


@pytest.mark.parametrize('viewport', [{'width': 1440, 'height': 900}, {'width': 390, 'height': 844}])
def test_async_menu_and_sheet_closings_return_focus_to_their_opener(browser, live_server, viewport):
    """WCAG 2.4.3: dialogs opened from async buttons or menus, and docked panels/sheets opened from popovers, return
    focus to their triggering control on close instead of dropping to body or #main."""
    context, page = sign_in(browser, live_server, 'coordinator', viewport=viewport)
    try:
        navigate(page, 'people')
        page.evaluate("""async () => {
          const {el, button, menu, showDialog} = await window.importBundle('dom.js');
          const {dockPanel} = await window.importBundle('side_panel.js');
          const host = el('div', {id: 'focus-return-fixture'});
          const asyncBtn = button('Open async dialog', async () => {
            await new Promise(r => setTimeout(r, 40));
            showDialog('Async focus dialog', '', body => body.append(el('input', {type: 'text', 'aria-label': 'Note'})));
          });
          asyncBtn.id = 'async-opener';
          const menuBtn = button('Open dialog menu', () => menu(menuBtn, 'Dialog menu', [
            {label: 'Open menu dialog', icon: 'edit', run: () => showDialog('Menu focus dialog', '', body => body.append(el('input', {type: 'text', 'aria-label': 'Item'})))},
          ]));
          menuBtn.id = 'menu-opener';
          const sheetBtn = button('Open panel menu', () => menu(sheetBtn, 'Panel menu', [
            {label: 'Open docked sheet', icon: 'people', run: () => dockPanel({key: 'focus-test-sheet', title: 'Focus test sheet', build: ({body}) => body.append(el('p', {}, 'Details'))})},
          ]));
          sheetBtn.id = 'sheet-opener';
          host.append(asyncBtn, menuBtn, sheetBtn);
          document.querySelector('#main').prepend(host);
        }""")

        # 1. Async button disables while awaiting, then opens dialog; Escape returns focus to that button.
        async_btn = page.locator('#async-opener')
        async_btn.click()
        dialog = page.get_by_role('dialog', name='Async focus dialog', exact=True)
        expect(dialog).to_be_visible()
        page.keyboard.press('Escape')
        expect(dialog).to_have_count(0)
        expect(async_btn).to_be_focused()

        # 2. Menu item opens dialog; Escape returns focus to the menu trigger button.
        menu_btn = page.locator('#menu-opener')
        menu_btn.click()
        page.get_by_role('menuitem', name='Open menu dialog', exact=True).click()
        menu_dialog = page.get_by_role('dialog', name='Menu focus dialog', exact=True)
        expect(menu_dialog).to_be_visible()
        page.keyboard.press('Escape')
        expect(menu_dialog).to_have_count(0)
        expect(menu_btn).to_be_focused()

        # 3. Menu item opens a docked panel (sheet on phone); closing returns focus to the menu trigger button.
        sheet_btn = page.locator('#sheet-opener')
        sheet_btn.click()
        page.get_by_role('menuitem', name='Open docked sheet', exact=True).click()
        panel = page.locator('.dock-panel')
        expect(panel).to_be_visible()
        panel.get_by_role('button', name='Close panel', exact=True).click()
        expect(panel).to_have_count(0)
        expect(sheet_btn).to_be_focused()
    finally:
        context.close()


MORE_ICON_CONTRAST = r"""() => {
  const rgb = c => c.match(/[\d.]+/g).map(Number).slice(0, 3);
  const lum = c => { const [r, g, b] = rgb(c).map(v => { v /= 255; return v <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4; });
                     return 0.2126 * r + 0.7152 * g + 0.0722 * b; };
  const ratio = (a, b) => { const [x, y] = [lum(a), lum(b)].sort((p, q) => p - q); return (y + 0.05) / (x + 0.05); };
  const under = n => { for (let e = n; e; e = e.parentElement) { const c = getComputedStyle(e).backgroundColor;
                       if (!/rgba\(.*,\s*0\)$/.test(c) && c !== 'transparent') return c; } return getComputedStyle(document.body).backgroundColor; };
  const out = [];
  for (const svg of document.querySelectorAll('button.icon-button svg[data-icon=dots]')) {
    const btn = svg.closest('button');
    const r = btn.getBoundingClientRect();
    if (!r.width || !r.height || getComputedStyle(btn).visibility === 'hidden') continue;
    const style = getComputedStyle(svg);
    out.push({
      label: btn.getAttribute('aria-label') || btn.className,
      ratio: ratio(style.stroke === 'none' ? getComputedStyle(btn).color : style.stroke, under(btn)),
      strokeWidth: parseFloat(style.strokeWidth),
    });
  }
  return out;
}"""


@pytest.mark.parametrize('scheme', ['light', 'dark'])
def test_more_icon_buttons_meet_3_to_1_contrast_in_light_and_dark(browser, live_server, h, scheme):
    """S-13 (WCAG 2.2 SC 1.4.11): visible More (⋯) icon buttons meet >= 3:1 contrast and render solid dots in both themes."""
    context, page = sign_in(browser, live_server, 'admin')
    try:
        page.emulate_media(color_scheme=scheme, reduced_motion='reduce')
        navigate(page, 'people')
        expect(page.locator('button.dt-more').first).to_be_visible()
        measured = page.evaluate(MORE_ICON_CONTRAST)
        assert measured, 'expected at least one visible More icon button'
        low = [m for m in measured if m['ratio'] < 3.0 or m['strokeWidth'] < 3.0]
        assert not low, f'{scheme}: {low}'
    finally:
        context.close()
