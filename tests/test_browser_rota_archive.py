"""Archive, Restore and Delete draft reviewed: one action per rota state named by
the server's allowed_actions, the same-button confirm with a reason, Undo after Archive, the server's refusal words, and
the Archived rotas list with who, when, why and Restore. Archived rotas leave the staff schedule until restored."""
import re
from datetime import date

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from .test_browser import browser, live_server, sign_in, open_rota, route_fetch  # noqa: F401
from .test_browser_schedule import at, october, show

pytestmark = pytest.mark.browser
ARMED = re.compile(r'\barmed\b')


def staff_sources(h):
    """The publications in force that staff read for 4–13 Oct (the schedule window's sources)."""
    return {s['id'] for s in h.get('staff', '/api/schedule/sessions?start=2026-10-04&end=2026-10-14')['sources']}


def confirm(dialog, reason=None, *, armed=True):
    """Fill the optional reason, then submit once or confirm with an armed second press."""
    if reason is not None:
        dialog.get_by_label('Reason').fill(reason)
    submit = dialog.locator('button[type=submit]')
    expect(submit).not_to_have_class(ARMED)
    submit.click()
    if armed:
        expect(submit).to_have_class(ARMED)
        submit.click()


def rota_tools(page):
    page.get_by_role('button', name='Rota tools', exact=True).click()
    return page.get_by_role('menu', name='Rota tools')


def test_direct_link_to_discarded_draft_offers_restore_instead_of_submit(browser, live_server, h):
    w = h.workspace('Discarded draft')
    h.command('coordinator', 'workspace.delete_draft', {'reason': 'Unused draft'}, w['id'], w['revision'])
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        open_rota(page, w['id'])
        bar = page.locator('.planner-bar')
        expect(bar.locator('.rota-status')).to_have_text('Archived')
        submit = bar.get_by_role('button', name='Submit for review…', exact=True)
        expect(submit).to_have_count(0)
        bar.get_by_role('button', name='Restore', exact=True).click()
        expect(bar.locator('.rota-status')).to_have_text('Draft')
        expect(submit).to_be_visible()
        assert h.detail(w)['workspace']['archived_at'] is None
    finally:
        context.close()


def test_archived_rotas_can_clear_earlier_draft_without_restoring(browser, live_server, h):
    earlier = h.workspace('Earlier draft', '2026-10-01', '2026-10-04')
    later = h.command('coordinator', 'workspace.create', {
        'name': 'Later draft', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'context_draft_id': earlier['id'],
    })['workspace']
    archived = h.lifecycle(later, 'archive')['workspace']
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        show(page, 'schedule/week/2026-10-04?edit=none')
        page.get_by_role('button', name=re.compile(r'^(Switch draft · |Choose a draft)')).click()
        page.get_by_role('dialog', name='Drafts', exact=True).get_by_role('button', name='Archived rotas', exact=True).click()
        panel = page.get_by_role('region', name='Archived rotas', exact=True)
        clear = panel.get_by_role('button', name='Clear earlier draft link for Later draft', exact=True)
        clear.click()
        dialog = page.get_by_role('dialog', name='Clear earlier draft link · Later draft', exact=True)
        confirm(dialog, 'Release the earlier draft')
        expect(page.get_by_text('Earlier draft link cleared.', exact=True)).to_be_visible()
        expect(clear).to_have_count(0)
        expect(panel.get_by_role('button', name='Restore Later draft', exact=True)).to_be_visible()
        current = h.detail(later)['workspace']
        assert current['archived_at'] == archived['archived_at']
        assert current['context_draft_id'] is None
    finally:
        context.close()


