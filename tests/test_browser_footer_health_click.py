"""maintenance hardening: the footer's rota health pill ("N must fix") opens its Rota health popover with a real pointer, at
the pill's centre, after a live redraw of the footer, when the footer redraws between pointer-down and pointer-up, and
after a reload. Footer controls act through one delegated handler (dom.ts footerAct). Real findings: two-place sessions
with one person. (A live update waits while a popover is open, readerBusy, so it never redraws under an open one.)"""
import re
import uuid

import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, sign_in, navigate, open_rota  # noqa: F401
from .test_browser_fix_list_panel import DESKTOP, real_gaps
from .test_browser import FIX_PILL, fix_pill

pytestmark = pytest.mark.browser

PILL = FIX_PILL + '.err'
# The pill on screen now is not the one marked before (the footer was drawn again).
REDRAWN = f"()=>{{const p=document.querySelector('{PILL}');return !!p&&!p.__before;}}"


def mark_pill(page):
    fix_pill(page, 'err').evaluate('n=>{n.__before=true;}')


def centre(page):
    box = fix_pill(page, 'err').bounding_box()
    return box['x'] + box['width'] / 2, box['y'] + box['height'] / 2


def rota_health(page):
    return page.get_by_role('dialog', name='Rota health')


def live_change(page, h, w):
    """A save from another tab, through the live server: its stream announces it and the open schedule redraws."""
    rev = h.detail(w)['workspace']['revision']
    payload = {'workspace_id': w['id'], 'assignment_type_id': h.seed['type'], 'location_id': h.seed['locations'][0],
               'service_ids': [h.seed['services'][0]], 'start': '2026-10-07T08:00:00+02:00', 'end': '2026-10-07T12:00:00+02:00',
               'participants': [], 'attributes': {}, 'override_reason': 'Footer redraw test'}
    reply = page.evaluate("""async ([payload, key, revision]) => {
        const csrf = document.cookie.split('; ').find(c => c.startsWith('rota_csrf=')).split('=')[1];
        const r = await fetch('/api/commands', {method: 'POST', headers: {'Content-Type': 'application/json',
            'X-CSRF-Token': csrf, 'Idempotency-Key': key}, body: JSON.stringify({kind: 'shift.create', payload, target_id: null, expected_revision: revision})});
        return {status: r.status, body: await r.text()};}""", [payload, str(uuid.uuid4()), rev])
    assert reply['status'] == 200, reply


def test_the_health_pill_opens_with_a_real_pointer_after_a_live_redraw_and_a_reload(browser, live_server, h):
    from .test_browser_team_box import open_view
    w, gaps, gap = real_gaps(h, 'footer click')
    context, page = sign_in(browser, live_server, 'coordinator', viewport=DESKTOP)
    try:
        open_view(page, w, 'Week')
        expect(fix_pill(page, 'err')).to_be_visible()
        # After a live redraw: the new pill opens at its centre with a real pointer.
        mark_pill(page)
        live_change(page, h, w)
        page.wait_for_function(REDRAWN, timeout=20000)
        page.mouse.click(*centre(page))
        expect(rota_health(page)).to_be_visible()
        expect(fix_pill(page, 'err')).to_have_attribute('aria-expanded', 'true')
        page.keyboard.press('Escape')
        expect(rota_health(page)).to_have_count(0)
        # After a reload: the same.
        page.reload()
        expect(fix_pill(page, 'err')).to_be_visible()
        page.mouse.click(*centre(page))
        expect(rota_health(page)).to_be_visible()
        expect(rota_health(page).get_by_role('button', name=re.compile(r'^Open all in Fix list \(\d+\)$'))).to_be_visible()
        # Opened right after a load, it settles above its pill, never over it (maintenance probe: once seen at top 792 of 900).
        page.wait_for_function(f"""()=>{{const p=document.querySelector('{PILL}'),d=document.querySelector('.popover.fix-pop');
          return !!p&&!!d&&d.getBoundingClientRect().bottom<=p.getBoundingClientRect().top+1;}}""", timeout=5000)
    finally:
        context.close()


def test_a_press_the_footer_redraws_under_still_opens_the_pill(browser, live_server, h):
    """The press begins on a pill a live update replaces before the button is released: the pill drawn again under the
    pointer is the one pressed, so the popover opens (once: no second, toggling press)."""
    from .test_browser_team_box import open_view
    w, gaps, gap = real_gaps(h, 'footer press redraw')
    context, page = sign_in(browser, live_server, 'coordinator', viewport=DESKTOP)
    try:
        open_view(page, w, 'Week')
        expect(fix_pill(page, 'err')).to_be_visible()
        mark_pill(page)
        x, y = centre(page)
        page.mouse.move(x, y)
        page.mouse.down()
        live_change(page, h, w)
        page.wait_for_function(REDRAWN, timeout=20000)
        page.mouse.move(*centre(page))
        page.mouse.up()
        expect(rota_health(page)).to_be_visible()
        expect(page.locator('.popover')).to_have_count(1)
    finally:
        context.close()


