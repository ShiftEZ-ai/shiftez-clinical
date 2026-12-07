"""maintenance/maintenance (maintenance review): a page opened again answers from the replies this tab holds (api.ts keptReads). A reply carries
more than the page that read it shows (/api/catalogues holds people and settings), so ANY live change forgets every kept
reply, including one on a page that shows nothing of it (Home and a people change), and a pulse held under an open
dialog forgets when it is applied, not before (maintenance's rule). The probe asks through the app's own api.js (the same module
instance) and says whether the answer came from memory (resolved before any network turn) or from the server."""
import json
import re
from pathlib import Path

import pytest
from playwright.sync_api import expect

from .test_browser import PAGE_LOAD_MS, browser, live_server, sign_in, navigate  # noqa: F401
from .test_browser_live_scopes import RECORD_PULSES, Reads, command
from .test_browser_qa_planner import settled
from .test_browser_schedule_export import open_export
from .governance_support import identity
from apps.api import models as m
from apps.api.db import transaction

pytestmark = pytest.mark.browser

# Branding is read once at boot and by no page's refresh: only the forgetting can send it to the server again.
KEPT = '/api/branding'
FROM_MEMORY = """async path => {const api = await window.importBundle('api.js'); let done = false;
  const opened = api.keptReads(() => api.get(path).then(() => {done = true;}), () => {});
  for (let i = 0; i < 5; i++) await Promise.resolve();
  const memory = done; await opened; return memory;}"""


def home_live():
    """Home's live scopes, read from the one definition (app.ts paths.home.live), never copied here."""
    source = (Path(__file__).resolve().parents[1] / 'apps/web/src/app.ts').read_text(encoding='utf-8')
    found = re.search(r"^\s*home:\{[^\n]*?live:(\[[^\]]*\])", source, re.M)
    assert found, 'paths.home.live not found in app.ts'
    return set(json.loads(found.group(1).replace("'", '"')))


def someone_adds_a_person(planner, page, name):
    """Another tab's save in the people scope; this tab's stream announces it. Its pulse also names `catalogue`, which
    Home shows: Home must apply it, so an open dialog holds it (the held-pulse test needs exactly that)."""
    since = page.evaluate('window.livePulses.length')
    command(planner, 'catalogue.create', {'catalogue': 'people', 'value': {'display_name': name}, 'reason': 'Fictional'})
    page.wait_for_function("""since => window.livePulses.slice(since).some(p => (p.changes || []).some(c => c.scope === 'people'))""",
                           arg=since, timeout=15000)
    page.clock.run_for(400)  # the pushed pulse's burst window (app.ts queuePulse)


def home_with_a_kept_reply(browser, live_server):
    planner = sign_in(browser, live_server, 'coordinator')[1]
    context, page = sign_in(browser, live_server, 'coordinator')
    context.add_init_script(RECORD_PULSES)
    page.reload()
    expect(page.locator('#main[data-loaded-view]')).to_have_count(1, timeout=PAGE_LOAD_MS)
    navigate(page, 'home')
    page.wait_for_function('() => window.livePulses.length > 0', timeout=15000)  # the stream's starting point
    # Read on Home (outside an opening, so from the server): the reply is kept as Home read it.
    page.evaluate("async path => {await (await window.importBundle('api.js')).get(path);}", KEPT)
    assert page.evaluate(FROM_MEMORY, KEPT) is True  # kept: an opening answers from memory
    return planner, context, page


