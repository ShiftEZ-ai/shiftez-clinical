"""Announcements in the browser: a coordinator writes one for a rank; the right people see it and are told."""
import pytest
from playwright.sync_api import expect
from tests.outbox_support import process_one_after_undo as process_one
from .test_browser import condition, department_tab, browser, live_server, sign_in, navigate, open_config  # noqa: F401
from .governance_support import identity
from .test_announcement_receipts import counts, notes, notice
from .test_browser_collection_toolbars import choose_view
from .test_browser_home import PHONE

pytestmark = pytest.mark.browser


def test_coordinator_announces_to_a_rank_and_only_they_are_told(browser, live_server, h):
    me = h.get('staff', '/api/me')['person_id']
    other = next(p for p in h.seed['people'] if p != me)
    identity(h, 'colleague', ['staff'], other)
    rank = h.configure('categories', {'name': 'Night registrar', 'starts_on': '2020-01-01'})['record']
    h.command('coordinator', 'membership.create', {'person_id': me, 'category_id': rank['id'], 'starts_on': '2020-01-01'})
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'inbox')
        page.get_by_role('button', name='New announcement', exact=True).click()
        form = page.get_by_role('dialog')
        form.get_by_label('Title', exact=True).fill('North clinic closed Thursday')
        form.get_by_label('Message', exact=True).fill('Use the South clinic rooms instead.')
        form.get_by_label('For', exact=True).select_option('some')
        form.locator('.cond-line').first.locator('.pick-button').click()  # "Where Rank is any of …"
        # The shared picker's rows are options of a multi-select listbox, ticked like the box they draw (X-36).
        page.locator('.picker').get_by_role('option', name='Night registrar', exact=True).check()
        page.keyboard.press('Escape')
        form.get_by_label('Importance', exact=True).select_option('important')
        form.get_by_label('Change reason', exact=True).fill('Tell the night registrars')
        form.locator('button[type=submit]').click()
        expect(page.get_by_text('Announcement saved.', exact=False)).to_be_visible()
    finally:
        context.close()
    process_one(h.app.state.engine)
    context, page = sign_in(browser, live_server, 'staff')
    try:
        navigate(page,'home')
        notice = page.locator('.home-notice-list li').filter(has_text='North clinic closed Thursday')
        expect(notice).to_contain_text('Important')
        navigate(page, 'inbox')
        # Showing the notice on Home marks it read. Check delivery across both read states.
        choose_view(page.locator('#main'), 'All notifications')
        expect(page.get_by_text('Important: North clinic closed Thursday')).to_be_visible()
    finally:
        context.close()
    context, page = sign_in(browser, live_server, 'colleague')
    try:
        navigate(page,'home')
        expect(page.locator('.home-notice-list li').filter(has_text='North clinic closed Thursday')).to_have_count(0)
    finally:
        context.close()


def test_coordinator_can_target_a_colleague_with_access_and_no_rank(browser, live_server, h):
    recipient = h.configure('people', {'display_name': 'Unranked recipient'})['record']
    identity(h, 'recipient', ['staff'], recipient['id'])
    title = 'Message for one colleague'
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'inbox')
        page.get_by_role('button', name='New announcement', exact=True).click()
        form = page.get_by_role('dialog')
        form.get_by_label('Title', exact=True).fill(title)
        form.get_by_label('Message', exact=True).fill('The room is ready.')
        form.get_by_label('For', exact=True).select_option('some')
        condition(form, 'Person', [recipient['display_name']])
        form.get_by_label('Change reason', exact=True).fill('Tell the intended recipient')
        form.locator('button[type=submit]').click()
        expect(page.get_by_text('Announcement saved.', exact=False)).to_be_visible()
    finally:
        context.close()
    process_one(h.app.state.engine)
    assert any(item['name'] == title for item in h.get('recipient', '/api/content')['items'])
    assert all(item['name'] != title for item in h.get('staff', '/api/content')['items'])


