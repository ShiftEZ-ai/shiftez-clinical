"""Named swap offers use the shared searchable picker across department-sized staff lists on keyboard and touch."""
import pytest
from playwright.sync_api import expect

from .governance_support import identity
from .swap_picker_support import ALWAYS_BLOCKED, DUTY_ONE_BLOCKED, ZOE, seed_department_swap_fixture
from .test_browser import browser, live_server, navigate, sign_in  # noqa: F401
from .test_browser_requests import new_request, no_horizontal_scroll, published

pytestmark = pytest.mark.browser
DESKTOP = {'width': 1440, 'height': 900}
TOUCH_PHONE = {'width': 390, 'height': 900}


def test_named_swap_colleague_picker_desktop_keyboard_and_one_tap_with_150_staff(browser, live_server, h):
    fixture = seed_department_swap_fixture(h)
    by_name = fixture['by_name']
    context, page = sign_in(browser, live_server, 'staff', DESKTOP)
    try:
        navigate(page, 'requests')
        dialog = new_request(page, 'Swap a duty')
        duty = dialog.get_by_label('Your duty to swap', exact=True)
        swap_with = dialog.get_by_label('Swap with', exact=True)

        # Before a duty is chosen, ineligible colleagues must never be exposed in the field.
        expect(duty).to_have_value('')
        expect(swap_with).to_be_disabled()
        expect(swap_with.locator('option[value]:not([value=""])')).to_have_count(0)

        duty.select_option(fixture['duty1_id'])
        expect(swap_with).to_be_enabled()
        expect(swap_with).to_have_value('')
        # 149 colleagues total minus Duty-One Blocked and Always Blocked = 147 eligible colleagues.
        expect(swap_with.locator('option[value]:not([value=""])')).to_have_count(147)

        # One-tap flow without typing: open the shared picker and click an eligible colleague directly.
        swap_with.click()
        picker = page.locator('.picker')
        expect(picker).to_be_visible()
        expect(picker.get_by_role('option')).to_have_count(147)
        labels = picker.locator('.picker-label').all_inner_texts()
        assert labels.index('Fictional colleague 2') < labels.index('Fictional colleague 10')
        assert DUTY_ONE_BLOCKED not in labels and ALWAYS_BLOCKED not in labels
        picker.get_by_role('option', name='Fictional colleague 2', exact=True).click()
        expect(picker).to_have_count(0)
        expect(swap_with).to_have_value(by_name['Fictional colleague 2'])

        # Desktop keyboard: Enter opens search, ineligible names never match, ArrowDown + Enter picks.
        swap_with.focus()
        page.keyboard.press('Enter')
        expect(picker).to_be_visible()
        combo = picker.get_by_role('combobox', name='Search Swap with', exact=True)
        expect(combo).to_be_focused()
        page.keyboard.type('Blocked')
        expect(picker.get_by_role('option')).to_have_count(0)
        expect(picker.get_by_text('Nothing matches', exact=False)).to_be_visible()
        page.keyboard.press('Escape')  # clears search without closing picker
        expect(combo).to_have_value('')
        expect(picker).to_be_visible()
        page.keyboard.type('colleague 14')
        expect(picker.get_by_role('option')).to_have_count(7)  # 14, 114, 140..144
        page.keyboard.press('ArrowDown')
        page.keyboard.press('Enter')
        expect(picker).to_have_count(0)
        expect(swap_with).to_have_value(by_name['Fictional colleague 114'])
        expect(swap_with).to_be_focused()

        # Desktop keyboard: typing directly on the closed control starts accent-insensitive search.
        page.keyboard.type('zoe')
        expect(picker).to_be_visible()
        expect(combo).to_have_value('zoe')
        expect(picker.get_by_role('option')).to_have_count(1)
        expect(picker.get_by_role('option', name=ZOE, exact=True)).to_be_visible()
        page.keyboard.press('Enter')
        expect(picker).to_have_count(0)
        expect(swap_with).to_have_value(by_name[ZOE])

        dialog.get_by_role('button', name='Send offer', exact=True).click()
        expect(page.get_by_text('Offer sent.', exact=False)).to_be_visible()
    finally:
        context.close()

    [swap] = h.get('staff', '/api/swaps')['swaps']
    assert swap['first_assignment_id'] == fixture['duty1_id']
    assert swap['recipient_person_id'] == by_name[ZOE]