def test_a_press_the_top_bar_redraws_under_still_opens_auto_schedule(browser, live_server, h):
    """Issue 1800: the press begins on Auto-schedule and a live update draws the top bar again before the button is
    released. The button drawn again under the pointer is the one pressed, so the panel opens and stays open."""
    from .test_browser_team_box import open_view
    w, gaps, gap = real_gaps(h, 'top bar press redraw')
    context, page = sign_in(browser, live_server, 'coordinator', viewport=DESKTOP)
    try:
        open_view(page, w, 'Week')
        auto = page.get_by_role('button', name='Auto-schedule', exact=True)
        expect(auto).to_have_attribute('aria-expanded', 'false')
        auto.evaluate('n=>{n.__before=true;}')

        def middle():
            box = auto.bounding_box()
            return box['x'] + box['width'] / 2, box['y'] + box['height'] / 2
        page.mouse.move(*middle())
        page.mouse.down()
        live_change(page, h, w)
        page.wait_for_function("()=>{const b=document.querySelector('.auto-button');return !!b&&!b.__before;}", timeout=20000)
        page.mouse.move(*middle())
        page.mouse.up()
        expect(page.locator('#auto-panel')).to_be_visible()
        expect(auto).to_have_attribute('aria-expanded', 'true')
    finally:
        context.close()


def test_the_health_popover_lists_the_current_check_after_a_must_fix_is_fixed_and_checked_again(browser, live_server, h):
    """Issue 2429: the page held the Fix list of a check with must-fix causes; the clinic was then authorised and a clean
    check stored, so the page's own check came back with an empty change against that clean check. The could-improve
    popover lists that check's causes (no must fix, the could-improve one), as the footer counts them, also after a reload."""
    person = h.seed['people'][0]
    h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, severity='advisory')
    clinic = h.configure('services', {'name': 'Recheck clinic', 'starts_on': '2020-01-01'})['record']
    duty = h.configure('assignment_types', {'name': 'Recheck duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1}]}})['record']
    w = h.workspace('Recheck popover')
    for day in (4, 5):
        start, end = f'2026-10-{day:02}T08:00:00+03:00', f'2026-10-{day:02}T12:00:00+03:00'
        w = h.command('coordinator', 'shift.create', {'workspace_id': w['id'], 'assignment_type_id': duty['id'],
            'location_id': h.seed['locations'][0], 'service_ids': [clinic['id']], 'start': start, 'end': end,
            'participants': [{'person_id': person, 'start': start, 'end': end}],
            'override_reason': 'Clinic authorisation follows'}, revision=w['revision'])['workspace']
    h.lifecycle(h.detail(w)['workspace'], 'validate')
    fix_path = f"/api/workspaces/{w['id']}/fix-list"
    before = h.get('coordinator', fix_path)
    old = [c['sentence'] for c in before['causes'] if c['level'] == 'must']
    assert old, before['summary']
    context, page = sign_in(browser, live_server, 'coordinator', viewport=DESKTOP)
    try:
        open_rota(page, w['id'])
        fix_pill(page, 'err').click()
        expect(rota_health(page)).to_contain_text(old[0])
        page.keyboard.press('Escape')
        expect(rota_health(page)).to_have_count(0)
        # The clinic is authorised and a clean check stored before the page checks again.
        h.command('credentialer', 'eligibility.create', {'person_id': person, 'service_id': clinic['id'], 'starts_on': '2026-10-01'})
        h.lifecycle(h.detail(w)['workspace'], 'validate')
        page.evaluate("""async ({id, revision}) => {
            const app = document.querySelector('script[type=module][src$="/app.js"]').src;
            const {command} = await import(new URL('api.js', app));
            await command('workspace.validate', {reason: 'Routine rota check'}, id, revision);
        }""", {'id': w['id'], 'revision': h.detail(w)['workspace']['revision']})
        after = h.get('coordinator', fix_path)
        could = [c['sentence'] for c in after['causes'] if c['level'] == 'could']
        assert after['summary']['must'] == 0 and could, after['summary']
        for reload in (False, True):
            if reload:
                page.reload()
            else:
                navigate(page, 'home')
                open_rota(page, w['id'])
            expect(fix_pill(page, 'err')).to_have_count(0)
            pill = fix_pill(page, 'could')
            expect(pill).to_contain_text(f"{len(could)} could improve")
            pill.click()
            popover = rota_health(page)
            expect(popover).to_contain_text(could[0])
            expect(popover).not_to_contain_text(re.compile(r'\d+ must fix'))
            for sentence in old:
                expect(popover).not_to_contain_text(sentence)
            expect(popover.get_by_role('button', name=f"Open all in Fix list ({len(after['causes'])})")).to_be_visible()
            page.keyboard.press('Escape')
    finally:
        context.close()
