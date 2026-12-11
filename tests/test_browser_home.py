"""Home: Needs you, the Rota months, Today by clinic, my duties, Away today and notices — every role, desktop and phone,
light and dark, then the journeys, failures and department scale (approved mockups HomeCoord / HomeStaff)."""
from packages.domain.time import now as clock_now
import json
import os
import re
from datetime import date, datetime, timedelta
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from .clock_support import freeze_clock
from .governance_support import identity, route
from .test_review_routes import submitted
from .test_browser import route_fetch, browser, live_server, sign_in, navigate, expect_loaded, restart_app  # noqa: F401
from .test_home import agreed_home_swap, big_department

pytestmark = pytest.mark.browser
SHOTS = os.getenv('HOME_SCREENSHOTS')  # a folder: save one screenshot per role, size and theme for review
PHONE = {'width': 390, 'height': 844}
DESKTOP = {'width': 1440, 'height': 1000}
PLANNERS = ('admin', 'coordinator', 'approver', 'programme', 'auditor')


def local_today():
    return clock_now().astimezone(ZoneInfo('Etc/GMT-2')).date()


def month_start(day, n=0):
    k = day.year * 12 + day.month - 1 + n
    return date(k // 12, k % 12 + 1, 1)


def test_approver_home_uses_one_actionable_review_count(browser, live_server, h):
    route(h, [{'key': 'clinical', 'label': 'Clinical review', 'approvals_required': 2}])
    month = month_start(local_today(), 1)

    def submit(name, start):
        start_at = f'{start.isoformat()}T08:00:00+02:00'
        end_at = f'{start.isoformat()}T12:00:00+02:00'
        w = h.workspace(name, start.isoformat(), (start + timedelta(days=7)).isoformat())
        return h.lifecycle(h.shift(w, start_at, end_at)['workspace'], 'submit')['workspace']

    earlier = h.lifecycle(submit('Reviewed by you', month), 'approve', 'approver')['workspace']
    later = submit('Ready for your review', month + timedelta(days=8))
    assert earlier['status'] == later['status'] == 'submitted'
    progress = h.get('approver', f"/api/workspaces/{earlier['id']}")['review_progress']
    assert not progress['can_decide'] and not progress['stale_inputs']
    assert h.get('approver', f"/api/workspaces/{later['id']}")['review_progress']['can_decide']

    context, page = sign_in(browser, live_server, 'approver', viewport=DESKTOP)
    try:
        needs = page.locator('.home-needs')
        review = needs.locator('li[data-need=reviews]')
        expect(needs.locator('.home-clear')).to_have_count(0)
        expect(review.locator('.home-count')).to_have_text('1')
        expect(review).to_contain_text('Ready for your review')
        cell = page.locator(f'.home-month[data-month="{month:%Y-%m}"]')
        expect(cell.locator('.badge.warn')).to_have_text('Waiting for approval')
        expect(cell).not_to_contain_text('draft')
        expect(page.locator('#department-nav [data-route=schedule]')).to_have_accessible_description(
            '1 rota waiting for review')
        cell.get_by_role('button', name='Review Ready for your review', exact=True).click()
        expect(page).to_have_url(re.compile(rf"approve={later['id']}$"))
    finally:
        context.close()


def test_home_review_stays_current_until_a_publication_enters_its_check_window(browser, live_server, h):
    from .test_later_month_submit_currency import month

    today = local_today()

    def rota(name, offset):
        start = month_start(today, offset)
        return month(h, name, start.isoformat(), month_start(today, offset + 1).isoformat(),
                     (start + timedelta(days=4)).isoformat())

    checked = rota('Rota waiting for review', 1)
    neighbouring = rota('Neighbouring rota', 2)
    distant = rota('Distant rota', 5)
    h.lifecycle(checked, 'submit')

    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'home')
        cell = page.locator(f'.home-month[data-month="{checked["starts_on"][:7]}"]')
        badge = cell.locator('.badge.warn')
        resubmit = page.locator('.home-needs li[data-need=resubmit]')
        expect(badge).to_have_text('Waiting for approval')
        expect(resubmit).to_have_count(0)

        h.publish(distant)
        with page.expect_response(lambda response: response.url.endswith('/api/home') and response.ok):
            page.reload()
        expect(badge).to_have_text('Waiting for approval')
        expect(resubmit).to_have_count(0)

        h.publish(neighbouring)
        page.reload()
        expect(resubmit).to_contain_text('Rota waiting for review')
    finally:
        context.close()


def populated(h):
    """A published rota from last month (today: a morning the staff member leads with a colleague, an afternoon on
    overtime, an evening; their next duties tomorrow and in three days), a draft after it with an open place, a leave
    request waiting, a proposed rule and a colleague on annual leave today."""
    a, b, c = h.seed['people']
    day = local_today()
    at = lambda d, hour: f'{d.isoformat()}T{hour:02}:00:00+02:00'
    end = max(month_start(day, 1), day + timedelta(days=8))
    w = h.workspace('Home published rota', month_start(day, -1).isoformat(), end.isoformat())
    for d, start, stop, people, service in ((day, 8, 12, [{'person_id': a, 'team_lead': True}, {'person_id': b}], 0),
                                            (day, 13, 17, [{'person_id': b, 'overtime': True}], 1),
                                            (day, 17, 21, [{'person_id': c}], 0),
                                            (day + timedelta(days=1), 8, 12, [{'person_id': a, 'team_lead': True}], 0),
                                            (day + timedelta(days=3), 13, 16, [{'person_id': a}], 1)):
        w = h.shift(w, start=at(d, start), end=at(d, stop), service=service,
                    people=[{**p, 'start': at(d, start), 'end': at(d, stop)} for p in people])['workspace']
    # A night duty from yesterday 22:00 still running this morning.
    night = (at(day - timedelta(days=1), 22), at(day, 6))
    w = h.shift(w, start=night[0], end=night[1], people=[{'person_id': b, 'start': night[0], 'end': night[1]}])['workspace']
    h.publish(w)
    h.command('staff', 'request.create', {'person_id': a, 'start': at(end, 9), 'end': at(end, 12), 'private_reason': 'Fictional private reason'})
    h.command('coordinator', 'policy.create', {'name': 'Home proposed rule', 'owner': 'Test policy owner', 'source': 'Constructed fixture',
        'starts_on': '2020-01-01', 'definition': {'rule': {'kind': 'maximum_participants', 'maximum': 3}, 'scope': {}, 'severity': 'mandatory'}})
    h.command('coordinator', 'availability.record', {'person_id': c, 'kind': 'recorded_leave', 'leave_type': 'Annual leave',
        'start': at(day, 0), 'end': at(day + timedelta(days=3), 0), 'private_reason': 'Fictional family visit'})
    with transaction(h.app.state.engine, write=True) as db:
        for person_id, blocking, retracted in ((a, False, False), (b, True, True)):
            db.add(m.Availability(department_id=h.seed['department_id'], person_id=person_id, kind='recorded_leave',
                start=datetime.fromisoformat(at(day, 0)), end=datetime.fromisoformat(at(day + timedelta(days=1), 0)),
                recorded_by=h.seed['identities']['coordinator'], private_reason='Synthetic absence reason',
                counts_as_unavailable=blocking, retracted=retracted))
        db.add(m.DepartmentContent(department_id=h.seed['department_id'], name='Ramadan hours from 1 Mar', starts_on=day - timedelta(days=1),
                                   description='Clinics close at 15:00. Evening sessions move to the virtual clinic.'))
    identity(h, 'programme', ['programme_lead'])
    # Check the draft after input changes so this fixture exercises fresh Home attention.
    h.shift(h.workspace('Home draft rota', end.isoformat(), (end + timedelta(days=7)).isoformat()),
            start=at(end, 8), end=at(end, 12), people=[])


def no_horizontal_scroll(page):
    assert page.evaluate('() => document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1')


def needs(page, title):
    return page.locator('#main .home-needs-list li').filter(has=page.locator('strong', has_text=re.compile('^' + re.escape(title) + '$')))


@pytest.mark.parametrize('phone_width', [320, 390])
def test_desktop_only_attention_is_counted_on_phone_and_only_empty_is_all_clear(browser, live_server, h, phone_width):
    """P3-UI-01: presentation restrictions cannot turn known credentialing work into an all-clear summary."""
    attention = [{'key': 'no_eligibility', 'count': 2}]

    def with_attention(route):
        response = route_fetch(route)
        body = response.json()
        body['attention'] = list(attention)
        route.fulfill(response=response, body=json.dumps(body))

    context, page = sign_in(browser, live_server, 'credentialer', viewport=DESKTOP, phone_notice=True)
    try:
        page.route('**/api/home', with_attention)
        # Reloads: Home opened again within the tab answers from its kept replies (api.ts keptReads), not the route.
        page.evaluate("location.hash='home'")
        page.reload()
        main = page.locator('#main')
        status = page.locator('.app-footer .page-status')
        expect(needs(page, 'People without clinics').locator('.home-count')).to_have_text('2')
        expect(status).not_to_contain_text('need')  # D-021: the card's rows, never repeated as a count in the footer
        page.set_viewport_size({'width': phone_width, 'height': PHONE['height']})
        expect(main.locator('.home-elsewhere')).to_have_text('1 item needs a desktop: People without clinics')
        expect(main.locator('.home-clear')).to_have_count(0)
        expect(main.locator('[data-need=no_eligibility]')).to_have_count(0)  # do not widen phone actions
        expect(status).not_to_contain_text('need')  # nor the items only a desktop can do
        page.reload()
        expect(main.locator('.home-elsewhere')).to_have_text('1 item needs a desktop: People without clinics')
        expect(main.locator('.home-clear')).to_have_count(0)
        expect(status).not_to_contain_text('need')  # nor the items only a desktop can do
        page.set_viewport_size(DESKTOP)
        expect(needs(page, 'People without clinics').locator('.home-count')).to_have_text('2')
        expect(main.locator('.home-elsewhere')).to_have_count(0)
        attention.clear()
        page.reload()
        expect(main.locator('.home-clear')).to_have_text('All clear ✓')
        # ME-17: the card says All clear; the footer does not say it again.
        expect(status).not_to_contain_text('Nothing needs you')
    finally:
        context.close()


def check_home(page, role):
    main = page.locator('#main')
    expect(main).to_have_attribute('data-loaded-view', 'home')
    expect(page.locator('.topbar h1')).to_have_text(re.compile(r'^Good (morning|afternoon|evening)'))
    expect(main.get_by_role('heading', name='Needs you', exact=True)).to_be_visible()
    heading = lambda name: main.get_by_role('heading', name=name, exact=True)
    for name in ('Rota', 'Today', 'Away today'):
        expect(heading(name)).to_have_count(1 if role in PLANNERS else 0)
    status = page.locator('.app-footer .page-status')
    if role in PLANNERS:
        expect(main.locator('.home-today table')).to_be_visible()
        expect(status).not_to_contain_text('Published to')  # no dates in the footer reviewed
        if role in ('approver', 'programme', 'auditor'):  # D-099: a draft's status is for whoever plans it
            expect(main.locator('.home-rota :is(.home-month, .home-none)').first).to_be_visible()
            expect(status).not_to_contain_text(re.compile(r'draft|needs a check|not checked'))
    elif role == 'staff':
        expect(main.locator('.home-hero')).to_contain_text(re.compile('Next duty|On duty now'))
        expect(heading('Coming up')).to_be_visible()
        expect(status).not_to_contain_text('Next duty')  # the hero says it; the footer never repeats it
    else:
        expect(status).not_to_contain_text('Nothing needs you')
    expect(main.locator('.home-notice-list li')).to_contain_text('Ramadan hours from 1 Mar')
    primary = {'admin': 'New rota', 'coordinator': 'New rota', 'staff': 'New request'}.get(role)
    actions = page.locator('.topbar .page-actions')
    if primary:
        expect(actions.get_by_role('button', name=primary, exact=True)).to_be_visible()
    else:
        expect(actions.get_by_role('button')).to_have_count(0)
    expect(main.locator('.loading')).to_have_count(0)
    expect(main.locator('[role=alert]')).to_have_count(0)


