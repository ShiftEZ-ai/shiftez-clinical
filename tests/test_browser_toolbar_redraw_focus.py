"""Keyboard journeys verifying toolbar and collection redraws transfer focus and re-anchor open popovers and pickers."""
import re

import pytest
from playwright.sync_api import expect

from .collection_fixture import mount
from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401

pytestmark = pytest.mark.browser


def anchored_to(trigger, panel):
    """The floating panel sits beside/below/above its live trigger and overlaps it horizontally."""
    t, p = trigger.bounding_box(), panel.bounding_box()
    assert t and p, (t, p)
    vertical = p['y'] >= t['y'] + t['height'] - 2 or p['y'] + p['height'] <= t['y'] + 2
    return vertical and p['x'] < t['x'] + t['width'] and p['x'] + p['width'] > t['x']


def test_settings_button_keyboard_journey_keeps_popover_and_focus_across_toolbar_redraw(browser, live_server, h):
    w = h.shift(
        h.workspace('Settings redraw draft', '2026-10-01', '2026-11-01'),
        start='2026-10-05T08:00:00+02:00',
        end='2026-10-05T12:00:00+02:00',
    )['workspace']
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        navigate(page, f"schedule/week/2026-10-04?edit={w['id']}")
        bar = page.locator('.planner-toolbar')
        settings = bar.get_by_role('button', name=re.compile(r'^View settings\b'))
        expect(settings).to_be_visible()

        # Open View settings strictly via keyboard.
        settings.focus()
        page.keyboard.press('Enter')
        pop = page.get_by_role('dialog', name='View settings', exact=True)
        expect(pop).to_be_visible()
        expect(settings).to_have_attribute('aria-expanded', 'true')
        expect(settings).to_have_class(re.compile(r'\bis-open\b'))

        # Change Layout via keyboard (manual activation: ArrowRight then Space), triggering a full toolbar redraw.
        old_btn = settings.element_handle()
        layout_group = pop.get_by_role('radiogroup', name='Layout', exact=True)
        cal_radio = layout_group.get_by_role('radio', name='Calendar', exact=True)
        list_radio = layout_group.get_by_role('radio', name='List', exact=True)
        expect(cal_radio).to_have_attribute('aria-checked', 'true')
        cal_radio.focus()
        for _ in range(6):
            if list_radio.evaluate('n => n === document.activeElement'):
                break
            page.keyboard.press('ArrowRight')
        expect(list_radio).to_be_focused()
        page.keyboard.press('Space')

        # The old toolbar button is detached; the popover stays open and re-anchors to the live replacement button.
        page.wait_for_function('node => !node.isConnected', arg=old_btn)
        expect(pop).to_be_visible()
        expect(list_radio).to_have_attribute('aria-checked', 'true')
        expect(settings).to_have_attribute('aria-expanded', 'true')
        expect(settings).to_have_class(re.compile(r'\bis-open\b'))
        expect(page.locator('.pop-arrow')).to_have_count(1)
        assert anchored_to(settings, pop)

        # Escape closes the popover and returns focus directly to the live replacement View settings button.
        page.keyboard.press('Escape')
        expect(pop).to_have_count(0)
        expect(settings).to_be_focused()
        expect(settings).to_have_attribute('aria-expanded', 'false')

        # With focus directly on the settings button (popover closed), a toolbar redraw transfers focus to the replacement.
        before_redraw = settings.element_handle()
        page.evaluate("window.dispatchEvent(new Event('rota-recheck'))")
        page.wait_for_function('node => !node.isConnected', arg=before_redraw)
        expect(settings).to_be_focused()
    finally:
        context.close()


