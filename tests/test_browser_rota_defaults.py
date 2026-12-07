"""Schedule default landing parity across desktop (1440) and phone (390): bare `#schedule` lands on the published
department schedule for every permitted role at both widths, while Home and explicit `?edit=`/`?approve=` links open
actionable drafts/reviews directly and preserve phone-mode planning guardrails."""
from datetime import timedelta
import re
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import pytest
from playwright.sync_api import expect

from packages.contracts.schemas import CAPABILITIES, ROLE_NAMES
from packages.domain.time import now
from .governance_support import identity
from .test_browser import browser, live_server, sign_in, navigate, expect_loaded, save_dialog  # noqa: F401

pytestmark = pytest.mark.browser
DESKTOP = {'width': 1440, 'height': 1000}
PHONE = {'width': 390, 'height': 844}


def _today_week(h):
    organisation = h.get('coordinator', '/api/me')['organisation']
    today = now().astimezone(ZoneInfo(organisation['timezone'])).date()
    first = today - timedelta(days=(today.weekday() - organisation['week_start']) % 7)
    return today, first, first + timedelta(days=7)


@pytest.mark.parametrize('role', ROLE_NAMES)
def test_undated_schedule_and_home_only_offer_actionable_drafts(browser, live_server, h, role):
    if role not in h.seed['identities']:
        identity(h, role, [role])
    today, first, end = _today_week(h)
    published = h.shift(h.workspace('D001 published', str(first), str(end)),
                        start=f'{today}T08:00:00+02:00', end=f'{today}T12:00:00+02:00')['workspace']
    h.publish(published)
    draft = h.shift(h.workspace('D001 draft', str(today), str(today + timedelta(days=1))),
                    start=f'{today}T13:00:00+02:00', end=f'{today}T14:00:00+02:00',
                    people=[])['workspace']
    check = h.command('coordinator', 'job.create', {'workspace_id': draft['id'], 'kind': 'validation'},
                      revision=draft['revision'])['job']
    while h.process_jobs():
        pass
    assert h.get('coordinator', '/api/jobs/' + check['id'])['job']['status'] == 'succeeded'
    # A participant edit retains the earlier check as stale, so the Home footer must say "needs a check".
    shift = h.detail(draft)['shifts'][0]
    payload = {key: shift[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end', 'attributes')}
    payload.update(workspace_id=draft['id'], shift_id=shift['id'],
                   participants=[{'person_id': h.seed['people'][1], 'start': shift['start'], 'end': shift['end']}])
    draft = h.command('coordinator', 'shift.update', payload, revision=draft['revision'])['workspace']
    roles = h.get(role, '/api/me')['roles']
    can_draft = any(r in CAPABILITIES['planning.draft'] for r in roles)
    planner = any(r in CAPABILITIES[key] for key in (
        'ui.coordinator', 'ui.approver', 'ui.auditor', 'ui.programme_lead') for r in roles)

    for width in (1440, 390):
        context, page = sign_in(browser, live_server, role, viewport={'width': width, 'height': 1000}, phone_notice=(width == 390))
        try:
            expect_loaded(page, 'home')
            if width == 1440:
                rota = page.locator('.home-rota')
                if planner:
                    expect(rota.locator('.home-month')).to_have_count(4)
                else:
                    expect(rota).to_have_count(0)
                expect(rota.get_by_role('button', name='Open D001 draft', exact=True)).to_have_count(1 if can_draft else 0)
                expect(page.locator('.app-footer .footer-status').filter(has_text='needs a check')).to_have_count(1 if can_draft else 0)
            else:
                expect(page.locator('.home-rota')).to_have_count(0)

            if role in ('credentialer', 'operator', 'installation_admin'):
                expect(page.locator('#department-nav [data-route=schedule]')).to_have_count(0)
                page.evaluate("location.hash='schedule'")
                expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'restricted')
                expect(page.get_by_role('heading', name='Restricted page', exact=True)).to_be_visible()
                assert 'edit' not in parse_qs(urlsplit(page.url).fragment.partition('?')[2])
                page.reload()
                expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'restricted')
                continue

            navigate(page, 'schedule')
            for reload in (False, True):
                if reload:
                    page.reload()
                    expect_loaded(page, 'schedule')
                edit = parse_qs(urlsplit(page.url).fragment.partition('?')[2]).get('edit')
                assert draft['id'] not in (edit or [])
                assert edit == (['none'] if planner else None)
                expect(page.locator('.topbar h1')).to_have_text('Schedule')
                session = page.locator(f'#schedule-view :is(.pchip,.pg-chip,.ag-item)[data-person~="{h.seed["people"][0]}"]')
                expect(session.first).to_be_visible()
                expect(page.locator(f'#schedule-view :is(.pchip,.pg-chip,.ag-item)[data-person~="{h.seed["people"][1]}"]')).to_have_count(0)
                expect(page.locator('#main [role=alert]')).to_have_count(0)
        finally:
            context.close()


