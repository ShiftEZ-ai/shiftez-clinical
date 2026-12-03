"""Recorded supervisors on paper (schedule_export.ts, planner_people.ts, team_view.ts): the People image names each paired
duty's supervisor on a line of its own, whole and never cut, with Supervision teams as its switch; the Service image
continues a row taller than a page on the next pages at whole sessions, teams or trainees, never shrunk, and a staff
reader's image holds only the pairs their own schedule shows; a group image keeps the People image's line."""
import re
import zipfile
from dataclasses import replace

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from apps.api.main import create_app
from .test_browser import browser, live_server, sign_in, navigate, view_settings, close_popover, show_names, route_fetch  # noqa: F401
from .test_browser_qa_planner import settled
from .test_browser_schedule_cards import paired
from .test_browser_schedule_export import open_export

pytestmark = pytest.mark.browser
START, END = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
# One word wider than a day column: it widens its day rather than break or end in "…".
LONG_WORD = 'Fictionalsupervisingconsultantnorthumberland'
PAGER = '4471'  # a contact part: rows show it, a supervisor's line never does
# What is really cut in a duty: an ellipsis on an element that holds more than it shows.
REALLY_CUT = '''p=>[...p.querySelectorAll('.export-body .pg-chip, .export-body .pg-chip *')].filter(n=>{const s=getComputedStyle(n);
  return s.textOverflow==='ellipsis'&&s.overflowX!=='visible'&&n.scrollWidth>n.clientWidth+1;}).map(n=>n.className)'''


def names(h):
    return {p['id']: p['display_name'] for p in h.get('coordinator', '/api/catalogues')['people']}


def test_people_image_names_each_supervisor_whole_and_supervision_teams_switches_it(browser, live_server, h):
    w = paired(h)
    trainee, supervisor = h.seed['people'][:2]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Person, supervisor).display_name = LONG_WORD
        db.get(m.Person, supervisor).pager = PAGER
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900}); errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    try:
        navigate(page, f"schedule/people/2026-10-04?edit={w['id']}"); settled(page)
        show_names(page, 'full')
        panel = view_settings(page.locator('.planner-toolbar'), 'Properties')
        panel.locator('.vs-row', has_text='Person label').click()
        panel.get_by_label('Add to the name', exact=True).select_option('pager')
        expect(panel.locator('.vs-prop[data-part="pager"]')).to_have_count(1)
        close_popover(page)
        grid = page.get_by_role('grid', name='Duties by person and day')
        # On screen the chip keeps the supervisor's code beside ↳; its name and card say who in full.
        with_lead = grid.get_by_role('button', name=re.compile(r'Paired teaching clinic · .*4 Oct 2026 .* · with ' + LONG_WORD))
        expect(with_lead.locator('.pr')).to_have_text(re.compile('^↳ '))
        expect(with_lead.locator('.pr')).not_to_have_text(re.compile(LONG_WORD))
        dialog, preview = open_export(page)
        mark = preview.locator('.export-page .pg-chip .pr')
        expect(mark).to_have_count(1)
        # On paper: the supervisor's name as their own row reads it, without the label's contact parts, on a line of its own
        # under the code, whole; the row keeps the whole label (issue 2174).
        row_name = preview.locator('.export-page .pg-name strong', has_text=LONG_WORD).first.inner_text().strip()
        assert row_name.startswith(LONG_WORD) and PAGER in row_name, row_name
        expect(mark).to_have_text('↳ ' + LONG_WORD)
        expect(preview.locator(f'.export-page .pg-chip[aria-label*="{PAGER}"]')).to_have_count(0)
        assert mark.evaluate('n=>getComputedStyle(n).display') == 'block'
        assert preview.evaluate(REALLY_CUT) == []
        assert mark.evaluate('n=>n.scrollWidth<=n.clientWidth+1'), 'the name is clipped'
        # The long word widens its own day: its cell is wider than a day with no supervisor named.
        widths = preview.evaluate('''p=>{const cells=[...p.querySelectorAll('.export-page .pg-cell')];
            const w=n=>n.getBoundingClientRect().width,has=cells.filter(c=>c.querySelector('.pr'));
            return [Math.max(...has.map(w)),Math.min(...cells.filter(c=>!c.querySelector('.pr')).map(w))];}''')
        assert widths[0] > widths[1] + 1, widths
        # A trainee whose supervisor is not on the session keeps TR and no name (the key below the rows has its own TR).
        alone = preview.locator('.export-body .pg-chip.alone')
        expect(alone).to_have_count(1)
        expect(alone.locator('.pr')).to_have_count(0)
        expect(preview).to_contain_text('On the same session as their supervisor')
        dialog.get_by_role('button', name='Cancel', exact=True).click()
        expect(dialog).to_have_count(0)
        # Supervision teams off: no ↳ on screen or on paper; the duty's name still says who.
        panel = view_settings(page.locator('.planner-toolbar'), 'Properties')
        expect(panel.get_by_label('Show Supervision teams as', exact=True)).to_have_count(0)  # People has no Tree or Box
        panel.get_by_role('button', name='Hide Supervision teams', exact=True).click()
        close_popover(page)
        expect(grid.locator('.pr')).to_have_count(0)
        expect(with_lead).to_have_count(1)
        dialog, preview = open_export(page)
        expect(preview.locator('.export-page .pg-chip')).not_to_have_count(0)
        expect(preview.locator('.export-page .pr')).to_have_count(0)
        expect(preview.locator(f'.export-page .pg-chip[aria-label*="with {LONG_WORD}"]')).to_have_count(1)
        dialog.get_by_role('button', name='Cancel', exact=True).click()
        assert not errors
    finally:
        context.close()