@pytest.mark.parametrize('role', ['admin', 'coordinator', 'approver', 'credentialer', 'programme', 'auditor', 'staff', 'operator'])
def test_every_role_desktop_and_phone_light_and_dark(browser, live_server, h, role):
    populated(h)
    context, page = sign_in(browser, live_server, role)
    try:
        for size in (DESKTOP, PHONE):
            page.set_viewport_size(size)
            for scheme in ('light', 'dark'):
                page.emulate_media(color_scheme=scheme)
                navigate(page, 'home')
                check_home(page, role)
                no_horizontal_scroll(page)
                if SHOTS:
                    page.screenshot(path=os.path.join(SHOTS, f'{role}-{size["width"]}-{scheme}.png'), full_page=True)
        main = page.locator('#main')
        if role == 'approver':
            row = needs(page, 'Leave request')
            expect(row.locator('.home-count')).to_have_text('1')
            expect(row).to_contain_text('Staff 01(test)')
            expect(needs(page, 'Rule change')).to_contain_text('Home proposed rule · proposed by Coordinator · Demo')
        if role == 'coordinator':
            row = needs(page, 'Home draft rota')
            expect(row).to_contain_text('Must fix before submitting')  # D9: its Fix list's must-fix causes
            expect(row.locator('.home-count')).to_have_text('1')
            # Rota: last month and this month published, the draft after them, today marked.
            months = main.locator('.home-month')
            expect(months).to_have_count(4)
            # How far the rota is published is shown by the month bars; neither the card head nor the footer repeats it.
            expect(main.locator('.home-rota .home-head')).not_to_contain_text('Published to')
            expect(months.nth(0)).to_contain_text('Published')
            expect(main.locator('.home-month .home-now')).to_have_count(1)
            expect(main.locator('.home-month').filter(has_text=re.compile(r'Draft · .*0% filled')).get_by_role('button', name='Open Home draft rota')).to_be_visible()
            # Today: a row per clinic, a column per part of the day, the people on duty (D14: never a ratio); the
            # names, with their TL and OT tags, behind Show people.
            today = main.locator('.home-today')
            # Columns are the sessions' own times (no invented day parts); the night duty still running names its day.
            yesterday = (local_today() - timedelta(days=1)).strftime('%a')
            expect(today.locator('thead th')).to_have_text([re.compile(n) for n in
                ('Clinic', f'{yesterday} 22:00–06:00', '08:00–12:00', '13:00–17:00', '17:00–21:00')])
            expect(today.locator('tbody tr')).to_have_count(2)
            expect(today.locator('.rp.person')).to_have_count(0)
            count = today.locator('tbody tr').filter(has_text='Continuity clinic').locator('.home-filled').first
            expect(count.locator('[aria-hidden=true]')).to_have_text('1')
            expect(count.locator('.sr-only')).to_have_text('1 on duty')
            expect(today).not_to_contain_text(re.compile(r'\d+/\d+'))
            today.get_by_role('button', name='Show people', exact=True).click()
            expect(today.get_by_role('button', name='Hide people', exact=True)).to_have_attribute('aria-expanded', 'true')
            expect(today.locator('.home-today-people tbody tr').filter(has_text='Continuity clinic').locator('.rp.person')).to_have_count(4)
            expect(today.locator('table .wk-tag.lead')).to_have_text('TL')
            expect(today.locator('table .wk-tag.ot')).to_have_text('OT')
            expect(today.get_by_role('list', name='Tags')).to_contain_text('Team lead')
            expect(today.locator('table').first.locator('tbody tr').filter(has_text='Review clinic').locator('td').nth(1)).to_have_text('—')
            away = main.locator('.home-away-list li')
            expect(away).to_have_count(1)
            expect(away).to_contain_text('Staff 03(test)')
            expect(away).to_contain_text('Annual · to')
            expect(main.get_by_role('region', name='Away today')).to_contain_text('1 person')
        if role == 'staff':
            # The pinned test clock is 09:00 today: the morning they lead is running, so it is the hero.
            hero = main.locator('.home-hero')
            expect(hero).to_contain_text('On duty now')
            expect(hero).to_contain_text('Continuity clinic')
            expect(hero.locator('.wk-tag.lead:not(.view-legend .wk-tag)')).to_have_text('TL')  # not the legend's sample of it
            expect(main.locator('.home-duties .home-duty-list li')).to_have_count(2)  # tomorrow and in three days
            expect(hero).to_contain_text('–12:00')  # when it ends is on the hero
            # D-111: staff Home has no screen status in the footer (the hero already says it).
            expect(page.locator('.app-footer .page-status')).to_have_text('')
            # Their own request waits on someone else: status under My requests, not work under Needs you.
            expect(needs(page, 'Leave request')).to_have_count(0)
            mine = main.get_by_role('region', name='My requests')
            expect(mine).to_contain_text('1 waiting')
            expect(mine.locator('.home-request-list li')).to_contain_text('Waiting for approval')
        if role == 'operator':
            main.get_by_role('button', name='Service health', exact=True).click()
            expect_loaded(page, 'system/operations')
    finally:
        context.close()


def test_journeys_open_the_right_page(browser, live_server, h):
    populated(h)
    draft = lambda: next(w for w in h.get('coordinator', '/api/workspaces')['workspaces'] if w['name'] == 'Home draft rota')
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'home')
        needs(page, 'Home draft rota').get_by_role('button', name='Fix list', exact=True).click()
        expect_loaded(page, 'schedule')
        # On a desktop a draft's Fix list opens beside its planner (app.ts openIssues), not as the issues page.
        assert 'edit=' + draft()['id'] in page.url, page.url
        # The docked Fix list draws its levels as sections, not panels (fix_list.ts fixList, panel:false).
        fixes = page.get_by_role('region', name='Fix list', exact=True)
        expect(fixes).to_be_visible()
        expect(fixes.get_by_role('region', name='Must fix', exact=True)).to_be_visible()
        navigate(page, 'home')
        page.get_by_role('button', name='Open Home draft rota').click()
        expect_loaded(page, 'schedule')
        assert draft()['id'] in page.url
        navigate(page, 'home')
        page.locator('.home-today').get_by_role('button', name='Open in Schedule →').click()
        expect_loaded(page, 'schedule')
        assert local_today().isoformat() in page.url
    finally:
        context.close()
    context, page = sign_in(browser, live_server, 'approver')
    try:
        navigate(page, 'home')
        needs(page, 'Leave request').get_by_role('button', name='Review').click()
        expect_loaded(page, 'requests')
        assert 'status=waiting' in page.url
    finally:
        context.close()
    context, page = sign_in(browser, live_server, 'staff', PHONE)
    try:
        navigate(page, 'home')
        page.locator('.topbar .page-actions').get_by_role('button', name='New request', exact=True).click()
        expect_loaded(page, 'requests')
        # The link opens New request once, then drops `new=1` so a reload does not reopen it.
        dialog = page.get_by_role('dialog', name='New request')
        expect(dialog).to_be_visible()
        assert 'new=1' not in page.url
        dialog.get_by_role('button', name='Cancel', exact=True).click()
        navigate(page, 'home')
        page.locator('.home-hero').get_by_role('button', name='Add to calendar', exact=True).click()
        expect(page.get_by_role('heading', name='Calendar subscription', exact=True)).to_be_visible()
        # The duty in the hero is running: there is nothing left to offer.
        expect(page.locator('.home-hero').get_by_role('button', name='Offer swap', exact=True)).to_have_count(0)
        # Staff-only accounts reach their hours and fairness from Home (Insights is not in their sidebar).
        page.get_by_role('button', name='My hours & fairness', exact=True).click()
        expect_loaded(page, 'insights')
    finally:
        context.close()


def test_new_request_waits_for_a_busy_requests_read_and_opens_after_retry(browser, live_server, h):
    """Home › New request whose first Requests read is answered busy (the server's write timeout): the note says the
    system is busy, never "not saved", in the warning tone, and what that leaves; Retry loads Requests and opens the form."""
    context, page = sign_in(browser, live_server, 'staff', PHONE)
    try:
        navigate(page, 'home')
        busy = []

        def answer(route):
            # Only the page's list read (paged by offset): the menu's waiting count and Home's own reads pass through.
            if busy or 'offset=' not in route.request.url:
                route.continue_()
                return
            busy.append(route.request.url)
            route.fulfill(status=503, content_type='application/json', body=json.dumps({'error': {
                'code': 'COMMAND_WRITE_TIMEOUT', 'message': 'The system is busy, so this change was not saved. Try again.'}}))
        page.route('**/api/requests/all?**', answer)
        page.locator('.topbar .page-actions').get_by_role('button', name='New request', exact=True).click()
        failed = page.locator('#main .read-failed')
        expect(failed).to_contain_text('Couldn’t load Requests. The system is busy; try again in a moment. '
                                       'The new request form opens once Requests loads.')
        expect(failed).not_to_contain_text('saved')
        expect(failed).to_have_class(re.compile(r'\bwarning\b'))
        dialog = page.get_by_role('dialog', name='New request')
        expect(dialog).to_have_count(0)
        failed.get_by_role('button', name='Retry', exact=True).click()
        expect_loaded(page, 'requests')
        expect(dialog).to_be_visible()
        assert len(busy) == 1 and 'new=1' not in page.url
        dialog.get_by_role('button', name='Cancel', exact=True).click()
    finally:
        context.close()