def test_bare_schedule_matches_published_week_across_desktop_and_phone_with_empty_draft(browser, live_server, h):
    """When a published department rota and an empty draft both cover today's week, bare `#schedule` lands on the
    published department week at both 1440 and 390 (and keeps it across reload and viewport resizes), while explicit
    draft selection opens the draft at 1440 and keeps the desktop notice on phone."""
    today, first, end = _today_week(h)
    published = h.shift(h.workspace('Current published week', str(first), str(end)),
                        start=f'{today}T08:00:00+02:00', end=f'{today}T12:00:00+02:00',
                        people=[h.seed['people'][0]])['workspace']
    h.publish(published)
    empty_draft = h.workspace('Empty overlapping draft', str(first), str(end))

    for viewport, is_phone in ((DESKTOP, False), (PHONE, True)):
        context, page = sign_in(browser, live_server, 'coordinator', viewport=viewport, phone_notice=is_phone)
        try:
            navigate(page, 'schedule')
            for reload in (False, True):
                if reload:
                    page.reload()
                    expect_loaded(page, 'schedule')
                edit = parse_qs(urlsplit(page.url).fragment.partition('?')[2]).get('edit')
                assert edit == ['none'], (viewport, page.url)
                expect(page.locator('.topbar h1')).to_have_text('Schedule')
                expect(page.locator('#main .desktop-only')).to_have_count(0)
                expect(page.get_by_role('heading', name='No sessions this week')).to_have_count(0)
                expect(page.locator(f'#schedule-view :is(.pchip,.pg-chip,.ag-item)[data-person~="{h.seed["people"][0]}"]').first).to_be_visible()

            # Resizing across the phone breakpoint keeps the published landing instead of flipping into the empty draft.
            page.set_viewport_size(DESKTOP if is_phone else PHONE)
            expect_loaded(page, 'schedule')
            expect(page.locator('.topbar h1')).to_have_text('Schedule')
            expect(page.locator('#main .desktop-only')).to_have_count(0)
            expect(page.get_by_role('heading', name='No sessions this week')).to_have_count(0)
            page.set_viewport_size(viewport)
            expect_loaded(page, 'schedule')

            if not is_phone:
                # Desktop keeps explicit draft opening via both the draft switcher and explicit ?edit=<id>.
                page.get_by_role('button', name='Choose a draft', exact=True).click()
                page.get_by_role('listbox', name='Drafts').get_by_role('option', name=re.compile('^Empty overlapping draft')).click()
                expect_loaded(page, 'schedule')
                expect(page.locator('.topbar h1')).to_have_text('Empty overlapping draft')
                expect(page.get_by_role('heading', name='No sessions this week')).to_be_visible()
                assert parse_qs(urlsplit(page.url).fragment.partition('?')[2]).get('edit') == [empty_draft['id']]
            else:
                # Phone keeps employee Schedule guardrails on bare #schedule and desktop notice on explicit ?edit=<id>.
                expect(page.locator('.rota-switcher')).to_have_count(0)
                page.evaluate("id => { location.hash = 'schedule/week?edit=' + id; }", empty_draft['id'])
                box = page.locator('#main .desktop-only')
                expect(box.get_by_role('heading', name='Best on a desktop', exact=True)).to_be_visible()
                expect(box.locator('p')).to_have_text('Schedule planning is built for a larger screen.')
        finally:
            context.close()