def test_archive_a_published_rota_hides_it_from_staff_until_restored(browser, live_server, h):
    pid, _ = october(h)
    assert pid in staff_sources(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 950})
    try:
        show(page, 'schedule/week/2026-10-04?edit=none')
        page.get_by_role('button', name='Schedule tools', exact=True).click()
        page.get_by_role('menu', name='Schedule tools').get_by_role('menuitem', name='Archive…', exact=True).click()
        dialog = page.get_by_role('dialog', name=re.compile('^Archive · October rota'))
        expect(dialog).to_contain_text('Staff will stop seeing this rota.')
        expect(dialog).to_contain_text('still to come')
        expect(dialog.get_by_role('list', name='Rotas that stop counting its duties')).to_contain_text('Mid-October draft · Draft')
        # A published rota needs a reason: the empty form does not arm.
        submit = dialog.locator('button[type=submit]')
        submit.click()
        expect(submit).not_to_have_class(ARMED)
        confirm(dialog, 'Replaced by the corrected rota')
        expect(page.locator('.toast', has_text='October rota archived.')).to_be_visible()
        assert pid not in staff_sources(h)

        # The Archived rotas list (the draft switcher's foot): who, when, why, and Restore.
        page.get_by_role('button', name=re.compile(r'^(Switch draft · |Choose a draft)')).click()
        page.get_by_role('dialog', name='Drafts', exact=True).get_by_role('button', name='Archived rotas', exact=True).click()
        panel = page.get_by_role('region', name='Archived rotas', exact=True)
        row = panel.locator('.discarded-row').filter(has_text='October rota')
        expect(row).to_contain_text('Archived by you')
        expect(row).to_contain_text('Replaced by the corrected rota')
        expect(row).to_contain_text('Published')
        row.get_by_role('button', name='Restore October rota', exact=True).click()
        expect(page.locator('.toast', has_text='October rota restored.')).to_be_visible()
        expect(panel).to_have_count(0)
        assert pid in staff_sources(h)
    finally:
        context.close()


def test_an_archived_rota_stays_readable_and_labelled_in_published_versions(browser, live_server, h):
    october(h)
    w = next(r for r in h.get('coordinator', '/api/workspaces')['workspaces'] if r['name'] == 'October rota')
    h.lifecycle(w, 'archive')
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 950})
    try:
        show(page, 'schedule/week/2026-10-04?edit=none')
        page.get_by_role('button', name='Schedule tools', exact=True).click()
        page.get_by_role('menu', name='Schedule tools').get_by_role('menuitem', name=re.compile('^Published versions')).click()
        version = page.get_by_role('region', name='Published versions').locator('.pub-version-item')
        expect(version).to_contain_text('October rota')
        expect(version.locator('.pub-version-badge')).to_have_text('Archived')
        version.click()
        # The version itself opens, with its sessions, not the schedule without it.
        expect(page).to_have_url(re.compile(r'[?&]source='))
        expect(page.locator('#schedule-view [data-session]').first).to_be_visible()
    finally:
        context.close()


def test_a_new_rota_on_worked_days_names_the_first_free_day_and_the_way_to_correct_them(browser, live_server, h):
    w = h.shift(h.workspace('Running rota', '2026-09-28', '2026-10-07'), '2026-10-02T08:00:00+02:00', '2026-10-02T12:00:00+02:00')['workspace']
    h.lifecycle(h.detail(h.publish(w)['workspace'])['workspace'], 'archive')
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 950})
    try:
        show(page, 'schedule/week/2026-10-04?edit=none')
        page.get_by_role('button', name='New rota', exact=True).click()
        dialog = page.get_by_role('dialog', name='New rota')
        name = dialog.get_by_label('Rota name', exact=True)
        expect(name).not_to_have_value('')
        name.fill('Planned again')
        dialog.get_by_label('First day', exact=True).fill('2026-10-03')
        dialog.get_by_label('Last day', exact=True).fill('2026-10-12')
        held = dialog.get_by_role('group', name='Archived rota on these days')
        expect(held).to_contain_text('Running rota · Archived')
        expect(held).to_contain_text('Keeps 3 Oct 2026 · A new rota can start on 4 Oct 2026')
        create = dialog.locator('button[type=submit]')
        expect(create).to_be_disabled()
        dialog.get_by_label('First day', exact=True).fill('2026-10-04')
        expect(held).to_have_count(0)
        expect(create).to_be_enabled()
        dialog.get_by_label('First day', exact=True).fill('2026-10-03')
        held.get_by_role('button', name='Change Running rota first', exact=True).click()
        # The archived rota opens as a draft with its sessions.
        expect(dialog).to_have_count(0)
        expect(page.get_by_role('button', name='Switch draft · Running rota', exact=True)).to_be_visible()
    finally:
        context.close()


def test_archive_offers_undo_that_restores(browser, live_server, h):
    w = h.lifecycle(h.shift(h.workspace('Submitted rota', '2026-11-01', '2026-11-08'), *at(1, month=11))['workspace'], 'submit')['workspace']
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        open_rota(page, w['id'])
        menu = rota_tools(page)
        expect(menu.get_by_role('menuitem', name='Delete draft…', exact=True)).to_have_count(0)
        menu.get_by_role('menuitem', name='Archive…', exact=True).click()
        dialog = page.get_by_role('dialog', name=re.compile('^Archive · Submitted rota'))
        expect(dialog).to_contain_text('Its review is withdrawn.')
        confirm(dialog, 'Planned again next month')
        toast = page.locator('.toast', has_text='Submitted rota archived.')
        expect(toast).to_be_visible()
        assert h.detail(w)['workspace']['archived_at'] is not None
        toast.get_by_role('button', name='Undo', exact=True).click()
        expect(page.get_by_text('Undone.', exact=False)).to_be_visible()
        restored = h.detail(w)['workspace']
        assert restored['archived_at'] is None and restored['status'] == 'submitted'
    finally:
        context.close()