def test_failure_shows_retry_and_recovers(browser, live_server, h):
    populated(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        page.route('**/api/home', lambda route: route.abort())
        page.reload()
        expect_loaded(page, 'home')
        main = page.locator('#main')
        expect(main.get_by_role('alert')).to_contain_text('Couldn’t load what needs you.')
        # The failure is said inside its card; the footer keeps the rota's own status, which wins over the counts (H-14).
        expect(page.locator('.app-footer .page-status')).to_contain_text(re.compile(r'(draft|rota) (\d+%|·)'))
        # The rest of Home still works without it.
        expect(main.locator('.home-today table')).to_be_visible()
        page.unroute('**/api/home')
        # Its Retry reads only what needs you (H-13), named like every card's Retry; the reader keeps their place (H-12).
        main.get_by_role('button', name='Retry loading what needs you', exact=True).click()
        expect(main.get_by_role('heading', name='Needs you')).to_be_focused()
        expect(needs(page, 'Home draft rota')).to_be_visible()
        expect(main.get_by_role('alert')).to_have_count(0)
        # Each other card fails and retries alone.
        for path in ('**/api/home/rotas?**', '**/api/schedule/sessions?**', '**/api/calendar?**', '**/api/content?**'):
            page.route(path, lambda route: route.abort())
        page.reload()
        expect_loaded(page, 'home')
        for title in ('Rota', 'Today', 'Away today', 'Notices', 'My next duties'):
            if title == 'My next duties' and not h.get('coordinator', '/api/me').get('person_id'):
                continue
            expect(main.get_by_role('region', name=title, exact=True)).to_contain_text(f'Couldn’t load {title.lower()}.')
        # The lost connection is one alert (the line above the cards); each card says its own failure quietly.
        expect(main.get_by_role('alert')).to_have_count(1)
        expect(main.locator('.home-offline')).to_have_count(1)
        expect(needs(page, 'Home draft rota')).to_be_visible()
        page.unroute_all()
        for title in ('Rota', 'Today', 'Away today', 'Notices'):
            main.get_by_role('button', name=f'Retry loading {title.lower()}').click()
            expect(main.get_by_role('region', name=title, exact=True).get_by_role('alert')).to_have_count(0)
        expect(main.locator('.home-today table')).to_be_visible()
        expect(main.locator('.home-month')).to_have_count(4)
        expect(main.locator('.home-notice-list li')).to_contain_text('Ramadan hours from 1 Mar')
    finally:
        context.close()


def test_rota_months_name_the_published_days_and_start_keeps_the_month(browser, live_server, h):
    """A rota published from the 15th reads "Published 15–31 Oct" with its bar where those days are; Start for a later
    month opens New draft for that month."""
    day = local_today()
    first, end = day.replace(day=15), month_start(day, 1)
    w = h.workspace('Half month rota', first.isoformat(), end.isoformat())
    w = h.shift(w, start=f'{first.isoformat()}T08:00:00+02:00', end=f'{first.isoformat()}T12:00:00+02:00')['workspace']
    h.publish(w)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'home')
        month = page.locator('.home-month').nth(1)
        span = f"{first:%d}".lstrip("0") + "–" + f"{end - timedelta(days=1):%d %b}"
        expect(month).to_contain_text('Published ' + span)
        fill = month.locator('.fill.published')
        expect(fill).to_have_count(1)
        assert fill.evaluate('f => f.style.getPropertyValue("--from")') != '0%'
        later = month_start(day, 2)
        page.get_by_role('button', name=f'Start the {later:%B} rota').click()
        form = page.get_by_role('dialog', name='New rota')
        expect(form.get_by_label('Rota name', exact=True)).to_have_value(f'{later:%B} rota')
        assert any(later.isoformat() in v or f'1 {later:%b}' in v for v in form.locator('input').evaluate_all('xs => xs.map(x => x.value)'))
        expect(form).to_contain_text(f'{(month_start(day, 3) - later).days} days')
    finally:
        context.close()


def test_open_places_today_show_as_a_dashed_chip(browser, live_server, h):
    """A gap in today's published check reads "1 open" beside the people of that session (from the stored coverage)."""
    populated(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        def gap(route):
            body = route_fetch(route).json()
            shift = next(s for s in body['shifts'] if s['participants'] and len(s['participants']) == 1)
            body['coverage'].append({'shift_id': shift['id'], 'status': 'gap', 'required': 2, 'scheduled': 1})
            shift['staffing'] = {**(shift.get('staffing') or {}), 'places_open': 1}  # maintenance staffing, read first
            route.fulfill(content_type='application/json', body=json.dumps(body))
        page.route('**/api/schedule/sessions?**', gap)
        page.reload()  # a fresh read (no remembered ETag)
        expect_loaded(page, 'home')
        chip = page.locator('.home-today .rp.open')
        expect(chip).to_have_count(1)
        expect(chip).to_have_text('1 open')
    finally:
        context.close()


def test_empty_department_is_calm(browser, live_server, h):
    with transaction(h.app.state.engine, write=True) as db:
        dept = m.Department(organisation_id=h.seed['organisation_id'], name='Empty department')
        db.add(dept)
        db.flush()
        dept_id = dept.id
    identity(h, 'empty-approver', ['approver'], department=dept_id)
    identity(h, 'empty-coordinator', ['coordinator'], department=dept_id)
    for role in ('empty-approver', 'empty-coordinator'):
        context, page = sign_in(browser, live_server, role, PHONE)
        try:
            navigate(page, 'home')
            main = page.locator('#main')
            if role == 'empty-approver':  # people belong to the organisation: a coordinator is still told who has no rank
                expect(main.locator('.home-clear')).to_have_text('All clear ✓')
            expect(main.get_by_text('No published sessions today.', exact=True)).to_be_visible()
            expect(main.get_by_text('Nobody is away today.', exact=True)).to_be_visible()
            # No rota yet: one line, not four empty months (H-25); nothing to start before duty types exist (H-20).
            expect(main.locator('.home-rota')).to_contain_text('No rota yet.')
            expect(main.locator('.home-month')).to_have_count(0)
            if role == 'empty-approver':
                expect(main.locator('.home-clear')).to_have_text('All clear ✓')
                expect(page.locator('.app-footer .page-status')).not_to_contain_text('Nothing needs you')
            no_horizontal_scroll(page)
            if SHOTS:
                page.screenshot(path=os.path.join(SHOTS, f'{role}-390-light.png'), full_page=True)
        finally:
            context.close()


def test_department_scale(browser, live_server, h):
    big_department(h, today_sessions=24)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        reads = []
        page.on('request', lambda r: reads.append(r.url) if '/api/' in r.url else None)
        navigate(page, 'home')
        main = page.locator('#main')
        # One row per draft (home.py), each its own Fix list's must-fix causes (D9), never the places summed.
        gaps = main.locator('.home-needs-list li').filter(has_text='Must fix before submitting')
        expect(gaps).to_have_count(3)
        # Today: a row per clinic with counts per part of the day in use (H-01), never 72 name chips; the names on request.
        today = main.locator('.home-today')
        expect(today.locator('tbody tr')).to_have_count(2)
        expect(today.locator('.rp.person')).to_have_count(0)
        filled = today.locator('.home-filled [aria-hidden=true]').all_inner_texts()
        assert filled and all(re.fullmatch(r'\d+', f) for f in filled), filled
        assert sum(map(int, filled)) == 72, filled
        expect(today.locator('.home-filled .sr-only')).to_have_text([f'{f} on duty' for f in filled])
        today.get_by_role('button', name='Show people', exact=True).click()
        expect(today.locator('.rp.person')).to_have_count(72)
        today.get_by_role('button', name='Hide people', exact=True).click()
        expect(today.locator('.home-today-people')).to_be_hidden()
        expect(today.locator('table').first.locator('thead th')).to_have_text([re.compile(n) for n in ('Clinic', '06:00–10:00', '10:00–14:00', '14:00–18:00', '18:00–22:00')])
        expect(main.locator('.home-month')).to_have_count(4)
        expect(main.locator('[role=alert]')).to_have_count(0)
        page.set_viewport_size(PHONE)
        no_horizontal_scroll(page)
        # One read per card, never one per person or per rota.
        paths = [re.sub(r'\?.*', '', u.split('/api/')[1]) for u in reads]
        assert all(paths.count(p) <= 2 for p in set(paths)), paths
        print('Home API reads at department scale:', sorted(set(paths)))
    finally:
        context.close()


def calendar_query(url):
    parsed = urlsplit(url)
    return parse_qs(parsed.query) if parsed.path == '/api/calendar' else None


# My next duties: the personal read stays scoped and a detached look-ahead stops.
def test_my_duties_personal_read_is_scoped_and_detached_lookahead_stops(browser, live_server, h):
    # A person-linked coordinator can read the team, so the personal query must narrow it explicitly.
    person = h.seed['people'][0]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Identity, h.seed['identities']['coordinator']).person_id = person
    context, page = sign_in(browser, live_server, 'coordinator')
    held = []
    reads = []

    def hold_later(route):
        query = calendar_query(route.request.url)
        reads.append(query)
        if query and query.get('person_id') and (datetime.fromisoformat(query['end'][0]) -
                datetime.fromisoformat(query['start'][0])).days == 31:
            held.append((route, route_fetch(route)))
        else:
            route.continue_()

    try:
        # Leave the landing page and start the app anew there, so no read of the landing Home is still on its way when
        # the route is added; then reload at #home without starting a hash navigation.
        navigate(page, 'requests')
        restart_app(page)
        page.route('**/api/calendar?**', hold_later)
        page.evaluate("history.replaceState(null, '', '#home')")
        last_start = (local_today() + timedelta(days=14 + 2 * 31)).isoformat()
        with page.expect_request(lambda r: (calendar_query(r.url) or {}).get('person_id') == [person] and
                calendar_query(r.url).get('start') == [last_start]):
            restart_app(page)
        expect_loaded(page, 'home')
        navigate(page,'requests')
        # The 14 days were empty: the three months after them are read together (H-22), never one after another.
        assert len(held) == 3
        pending = held[:]
        held.clear()
        for route, response in pending:
            route.fulfill(response=response)
        # The released reply would schedule another window from its handler: let the page's event loop turn twice
        # (a frame, then a task) instead of a fixed wait, then count.
        page.evaluate("() => new Promise(r => requestAnimationFrame(() => setTimeout(r)))")
        later = [q for q in reads if q and q.get('person_id') and (datetime.fromisoformat(q['end'][0]) -
                 datetime.fromisoformat(q['start'][0])).days == 31]
        assert len(later) == 3, reads  # released replies start no further window
        first = next(q for q in reads if q and (datetime.fromisoformat(q['end'][0]) -
                     datetime.fromisoformat(q['start'][0])).days == 14)
        assert first.get('person_id') == [person], first
        print('Detached personal lookahead windows:', len(later))
    finally:
        for route, _ in held:
            route.abort()
        context.close()


def test_rota_month_with_an_empty_draft_says_there_is_nothing_to_fill(browser, live_server, h):
    """An empty draft has no staffing progress or missing minimum to report, even when its check is current."""
    start = month_start(local_today(), 1)
    draft = h.workspace('Empty next-month draft', start.isoformat(), month_start(local_today(), 2).isoformat())
    h.workspace('Last month draft', month_start(local_today(), -1).isoformat(), month_start(local_today()).isoformat())
    strip = h.get('coordinator', f'/api/home/rotas?start={start}&end={month_start(local_today(), 2)}')['workspaces']
    health = next(row['health'] for row in strip if row['id'] == draft['id'])
    assert health['fresh'] and health['summary']['session_count'] == 0
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'home')
        month = page.locator('#main .home-month').nth(2)
        expect(month).to_contain_text('Draft · Empty next-month draft')
        expect(month).not_to_contain_text('no staffing minimum set')
        expect(page.locator('#main .home-rota')).not_to_contain_text('100%')
        # The footer names the coming month's draft, not last month's.
        expect(page.locator('.app-footer')).not_to_contain_text('no staffing minimum set')
    finally:
        context.close()


def test_recent_changes_leave_out_sign_ins(browser, live_server, h):
    """Sign-ins are not changes: Home's Recent changes leaves auth events out (services/home.py); the person record's
    audit still words them "signed in on a device" (test_browser_person_record.py)."""
    context, page = sign_in(browser, live_server, 'admin')
    try:
        navigate(page, 'home')
        expect(page.locator('#main h2').first).to_be_visible()  # Home is drawn; with only sign-ins there are no recent changes
        expect(page.locator('#main')).not_to_contain_text('signed in')
        expect(page.locator('#main .role-chip').filter(has_text='auth')).to_have_count(0)
    finally:
        context.close()