def test_explicit_draft_new_rota_and_review_links_open_directly_alongside_published_bare_schedule(browser, live_server, h):
    """Explicit Home Open, New rota, and ?approve=<id> links continue opening the target draft/review directly while
    bare `#schedule` stays on the published week across desktop and phone."""
    today, first, end = _today_week(h)
    published = h.shift(h.workspace('Published baseline', str(first), str(end)),
                        start=f'{today}T08:00:00+02:00', end=f'{today}T12:00:00+02:00',
                        people=[h.seed['people'][0]])['workspace']
    h.publish(published)
    editable = h.workspace('Editable draft', str(end), str(end + timedelta(days=7)))
    review_ws = h.shift(h.workspace('Review candidate', str(end + timedelta(days=7)), str(end + timedelta(days=14))),
                        start=f'{end + timedelta(days=8)}T08:00:00+02:00',
                        end=f'{end + timedelta(days=8)}T12:00:00+02:00',
                        people=[h.seed['people'][1]])['workspace']
    review_ws = h.lifecycle(review_ws, 'submit')['workspace']

    # Desktop coordinator: Home › Open <draft> and Schedule › New rota both open their drafts directly.
    context, page = sign_in(browser, live_server, 'coordinator', viewport=DESKTOP)
    try:
        expect_loaded(page, 'home')
        page.locator('.home-rota').get_by_role('button', name='Open Editable draft', exact=True).click()
        expect_loaded(page, 'schedule')
        expect(page.locator('.topbar h1')).to_have_text('Editable draft')
        assert parse_qs(urlsplit(page.url).fragment.partition('?')[2]).get('edit') == [editable['id']]

        navigate(page, 'schedule/week?edit=none')
        page.get_by_role('button', name='New rota', exact=True).click()
        dialog = page.get_by_role('dialog', name='New rota', exact=True)
        dialog.get_by_label('Rota name', exact=True).fill('Created from published')
        dialog.get_by_label('First day', exact=True).fill(str(end + timedelta(days=14)))
        dialog.get_by_label('Last day', exact=True).fill(str(end + timedelta(days=20)))
        save_dialog(dialog)
        expect_loaded(page, 'schedule')
        expect(page.locator('.topbar h1')).to_have_text('Created from published')
        created = next(w for w in h.get('coordinator', '/api/workspaces?limit=50&offset=0')['workspaces']
                       if w['name'] == 'Created from published')
        assert parse_qs(urlsplit(page.url).fragment.partition('?')[2]).get('edit') == [created['id']]
    finally:
        context.close()

    # Approver at 1440 and 390: bare `#schedule` opens published Schedule; explicit `?approve=<id>` opens review.
    for viewport, is_phone in ((DESKTOP, False), (PHONE, True)):
        context, page = sign_in(browser, live_server, 'approver', viewport=viewport, phone_notice=is_phone)
        try:
            navigate(page, 'schedule')
            expect(page.locator('.topbar h1')).to_have_text('Schedule')
            assert parse_qs(urlsplit(page.url).fragment.partition('?')[2]).get('edit') == ['none']
            expect(page.locator('#main .desktop-only')).to_have_count(0)

            navigate(page, f"schedule?approve={review_ws['id']}")
            dialog = page.get_by_role('dialog', name='Approve rota')
            expect(dialog).to_be_visible()
            expect(page.locator('#main .desktop-only')).to_have_count(0)
            dialog.get_by_role('button', name='Cancel', exact=True).click()
            expect(page.locator('.planner-bar').get_by_role('button', name='Approve rota', exact=True)).to_be_visible()
        finally:
            context.close()