def test_named_swap_colleague_picker_touch_phone_excludes_ineligible_and_stale_recent_with_150_staff(browser, live_server, h):
    fixture = seed_department_swap_fixture(h)
    by_name = fixture['by_name']
    context, page = sign_in(browser, live_server, 'staff', TOUCH_PHONE, has_touch=True, is_mobile=True)
    try:
        navigate(page, 'requests')
        dialog = new_request(page, 'Swap a duty')
        duty = dialog.get_by_label('Your duty to swap', exact=True)
        swap_with = dialog.get_by_label('Swap with', exact=True)

        # Pick Duty 2 first, where Duty-One Blocked IS allowed, so they enter Recent picks.
        duty.select_option(fixture['duty2_id'])
        expect(swap_with).to_be_enabled()
        swap_with.tap()
        sheet = page.locator('.picker.sheet')
        expect(sheet).to_be_visible()
        no_horizontal_scroll(page)
        box = sheet.bounding_box()
        assert box is not None
        assert box['x'] >= 0 and box['x'] + box['width'] <= TOUCH_PHONE['width'] + 1
        assert box['y'] >= 0 and box['y'] + box['height'] <= TOUCH_PHONE['height'] + 1

        combo = sheet.get_by_role('combobox', name='Search Swap with', exact=True)
        combo.fill('Duty-One Blocked')
        expect(sheet.get_by_role('option', name=DUTY_ONE_BLOCKED, exact=True)).to_be_visible()
        sheet.get_by_role('option', name=DUTY_ONE_BLOCKED, exact=True).tap()
        expect(sheet).to_have_count(0)
        expect(swap_with).to_have_value(by_name[DUTY_ONE_BLOCKED])

        # Reopen the sheet so Duty-One Blocked is visible in Recent, then switch duty while open:
        # stale colleagues must vanish and the sheet must close immediately.
        swap_with.tap()
        expect(sheet).to_be_visible()
        expect(sheet.locator('.picker-group').first).to_contain_text('Recent')
        expect(sheet.get_by_role('option', name=DUTY_ONE_BLOCKED, exact=True)).to_be_visible()
        duty.evaluate("""(sel, id) => {
            sel.value = id;
            sel.dispatchEvent(new Event('change', {bubbles: true}));
        }""", fixture['duty1_id'])
        expect(sheet).to_have_count(0)
        expect(swap_with).to_be_enabled()
        expect(swap_with).to_have_value('')

        # On Duty 1, Duty-One Blocked is NOT allowed: never in Recent, never in list, never in search.
        swap_with.tap()
        expect(sheet).to_be_visible()
        expect(sheet.get_by_role('option', name=DUTY_ONE_BLOCKED, exact=True)).to_have_count(0)
        expect(sheet.get_by_role('option', name=ALWAYS_BLOCKED, exact=True)).to_have_count(0)
        combo = sheet.get_by_role('combobox', name='Search Swap with', exact=True)
        combo.fill(DUTY_ONE_BLOCKED)
        expect(sheet.get_by_role('option')).to_have_count(0)
        combo.fill(ALWAYS_BLOCKED)
        expect(sheet.get_by_role('option')).to_have_count(0)
        combo.fill('colleague 137')
        expect(sheet.get_by_role('option')).to_have_count(1)
        sheet.get_by_role('option', name='Fictional colleague 137', exact=True).tap()
        expect(sheet).to_have_count(0)
        expect(swap_with).to_have_value(by_name['Fictional colleague 137'])

        no_horizontal_scroll(page)
        dialog.get_by_role('button', name='Send offer', exact=True).tap()
        expect(page.get_by_text('Offer sent.', exact=False)).to_be_visible()
    finally:
        context.close()

    [swap] = h.get('staff', '/api/swaps')['swaps']
    assert swap['first_assignment_id'] == fixture['duty1_id']
    assert swap['recipient_person_id'] == by_name['Fictional colleague 137']


def test_named_swap_colleague_picker_uses_shared_picker_on_touch_phone_for_short_eligible_list(browser, live_server, h):
    colleague = h.seed['people'][1]
    identity(h, 'staff_two', ['staff'], colleague)
    published(h, days=2)
    context, page = sign_in(browser, live_server, 'staff', TOUCH_PHONE, has_touch=True, is_mobile=True)
    try:
        navigate(page, 'requests')
        dialog = new_request(page, 'Swap a duty')
        swap_with = dialog.get_by_label('Swap with', exact=True)
        expect(swap_with).to_be_enabled()
        swap_with.tap()
        sheet = page.locator('.picker.sheet')
        expect(sheet).to_be_visible()
        expect(sheet.get_by_role('combobox', name='Search Swap with', exact=True)).to_be_visible()
        sheet.get_by_role('option').first.tap()
        expect(sheet).to_have_count(0)
        expect(swap_with).to_have_value(colleague)
        dialog.get_by_role('button', name='Send offer', exact=True).tap()
        expect(page.get_by_text('Offer sent.', exact=False)).to_be_visible()
    finally:
        context.close()