def big_team(h, trainees=20):
    """One supervisor with a team taller than an A4 page at 200 % with wide margins: every trainee names them, in one
    session, at the contract's largest team (trainees_per_supervisor)."""
    # About 100 fixture commands in one window: the command rate limit has its own tests (test_rate_limits.py).
    h.app.state.engine.dispose()
    h.settings = replace(h.settings, rate_commands_per_minute=10_000)
    h.app, h.clients = create_app(h.settings), {}
    people = [h.configure('people', {'display_name': 'Fictional Team Supervisor'})['record']['id']]
    people += [h.configure('people', {'display_name': f'Fictional Team Trainee {i:02}'})['record']['id'] for i in range(trainees)]
    for i, person in enumerate(people):
        h.command('coordinator', 'membership.create', {'person_id': person, 'starts_on': '2020-01-01',
            'category_id': h.seed['trainee_category'] if i else h.seed['category']})
        h.command('credentialer', 'eligibility.create', {'person_id': person, 'service_id': h.seed['services'][0],
            'starts_on': '2020-01-01'})
    h.command('credentialer', 'grant.create', {'person_id': people[0], 'capability_id': h.seed['supervisor_capability'],
        'starts_on': '2020-01-01', 'evidence': 'Synthetic supervision qualification'})
    typ = h.configure('assignment_types', {'name': 'Fictional large teaching clinic', 'starts_on': '2020-01-01',
        'definition': {'supervision': {'trainee_category_ids': [h.seed['trainee_category']],
            'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': trainees}}})['record']['id']
    parts = [{'person_id': p, 'start': START, 'end': END,
              **({'participation': 'supervisor'} if i == 0 else {'participation': 'trainee', 'supervisor_person_id': people[0]})}
             for i, p in enumerate(people)]
    return h.shift(h.workspace('Fictional large team print week', '2026-10-04', '2026-10-11'), typ=typ, people=parts)['workspace']