def test_open_on_a_month_with_several_drafts_lands_on_that_month_and_draft(browser, live_server, h):
    """Review maintenance item 11: a month with two drafts opens the Schedule on that month with its named draft in edit, not
    on whichever month the Schedule showed last."""
    start, end = month_start(local_today(), 2), month_start(local_today(), 3)
    ids = {h.workspace(name, start.isoformat(), end.isoformat())['id'] for name in ('Two drafts A', 'Two drafts B')}
    context, page = sign_in(browser, live_server, 'coordinator', viewport=DESKTOP)
    try:
        # The Schedule last showed another month: Open must not land there.
        navigate(page, f'schedule/week/{local_today().isoformat()}?edit=none')
        navigate(page, 'home')
        month = page.locator(f'#main .home-month[data-month="{start.isoformat()[:7]}"]')
        expect(month).to_contain_text('+1 draft')
        month.get_by_label(re.compile(r'^Open the .+ drafts$')).click()
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'schedule')
        expect(page).to_have_url(re.compile(rf'#schedule/month/{start.isoformat()}\?edit=({"|".join(ids)})$'))
    finally:
        context.close()


def test_drafts_with_gaps_name_their_open_places(browser, live_server, h):
    """H-01/H-03/H-05/H-06/H-26: two checked drafts of next month with an open place each. Counts over several drafts
    do not say which drafts they hold, so blocking issues and gaps stay two rows (no head count); the month names the
    first draft, "+1 draft" and its open places (never "no places to fill"), count pills share one width, and rows and
    months carry their keys (data-need, data-month)."""
    start, end = month_start(local_today(), 1), month_start(local_today(), 2)
    at = lambda hour: f'{start.isoformat()}T{hour:02}:00:00+02:00'
    for name in ('Gap draft A', 'Gap draft B'):
        w = h.shift(h.workspace(name, start.isoformat(), end.isoformat()), start=at(8), end=at(12), people=[])['workspace']
        h.lifecycle(w, 'validate')
    context, page = sign_in(browser, live_server, 'coordinator')

    def no_places_counted(route):
        # The check found open places but counted no places needed (the scale case H-01): the strip must still say so.
        body = route_fetch(route).json()
        for w in body['workspaces']:
            if w.get('health') and w['health'].get('summary'):
                w['health']['summary'].update(places_needed=0, places_filled=0, places_open=3)
        route.fulfill(json=body)
    try:
        page.route('**/api/home/rotas?**', no_places_counted)
        page.reload()  # signing in already drew Home (and read the rotas) before the route was in place
        navigate(page, 'home')
        main = page.locator('#main')
        rows = main.locator('.home-needs-list li[data-need=blocking], .home-needs-list li[data-need=open_places]')
        expect(rows).to_have_count(2)
        expect(main.locator('.home-needs .home-head .home-aside')).to_have_text('')
        month = main.locator(f'.home-month[data-month="{start.isoformat()[:7]}"]')
        expect(month).to_contain_text('+1 draft')
        expect(month).to_contain_text('3 open')
        expect(month).not_to_contain_text('no places to fill')
        expect(main.locator('.home-month')).to_have_count(4)
        widths = main.locator('.home-count').evaluate_all('ns => ns.map(n => Math.round(n.getBoundingClientRect().width))')
        assert len(set(widths)) == 1, widths
        # A draft edited after its check: the old open places are stale, so the month drops them and the coordinator's
        # footer asks for a check instead (a coordinator's month shows a check's words only while it is current).
        page.unroute_all()

        def stale(route):
            body = route_fetch(route).json()
            for w in body['workspaces']:
                if w.get('health') and w['health'].get('summary'):
                    w['health'].update(fresh=False, checked=True)
                    w['health']['summary'].update(places_open=3)
            route.fulfill(json=body)
        page.route('**/api/home/rotas?**', stale)
        page.reload()
        expect(page.locator('.app-footer .page-status')).to_contain_text(f'{start:%B} draft · needs a check')
        expect(month).to_contain_text('+1 draft')
        expect(month).not_to_contain_text('3 open')
        # A fresh check with no open place but a session missing its lead: that is a session, worded as one.
        page.unroute_all()

        def lead_gap(route):
            body = route_fetch(route).json()
            for w in body['workspaces']:
                if w.get('health') and w['health'].get('summary'):
                    w['health'].update(fresh=True, checked=True, open_places=1)
                    w['health']['summary'].update(places_needed=0, places_filled=0, places_open=0, sessions_with_gaps=1)
            route.fulfill(json=body)
        page.route('**/api/home/rotas?**', lead_gap)
        page.reload()
        expect(month).to_contain_text('1 session with open places')
        expect(month).not_to_contain_text('1 open')
    finally:
        context.close()


def test_cards_read_alongside_the_counts(browser, live_server, h):
    """H-09: the cards start their reads while /api/home is still on its way (no waterfall); Needs you fills in after."""
    populated(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    held = []
    try:
        page.route('**/api/home', lambda route: held.append(route))
        # A reload: Home opened again within the tab answers from its kept replies (api.ts keptReads) and reads nothing.
        page.evaluate("location.hash='home'")
        with page.expect_request(lambda r: '/api/home/rotas?' in r.url):
            page.reload()
        assert held, 'the Rota card read started before /api/home answered'
        expect(page.locator('#main .home-needs .loading')).to_have_count(1)
        for route in held:
            route.continue_()
        page.unroute('**/api/home')
        expect(needs(page, 'Home draft rota')).to_be_visible()
    finally:
        context.close()


def test_a_notice_to_acknowledge_is_work_in_needs_you(browser, live_server, h):
    """H-18/H-17: a notice waiting for the reader's acknowledgement is a Needs you row (never "All clear"), badged
    "Read and acknowledge"; acknowledging it clears the row."""
    from .test_announcement_receipts import notice
    notice(h, {'roles': ['staff']}, importance='must_acknowledge', name='Read the new handover rule')
    context, page = sign_in(browser, live_server, 'staff')
    try:
        navigate(page, 'home')
        main = page.locator('#main')
        row = main.locator('.home-needs-list li[data-need=acknowledge]')
        expect(row).to_contain_text('Notice to acknowledge')
        expect(row).to_contain_text('Read the new handover rule')
        expect(main.locator('.home-clear')).to_have_count(0)
        expect(page.locator('.app-footer .page-status')).not_to_contain_text('Nothing needs you')
        item = main.locator('.home-notice-list li').filter(has_text='Read the new handover rule')
        expect(item.locator('.badge')).to_have_text('Read and acknowledge')
        row.get_by_role('button', name='Read').click()
        expect(item.get_by_role('button', name=re.compile('^I acknowledge'))).to_be_focused()
        page.keyboard.press('Enter')
        expect(item).to_contain_text('Acknowledged')
        expect(row).to_have_count(0)
    finally:
        context.close()


def test_a_lost_connection_is_said_once_and_the_rota_status_stays(browser, live_server, h):
    """H-13/N-10/H-14: every card read failing to reach the server shows one line with one Retry (no problem report on a
    lost connection); when only the counts fail, the footer still says the rota status."""
    populated(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'requests')
        for path in ('**/api/home/rotas?**', '**/api/schedule/sessions?**', '**/api/calendar?**', '**/api/content?**'):
            page.route(path, lambda route: route.abort())
        # Reloads on #home: Home opened again within the tab answers from its kept replies (api.ts keptReads,
        # c6d9edec1), so its card reads would never meet the routes (as 4571a4e0e).
        page.evaluate("location.hash='home'")
        page.reload()
        expect_loaded(page, 'home')
        main = page.locator('#main')
        line = main.locator('.home-offline')
        expect(line).to_have_count(1)
        expect(line).to_contain_text('Can’t reach the server.')
        expect(main.get_by_role('button', name='Report this problem')).to_have_count(0)
        page.unroute_all()
        line.get_by_role('button', name='Retry', exact=True).click()
        expect(line).to_have_count(0)
        expect(main.locator('.home-month')).to_have_count(4)
        page.route('**/api/home', lambda route: route.abort())
        page.reload()
        expect_loaded(page, 'home')
        expect(page.locator('.app-footer .page-status')).to_contain_text(re.compile(r' draft '))
    finally:
        context.close()


def test_a_server_fault_on_several_cards_is_said_once(browser, live_server, h):
    """Several cards failing with a server fault: one line with one Retry and one Report this problem; the cards' own
    notes are quiet (no alert per card)."""
    populated(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        # Start the app anew away from Home: the landing Home's replies are kept for a few seconds and would answer
        # the cards below without passing through the routes.
        navigate(page, 'requests')
        restart_app(page)
        for path in ('**/api/home/rotas?**', '**/api/schedule/sessions?**', '**/api/calendar?**', '**/api/content?**'):
            page.route(path, lambda route: route.fulfill(status=500, json={'detail': 'Simulated failure'}))
        page.locator('#department-nav [data-route=home]').click()
        expect_loaded(page, 'home')
        main = page.locator('#main')
        line = main.locator('.home-offline')
        expect(line).to_contain_text('Couldn’t load parts of Home.')
        for card in ('rota', 'today', 'away', 'notices'):  # every routed read reached its card
            expect(main.locator(f'.home-{card} [data-offline]')).to_have_count(1)
        expect(main.get_by_role('alert')).to_have_count(1)
        expect(main.get_by_role('button', name='Report this problem')).to_have_count(1)
        page.unroute_all()
        line.get_by_role('button', name='Retry', exact=True).click()
        expect(line).to_have_count(0)
        expect(main.locator('.home-month')).to_have_count(4)
    finally:
        context.close()


def test_staff_home_fills_coming_up_across_calendar_windows(browser, live_server, h):
    staff = h.get('staff', '/api/me')
    person = staff['person_id']
    revisions = {key: staff['organisation'][key] for key in ('input_revision', 'availability_revision')}
    day = local_today()

    def duty(offset, overnight=False):
        starts = (day + timedelta(days=offset)).isoformat()
        ends = (day + timedelta(days=offset + int(overnight))).isoformat()
        return {'id': f'duty-{offset}', 'source_id': 'published-rota', 'kind': 'duty', 'person_id': person,
                'start': f'{starts}T08:00:00+02:00', 'end': f'{ends}T12:00:00+02:00',
                'services': [{'name': f'Clinic {offset}'}]}

    boundary = duty(13, overnight=True)
    windows = {0: [boundary], 14: [duty(20), boundary], 45: [duty(i) for i in range(51, 45, -1)],
               76: [duty(78), duty(77)]}

    def lookahead(route):
        query = calendar_query(route.request.url) or {}
        if query.get('person_id') != [person]:
            return route.continue_()
        offset = (date.fromisoformat(query['start'][0]) - day).days
        route.fulfill(json={'events': windows[offset], 'pair_names': {}, **revisions})

    context, page = sign_in(browser, live_server, 'staff', viewport=PHONE)
    try:
        navigate(page, 'requests')
        page.route('**/api/calendar?**', lookahead)
        page.evaluate("history.replaceState(null, '', '#home')")
        restart_app(page)
        expect(page.locator('.home-hero')).to_contain_text('Clinic 13')
        upcoming = page.get_by_role('region', name='Coming up')
        expect(upcoming.locator('.home-duty-list .home-clinic')).to_have_text(
            [f'Clinic {i}' for i in (20, 46, 47, 48, 49, 50, 51, 77)])
    finally:
        context.close()


def test_a_later_failed_month_does_not_hide_the_next_duty(browser, live_server, h):
    """The look-ahead months are read together but judged in date order: a duty in the first month shows even when the
    second month's read fails."""
    person = h.seed['people'][0]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Identity, h.seed['identities']['coordinator']).person_id = person
    organisation = h.get('coordinator', '/api/me')['organisation']
    revisions = {key: organisation[key] for key in ('input_revision', 'availability_revision')}
    day = local_today()
    starts = (day + timedelta(days=20)).isoformat()

    def lookahead(route):
        query = calendar_query(route.request.url)
        if not query or query.get('person_id') != [person]:
            return route.continue_()
        offset = (date.fromisoformat(query['start'][0]) - day).days
        if offset == 45:
            return route.fulfill(status=500, json={'detail': 'boom'})
        events = [{'kind': 'duty', 'person_id': person, 'cancelled': False, 'label': 'Look-ahead duty',
                   'start': f'{starts}T08:00:00+02:00', 'end': f'{starts}T12:00:00+02:00',
                   'services': [{'name': 'Look-ahead clinic'}]}] if offset == 14 else []
        route.fulfill(json={'events': events, 'pair_names': {}, **revisions})
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'requests')
        page.route('**/api/calendar?**', lookahead)
        page.evaluate("history.replaceState(null, '', '#home')")
        restart_app(page)
        duties = page.locator('#main .home-duties')
        expect(duties).to_contain_text('Look-ahead clinic')
        expect(duties.locator('[role=alert], .note.error')).to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize('blocking_rotas', [1, 2], ids=['wider', 'same-size'])