def test_must_acknowledge_survives_edits_and_staff_acknowledge_on_home_and_in_the_inbox(browser, live_server, h):
    other = next(p for p in h.seed['people'] if p != h.get('staff', '/api/me')['person_id'])
    identity(h, 'colleague', ['staff'], other)
    title = 'Fire drill procedure updated'
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'inbox')
        page.get_by_role('button', name='New announcement', exact=True).click()
        form = page.get_by_role('dialog')
        form.get_by_label('Title', exact=True).fill(title)
        form.get_by_label('Message', exact=True).fill('Read the new evacuation routes.')
        form.get_by_label('Importance', exact=True).select_option('must_acknowledge')
        form.get_by_label('Change reason', exact=True).fill('Everyone must confirm the new routes')
        form.locator('button[type=submit]').click()
        expect(page.get_by_text('Announcement saved.', exact=False)).to_be_visible()
        notice = next(i for i in h.get('coordinator', '/api/content?page_size=50')['items'] if i['name'] == title)
        assert notice['importance'] == 'must_acknowledge'
    finally:
        context.close()
    process_one(h.app.state.engine)  # delivered to inboxes before the edit
    # Reopen and change only the message: the importance is kept, not reset to Normal.
    context, page = sign_in(browser, live_server, 'admin')
    try:
        page.goto(live_server + '/#configuration/announcements?open=' + notice['id'])
        form = page.get_by_role('dialog', name='Edit announcement', exact=True)
        expect(form.get_by_label('Importance', exact=True)).to_have_value('must_acknowledge')
        form.get_by_label('Message', exact=True).fill('Read the new evacuation routes on the intranet.')
        form.get_by_label('Change reason', exact=True).fill('Clarify where the routes are')
        form.locator('button[type=submit]').click()
        expect(page.get_by_text('Announcement saved.', exact=False)).to_be_visible()
        saved = next(i for i in h.get('coordinator', '/api/content?page_size=50')['items'] if i['name'] == title)
        assert saved['importance'] == 'must_acknowledge' and saved['description'].endswith('on the intranet.')
    finally:
        context.close()
    context, page = sign_in(browser, live_server, 'staff')
    try:
        navigate(page, 'home')
        notice = page.locator('.home-notice-list li').filter(has_text=title)
        notice.get_by_role('button', name='I acknowledge: ' + title, exact=True).click()
        expect(notice.get_by_text('Acknowledged', exact=True)).to_be_visible()
        item = next(i for i in h.get('staff', '/api/content?page_size=50')['items'] if i['name'] == title)
        assert item['receipt']['acknowledged_at']
    finally:
        context.close()
    context, page = sign_in(browser, live_server, 'colleague')
    try:
        navigate(page, 'inbox')
        # Signing in opens Home, which may mark this notice read while acknowledgement is still due.
        choose_view(page.locator('#main'), 'All notifications')
        ack = page.get_by_role('button', name='I acknowledge: Important: ' + title, exact=True)
        ack.click()
        expect(ack).to_have_count(0)
        note = next(n for n in h.get('colleague', '/api/notifications')['notifications'] if n['title'].endswith(title))
        assert note['acknowledged_at']
    finally:
        context.close()