def test_a_team_taller_than_a_page_continues_on_the_next_page_never_shrunk(browser, live_server, h):
    w = big_team(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        navigate(page, f"schedule/week/2026-10-04?edit={w['id']}"); settled(page)
        show_names(page, 'full')
        dialog, preview = open_export(page)
        dialog.get_by_label('Scale', exact=True).select_option('custom')
        zoom = dialog.get_by_label('Zoom (%)', exact=True)
        zoom.fill('200'); zoom.dispatch_event('change')
        dialog.get_by_role('radiogroup', name='Margins').get_by_role('radio', name='Wide', exact=True).click()
        pages = preview.locator('.export-page')
        # The pages drawn at the last choice (Wide margins, 20 mm), counted once the summary says the same count.
        expect(preview.locator('.export-doc')).to_have_attribute('style', re.compile(r'--pm:\s*20mm'))
        expect(pages.nth(1)).to_be_visible()
        count = pages.count()
        expect(dialog.locator('.export-summary')).to_contain_text(f'{count} pages')
        # Never shrunk to fit: every page keeps the chosen zoom.
        assert {float(b.evaluate("b=>getComputedStyle(b).zoom")) for b in preview.locator('.export-body').all()} == {2.0}
        # Every trainee once, on whole lines; the supervisor's line on each page, never alone at a page's end.
        # The rows only: the key repeated below them on every page draws a sample team box of its own.
        trainees = [t.strip() for t in preview.locator('.export-body .team-box .tm-tr .pchip-name').all_inner_texts()]
        assert sorted(trainees) == [f'Fictional Team Trainee {i:02}' for i in range(20)], trainees
        for k in range(count):
            box = pages.nth(k).locator('.export-body .team-box')
            expect(box).to_have_count(1)
            expect(box.locator('.tm-sup')).to_contain_text('Fictional Team Supervisor')
            assert box.locator('.tm-tr').count() >= 1, f'page {k + 1} ends with the supervisor alone'
            # The page holds what it draws: nothing runs off the paper.
            assert pages.nth(k).evaluate('p=>p.scrollHeight<=p.clientHeight+1'), f'page {k + 1} overflows'
        # Later pages say they continue: the row's head and the supervisor's line.
        for k in range(1, count):
            expect(pages.nth(k).locator('.wk-rowhead').first).to_contain_text('(continued)')
            expect(pages.nth(k).locator('.team-box .tm-sup .export-cont')).to_have_text(' (continued)')
        expect(pages.first.locator('.export-cont')).to_have_count(0)
        # The day keeps its column on every page.
        lefts = {round(pages.nth(k).evaluate('''p=>p.querySelector('.export-body .team-box').closest('.wk-cell').getBoundingClientRect().left
            -p.getBoundingClientRect().left''')) for k in range(count)}
        assert len(lefts) == 1, lefts
        dialog.get_by_role('button', name='Cancel', exact=True).click()
    finally:
        context.close()


def test_a_staff_readers_image_holds_only_their_own_pairs(browser, live_server, h):
    """No API change: the image draws what the reader's schedule read returns, so a staff trainee's image names their
    supervisor and never a fellow trainee on the same team."""
    mine, supervisor, fellow = h.seed['people'][:3]
    typ = h.configure('assignment_types', {'name': 'Paired image scope', 'starts_on': '2020-01-01', 'definition': {'supervision': {
        'trainee_category_ids': [h.seed['trainee_category']], 'capability_id': h.seed['supervisor_capability'],
        'trainees_per_supervisor': 2}}})['record']
    h.publish(h.shift(h.workspace(), START, END, typ=typ['id'], people=[
        {'person_id': mine, 'start': START, 'end': END, 'participation': 'trainee', 'supervisor_person_id': supervisor},
        {'person_id': fellow, 'start': START, 'end': END, 'participation': 'trainee', 'supervisor_person_id': supervisor},
        {'person_id': supervisor, 'start': START, 'end': END, 'participation': 'supervisor'}])['workspace'])
    who = names(h)
    context, page = sign_in(browser, live_server, 'staff', {'width': 1440, 'height': 900})
    try:
        navigate(page, 'schedule/week/2026-10-04')
        dialog, preview = open_export(page)
        expect(preview).to_contain_text(who[supervisor])
        expect(preview).not_to_contain_text(who[fellow])
        dialog.get_by_role('button', name='Cancel', exact=True).click()
    finally:
        context.close()


TRAINEE, SUPERVISOR = 'Fictional Trainee (test)', 'Fictional Supervisor (test)'
# Every page saved as an image, as drawn for it (pagePng's offscreen copy): per page, its duties' day, name and line.
SAVED = '''()=>{window.saved=[];new MutationObserver(ms=>{for(const m of ms)for(const n of m.addedNodes)
  if(n instanceof HTMLElement&&n.isConnected&&n.matches('.export-offscreen.export-png')&&n.querySelector('.export-doc'))
    window.saved.push([...n.querySelectorAll('.export-doc>.export-page')].map(p=>[...p.querySelectorAll('.export-body .people-grid .pg-chip')]
      .map(c=>[c.closest('.pg-cell')?.dataset.day||'',c.getAttribute('aria-label')||'',c.querySelector('.pr')?.textContent||''])));})
  .observe(document.body,{childList:true});}'''


def paired_weeks(h):
    """Published: a trainee and their named supervisor on one duty on 4 Oct and again on 11 Oct, and a People view
    whose filter is the two of them."""
    trainee, supervisor = h.seed['people'][:2]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Person, trainee).display_name = TRAINEE
        db.get(m.Person, supervisor).display_name = SUPERVISOR
    typ = h.configure('assignment_types', {'name': 'Paired group clinic', 'starts_on': '2020-01-01', 'definition': {'supervision': {
        'trainee_category_ids': [h.seed['trainee_category']], 'capability_id': h.seed['supervisor_capability'],
        'trainees_per_supervisor': 1}}})['record']['id']
    w = h.workspace('Paired group weeks', '2026-10-04', '2026-10-18')
    for day in ('04', '11'):
        s, e = f'2026-10-{day}T08:00:00+03:00', f'2026-10-{day}T12:00:00+03:00'
        w = h.shift(w, s, e, typ=typ, people=[
            {'person_id': trainee, 'start': s, 'end': e, 'participation': 'trainee', 'supervisor_person_id': supervisor},
            {'person_id': supervisor, 'start': s, 'end': e, 'participation': 'supervisor'}])['workspace']
    h.publish(w)
    h.command('coordinator', 'table_view.create', {'table_key': 'planner', 'name': 'Supervised pair', 'definition': {
        'planner': {'mode': 'person', 'range': 'week', 'week_start': 0, 'filters': {'person_ids': [trainee, supervisor]}}}})


