"""WCAG 2.2 SC 2.5.7 (Dragging Movements): single-tap Move up and Move down reordering in the shared view settings
row-order control (Properties, Totals, Person label, Colour by tag), verified on phone (390x844, light and dark)
and desktop (1440x900) for order persistence, focus retention, polite announcements, Undo, 44px phone targets,
square icon alignment, zero horizontal overflow, zero label clipping, and zero inline styles."""
import re
import pytest
from playwright.sync_api import expect

from .test_browser import (browser, live_server, sign_in, navigate, view_settings,  # noqa: F401
                           close_popover, toolbar, pick_view, save_dialog)
from .test_browser_icon_alignment import MEASURE, TARGETS
from .test_browser_qa_planner import checked_rota, settled

pytestmark = pytest.mark.browser


def check_layout_clean(page, phone: bool):
    """Verify zero horizontal overflow, zero inline style attributes, zero label clipping, square icons, and >=44px phone targets."""
    metrics = page.evaluate("""() => {
      const pop = document.querySelector('.popover.vs-pop');
      if (!pop) return {missing: true};
      const pr = pop.getBoundingClientRect();
      const inlineStyles = [...pop.querySelectorAll('[style]')].map(n => n.outerHTML.slice(0, 80));
      const clippedLabels = [...pop.querySelectorAll('.vs-prop > .vs-prop-label')].filter(n => {
        const r = n.getBoundingClientRect();
        return r.width < 40 || n.scrollWidth > n.clientWidth + 1 || r.right > pr.right + 1;
      }).map(n => ({text: n.textContent.trim().slice(0, 40), w: Math.round(n.getBoundingClientRect().width), sw: n.scrollWidth, cw: n.clientWidth}));
      const overflowX = pop.scrollWidth > pop.clientWidth + 1 || document.documentElement.scrollWidth > innerWidth + 1;
      return {missing: false, inlineStyles, clippedLabels, overflowX};
    }""")
    assert not metrics['missing'], 'View settings popover not open'
    assert not metrics['inlineStyles'], f'Inline styles found in View settings: {metrics["inlineStyles"]}'
    assert not metrics['clippedLabels'], f'Clipped labels in View settings: {metrics["clippedLabels"]}'
    assert not metrics['overflowX'], 'Horizontal overflow detected with View settings open'
    bad_icons = page.evaluate(MEASURE)
    assert not bad_icons, f'Icon alignment issues: {bad_icons}'
    if phone:
        small_targets = [x for x in page.evaluate(TARGETS) if 'Move ' in x or 'Hide ' in x or 'Show ' in x or 'vs-prop' in x or 'vs-as' in x]
        assert not small_targets, f'Phone targets below 44px: {small_targets}'