@pytest.mark.parametrize('baseline', [True, False], ids=['recoverable', 'legacy'])
def test_delete_draft_has_exactly_one_notification_with_undo_only_when_recoverable(browser, live_server, h, baseline):
    if baseline:
        w = h.shift(h.workspace('Unused draft', '2026-11-01', '2026-11-08'), *at(1, month=11))['workspace']
    else:
        # No command creates a legacy draft: seed the historical row without deleting immutable baseline evidence.
        with transaction(h.app.state.engine, write=True) as db:
            actor = h.seed['identities']['coordinator']
            row = m.Workspace(id=m.uid(), department_id=h.seed['department_id'], created_by=actor, last_edited_by=actor,
                name='Unused draft', starts_on=date(2026, 11, 1), ends_on=date(2026, 11, 8),
                status='draft', revision=1, content_revision=1)
            db.add(row)
            db.flush()
            w = {'id': row.id}
    assert bool(h.detail(w)['workspace'].get('baseline')) is baseline
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        open_rota(page, w['id'])
        menu = rota_tools(page)
        if baseline:
            expect(menu.get_by_role('menuitem', name='Delete draft…', exact=True)).to_have_count(0)
            menu.get_by_role('menuitem', name='Archive…', exact=True).click()
            dialog = page.get_by_role('dialog', name=re.compile('^Archive · Unused draft'))
            expect(dialog.locator('button[type=submit]')).to_have_text('Archive')
            expect(dialog).not_to_contain_text('This can’t be undone.')
        else:
            expect(menu.get_by_role('menuitem', name='Archive…', exact=True)).to_have_count(0)
            menu.get_by_role('menuitem', name='Delete draft…', exact=True).click()
            dialog = page.get_by_role('dialog', name=re.compile('^Delete draft · Unused draft'))
            expect(dialog.locator('button[type=submit]')).to_have_text('Delete draft')
            expect(dialog).to_contain_text('This can’t be undone.')
        confirm(dialog)  # Both draft deletions arm; a draft's reason is optional.
        expect(dialog).to_be_hidden()
        messages = page.get_by_role('region', name='Messages', exact=True)
        expect(messages.get_by_role('status')).to_have_count(1)
        expect(messages.get_by_role('alert')).to_have_count(0)
        toast = messages.get_by_role('status')
        expect(toast).to_be_visible()
        expect(toast.get_by_text('Unused draft archived.' if baseline else 'Unused draft deleted.', exact=True)).to_be_visible()
        expect(toast.get_by_role('button', name='Undo', exact=True)).to_have_count(1 if baseline else 0)
        ids = {r['id'] for r in h.get('coordinator', '/api/workspaces?include_archived=true&limit=100')['workspaces']}
        assert (w['id'] in ids) is baseline
        if baseline:
            assert h.detail(w)['workspace']['archived_at'] is not None
            toast.get_by_role('button', name='Undo', exact=True).click()
            expect(page.get_by_text('Undone.', exact=False)).to_be_visible()
            assert h.detail(w)['workspace']['archived_at'] is None
            assert h.detail(w)['workspace']['baseline']
        else:
            h.get('coordinator', '/api/workspaces/' + w['id'], status=404)
    finally:
        context.close()


@pytest.mark.parametrize('status,code,words', [
    (409, 'ROTA_JOB_RUNNING', 'A check or auto-schedule is running on this rota. Try again when it finishes.'),
    (403, 'GROUP_EDIT_AUTHORITY', 'Only the Rota Coordinator can change the integrated rota lifecycle'),
])
def test_a_refusal_shows_the_server_words(browser, live_server, h, status, code, words):
    w = h.shift(h.workspace('Busy draft', '2026-11-01', '2026-11-08'), *at(1, month=11))['workspace']
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        open_rota(page, w['id'])

        def refuse(route):
            if 'workspace.delete_draft' in (route.request.post_data or ''):
                return route.fulfill(status=status, json={'error': {'code': code, 'message': words}})
            return route.continue_()
        page.route('**/api/commands', refuse)
        rota_tools(page).get_by_role('menuitem', name='Archive…', exact=True).click()
        dialog = page.get_by_role('dialog', name=re.compile('^Archive'))
        confirm(dialog)
        expect(dialog).to_contain_text(words)
        assert h.detail(w)['workspace']['id'] == w['id']
    finally:
        context.close()