def test_a_people_change_on_home_forgets_every_kept_reply(browser, live_server, h):
    """A trainee note's pulse names only `people`, which Home does not show: Home reads nothing for it, so only the
    forgetting of every kept reply sends the probe to the server."""
    programme = h.configure('programmes', {'name': 'Fictional kept-reply programme', 'starts_on': '2026-01-01'})['record']
    trainee = h.configure('people', {'display_name': 'Fictional kept-reply trainee'})['record']['id']
    lead = h.configure('people', {'display_name': 'Fictional kept-reply lead'})['record']['id']
    identity(h, 'programme_lead', ['programme_lead'], lead)  # the harness seeds no programme lead sign-in
    for person in (lead, trainee):  # the lead leads the trainee's programme
        h.configure('programme_memberships', {'person_id': person, 'programme_id': programme['id'],
                    'starts_on': '2026-01-01', 'ends_on': '2027-11-01'}, role='coordinator')
    planner, context, page = home_with_a_kept_reply(browser, live_server)
    lead_context, lead_page = sign_in(browser, live_server, 'programme_lead')
    try:
        since = page.evaluate('window.livePulses.length')
        # Through the live server (another tab), so its stream announces it: a harness write stays in the test process.
        command(lead_page, 'trainee_note.create', {'person_id': trainee, 'body': 'Fictional progress note'})
        page.wait_for_function("""since => window.livePulses.slice(since).some(p => (p.changes || []).some(c => c.scope === 'people'))""",
                               arg=since, timeout=15000)
        scopes = {c['scope'] for p in page.evaluate('since => window.livePulses.slice(since)', since) for c in p.get('changes') or []}
        assert 'people' in scopes and not scopes & home_live(), scopes  # nothing Home shows: Home itself reads nothing
        page.clock.run_for(400)  # the pushed pulse's burst window (app.ts queuePulse)
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'home')
        assert page.evaluate(FROM_MEMORY, KEPT) is False  # asked again (conditional when it has an ETag)
        assert page.evaluate(FROM_MEMORY, KEPT) is True  # and kept again
    finally:
        lead_context.close()
        context.close()
        planner.context.close()


def test_a_held_pulse_forgets_kept_replies_when_it_is_applied(browser, live_server, h):
    planner, context, page = home_with_a_kept_reply(browser, live_server)
    try:
        page.keyboard.press('Control+k')
        menu = page.get_by_role('dialog', name='Command menu')
        expect(menu).to_be_visible()
        someone_adds_a_person(planner, page, 'Held pulse person')
        assert page.evaluate(FROM_MEMORY, KEPT) is True  # held under the open dialog: nothing forgotten yet
        page.keyboard.press('Escape')
        expect(menu).to_be_hidden()
        page.clock.run_for(11_000)  # the 10 s tick applies the held pulse
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'home')
        assert page.evaluate(FROM_MEMORY, KEPT) is False
    finally:
        context.close()
        planner.context.close()


CHECK_IN_AN_OPENING = """async ([path, id, revision]) => {const api = await window.importBundle('api.js');
  const probe = async () => {let done = false, reply;
    const asked = api.get(path).then(r => {done = true; reply = r;});
    for (let i = 0; i < 5; i++) await Promise.resolve();
    const memory = done; await asked; return {memory, workspace: JSON.stringify(reply.workspace)};};
  await api.get(path);  // read outside an opening: kept
  let before, after;
  await api.keptReads(async () => {
    before = await probe();
    await api.command('workspace.validate', {reason: 'Automatic rota check', automatic: true}, id, revision);
    after = await probe();
  }, () => {});
  return {before, after};}"""


def test_an_automatic_check_that_answers_during_an_opening_is_not_shown_from_a_kept_reply(browser, live_server, h):
    """Issue 2034: the Schedule's automatic check is not the person's save, yet it changes the rota. When it answered
    while the page opening was still running, the redraw was answered from the rota reply kept before the check, so the
    rota stayed shown as unchecked ("Needs a check") with nothing left to read it again."""
    w = h.workspace('Kept reply check')
    # Creating a small draft already stores a current check, which the automatic check reuses unchanged; erased, the
    # rota needs a check, as it did after the activation in issue 2034.
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Workspace, w['id']).validation = None
    w = h.detail(w)['workspace']
    assert w['validation_current'] is False
    context, page = sign_in(browser, live_server, 'coordinator')
    try:
        path = f"/api/workspaces/{w['id']}?view=compact"
        seen = page.evaluate(CHECK_IN_AN_OPENING, [path, w['id'], w['revision']])
        assert seen['before']['memory'] is True  # kept: an opening answers from memory
        assert seen['after']['memory'] is False  # the check's answer sends the next read to the server
        assert seen['after']['workspace'] != seen['before']['workspace']  # and it shows the checked rota
        assert json.loads(seen['before']['workspace'])['validation_current'] is False
        assert json.loads(seen['after']['workspace'])['validation_current'] is True
    finally:
        context.close()