def test_collection_settings_button_keyboard_journey_survives_full_table_redraw(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        navigate(page, 'people')
        toolbar = page.locator('#main .dt-toolbar')
        settings = toolbar.get_by_role('button', name=re.compile(r'^View settings\b'))
        expect(settings).to_be_visible()

        settings.focus()
        page.keyboard.press('Enter')
        pop = page.get_by_role('dialog', name='View settings', exact=True)
        expect(pop).to_be_visible()

        layouts = pop.get_by_role('radiogroup', name='Layout', exact=True)
        table_radio = layouts.get_by_role('radio', name='Table', exact=True)
        cards_radio = layouts.get_by_role('radio', name='Cards', exact=True)
        expect(table_radio).to_be_focused()
        page.keyboard.press('ArrowRight')
        expect(cards_radio).to_be_focused()
        page.keyboard.press('Space')
        expect(cards_radio).to_have_attribute('aria-checked', 'true')
        expect(page.locator('#main .dt-cards')).to_be_visible()

        # Trigger a full page redraw replacing the table and toolbar while View settings is open.
        old_btn = settings.element_handle()
        page.evaluate("window.dispatchEvent(new Event('rota-recheck'))")
        page.wait_for_function('node => !node.isConnected', arg=old_btn)
        expect(pop).to_be_visible()
        expect(settings).to_have_attribute('aria-expanded', 'true')
        expect(settings).to_have_class(re.compile(r'\bis-open\b'))
        assert anchored_to(settings, pop)

        # Switching back to Table inside the adopted popover updates the live replacement collection.
        cards_radio.focus()
        page.keyboard.press('ArrowLeft')
        expect(table_radio).to_be_focused()
        page.keyboard.press('Space')
        expect(page.locator('#main .dt-table')).to_be_visible()

        # Escape closes View settings and returns focus to the live replacement View settings button.
        page.keyboard.press('Escape')
        expect(pop).to_have_count(0)
        expect(settings).to_be_focused()
    finally:
        context.close()


def test_column_value_picker_keyboard_journey_reanchors_and_returns_focus_across_redraw(browser, live_server, h):
    rank_a = h.configure('categories', {'name': 'Synthetic rank alpha', 'starts_on': '2020-01-01', 'sort_order': 1})['record']['id']
    rank_b = h.configure('categories', {'name': 'Synthetic rank beta', 'starts_on': '2020-01-01', 'sort_order': 2})['record']['id']
    p1 = h.configure('people', {'display_name': 'Synthetic clinician alpha'})['record']['id']
    p2 = h.configure('people', {'display_name': 'Synthetic clinician beta'})['record']['id']
    h.command('coordinator', 'membership.create', {'person_id': p1, 'category_id': rank_a, 'starts_on': '2020-01-01'})
    h.command('coordinator', 'membership.create', {'person_id': p2, 'category_id': rank_b, 'starts_on': '2020-01-01'})

    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        navigate(page, 'people')
        main = page.locator('#main')
        rank_btn = main.locator('thead th[data-col="rank"] > .dt-sort')
        expect(rank_btn).to_be_visible()
        initial_rows = main.locator('tbody tr[data-row]').count()
        assert initial_rows >= 2

        # Keyboard: open Current rank column menu -> navigate to "Filter by Current rank…" -> open value picker.
        rank_btn.focus()
        page.keyboard.press('Enter')
        col_pop = page.get_by_role('dialog', name='Current rank column', exact=True)
        expect(col_pop).to_be_visible()
        filter_item = col_pop.get_by_role('menuitem', name='Filter by Current rank…', exact=True)
        for _ in range(8):
            if filter_item.evaluate('n => n === document.activeElement'):
                break
            page.keyboard.press('ArrowDown')
        expect(filter_item).to_be_focused()
        page.keyboard.press('Enter')

        pick_trigger = col_pop.locator('.pick-button')
        expect(pick_trigger).to_be_focused()
        page.keyboard.press('Enter')
        picker = page.locator('.picker')
        combo = picker.get_by_role('combobox')
        expect(picker).to_be_visible()
        expect(combo).to_be_focused()

        # Toggle "Synthetic rank alpha" via keyboard: triggers table redraw that replaces thead/tbody.
        old_header = rank_btn.element_handle()
        combo.fill('Synthetic rank alpha')
        expect(picker.get_by_role('option', name='Synthetic rank alpha', exact=True)).to_be_visible()
        page.keyboard.press('Enter')

        # Old header button is detached; popover and picker stay open and re-anchor to the live replacement header.
        page.wait_for_function('node => !node.isConnected', arg=old_header)
        expect(col_pop).to_be_visible()
        expect(picker).to_be_visible()
        expect(combo).to_be_focused()
        expect(rank_btn).to_have_attribute('aria-expanded', 'true')
        expect(rank_btn).to_have_class(re.compile(r'\bis-open\b'))
        assert anchored_to(rank_btn, col_pop)
        expect(main.locator('tbody tr[data-row]')).to_have_count(1)
        expect(main.locator('tbody')).to_contain_text('Synthetic clinician alpha')

        # Trigger a full page redraw while the column-value picker is still open.
        before_page_redraw = rank_btn.element_handle()
        page.evaluate("window.dispatchEvent(new Event('rota-recheck'))")
        page.wait_for_function('node => !node.isConnected', arg=before_page_redraw)
        expect(col_pop).to_be_visible()
        expect(picker).to_be_visible()
        expect(rank_btn).to_have_attribute('aria-expanded', 'true')
        expect(rank_btn).to_have_class(re.compile(r'\bis-open\b'))
        assert anchored_to(rank_btn, col_pop)

        # Adding a second value inside the adopted picker updates the live replacement table.
        combo.fill('Synthetic rank beta')
        expect(picker.get_by_role('option', name='Synthetic rank beta', exact=True)).to_be_visible()
        page.keyboard.press('Enter')
        expect(main.locator('tbody tr[data-row]')).to_have_count(2)
        expect(main.locator('tbody')).to_contain_text('Synthetic clinician beta')

        # Escape clears search, next Escape closes picker back to pick_trigger, final Escape returns focus to live header.
        page.keyboard.press('Escape')
        expect(combo).to_have_value('')
        expect(picker).to_be_visible()
        page.keyboard.press('Escape')
        expect(picker).to_have_count(0)
        expect(pick_trigger).to_be_focused()
        page.keyboard.press('Escape')
        expect(col_pop).to_have_count(0)
        expect(rank_btn).to_be_focused()
        expect(rank_btn).to_have_attribute('aria-expanded', 'false')
    finally:
        context.close()


def test_column_value_picker_closes_cleanly_when_redraw_removes_header(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        navigate(page, 'people')
        fixture = mount(page, 'fixture-col-orphan', rows=6)
        status_btn = fixture.locator('thead th[data-col="status"] > .dt-sort')
        status_btn.focus()
        page.keyboard.press('Enter')
        col_pop = page.get_by_role('dialog', name='Status column', exact=True)
        expect(col_pop).to_be_visible()
        col_pop.get_by_role('menuitem', name='Filter by Status…', exact=True).click()
        col_pop.locator('.pick-button').click()
        expect(page.locator('.picker')).to_be_visible()

        # Redraw into an empty state that removes the table header entirely: no orphaned popover or picker remains.
        page.evaluate("window.fixture.rows.length = 0; window.fixture.table.refresh();")
        expect(col_pop).to_have_count(0)
        expect(page.locator('.picker')).to_have_count(0)
        expect(page.locator('.pop-arrow')).to_have_count(0)
        assert page.evaluate("document.activeElement !== document.body")
    finally:
        context.close()
