"""The pinned row actions on the Schedule list and People list (#2270): the pinned cell is opaque, and scrolled fully
sideways it sits in its own place at the end, so no visible text of its row runs under it, on desktop and phone."""
import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, sign_in, navigate, toolbar, close_popover  # noqa: F401
from .test_browser_schedule import show
from .test_browser_qa_planner import checked_rota

pytestmark = pytest.mark.browser
SIZES = [pytest.param({'width': 1440, 'height': 900}, id='desktop'), pytest.param({'width': 390, 'height': 844}, id='phone')]

# For each drawn row in view: the pinned cell's background alpha, and every visible text box of the row's other cells
# that intersects the pinned cell, after the table box is scrolled fully sideways.
PINNED = """s => {s.scrollLeft = s.scrollWidth;
  const box = s.getBoundingClientRect(), alpha = c => {const m = getComputedStyle(c).backgroundColor.match(/[\\d.]+/g) || [];
    return m.length < 4 ? 1 : Number(m[3]);};
  const rows = [...s.querySelectorAll('tbody tr[data-row]')].filter(r => {const b = r.getBoundingClientRect(); return b.bottom > box.top && b.top < box.bottom;});
  return {head: alpha(s.querySelector('th.dt-actions-col')), rows: rows.slice(0, 15).map(r => {
    const a = r.querySelector('td.dt-actions-col').getBoundingClientRect(), hits = [];
    for (const td of r.querySelectorAll(':scope > td:not(.dt-actions-col)')) {
      const walk = document.createTreeWalker(td, NodeFilter.SHOW_TEXT);
      for (let n = walk.nextNode(); n; n = walk.nextNode()) {
        if (!n.textContent.trim() || n.parentElement.closest('.sr-only')) continue;
        const range = document.createRange(); range.selectNodeContents(n);
        // A text box is visible only inside its clipping boxes (an ellipsis clip, the cell) and the table box.
        let clip = [box.left, box.right];
        for (let e = n.parentElement; e && e !== r; e = e.parentElement)
          if (getComputedStyle(e).overflowX !== 'visible') {const b = e.getBoundingClientRect(); clip = [Math.max(clip[0], b.left), Math.min(clip[1], b.right)];}
        for (const t of range.getClientRects()) {
          const left = Math.max(t.left, clip[0]), right = Math.min(t.right, clip[1]);
          const visible = right > left && t.height > 0 && t.bottom > box.top && t.top < box.bottom;
          if (visible && right > a.left + 0.5 && left < a.right - 0.5 && t.bottom > a.top && t.top < a.bottom) hits.push(n.textContent.trim());}}}
    return {alpha: alpha(r.querySelector('td.dt-actions-col')), hits};})};}"""


def assert_pinned_clear(table):
    scroll = table.locator('.table-scroll')
    expect(scroll.locator('tbody tr[data-row] td.dt-actions-col').first).to_be_visible()
    got = scroll.evaluate(PINNED)
    assert got['head'] == 1, got
    assert got['rows'] and all(r['alpha'] == 1 for r in got['rows']), got
    assert not [r['hits'] for r in got['rows'] if r['hits']], got


@pytest.mark.parametrize('viewport', SIZES)
def test_people_list_pinned_actions_cover_no_text(browser, live_server, h, viewport):
    context, page = sign_in(browser, live_server, 'coordinator', viewport)
    try:
        navigate(page, 'people')
        table = page.locator('#main [data-table=people]')
        if viewport['width'] < 600:  # a phone opens cards; the table is one choice away
            toolbar(table, 'View settings').get_by_role('radio', name='Table', exact=True).click()
            close_popover(page)
        assert_pinned_clear(table)
    finally:
        context.close()


@pytest.mark.parametrize('viewport', SIZES)
def test_schedule_list_pinned_actions_cover_no_text(browser, live_server, h, viewport):
    w, _ = checked_rota(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport)
    try:
        show(page, f"schedule/list/2026-10-05?edit={w['id']}")
        table = page.locator('#main [data-table=planner-list]')
        expect(table.locator('tbody tr[data-row], .dt-card').first).to_be_visible()
        if table.locator('.table-scroll').count():
            assert_pinned_clear(table)
        else:  # a phone draws the list as cards: nothing is pinned over a row
            expect(table.locator('td.dt-actions-col')).to_have_count(0)
    finally:
        context.close()