@pytest.mark.parametrize('phone_width', [320, 390])
def test_staff_acknowledge_a_required_notice_from_the_inbox_on_a_phone(browser, live_server, h, phone_width):
    row = notice(h, {'roles': ['staff']}, importance='must_acknowledge', notify=True, name='Theatre exits moved')
    process_one(h.app.state.engine)
    [note] = notes(h, row['id'])
    assert note['acknowledgement_required'] and note['read_at'] is None and note['acknowledged_at'] is None
    unread = h.get('staff', '/api/notifications')['unread_total']

    def waiting():  # Home's server count of notices still waiting for this reader's acknowledgement
        return next((i['count'] for i in h.get('staff', '/api/home')['attention'] if i['key'] == 'acknowledgements'), 0)

    pending = waiting()
    assert pending >= 1
    # Straight onto the Inbox: Home would mark the notice read before the inbox shows it.
    context, page = sign_in(browser, live_server, 'staff', {'width': phone_width, 'height': PHONE['height']},
                            route='inbox', phone_notice=True)
    try:
        bell = page.locator('.topbar .bell')
        expect(bell).to_have_attribute('aria-label', f'Inbox · {unread} unread')
        ack = page.get_by_role('button', name='I acknowledge: ' + note['title'], exact=True)
        expect(ack).to_be_visible()
        box = ack.bounding_box()
        assert box['x'] >= 0 and box['x'] + box['width'] <= phone_width, box
        assert page.evaluate('() => document.documentElement.scrollWidth <= document.documentElement.clientWidth')
        ack.click()
        expect(ack).to_have_count(0)
        expect(bell).to_have_attribute('aria-label', f'Inbox · {unread - 1} unread' if unread > 1 else 'Inbox')
        [done] = notes(h, row['id'])
        assert done['read_at'] and done['acknowledged_at']
        assert counts(h, row['id'])['acknowledged'] == 1
        assert waiting() == pending - 1
        navigate(page, 'home')
        card = page.locator('.home-notice-list li').filter(has_text=row['name'])
        expect(card.get_by_text('Acknowledged', exact=True)).to_be_visible()
        expect(page.locator('.home-needs .loading')).to_have_count(0)
        expect(page.locator('.home-needs [data-need=acknowledge]')).to_have_count(pending - 1)
    finally:
        context.close()
    # A second acknowledgement never adds one: the stale view is refused (common.expected), and the current revision
    # leaves the first stamp as it was (notifications.command keeps acknowledged_at once set).
    stale = h.command('staff', 'notification.acknowledge', {'reason': 'Second tap'}, note['id'], note['revision'], status=409)
    assert stale['error']['code'] == 'STALE_REVISION'
    h.command('staff', 'notification.acknowledge', {'reason': 'Second tap'}, done['id'], done['revision'])
    [again] = notes(h, row['id'])
    assert (again['acknowledged_at'], again['revision']) == (done['acknowledged_at'], done['revision'])
    assert counts(h, row['id'])['acknowledged'] == 1


def test_announcement_send_time_and_reminders_are_department_settings_with_undo(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'admin')
    try:
        open_config(page, 'Department settings')
        department_tab(page, 'Announcements')
        pane = page.locator('.config-pane')
        expect(pane.get_by_label('Announcements reach inboxes at', exact=True)).to_have_value('07:00')
        expect(pane.get_by_label('Remind people who have not read after (days)', exact=True)).to_have_value('')
        pane.get_by_label('Announcements reach inboxes at', exact=True).fill('06:30')
        pane.get_by_label('Remind people who have not read after (days)', exact=True).fill('3')
        pane.get_by_label('Hours between reminders', exact=True).fill('48')
        pane.get_by_role('button', name='Save settings', exact=True).click()
        page.get_by_role('dialog').get_by_label('Reason', exact=True).fill('Remind unread notices')
        page.get_by_role('dialog').get_by_role('button', name='Save settings', exact=True).click()
        undo = page.get_by_role('button', name='Undo', exact=True)
        expect(undo).to_be_visible()
        department = h.get('admin', '/api/me')['department']
        assert (department['announcement_send_time'], department['announcement_auto_reminder_days'],
                department['announcement_reminder_interval_hours']) == ('06:30', 3, 48)
        undo.click()
        expect(pane.get_by_label('Remind people who have not read after (days)', exact=True)).to_have_value('')
        department = h.get('admin', '/api/me')['department']
        assert (department['announcement_send_time'], department['announcement_auto_reminder_days'],
                department['announcement_reminder_interval_hours']) == ('07:00', None, 24)
    finally:
        context.close()


def test_announcement_form_toggle_help_matches_history_preserving_switch_off(browser, live_server, h):
    row = h.configure('department_content', {
        'name': 'Room move notice', 'description': 'Use room 4 today.', 'starts_on': '2026-10-04',
        'kind': 'announcement', 'importance': 'normal', 'active': True,
    })['record']
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'inbox')
        page.get_by_role('button', name='New announcement', exact=True).click()
        form = page.get_by_role('dialog', name='New announcement', exact=True)
        expect(form).to_contain_text('Switch off to hide it from everyone while keeping it in history.')
        expect(form).not_to_contain_text('deleting')
        form.get_by_role('button', name='Cancel', exact=True).click()
        page.goto(live_server + '/#configuration/announcements?open=' + row['id'])
        edit = page.get_by_role('dialog', name='Edit announcement', exact=True)
        expect(edit).to_contain_text('Switch off to hide it from everyone while keeping it in history.')
        expect(edit).not_to_contain_text('deleting')
    finally:
        context.close()