def test_a_blocking_draft_and_a_wider_gap_count_stay_two_rows(browser, live_server, h, blocking_rotas):
    """Blocking issues and an open places count whose drafts may differ (A, and A+B; or A+B and A+C: the same count of
    drafts is not the same drafts) are two rows, each naming its drafts with its own count."""
    typ = h.configure('assignment_types', {'name': 'Three open places', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 3}]}})['record']['id']
    drafts = [h.shift(h.workspace(name), typ=typ, people=[])['workspace'] for name in ('Draft A', 'Draft B')]
    summaries = [h.get('coordinator', f"/api/workspaces/{draft['id']}/summary") for draft in drafts]
    places_open = sum(summary['places_open'] for summary in summaries)
    assert places_open > sum(summary['sessions_with_gaps'] for summary in summaries)

    def attention(route):
        body = route_fetch(route).json()
        body['attention'] = [
            {'key': 'blocking', 'count': 1, 'rota_id': drafts[0]['id'], 'rota_name': drafts[0]['name'], 'rotas': blocking_rotas},
            {'key': 'open_places', 'count': places_open, 'rota_id': drafts[0]['id'], 'rota_name': drafts[0]['name'], 'rotas': 2}]
        route.fulfill(json=body)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'requests')
        page.route('**/api/home', attention)
        page.evaluate("history.replaceState(null, '', '#home')")
        restart_app(page)
        main = page.locator('#main')
        blocking = main.locator('.home-needs-list li[data-need=blocking]')
        gaps = main.locator('.home-needs-list li[data-need=open_places]')
        expect(blocking).to_contain_text('Must fix before submitting')  # D9: one unit, causes
        expect(gaps).to_contain_text('Draft A and 1 other')
        expect(blocking).to_contain_text('Draft A and 1 other' if blocking_rotas == 2 else 'Draft A')
        expect(main.locator('.home-needs-list li')).to_have_count(2)
        expect(blocking.locator('.home-count')).to_have_text('1')
        expect(gaps.locator('.home-count')).to_have_text(str(places_open))  # no Fix list attached: the server's count
    finally:
        context.close()


def test_cards_retried_one_by_one_clear_the_lost_connection_line(browser, live_server, h):
    """N-10: once every card that failed offline loaded again through its own Retry (Needs you included), the page-wide
    "Can't reach the server" line goes."""
    populated(h)
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        navigate(page, 'requests')
        for path in ('**/api/home', '**/api/workspaces?**', '**/api/schedule/sessions?**', '**/api/calendar?**', '**/api/content?**'):
            page.route(path, lambda route: route.abort())
        # Reloads on #home: Home opened again within the tab answers from its kept replies (api.ts keptReads,
        # c6d9edec1), so its card reads would never meet the routes (as 4571a4e0e).
        page.evaluate("location.hash='home'")
        page.reload()
        expect_loaded(page, 'home')
        main = page.locator('#main')
        line = main.locator('.home-offline')
        expect(line).to_have_count(1)
        # Needs you is retried while still offline and fails again: still one entry for that card, not two.
        main.get_by_role('button', name='Retry loading what needs you').click()
        expect(main.get_by_role('button', name='Retry loading what needs you')).to_be_visible()
        page.unroute_all()
        retries = main.locator('.home-card button[aria-label^="Retry loading"]')
        expect(retries.first).to_be_visible()
        while retries.count():
            retries.first.click()
        expect(main.locator('.home-month')).to_have_count(4)
        expect(needs(page, 'Home draft rota')).to_be_visible()
        expect(line).to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize('key,target', [('rules', 'rules/policy-under-review'), ('exceptions', 'rules?exceptions=1')])
def test_needs_you_rule_change_deep_links(browser, live_server, h, key, target):
    """maintenance: Needs you › Rule change(s) / Rule exception(s) opens what waits (the server's link_target), not the bare
    Rules list; without one it still opens Rules."""
    context, page = sign_in(browser, live_server, 'approver')

    def with_item(route):
        reply = route_fetch(route)
        data = reply.json()
        data['attention'] = [*data.get('attention', []), {'key': key, 'count': 1, 'link_target': '#' + target,
            'sample': [{'name': 'Weekly limit', 'by': 'Coordinator'}] if key == 'rules' else []}]
        route.fulfill(response=reply, body=json.dumps(data))

    try:
        page.route(re.compile(r'/api/home$'), with_item)
        page.evaluate("location.hash = 'home'; location.reload()")
        title = 'Rule change' if key == 'rules' else 'Rule exception'
        page.locator(f'#main [data-need="{key}"]').get_by_role('button', name=f'Review, {title},').click()
        page.wait_for_function('t => location.hash.startsWith("#" + t.split("?")[0])', arg=target)
        assert page.evaluate('location.hash').startswith('#rules')
    finally:
        context.close()


@pytest.mark.parametrize('scheme', ['light', 'dark'])
def test_today_says_people_on_duty_never_a_ratio(browser, live_server, h, scheme):
    """D14 (B6): each cell is the people on duty, with or without a configured minimum; no "2/2" ratio or bar."""
    day = local_today().isoformat()
    w = h.workspace('Configured and unset staffing minima', day, (local_today() + timedelta(days=1)).isoformat())
    for minimum, hour in ((2, 8), (0, 13)):
        typ = h.configure('assignment_types', {'name': f'Fictional minimum {minimum}', 'starts_on': '2020-01-01',
            'definition': {'requirements': [{'minimum': minimum}]}})['record']['id']
        w = h.shift(w, start=f'{day}T{hour:02}:00:00+02:00', end=f'{day}T{hour+4:02}:00:00+02:00', typ=typ,
                    people=h.seed['people'][:2] if minimum else h.seed['people'][:1])['workspace']
    h.publish(w)
    context, page = sign_in(browser, live_server, 'coordinator', viewport=DESKTOP)
    try:
        page.emulate_media(color_scheme=scheme)
        navigate(page, 'home')
        today = page.locator('.home-today')
        expect(today.locator('.home-filled[title="2 on duty"] [aria-hidden=true]')).to_have_text('2')
        expect(today.locator('.home-filled[title="1 on duty"] [aria-hidden=true]')).to_have_text('1')
        expect(today.locator('.home-bar-mini')).to_have_count(0)
        expect(today.locator('.rp.open')).to_have_count(0)  # nobody short: no open chip
        expect(today).not_to_contain_text(re.compile(r'\d+/\d+'))
    finally:
        context.close()


def test_a_replaced_proposal_is_not_ready_on_home(browser, live_server, h):
    """R3-N: a proposal that a newer run of the same sessions replaced is not "proposal ready" on Home: its month shows
    the shared badge and its next step opens Auto-schedule on the latest run."""
    from apps.worker.main import process_one
    start, end = month_start(local_today(), 1), month_start(local_today(), 2)
    w = h.shift(h.workspace('Replaced proposal', start.isoformat(), end.isoformat()),
                start=f'{start.isoformat()}T08:00:00+02:00', end=f'{start.isoformat()}T12:00:00+02:00', people=[])['workspace']
    run = lambda: h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'generation',
        'generation_options': {'mode': 'fill_gaps'}}, revision=h.detail(w)['workspace']['revision'])['job']
    older = run()
    assert process_one(h.app.state.engine)
    assert h.get('coordinator', '/api/jobs/' + older['id'])['job']['result']['additions']
    run()  # a newer run of the same sessions, still queued
    assert h.get('coordinator', '/api/jobs/' + older['id'])['job']['currency'] == 'superseded'
    context, page = sign_in(browser, live_server, 'coordinator', viewport=DESKTOP)
    try:
        navigate(page, 'home')
        month = page.locator(f'#main .home-month[data-month="{start.isoformat()[:7]}"]')
        expect(month.locator('.badge', has_text='Replaced by a newer run')).to_be_visible()
        expect(month).not_to_contain_text('proposal ready')
        month.get_by_role('button', name=f"Review latest run for {w['name']}", exact=True).click()
        expect(page).to_have_url(re.compile(rf"edit={w['id']}&review=proposal$"))
        expect(page.locator('#auto-panel')).to_be_visible()
    finally:
        context.close()


@pytest.mark.parametrize('who', ['admin', 'owner'])
def test_self_approved_row_opens_your_own_decisions(browser, live_server, h, who):
    """The owner and administrators hold no audit role: Open lists their own self-approved decisions, not a refused page."""
    grant = {'actions': ['rule.activate'], 'starts_on': '2026-01-01', 'ends_on': '2027-01-01', 'reason': 'Only one approver this quarter'}
    if who == 'admin':
        h.command('admin', 'self_approval.grant', {**grant, 'identity_id': h.seed['identities']['admin']})
    else:
        identity(h, 'owner', ['coordinator', 'approver', 'admin'])
        h.command('admin', 'self_approval.grant', {**grant, 'identity_id': h.seed['identities']['owner']})
        rule = h.command('owner', 'policy.create', {'name': 'Own rest rule', 'owner': 'QA', 'source': 'Home self-approval test',
            'starts_on': '2020-01-01', 'definition': {'rule': {'kind': 'min_rest', 'hours': 11}}})['record']
        h.command('owner', 'policy.activate', {'reason': 'Reviewed with the clinical lead by phone'}, rule['id'], rule['revision'])
    name = h.get(who, '/api/me')['display_name']
    context, page = sign_in(browser, live_server, who, viewport=DESKTOP)
    refused = []
    page.on('response', lambda r: refused.append(r.url) if r.status == 403 else None)
    try:
        navigate(page, 'home')
        page.locator('#main .home-needs-list li[data-need=self_approved]').get_by_role('button', name='Open', exact=True).click()
        panel = page.get_by_role('region', name='Self-approved decisions')
        row = panel.locator('.audit-row')
        expect(row).to_have_count(1)
        expect(row).to_contain_text(name)
        expect(row.locator('.audit-self')).to_contain_text('Self-approved')
        assert refused == []
    finally:
        context.close()


@pytest.fixture
def delegation_test_server(request, monkeypatch, tmp_path):
    clock = tmp_path / 'clock.txt'
    change = tmp_path / 'clock-next.txt'

    def set_clock(moment):
        change.write_text(moment.isoformat(), encoding='utf-8')
        change.replace(clock)

    set_clock(clock_now())
    freeze_clock(monkeypatch, lambda: datetime.fromisoformat(clock.read_text(encoding='utf-8')))
    return request.getfixturevalue('live_server'), set_clock