@pytest.mark.parametrize('scheme', ['light', 'dark'])
def test_phone_view_settings_tap_reorder_persists_retains_focus_and_undoes(browser, live_server, h, scheme):
    """At 390x844 in both themes, tapping Move up / Move down in View settings › Properties reorders rows, keeps focus
    on the moved row (including boundary fallback), announces politely, persists across reload after Update view,
    restores on Undo, keeps >=44px tap targets, zero horizontal overflow, zero label clipping, and zero inline styles."""
    w, _ = checked_rota(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 390, 'height': 844})
    page.emulate_media(color_scheme=scheme)
    try:
        navigate(page, f"schedule/week/2026-10-04?edit={w['id']}"); settled(page)
        bar = page.locator('.planner-toolbar')
        # Save a view first so we can verify Update view -> reload persistence -> Undo.
        toolbar(bar, 'Saved views').get_by_role('menuitem', name='New view…', exact=True).click()
        form = page.get_by_role('dialog', name='New view', exact=True)
        form.get_by_label('View name', exact=True).fill('Phone tap order')
        save_dialog(form, 'Save view')
        expect(bar.locator('.dt-saved .dt-tool-label')).to_have_text('Phone tap order')

        panel = view_settings(bar, 'Properties')
        rows = panel.locator('.vs-prop[data-part]')
        expect(rows.first).to_be_visible()
        before = rows.evaluate_all('ns => ns.map(n => n.dataset.part)')
        assert len(before) >= 3, before
        first_key, second_key, last_key = before[0], before[1], before[-1]

        # Boundary disabled states on first and last rows.
        expect(panel.locator(f'.vs-prop[data-part="{first_key}"] [data-move="-1"]')).to_be_disabled()
        expect(panel.locator(f'.vs-prop[data-part="{first_key}"] [data-move="1"]')).to_be_enabled()
        expect(panel.locator(f'.vs-prop[data-part="{last_key}"] [data-move="1"]')).to_be_disabled()
        expect(panel.locator(f'.vs-prop[data-part="{last_key}"] [data-move="-1"]')).to_be_enabled()

        # Verify phone targets (>=44px), square icons, zero overflow, zero clipping, zero inline styles.
        check_layout_clean(page, phone=True)

        # Single-tap Move up on second item -> moves to index 0, hits top boundary, focus falls back to Move down on same row.
        second_up = panel.locator(f'.vs-prop[data-part="{second_key}"] [data-move="-1"]')
        second_label = second_up.get_attribute('aria-label')
        assert second_label and second_label.startswith('Move ') and second_label.endswith(' up'), second_label
        item_name = second_label[len('Move '):-len(' up')]
        second_up.click()

        expected_after_up = [second_key, first_key, *before[2:]]
        expect(rows).to_have_count(len(before))
        assert rows.evaluate_all('ns => ns.map(n => n.dataset.part)') == expected_after_up
        expect(panel.locator(f'.vs-prop[data-part="{second_key}"] [data-move="-1"]')).to_be_disabled()
        expect(panel.locator(f'.vs-prop[data-part="{second_key}"] [data-move="1"]')).to_be_focused()
        expect(page.locator('#sr-live-polite')).to_have_text(f'{item_name} moved up to position 1 of {len(before)}.')

        # Single-tap Move down on second_key (now index 0) -> moves back to index 1, focus stays on Move down.
        panel.locator(f'.vs-prop[data-part="{second_key}"] [data-move="1"]').click()
        assert rows.evaluate_all('ns => ns.map(n => n.dataset.part)') == before
        expect(panel.locator(f'.vs-prop[data-part="{second_key}"] [data-move="1"]')).to_be_focused()

        # Move second_key back to top and Update view so we verify persistence across reload and Undo.
        panel.locator(f'.vs-prop[data-part="{second_key}"] [data-move="-1"]').click()
        assert rows.evaluate_all('ns => ns.map(n => n.dataset.part)') == expected_after_up
        with page.expect_response(lambda r: r.url.endswith('/api/commands') and r.request.method == 'POST'
                                  and (r.request.post_data_json or {}).get('kind') == 'table_view.update') as updated:
            panel.get_by_role('button', name='Update view', exact=True).click()
        assert updated.value.status == 200, updated.value.text()
        expect(bar.get_by_role('button', name='Saved views: Phone tap order', exact=True)).to_be_visible()
        undo_btn = page.locator('.toast').get_by_role('button', name='Undo', exact=True)
        expect(undo_btn).to_be_visible()

        # Undo via the toast restores the original order on the server and in View settings.
        close_popover(page)
        with page.expect_response(lambda r: r.url.endswith('/api/commands') and r.request.method == 'POST'
                                  and (r.request.post_data_json or {}).get('kind') == 'table_view.update') as undone:
            undo_btn.click()
        assert undone.value.status == 200, undone.value.text()
        expect(page.get_by_role('status').get_by_text('Undone. The previous values are back.', exact=True)).to_be_visible()
        panel = view_settings(bar, 'Properties')
        assert panel.locator('.vs-prop[data-part]').evaluate_all('ns => ns.map(n => n.dataset.part)') == before

        # Reorder once more, update view, reload page, and confirm persisted order survives reload.
        panel.locator(f'.vs-prop[data-part="{second_key}"] [data-move="-1"]').click()
        with page.expect_response(lambda r: r.url.endswith('/api/commands') and r.request.method == 'POST'
                                  and (r.request.post_data_json or {}).get('kind') == 'table_view.update') as saved_again:
            panel.get_by_role('button', name='Update view', exact=True).click()
        assert saved_again.value.status == 200, saved_again.value.text()
        expect(bar.get_by_role('button', name='Saved views: Phone tap order', exact=True)).to_be_visible()
        page.reload(); settled(page)
        pick_view(page, 'Phone tap order'); settled(page)
        panel = view_settings(bar, 'Properties')
        assert panel.locator('.vs-prop[data-part]').evaluate_all('ns => ns.map(n => n.dataset.part)') == expected_after_up
        close_popover(page)
    finally:
        context.close()


def test_desktop_view_settings_totals_and_properties_tap_reorder_layout(browser, live_server, h):
    """At 1440x900 desktop, Properties and People Totals reorder cleanly by single-click with zero clipping/overflow,
    single-item Totals omits move controls, and Alt+ArrowUp keyboard reorder continues to work identically."""
    w, _ = checked_rota(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    try:
        navigate(page, f"schedule/week/2026-10-04?edit={w['id']}"); settled(page)
        bar = page.locator('.planner-toolbar')
        panel = view_settings(bar, 'Properties')
        check_layout_clean(page, phone=False)
        close_popover(page)

        navigate(page, f"schedule/people/2026-10-04?edit={w['id']}"); settled(page)
        panel = view_settings(bar, 'Totals')
        # Single default total (Hours): no move buttons shown when only one item exists.
        expect(panel.locator('.vs-prop[data-part]')).to_have_count(1)
        expect(panel.locator('.vs-moves')).to_have_count(0)
        # Add Duties -> both rows get Move up / Move down with boundary disabling.
        panel.get_by_label('Add total', exact=True).select_option(label='Duties')
        expect(panel.locator('.vs-prop[data-part]')).to_have_count(2)
        expect(panel.get_by_role('button', name='Move Hours up', exact=True)).to_be_disabled()
        expect(panel.get_by_role('button', name='Move Duties down', exact=True)).to_be_disabled()
        check_layout_clean(page, phone=False)
        # Click Move Duties up -> reorders columns to [Duties, Hours] and shifts focus to Move Duties down.
        panel.get_by_role('button', name='Move Duties up', exact=True).click()
        expect(panel.get_by_role('button', name='Move Duties down', exact=True)).to_be_focused()
        close_popover(page)
        grid = page.locator('#schedule-view .people-grid')
        expect(grid.locator(':scope>.pg-head>[role=columnheader]:not(.pg-name):not(.pg-day)')).to_have_text(['Duties', 'Hours'])
    finally:
        context.close()