def test_only_the_actions_the_server_allows_are_offered(browser, live_server, h):
    w = h.lifecycle(h.shift(h.workspace('Review rota', '2026-11-01', '2026-11-08'), *at(1, month=11))['workspace'], 'submit')['workspace']
    assert 'workspace.archive' not in (h.get('approver', '/api/workspaces/' + w['id'])['workspace'].get('allowed_actions') or [])
    context, page = sign_in(browser, live_server, 'approver')
    try:
        open_rota(page, w['id'])
        menu = rota_tools(page)
        expect(menu).to_be_visible()
        expect(menu.get_by_role('menuitem', name=re.compile(r'^(Archive|Delete draft|Restore)…'))).to_have_count(0)
    finally:
        context.close()


def test_a_coordinator_without_edit_rights_is_not_offered_the_action(browser, live_server, h):
    """The period's integrated rota: only its Rota Coordinator (here the admin) may archive or delete it."""
    from .test_planning_groups_drafts import integrated
    w, _, _ = integrated(h)
    assert h.get('coordinator', '/api/workspaces/' + w['id'])['workspace']['allowed_actions'] == []
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        open_rota(page, w['id'])
        menu = rota_tools(page)
        expect(menu).to_be_visible()
        expect(menu.get_by_role('menuitem', name=re.compile(r'^(Archive|Delete draft|Restore)…'))).to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize('listed', ['without its actions', 'absent'])
def test_the_rota_s_own_read_names_its_action_past_the_list_s_first_page(browser, live_server, h, listed):
    """A rota past the list's first 50 has no row (or one without allowed_actions): the rota's own read, whole or
    compact, carries them, so its menu still offers the action."""
    w = h.shift(h.workspace('Far rota', '2026-11-01', '2026-11-08'), *at(1, month=11))['workspace']
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        def page_one(route):
            response = route_fetch(route)
            if response.status != 200:
                return route.fulfill(response=response)
            body = response.json()
            rows = [r for r in body['workspaces'] if r['id'] != w['id']] if listed == 'absent' else [
                {k: v for k, v in r.items() if k != 'allowed_actions'} if r['id'] == w['id'] else r for r in body['workspaces']]
            route.fulfill(response=response, json={**body, 'workspaces': rows})
        page.route(re.compile(r'/api/workspaces\?'), page_one)
        open_rota(page, w['id'])
        expect(rota_tools(page).get_by_role('menuitem', name='Archive…', exact=True)).to_be_visible()
    finally:
        context.close()


def test_archived_rotas_name_who_archived_them(browser, live_server, h):
    w = h.lifecycle(h.shift(h.workspace('Admin archived rota', '2026-11-01', '2026-11-08'), *at(1, month=11))['workspace'], 'submit')['workspace']
    h.command('admin', 'workspace.archive', {'reason': 'Superseded by the new plan'}, w['id'], w['revision'])
    name = h.get('admin', '/api/me')['display_name']
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        show(page, 'schedule/week/2026-11-01?edit=none')
        page.get_by_role('button', name=re.compile(r'^(Switch draft · |Choose a draft)')).click()
        page.get_by_role('dialog', name='Drafts', exact=True).get_by_role('button', name='Archived rotas', exact=True).click()
        row = page.get_by_role('region', name='Archived rotas', exact=True).locator('.discarded-row').filter(has_text='Admin archived rota')
        expect(row).to_contain_text(f'Archived by {name}')
        expect(row).to_contain_text('Superseded by the new plan')
    finally:
        context.close()