def test_open_home_updates_when_a_review_delegation_starts_and_expires(browser, h, delegation_test_server):
    live_server, set_clock = delegation_test_server
    clock = m.now()
    identity(h, 'programme', ['programme_lead'])
    review = route(h, [{'key': 'programme', 'label': 'Programme review', 'role': 'programme_lead'}])
    rota = submitted(h)
    starts = clock + timedelta(minutes=2)
    expires = starts + timedelta(minutes=2)
    h.command('programme', 'review_delegation.create', {
        'route_id': review['id'], 'step_key': 'programme', 'delegate_id': h.seed['identities']['approver'],
        'starts_at': starts.isoformat(), 'expires_at': expires.isoformat(), 'reason': 'Bounded independent delegation',
    })
    assert h.detail(rota)['review_progress']['stale_inputs'] is False
    context, page = sign_in(browser, live_server, 'approver', DESKTOP)
    try:
        navigate(page, 'home')
        card = page.locator('.home-needs')
        expect(card).to_be_visible()
        expect(card.locator('[aria-busy="true"]')).to_have_count(0)
        row = card.locator('[data-need="reviews"]')
        expect(row).to_have_count(0)

        set_clock(starts)
        page.clock.fast_forward(120_050)
        expect(row).to_contain_text(rota['name'])

        set_clock(expires)
        page.clock.fast_forward(120_050)
        expect(row).to_have_count(0)
    finally:
        context.close()


def test_home_swap_has_one_action_and_each_review_button_names_its_item(browser, live_server, h):
    h.command('staff', 'request.create', {
        'person_id': h.seed['people'][0], 'start': '2026-10-07T09:00:00+02:00', 'end': '2026-10-07T12:00:00+02:00',
        'private_reason': 'Synthetic leave request',
    })
    h.command('coordinator', 'policy.create', {
        'name': 'Weekly staffing limit', 'owner': 'Test policy owner', 'source': 'Constructed fixture',
        'starts_on': '2026-01-01', 'definition': {'rule': {'kind': 'maximum_participants', 'maximum': 3}},
    })
    swap = agreed_home_swap(h)
    assert swap['status'] == 'reviewing'
    detail = h.get('admin', '/api/workspaces/' + swap['workspace_id'])
    assert detail['review_progress']['can_decide']

    context, page = sign_in(browser, live_server, 'admin', DESKTOP)
    try:
        navigate(page, 'home')
        card = page.get_by_role('region', name='Needs you', exact=True)
        swap_review = card.get_by_role('button', name=re.compile('^Review, Amendment to review, .+'))
        expect(swap_review).to_have_count(1)
        expect(swap_review).to_have_text('Review')
        expect(needs(page, 'Swap to apply')).to_have_count(0)
        expect(card.get_by_role('button', name=re.compile('^Review, Leave request, .+'))).to_have_count(1)
        expect(card.get_by_role('button', name=re.compile('^Review, Rule change, Weekly staffing limit'))).to_have_count(1)
        expect(card.get_by_role('button', name='Review', exact=True)).to_have_count(0)
        swap_review.click()
        expect(page.get_by_role('dialog', name='Approve changes', exact=True)).to_be_visible()
    finally:
        context.close()


def test_a_rota_months_ahead_is_offered_for_review_on_home(browser, live_server, h):
    """A submitted rota three months ahead waits in Needs you as Rota to review, and Review opens its review."""
    start = local_today() + timedelta(days=99)
    at = lambda hour: f'{start.isoformat()}T{hour:02}:00:00+02:00'
    w = h.workspace('Far review rota', start.isoformat(), (start + timedelta(days=7)).isoformat())
    w = h.lifecycle(h.shift(w, start=at(8), end=at(12))['workspace'], 'submit')['workspace']
    context, page = sign_in(browser, live_server, 'approver', DESKTOP)
    try:
        navigate(page, 'home')
        row = needs(page, 'Rota to review')
        expect(row).to_contain_text('Far review rota')
        row.get_by_role('button', name=re.compile('^Review')).click()
        dialog = page.get_by_role('dialog', name='Approve rota')
        expect(dialog).to_be_visible()
        dialog.get_by_role('button', name='Cancel', exact=True).click()
        expect(page).to_have_url(re.compile('edit=' + re.escape(w['id'])))
    finally:
        context.close()


@pytest.mark.parametrize('viewport', [DESKTOP, PHONE], ids=['desktop', 'phone'])
def test_my_requests_waiting_count_aligns_with_card_heading_and_all_link(browser, live_server, h, viewport):
    """S-15: the 'N waiting' count on My requests aligns vertically with the heading and All link on desktop and phone."""
    person = h.seed['people'][0]
    day = local_today() + timedelta(days=5)
    for offset in (0, 2):
        d = (day + timedelta(days=offset)).isoformat()
        h.command('staff', 'request.create', {
            'person_id': person, 'start': f'{d}T09:00:00+02:00', 'end': f'{d}T12:00:00+02:00',
            'private_reason': f'Synthetic leave request {offset}',
        })
    context, page = sign_in(browser, live_server, 'staff', viewport)
    try:
        navigate(page, 'home')
        card = page.locator('.home-requests')
        expect(card.locator('.home-waiting')).to_have_text('2 waiting')
        metrics = card.evaluate("""c => {
            const h = c.querySelector('#home-requests-title').getBoundingClientRect();
            const w = c.querySelector('.home-waiting').getBoundingClientRect();
            const a = c.querySelector('.home-links .link-button').getBoundingClientRect();
            const mid = r => r.top + r.height / 2;
            return {headMid: mid(h), waitMid: mid(w), linkMid: mid(a), waitH: w.height, linkH: a.height};
        }""")
        assert abs(metrics['waitMid'] - metrics['linkMid']) <= 2, metrics
        assert abs(metrics['waitMid'] - metrics['headMid']) <= 2, metrics
        no_horizontal_scroll(page)
    finally:
        context.close()


def test_recipient_home_swap_item_says_waiting_for_your_reply(browser, live_server, h):
    """On the recipient colleague's Home, a swap offer waiting for them says 'Waiting for your reply'
    rather than 'Waiting for <their own name>'."""
    colleague_id = h.seed['people'][1]
    identity(h, 'staff_two', ['staff'], colleague_id)
    colleague_name = next(p['display_name'] for p in h.get('admin', '/api/catalogues')['people'] if p['id'] == colleague_id)
    start = local_today() + timedelta(days=5)
    w = h.workspace('Home swap rota', start.isoformat(), (start + timedelta(days=7)).isoformat())
    w = h.shift(w, f'{start.isoformat()}T08:00:00+02:00', f'{start.isoformat()}T12:00:00+02:00', people=[h.seed['people'][0]])['workspace']
    next_day = (start + timedelta(days=1)).isoformat()
    w = h.shift(w, f'{next_day}T08:00:00+02:00', f'{next_day}T12:00:00+02:00', people=[colleague_id])['workspace']
    pub = h.publish(w)['publication_id']
    duty = h.get('staff', '/api/swaps/options')['assignments'][0]
    h.command('staff', 'swap.offer', {
        'publication_id': pub, 'assignment_id': duty['assignment_id'],
        'recipient_person_id': colleague_id, 'expires_at': (clock_now() + timedelta(days=1)).isoformat(),
        'reason': 'Home wording check',
    })

    context, page = sign_in(browser, live_server, 'staff_two', DESKTOP)
    try:
        navigate(page, 'home')
        mine = page.get_by_role('region', name='My requests')
        item = mine.locator('.home-request-list li').first
        expect(item.locator('.badge')).to_have_text('Waiting for your reply')
        expect(mine).not_to_contain_text(f'Waiting for {colleague_name}')
    finally:
        context.close()

    context, page = sign_in(browser, live_server, 'staff', DESKTOP)
    try:
        navigate(page, 'home')
        mine = page.get_by_role('region', name='My requests')
        expect(mine.locator('.home-request-list li .badge').first).to_have_text(f'Waiting for {colleague_name}')
    finally:
        context.close()


def test_home_greeting_wraps_without_truncation_on_phone(browser, live_server, h):
    """S-03 (WCAG 1.4.10): at 390 px phone width the Home greeting wraps cleanly with zero ellipsis truncation
    and zero horizontal page overflow."""
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Identity, h.seed['identities']['staff']).display_name = 'Coordinator Example'
    context, page = sign_in(browser, live_server, 'staff', viewport=PHONE, phone_notice=True)
    try:
        navigate(page, 'home')
        heading = page.locator('.topbar h1')
        expect(heading).to_have_text(re.compile(r'^Good (morning|afternoon|evening), Coordinator$'))
        metrics = heading.evaluate("""el => {
          const style = getComputedStyle(el);
          return {
            scrollWidth: el.scrollWidth,
            clientWidth: el.clientWidth,
            textOverflow: style.textOverflow,
            whiteSpace: style.whiteSpace,
          };
        }""")
        assert metrics['scrollWidth'] <= metrics['clientWidth'] + 1, metrics
        assert metrics['textOverflow'] != 'ellipsis', metrics
        assert metrics['whiteSpace'] != 'nowrap', metrics
        assert page.locator('.topbar').bounding_box()['height'] <= 64
        no_horizontal_scroll(page)
    finally:
        context.close()


def test_home_rota_strip_aligns_columns_and_wraps_without_leading_dot(browser, live_server, h):
    """Issue 2967 S6: on Approver Home at 1440 wide, a long wrapped rota status keeps all month headings and status
    bars aligned horizontally and never renders a visible leading middle dot at the start of a wrapped line."""
    start, end = month_start(local_today(), 1), month_start(local_today(), 2)
    w = h.shift(
        h.workspace('Clinical Department Extended Rota For Review', start.isoformat(), end.isoformat()),
        start=f'{start.isoformat()}T08:00:00+02:00', end=f'{start.isoformat()}T12:00:00+02:00',
        people=[h.seed['people'][0]],
    )['workspace']
    w = h.command('coordinator', 'workspace.validate', {'reason': 'Ready to submit'}, w['id'], w['revision'])['workspace']
    h.command('coordinator', 'workspace.submit', {'reason': 'Submitted for review'}, w['id'], w['revision'])
    context, page = sign_in(browser, live_server, 'approver', viewport=DESKTOP)
    try:
        navigate(page, 'home')
        months = page.locator('#main .home-month')
        expect(months).to_have_count(4)
        target = page.locator(f'#main .home-month[data-month="{start.isoformat()[:7]}"]')
        expect(target).to_contain_text('Clinical Department Extended Rota For Review')
        expect(target).to_contain_text('Waiting for approval')
        layout = months.evaluate_all("""cols => cols.map(col => {
            const head = col.querySelector('.home-month-head strong').getBoundingClientRect();
            const bar = col.querySelector('.home-bar').getBoundingClientRect();
            const state = col.querySelector('.home-month-state');
            const sr = state ? state.getBoundingClientRect() : null;
            const visibleLeadingDots = state ? [...state.querySelectorAll('.home-month-part')].filter(part => {
                const sep = part.querySelector('.home-month-sep');
                if (!sep) return false;
                const pr = part.getBoundingClientRect(), sepr = sep.getBoundingClientRect();
                // A wrapped part starting at the left edge must have its separator clipped outside state's left edge.
                return pr.left <= sr.left + 2 && sepr.right > sr.left + 1;
            }).length : 0;
            return {headTop: Math.round(head.top), barTop: Math.round(bar.top), visibleLeadingDots};
        })""")
        head_tops = [c['headTop'] for c in layout]
        bar_tops = [c['barTop'] for c in layout]
        assert max(head_tops) - min(head_tops) <= 1, layout
        assert max(bar_tops) - min(bar_tops) <= 1, layout
        assert all(c['visibleLeadingDots'] == 0 for c in layout), layout
    finally:
        context.close()