def _command_json(page, kind, payload, target=None, revision=None):
    """Run a command through another tab on the live server and return its parsed JSON body."""
    import uuid
    reply = page.evaluate("""async ([kind, payload, key, target, revision]) => {
        const csrf = document.cookie.split('; ').find(c => c.startsWith('rota_csrf=')).split('=')[1];
        const r = await fetch('/api/commands', {method: 'POST', headers: {'Content-Type': 'application/json',
            'X-CSRF-Token': csrf, 'Idempotency-Key': key}, body: JSON.stringify({kind, payload, target_id: target, expected_revision: revision})});
        return {status: r.status, body: await r.text()};}""", [kind, payload, str(uuid.uuid4()), target, revision])
    assert reply['status'] == 200, reply
    return json.loads(reply['body'])


def test_off_page_catalogue_and_people_updates_render_real_names_after_spa_navigation(browser, live_server, h):
    """Issue 3078: User B sits on #requests (off-page for catalogue and people) after hydrating catalogues, while
    User A creates a new clinic, person and rota through live_server. Once User B's off-page pulse has flushed,
    SPA-navigating to the new rota's List view and Export preview must refresh catalogues conditionally and render
    the real clinic and person names (never "Unavailable record")."""
    planner_ctx, planner = sign_in(browser, live_server, 'admin')
    context, page = sign_in(browser, live_server, 'coordinator', {'width': 1440, 'height': 900})
    try:
        context.add_init_script(RECORD_PULSES)
        page.reload()
        expect(page.locator('#main[data-loaded-view]')).to_have_count(1, timeout=PAGE_LOAD_MS)
        # Hydrate deferred catalogues first (as after visiting Schedule), then sit on Requests (off-page for catalogue/people).
        navigate(page, 'schedule/list')
        settled(page)
        navigate(page, 'requests')
        page.wait_for_function('() => window.livePulses.length > 0', timeout=15000)
        reads = Reads(page)
        reads.seen.clear()
        since = page.evaluate('window.livePulses.length')

        clinic_name = 'Fictional off-page live clinic'
        person_name = 'Fictional off-page clinician'
        service = _command_json(planner, 'catalogue.create', {
            'catalogue': 'services', 'value': {'name': clinic_name, 'starts_on': '2020-01-01'}, 'reason': 'Fictional'
        })['record']
        person = _command_json(planner, 'catalogue.create', {
            'catalogue': 'people', 'value': {'display_name': person_name}, 'reason': 'Fictional'
        })['record']
        workspace = _command_json(planner, 'workspace.create', {
            'name': 'Fictional off-page live rota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11'
        })['workspace']
        _command_json(planner, 'shift.create', {
            'workspace_id': workspace['id'], 'assignment_type_id': h.seed['type'],
            'location_id': h.seed['locations'][0], 'service_ids': [service['id']],
            'start': '2026-10-05T08:00:00+02:00', 'end': '2026-10-05T12:00:00+02:00',
            'participants': [{'person_id': person['id'], 'start': '2026-10-05T08:00:00+02:00',
                              'end': '2026-10-05T12:00:00+02:00'}],
            'attributes': {}, 'override_reason': 'Fictional off-page live test'
        }, target=None, revision=workspace['revision'])

        # Wait for the off-page catalogue, people and workspace pulses to arrive and flush on #requests (consuming seenActivity).
        page.wait_for_function(
            """since => {const scopes = new Set(window.livePulses.slice(since).flatMap(p => (p.changes || []).map(c => c.scope)));
                return scopes.has('catalogue') && scopes.has('people') && scopes.has('workspace');}""",
            arg=since, timeout=15000)
        page.clock.run_for(500)
        expect(page.locator('#main')).to_have_attribute('data-loaded-view', 'requests')
        assert not [r for r in reads.seen if r.startswith('/api/catalogues')], reads.seen

        reads.seen.clear()
        navigate(page, f"schedule/list/2026-10-04?edit={workspace['id']}")
        settled(page)
        view = page.locator('#schedule-view')
        expect(view).to_contain_text(clinic_name)
        expect(view).to_contain_text(person_name)
        expect(view).not_to_contain_text('Unavailable record')
        # one conditional /api/catalogues refresh occurred, not repeated fetches.
        cat_reads = [r for r in reads.seen if r.startswith('/api/catalogues')]
        assert len(cat_reads) == 1 and 'known=' in cat_reads[0], cat_reads

        dialog, preview = open_export(page)
        expect(preview).to_contain_text(clinic_name)
        expect(preview).to_contain_text(person_name)
        expect(preview).not_to_contain_text('Unavailable record')
        dialog.get_by_role('button', name='Cancel', exact=True).click()
    finally:
        context.close()
        planner_ctx.close()