def each_group(page):
    """Print or export of the People view as images of Each group › Supervised pair, 4–17 Oct, a page per week."""
    dialog, preview = open_export(page)
    dialog.get_by_role('radiogroup', name='Format').get_by_role('radio', name='Image (PNG)', exact=True).click()
    dialog.get_by_label('Range', exact=True).select_option('dates')
    group = dialog.get_by_role('group', name='Dates', exact=True)
    for field, day in (('First day', '2026-10-04'), ('Last day', '2026-10-17')):
        group.get_by_label(field, exact=True).fill(day)
        group.get_by_label(field, exact=True).press('Tab')
    dialog.get_by_label('Page break', exact=True).select_option('week')
    dialog.get_by_role('radiogroup', name='Images for').get_by_role('radio', name='Each group', exact=True).click()
    dialog.get_by_role('button', name=re.compile('^Add group')).click()
    page.locator('.picker').get_by_role('option', name=re.compile('^Supervised pair')).check()
    page.keyboard.press('Escape')
    expect(dialog.get_by_label('Group and page', exact=True)).to_contain_text('Supervised pair · page 1 of 2')
    return dialog, preview


def duty(preview, who):
    return preview.locator('.export-body .people-grid .person-group').filter(
        has=preview.page.locator('.pg-name', has_text=who)).locator('.pg-chip')