@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_phone_home_opens_rota_to_resubmit_and_overlapping_rota(browser, live_server, h, theme):
    """Phone Home exposes Open for both Rota to resubmit and Overlapping rota (never under 'more items need a
    desktop'), and tapping Open displays each target rota cleanly at 390 px without hitting the desktop gate."""
    today = local_today()
    start_resubmit = month_start(today, 1)
    at = lambda d, hour: f'{d.isoformat()}T{hour:02}:00:00+02:00'
    resubmit_rota = h.workspace('Outdated approved rota', start_resubmit.isoformat(), (start_resubmit + timedelta(days=7)).isoformat())
    resubmit_rota = h.shift(resubmit_rota, start=at(start_resubmit, 8), end=at(start_resubmit, 12))['workspace']
    resubmit_rota = h.lifecycle(resubmit_rota, 'submit')['workspace']
    resubmit_rota = h.lifecycle(resubmit_rota, 'approve', 'approver')['workspace']
    assert resubmit_rota['status'] == 'approved'
    # A mandatory rule activated after approval puts the approved rota out of date (resubmit).
    h.policy({'kind': 'max_hours', 'hours': 100, 'window': 'week'}, severity='mandatory')

    start_overlap = month_start(today, 2)
    published_rota = h.workspace('Published month rota', start_overlap.isoformat(), (start_overlap + timedelta(days=7)).isoformat())
    published_rota = h.shift(published_rota, start=at(start_overlap, 8), end=at(start_overlap, 12))['workspace']
    h.publish(published_rota)
    overlap_rota = h.workspace('Overlapping draft rota', start_overlap.isoformat(), (start_overlap + timedelta(days=7)).isoformat())
    overlap_rota = h.shift(overlap_rota, start=at(start_overlap, 8), end=at(start_overlap, 12))['workspace']
    h.lifecycle(overlap_rota, 'validate')

    attention = {item['key']: item for item in h.get('coordinator', '/api/home')['attention']}
    assert attention['resubmit']['rota_id'] == resubmit_rota['id']
    assert attention['overlap']['rota_id'] == overlap_rota['id']

    context, page = sign_in(browser, live_server, 'coordinator', viewport=PHONE, phone_notice=True)
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))

    def tap_box(btn):
        # Retried and re-resolved: a background redraw (notices, live refresh) may replace the row or bar between the
        # visibility check and the read, so bounding_box() can see a detached button once.
        for _ in range(50):
            expect(btn).to_be_visible()
            box = btn.bounding_box()
            if box is not None:
                return box
            page.wait_for_timeout(100)
        raise AssertionError(f'{btn} never settled attached')

    try:
        page.evaluate("t => localStorage.setItem('rota.prefs', JSON.stringify({forms:'all', theme:t}))", theme)
        page.reload()
        expect_loaded(page, 'home')
        expect(page.locator('html')).to_have_attribute('data-theme', theme)
        main = page.locator('#main')
        resubmit_row = main.locator('.home-needs-list li[data-need=resubmit]')
        overlap_row = main.locator('.home-needs-list li[data-need=overlap]')
        expect(resubmit_row).to_be_visible()
        expect(resubmit_row).to_contain_text('Rota to resubmit')
        expect(resubmit_row).to_contain_text('Outdated approved rota')
        expect(overlap_row).to_be_visible()
        expect(overlap_row).to_contain_text('Overlapping rota')
        expect(overlap_row).to_contain_text('Overlapping draft rota')
        elsewhere = main.locator('.home-elsewhere')
        if elsewhere.count():
            expect(elsewhere).not_to_contain_text('Rota to resubmit')
            expect(elsewhere).not_to_contain_text('Overlapping rota')
        resubmit_open = resubmit_row.get_by_role('button', name='Open', exact=True)
        overlap_open = overlap_row.get_by_role('button', name='Open', exact=True)
        for btn in (resubmit_open, overlap_open):
            box = tap_box(btn)
            assert box['width'] >= 44 and box['height'] >= 44, box
        no_horizontal_scroll(page)

        # Open Rota to resubmit on phone: loads the target rota directly with Reopen as draft.
        resubmit_open.click()
        expect_loaded(page, 'schedule')
        expect(page.locator('#main .desktop-only, #main .phone-banner')).to_have_count(0)
        expect(page).to_have_url(re.compile(rf'edit={re.escape(resubmit_rota["id"])}.*rota={re.escape(resubmit_rota["id"])}'))
        bar = page.locator('.topbar .planner-bar')
        expect(bar).to_contain_text('Outdated approved rota')
        expect(bar).to_contain_text('Needs resubmitting')
        reopen_btn = bar.get_by_role('button', name='Reopen as draft', exact=True)
        reopen_box = tap_box(reopen_btn)
        assert reopen_box['width'] >= 44 and reopen_box['height'] >= 44, reopen_box
        no_horizontal_scroll(page)
        page.reload()
        expect_loaded(page, 'schedule')
        expect(page.locator('#main .desktop-only, #main .phone-banner')).to_have_count(0)
        expect(page.locator('.topbar .planner-bar').get_by_role('button', name='Reopen as draft', exact=True)).to_be_visible()
        no_horizontal_scroll(page)

        # Return to Home and open Overlapping rota on phone: loads target draft and its overlap dialog cleanly.
        navigate(page, 'home')
        expect_loaded(page, 'home')
        main.locator('.home-needs-list li[data-need=overlap]').get_by_role('button', name='Open', exact=True).click()
        expect_loaded(page, 'schedule')
        expect(page.locator('#main .desktop-only, #main .phone-banner')).to_have_count(0)
        expect(page).to_have_url(re.compile(rf'edit={re.escape(overlap_rota["id"])}.*rota={re.escape(overlap_rota["id"])}'))
        expect(page.locator('.topbar .planner-bar')).to_contain_text('Overlapping draft rota')
        overlap_pill = page.locator('.app-footer').get_by_role('button', name=re.compile(r'overlap', re.I))
        expect(overlap_pill).to_be_visible()
        no_horizontal_scroll(page)
        overlap_pill.click()
        dialog = page.get_by_role('dialog')
        expect(dialog).to_be_visible()
        expect(dialog).to_contain_text('These days already have a published rota')
        no_horizontal_scroll(page)
        dialog.get_by_role('button', name='Cancel', exact=True).click()
        expect(dialog).to_have_count(0)
        page.reload()
        expect_loaded(page, 'schedule')
        expect(page.locator('#main .desktop-only, #main .phone-banner')).to_have_count(0)
        expect(page.locator('.topbar .planner-bar')).to_contain_text('Overlapping draft rota')
        no_horizontal_scroll(page)
        assert not errors, errors
    finally:
        context.close()