def test_direct_link_to_archived_draft_shows_read_only_state_without_drift_or_refused_requests(browser, live_server, h):
    w = h.shift(h.workspace('Archived direct-link draft', '2026-10-04', '2026-10-11'), *at(4))['workspace']
    w = h.command('coordinator', 'workspace.archive', {'reason': 'Replaced by updated draft'}, w['id'], w['revision'])['workspace']
    assert w['archived_at'] is not None
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    requests = []
    bad_responses = []

    def on_request(req):
        requests.append((req.method, req.url))

    def on_response(res):
        if res.status >= 400:
            bad_responses.append((res.status, res.request.method, res.url))

    try:
        page.on('request', on_request)
        page.on('response', on_response)
        show(page, f"schedule/week/2026-10-04?edit={w['id']}")
        bar = page.locator('.planner-bar')
        expect(bar.locator('.rota-status')).to_have_text('Archived')
        archived_note = page.locator('.planner-main .notice.info').filter(has_text='Replaced by updated draft')
        expect(archived_note).to_be_visible()
        expect(archived_note).to_contain_text('Archived by you')
        expect(archived_note).to_contain_text('Read-only until restored.')

        expect(bar.locator('.baseline-drift')).to_have_count(0)
        expect(page.locator('.read-failed')).to_have_count(0)
        expect(bar.get_by_role('button', name='Submit for review…', exact=True)).to_have_count(0)
        expect(bar.get_by_role('button', name=re.compile(r'^Undo\b'))).to_have_count(0)
        expect(page.get_by_role('button', name='Add session', exact=True)).to_have_count(0)
        restore = bar.get_by_role('button', name='Restore', exact=True)
        expect(restore).to_be_visible()

        menu = rota_tools(page)
        expect(menu.get_by_role('menuitem', name='Refresh draft baseline', exact=True)).to_have_count(0)
        expect(menu.get_by_role('menuitem', name='Add recurring sessions', exact=True)).to_have_count(0)
        expect(menu.get_by_role('menuitem', name='Fix list', exact=True)).to_have_count(0)
        page.keyboard.press('Escape')

        # Opening a session on an archived draft stays read-only with no draft mutation buttons.
        page.locator('#schedule-view [data-session] button').first.click()
        dock = page.get_by_role('region', name=re.compile(r'^\w+ \d+ \w+ · '))
        expect(dock).to_be_visible()
        expect(dock.get_by_role('button', name='Edit session', exact=True)).to_have_count(0)
        expect(dock.get_by_role('button', name='Close session', exact=True)).to_have_count(0)
        expect(dock.get_by_role('button', name='Prepare automatic cover', exact=True)).to_have_count(0)
        page.keyboard.press('Escape')

        assert not [u for _, u in requests if '/baseline/refresh-preview' in u], requests
        assert not [u for method, u in requests if method == 'POST' and u.endswith('/api/commands')], requests
        assert not bad_responses, bad_responses

        restore.click()
        expect(bar.locator('.rota-status')).to_have_text('Draft')
        expect(bar.get_by_role('button', name='Submit for review…', exact=True)).to_be_visible()
        expect(archived_note).to_have_count(0)
        assert h.detail(w)['workspace']['archived_at'] is None
    finally:
        page.remove_listener('request', on_request)
        page.remove_listener('response', on_response)
        context.close()


def test_direct_link_to_archived_draft_hides_restore_for_read_only_reader(browser, live_server, h):
    w = h.shift(h.workspace('Read-only archived draft', '2026-10-04', '2026-10-11'), *at(4))['workspace']
    w = h.command('coordinator', 'workspace.archive', {'reason': 'Superseded draft'}, w['id'], w['revision'])['workspace']
    assert w['archived_at'] is not None
    context, page = sign_in(browser, live_server, 'approver', {'width': 1440, 'height': 900})
    requests = []
    bad_responses = []

    def on_request(req):
        requests.append((req.method, req.url))

    def on_response(res):
        if res.status >= 400:
            bad_responses.append((res.status, res.request.method, res.url))

    try:
        page.on('request', on_request)
        page.on('response', on_response)
        show(page, f"schedule/week/2026-10-04?edit={w['id']}")
        bar = page.locator('.planner-bar')
        expect(bar.locator('.rota-status')).to_have_text('Archived')
        archived_note = page.locator('.planner-main .notice.info').filter(has_text='Superseded draft')
        expect(archived_note).to_be_visible()
        expect(archived_note).to_contain_text('Read-only.')
        expect(archived_note).not_to_contain_text('Read-only until restored.')

        expect(bar.get_by_role('button', name='Restore', exact=True)).to_have_count(0)
        expect(bar.get_by_role('button', name='Submit for review…', exact=True)).to_have_count(0)
        expect(bar.get_by_role('button', name='Approve rota', exact=True)).to_have_count(0)
        expect(bar.locator('.baseline-drift')).to_have_count(0)
        expect(page.locator('.read-failed')).to_have_count(0)

        assert not [u for _, u in requests if '/baseline/refresh-preview' in u], requests
        assert not [u for method, u in requests if method == 'POST' and u.endswith('/api/commands')], requests
        assert not bad_responses, bad_responses
    finally:
        page.remove_listener('request', on_request)
        page.remove_listener('response', on_response)
        context.close()