def test_group_images_keep_the_supervisor_line_of_the_people_image(browser, live_server, h):
    """Issue 2456: a trainee's duty on a group image keeps the People image's supervisor line (↳ and the print name), on
    every page with its own duty, in the preview and in the saved images; the key names it; Supervision teams off, no line."""
    paired_weeks(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900}); errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    try:
        navigate(page, 'schedule/people/2026-10-04?edit=none'); settled(page)
        show_names(page, 'full')
        dialog, preview = each_group(page)
        for n, day in ((1, '2026-10-04'), (2, '2026-10-11')):
            dialog.get_by_label('Group and page', exact=True).select_option(label=f'Supervised pair · page {n} of 2')
            lined = duty(preview, TRAINEE)
            expect(lined).to_have_count(1)
            expect(lined.locator('xpath=..')).to_have_attribute('data-day', day)
            expect(lined.locator('.pr')).to_have_text('↳ ' + SUPERVISOR)
            expect(lined).to_have_attribute('aria-label', re.compile(f'^{re.escape(TRAINEE)} · (.+ · )?with {re.escape(SUPERVISOR)}( · |$)'))
            expect(lined).not_to_have_attribute('aria-label', re.compile('↳'))
            # The supervisor's own duty draws no line.
            expect(duty(preview, SUPERVISOR)).to_have_count(1)
            expect(duty(preview, SUPERVISOR).locator('.pr')).to_have_count(0)
            expect(preview.locator('.export-page')).to_contain_text('On the same session as their supervisor')
        page.evaluate(SAVED)
        with page.expect_download() as download:
            dialog.get_by_role('button', name='Save images', exact=True).click()
        with zipfile.ZipFile(download.value.path()) as bundle:
            images = [n for n in bundle.namelist() if n.endswith('.png')]
        saved = page.evaluate('window.saved')
        assert len(images) == len(saved) == 2, (images, saved)
        for drawn in saved:  # each image is a page of this document
            assert len(drawn) == 2, drawn
            for chips, day in zip(drawn, ('2026-10-04', '2026-10-11')):
                assert sorted((d, line) for d, _, line in chips) == [(day, ''), (day, '↳ ' + SUPERVISOR)], chips
                label = next(a for _, a, line in chips if line)
                assert label.startswith(TRAINEE + ' · ') and f'with {SUPERVISOR}' in label and '↳' not in label, label
        expect(dialog).to_have_count(0)
        # Supervision teams off: the People image draws no line, so neither does the group image, nor its key.
        panel = view_settings(page.locator('.planner-toolbar'), 'Properties')
        panel.get_by_role('button', name='Hide Supervision teams', exact=True).click()
        close_popover(page)
        dialog, preview = each_group(page)
        expect(duty(preview, TRAINEE)).to_have_count(1)
        expect(preview.locator('.export-page .pr')).to_have_count(0)
        expect(duty(preview, TRAINEE)).not_to_have_attribute('aria-label', re.compile(' with '))
        expect(preview.locator('.export-page')).not_to_contain_text('On the same session as their supervisor')
        dialog.get_by_role('button', name='Cancel', exact=True).click()
        assert not errors
    finally:
        context.close()


def test_a_group_image_draws_no_line_when_the_reply_carries_no_pairing(browser, live_server, h):
    """The group image never works a pairing out: a sessions reply without the trainee's recorded supervisor (as a role
    that is not given it would read) draws no line, though both are on the same duty."""
    paired_weeks(h)
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})

    def unpaired(route):
        response = route_fetch(route)
        body = response.json()
        for shift in body['shifts']:
            for p in shift['participants']:
                p.pop('supervisor_person_id', None)
        route.fulfill(response=response, json=body)
    try:
        page.route('**/api/schedule/sessions?**', unpaired)
        navigate(page, 'schedule/people/2026-10-04?edit=none'); settled(page)
        show_names(page, 'full')
        # The reply is the one drawn: on screen the trainee is without their supervisor.
        expect(page.get_by_role('grid', name='Duties by person and day').get_by_role(
            'button', name=re.compile(f'^{re.escape(TRAINEE)} · .* · without their supervisor')).first).to_be_visible()
        dialog, preview = each_group(page)
        expect(duty(preview, TRAINEE)).to_have_count(1)
        expect(preview.locator('.export-page .pr')).to_have_count(0)
        expect(duty(preview, TRAINEE)).not_to_have_attribute('aria-label', re.compile(' with '))
        expect(preview.locator('.export-page')).not_to_contain_text('On the same session as their supervisor')
        dialog.get_by_role('button', name='Cancel', exact=True).click()
    finally:
        page.unroute_all(behavior='ignoreErrors')
        context.close()