@pytest.mark.parametrize('theme', ['light', 'dark'])
def test_phone_home_short_staffing_rows_open_published_duties(browser, live_server, h, theme):
    """Coordinator Home Today short rows on a 390 px phone open a single short duty directly in its published
    session sheet (for both headcount and missing lead gaps), and open a grouped short row on that day, time and
    service with every short duty in the group marked."""
    a, b, c = h.seed['people']
    today = local_today()
    day_iso = today.isoformat()
    at = lambda hour: f'{day_iso}T{hour:02}:00:00+02:00'

    svc_names = {row['id']: row['name'] for row in h.get('coordinator', '/api/catalogues')['services']}
    group_clinic = svc_names[h.seed['services'][0]]
    single_clinic = svc_names[h.seed['services'][1]]
    typ_a = h.configure('assignment_types', {'name': 'Morning cover alpha', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1}]}})['record']['id']
    typ_b = h.configure('assignment_types', {'name': 'Morning cover beta', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1}]}})['record']['id']
    typ_single = h.configure('assignment_types', {'name': 'Single gap duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1}]}})['record']['id']
    typ_lead = h.configure('assignment_types', {'name': 'Lead gap duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1}]}})['record']['id']

    w = h.workspace('Phone today short rota', day_iso, (today + timedelta(days=1)).isoformat())
    # Two sessions in service 0 at 08:00-11:00 (grouped short row) plus one filled later session in service 0.
    w = h.shift(w, start=at(8), end=at(11), typ=typ_a, service=0, people=[a])['workspace']
    w = h.shift(w, start=at(8), end=at(11), typ=typ_b, service=0, people=[b])['workspace']
    w = h.shift(w, start=at(15), end=at(18), typ=typ_a, service=0, people=[b])['workspace']
    # One single-duty headcount gap in service 1 at 11:00-14:00.
    w = h.shift(w, start=at(11), end=at(14), typ=typ_single, service=1, people=[c])['workspace']
    # One missing team-lead gap (headcount met) in service 1 at 15:00-18:00.
    w = h.shift(w, start=at(15), end=at(18), typ=typ_lead, service=1, people=[a])['workspace']

    shifts = h.detail(w)['shifts']
    s_group_1, s_later = [s['id'] for s in sorted((s for s in shifts if s['assignment_type_id'] == typ_a), key=lambda s: s['start'])]
    s_group_2 = next(s['id'] for s in shifts if s['assignment_type_id'] == typ_b)
    s_single = next(s['id'] for s in shifts if s['assignment_type_id'] == typ_single)
    s_lead = next(s['id'] for s in shifts if s['assignment_type_id'] == typ_lead)

    h.publish(w)

    extra_coverage = [
        {'shift_id': s_group_1, 'status': 'gap', 'required': 2, 'scheduled': 1, 'available_eligible': 1, 'places_needed': 2, 'places_filled': 1, 'places_open': 1},
        {'shift_id': s_group_2, 'status': 'gap', 'required': 2, 'scheduled': 1, 'available_eligible': 1, 'places_needed': 2, 'places_filled': 1, 'places_open': 1},
        {'shift_id': s_single, 'status': 'gap', 'required': 2, 'scheduled': 1, 'available_eligible': 1, 'places_needed': 2, 'places_filled': 1, 'places_open': 1},
        {'shift_id': s_lead, 'status': 'gap', 'required': 1, 'scheduled': 1, 'available_eligible': 1, 'places_needed': 1, 'places_filled': 1, 'places_open': 0},
    ]
    extra_findings = [
        {
            'code': 'COVERAGE_GAP', 'severity': 'error', 'shift_id': s_single,
            'message': 'Minimum staffing is not met (1 of 2)', 'detail': {'required': 2, 'available': 1},
        },
        {
            'code': 'LEAD_GAP', 'severity': 'error', 'shift_id': s_lead,
            'message': 'This session needs a team lead', 'detail': {'required': 1, 'actual': 0},
        },
    ]
    open_by_shift = {s_group_1: 1, s_group_2: 1, s_single: 1, s_lead: 0}

    def with_gaps(route):
        response = route_fetch(route)
        body = response.json()
        body['coverage'] = [row for row in (body.get('coverage') or []) if row.get('shift_id') not in open_by_shift] + extra_coverage
        body['findings'] = list(body.get('findings') or []) + extra_findings
        for shift in body.get('shifts') or []:
            if shift['id'] in open_by_shift:
                shift['staffing'] = {**(shift.get('staffing') or {}), 'places_open': open_by_shift[shift['id']]}
        route.fulfill(response=response, body=json.dumps(body))

    def with_live_gaps(route):
        response = route_fetch(route)
        body = response.json()
        ev = dict(body.get('evaluation') or {})
        ev['coverage'] = [row for row in (ev.get('coverage') or []) if row.get('shift_id') not in open_by_shift] + extra_coverage
        ev['findings'] = list(ev.get('findings') or []) + extra_findings
        ev['valid'] = False
        ev['error_count'] = len(ev['findings'])
        body['evaluation'] = ev
        route.fulfill(response=response, body=json.dumps(body))

    context, page = sign_in(browser, live_server, 'coordinator', viewport=PHONE, phone_notice=True)
    try:
        page.route('**/api/schedule/sessions?**', with_gaps)
        page.route('**/api/publications/*/coverage', with_live_gaps)
        page.evaluate("t => localStorage.setItem('rota.prefs', JSON.stringify({forms:'all', theme:t}))", theme)
        page.reload()
        expect_loaded(page, 'home')
        today_card = page.locator('#main .home-today')
        expect(today_card.locator('table')).to_have_count(0)

        # 1. Single-duty headcount gap: tappable 44px row opens its published duty sheet directly.
        single_row = today_card.get_by_role('button', name=re.compile(rf'Open {re.escape(single_clinic)}, 11:00–14:00, 1 open'))
        expect(single_row).to_be_visible()
        assert single_row.bounding_box()['height'] >= 44
        no_horizontal_scroll(page)
        single_row.click()

        expect_loaded(page, 'schedule')
        expect(page.locator('#main .desktop-only, #main .phone-banner')).to_have_count(0)
        sheet = page.locator('aside.side-panel.dock-panel')
        expect(sheet).to_be_visible()
        expect(sheet.locator('h2')).to_contain_text('Single gap duty')
        expect(sheet).to_contain_text('Fewer people than the minimum')
        expect(sheet.get_by_role('button', name='Add a person', exact=True)).to_be_visible()
        no_horizontal_scroll(page)
        page.keyboard.press('Escape')
        expect(sheet).to_have_count(0)
        expect(page.locator(f'.ag-item[data-session="{s_single}"]')).to_be_focused()
        expect(page.locator(f'.ag-item[data-session="{s_single}"]')).to_contain_text('1 open')
        assert 'panel=session' not in page.evaluate('location.hash')

        # 2. Grouped short row standing for two short duties: opens day/time and service with both marked.
        navigate(page, 'home')
        expect_loaded(page, 'home')
        group_row = today_card.get_by_role('button', name=re.compile(rf'Open {re.escape(group_clinic)}, 08:00–11:00, 2 open, 2 short sessions'))
        expect(group_row).to_be_visible()
        assert group_row.bounding_box()['height'] >= 44
        group_row.click()

        expect_loaded(page, 'schedule')
        expect(page.locator('#schedule-view[data-live-checked]')).to_have_count(1)
        expect(page.locator('#main .desktop-only, #main .phone-banner')).to_have_count(0)
        bar = page.locator('.short-focus-bar')
        expect(bar).to_be_visible()
        expect(bar).to_contain_text(group_clinic)
        expect(bar).to_contain_text('08:00–11:00')
        expect(bar).to_contain_text('2 short sessions')
        show_all = bar.get_by_role('button', name='Show all', exact=True)
        expect(show_all).to_be_visible()
        assert show_all.bounding_box()['height'] >= 44
        marked = page.locator('.ag-item.cause-ring[data-short-marked="true"]')
        expect(marked).to_have_count(2)
        expect(page.locator(f'.ag-item[data-session="{s_group_1}"]')).to_have_class(re.compile(r'\bcause-ring\b'))
        expect(page.locator(f'.ag-item[data-session="{s_group_1}"]')).to_contain_text('1 open')
        expect(page.locator(f'.ag-item[data-session="{s_group_2}"]')).to_have_class(re.compile(r'\bcause-ring\b'))
        expect(page.locator(f'.ag-item[data-session="{s_group_2}"]')).to_contain_text('1 open')
        # Later filled duty in the same service stays visible (not ringed); unrelated clinics are filtered out.
        expect(page.locator(f'.ag-item[data-session="{s_later}"]')).to_have_count(1)
        expect(page.locator(f'.ag-item[data-session="{s_later}"]')).not_to_have_class(re.compile(r'\bcause-ring\b'))
        expect(page.locator(f'.ag-item[data-session="{s_single}"]')).to_have_count(0)
        no_horizontal_scroll(page)

        # Tapping a marked duty opens its sheet; closing returns focus and keeps both short duties marked.
        page.locator(f'.ag-item[data-session="{s_group_1}"]').click()
        expect(sheet).to_be_visible()
        expect(sheet.locator('h2')).to_contain_text('Morning cover alpha')
        page.keyboard.press('Escape')
        expect(sheet).to_have_count(0)
        expect(page.locator(f'.ag-item[data-session="{s_group_1}"]')).to_be_focused()
        expect(marked).to_have_count(2)

        # Show all clears the filter and marks, restoring all clinics on today's published schedule.
        show_all.click()
        expect(bar).to_have_count(0)
        expect(page.locator(f'.ag-item[data-session="{s_single}"]')).to_have_count(1)
        no_horizontal_scroll(page)

        # 3. Missing team lead gap (headcount met): tappable row opens that published duty directly.
        navigate(page, 'home')
        expect_loaded(page, 'home')
        lead_row = today_card.get_by_role('button', name=re.compile(rf'Open {re.escape(single_clinic)}, 15:00–18:00, This session needs a team lead'))
        expect(lead_row).to_be_visible()
        assert lead_row.bounding_box()['height'] >= 44
        no_horizontal_scroll(page)
        lead_row.click()

        expect_loaded(page, 'schedule')
        expect(page.locator('#main .desktop-only, #main .phone-banner')).to_have_count(0)
        expect(sheet).to_be_visible()
        expect(sheet.locator('h2')).to_contain_text('Lead gap duty')
        expect(sheet).to_contain_text('This session needs a team lead')
        expect(sheet.get_by_role('button', name='Add a person', exact=True)).to_be_visible()
        no_horizontal_scroll(page)
        page.keyboard.press('Escape')
        expect(sheet).to_have_count(0)
        expect(page.locator(f'.ag-item[data-session="{s_lead}"]')).to_be_focused()
        expect(page.locator(f'.ag-item[data-session="{s_lead}"]')).to_contain_text('Needs a team lead')
    finally:
        context.close()


@pytest.mark.parametrize('viewport,scheme', [
    (DESKTOP, 'light'),
    (DESKTOP, 'dark'),
    (PHONE, 'light'),
    (PHONE, 'dark'),
], ids=['desktop-light', 'desktop-dark', 'phone-light', 'phone-dark'])
def test_cold_submitted_rota_outside_home_months_shows_on_desktop_rota_card_and_opens_review(
    browser, live_server, h, viewport, scheme
):
    """Issue 2411: a cold submitted rota five months ahead never reads Needs resubmitting; desktop Home's Rota card
    lists submitted rotas outside its four months (excluding drafts/approved/published) with one status badge and Open."""
    start = month_start(local_today(), 5)
    at = lambda day, hour: f'{day.isoformat()}T{hour:02}:00:00+02:00'

    def make_rota(name, day):
        w = h.workspace(name, day.isoformat(), (day + timedelta(days=7)).isoformat())
        return h.shift(w, start=at(day, 8), end=at(day, 12))['workspace']

    far_submitted = h.lifecycle(make_rota('Far review rota', start), 'submit')['workspace']
    far_approved = h.lifecycle(
        h.lifecycle(make_rota('Far approved rota', start + timedelta(days=7)), 'submit')['workspace'],
        'approve', 'approver')['workspace']
    h.workspace('Far draft rota', (start + timedelta(days=14)).isoformat(), (start + timedelta(days=21)).isoformat())
    assert far_approved['status'] == 'approved'

    # Cold read after an unrelated input revision bump, before the background worker runs.
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1

    context, page = sign_in(browser, live_server, 'approver', viewport=viewport, color_scheme=scheme, phone_notice=(viewport == PHONE))
    try:
        navigate(page, 'home')
        expect_loaded(page, 'home')
        row = needs(page, 'Rota to review')
        expect(row).to_contain_text('Far review rota')
        review = row.get_by_role('button', name=re.compile('^Review'))
        expect(review).to_be_enabled()
        expect(row).not_to_contain_text('Needs resubmitting')
        no_horizontal_scroll(page)

        card = page.locator('.home-rota')
        if viewport == DESKTOP:
            expect(card.locator('.home-none')).to_have_count(0)
            expect(card.locator('.home-month')).to_have_count(4)
            outside = card.locator('.home-review-months li')
            expect(outside).to_have_count(1)
            expect(card.get_by_role('button', name='Open Far draft rota')).to_have_count(0)
            expect(card.get_by_role('button', name='Open Far approved rota')).to_have_count(0)
            expect(outside).to_contain_text(start.strftime('%B %Y'))
            expect(outside.locator('.badge')).to_have_count(1)
            expect(outside.locator('.badge.warn')).to_have_text('Waiting for approval')
            expect(outside.locator('.spinner')).to_have_count(0)
            expect(outside).not_to_contain_text('Needs resubmitting')
            outside.get_by_role('button', name='Open Far review rota', exact=True).click()
            expect(page).to_have_url(re.compile('edit=' + re.escape(far_submitted['id'])))
            navigate(page, 'home')
            expect_loaded(page, 'home')
        else:
            expect(card).to_have_count(0)

        needs(page, 'Rota to review').get_by_role('button', name=re.compile('^Review')).click()
        dialog = page.get_by_role('dialog', name='Approve rota')
        expect(dialog).to_be_visible()
        dialog.get_by_role('button', name='Cancel', exact=True).click()

        if viewport == DESKTOP:
            # A real mandatory rule change updates the outside Rota card line to Needs resubmitting.
            h.policy({'kind': 'max_hours', 'hours': 100, 'window': 'week'})
            navigate(page, 'home')
            expect_loaded(page, 'home')
            outside = page.locator('.home-rota .home-review-months li')
            expect(outside).to_have_count(1)
            expect(outside.locator('.badge')).to_have_count(1)
            expect(outside.locator('.badge.warn')).to_have_text('Needs resubmitting')
            expect(outside).not_to_contain_text('Waiting for approval')
            expect(needs(page, 'Rota to review')).to_have_count(0)
    finally:
        context.close()


def test_open_give_away_on_home_reads_as_on_requests(browser, live_server, h):
    """Issue 3245: a colleague's open give-away on Home's My requests is named as Requests names it, never '<name> and null'."""
    from .test_open_swaps import audience_ready
    colleague_id = h.seed['people'][1]
    identity(h, 'staff_two', ['staff'], colleague_id)
    start = local_today() + timedelta(days=5)
    w = h.workspace('Home open offer rota', start.isoformat(), (start + timedelta(days=7)).isoformat())
    w = h.shift(w, f'{start.isoformat()}T08:00:00+02:00', f'{start.isoformat()}T12:00:00+02:00', people=[h.seed['people'][0]])['workspace']
    next_day = (start + timedelta(days=1)).isoformat()
    w = h.shift(w, f'{next_day}T08:00:00+02:00', f'{next_day}T12:00:00+02:00', people=[colleague_id])['workspace']
    pub = h.publish(w)['publication_id']
    duty = h.get('staff', '/api/swaps/options')['assignments'][0]
    h.command('staff', 'swap.offer', {'kind': 'give', 'publication_id': pub, 'assignment_id': duty['assignment_id'],
                                      'expires_at': (clock_now() + timedelta(days=1)).isoformat(), 'reason': 'Home open offer check'})
    audience_ready(h)

    for role in ('staff_two', 'staff'):
        context, page = sign_in(browser, live_server, role, DESKTOP)
        try:
            navigate(page, 'home')
            mine = page.get_by_role('region', name='My requests')
            item = mine.locator('.home-request-list li').first
            expect(item).to_contain_text('Open give-away')
            expect(item.locator('.badge')).to_have_text('Waiting for a colleague')
            expect(mine).not_to_contain_text('null')
        finally:
            context.close()
