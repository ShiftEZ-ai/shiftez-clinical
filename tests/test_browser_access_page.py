"""Access & approvals › People & roles: neutral role chips, one Give a role form with Undo, one access read a visit."""
import re

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from .governance_support import identity
from .test_browser import TEST_PASSWORD, browser, fonts_ready, live_server, navigate, route_fetch, sign_in  # noqa: F401
from .test_browser_accounts import users_file  # noqa: F401  (accounts on: Invite person is offered)

pytestmark = pytest.mark.browser


def staff_identity(h):
    staff_id = h.get('staff', '/api/me')['identity_id']
    return next(i for i in h.get('admin', '/api/access')['identities'] if i['id'] == staff_id)


def test_role_history_groups_sign_ins_with_the_same_name_and_shows_disabled_grants(browser, live_server, h):
    name = 'Shared sign-in label'
    enabled_name, disabled_name = 'role.history.staff', 'role.history.approver'
    enabled = identity(h, enabled_name, ['staff', 'auditor'])
    disabled = identity(h, disabled_name, ['approver'])
    pending = identity(h, 'role.history.pending', ['credentialer'])
    with transaction(h.app.state.engine, write=True) as db:
        for identity_id, username in ((enabled, enabled_name), (disabled, disabled_name)):
            sign_in_identity = db.get(m.Identity, identity_id)
            sign_in_identity.display_name = name
            sign_in_identity.disabled = identity_id == disabled
            db.add(m.Account(identity_id=identity_id, username=username,
                             email=f'{username}@example.test', accepted_at=sign_in_identity.created_at))
        # An account never accepted and with no open invitation reads as People & roles says it.
        db.get(m.Identity, pending).display_name = 'Pending sign-in label'
        db.add(m.Account(identity_id=pending, username='role.history.pending',
                         email='role.history.pending@example.test', accepted_at=None))

    context, page = sign_in(browser, live_server, 'admin', viewport={'width': 1440, 'height': 900})
    try:
        navigate(page, 'access/history')
        main = page.locator('#main')
        main.get_by_role('searchbox', name='Search access history').fill(name)
        table = main.get_by_role('table', name='Grants')
        groups = table.locator('tr.dt-group')
        expect(groups).to_have_count(2)
        enabled_group = groups.locator(f'button[data-group="{enabled}"]')
        expect(enabled_group.get_by_text(f'{name} · {enabled_name}', exact=True)).to_be_visible()
        expect(enabled_group.locator('.gt-count')).to_have_text('2')
        expect(groups.locator(f'button[data-group="{disabled}"]').get_by_text(
            f'{name} · {disabled_name}', exact=True)).to_be_visible()
        expect(table.get_by_role('columnheader', name='Person')).to_have_count(0)

        enabled_row = table.get_by_role('row').filter(has=page.get_by_role('cell', name='Staff', exact=True))
        disabled_row = table.get_by_role('row').filter(has=page.get_by_role('cell', name='Approver', exact=True))
        expect(enabled_row.locator('.badge.ok')).to_have_text('Current')
        expect(disabled_row.locator('.badge.neutral')).to_have_text('Disabled')
        expect(disabled_row.locator('.badge.ok')).to_have_count(0)
        enabled_group.click()
        expect(enabled_row).to_have_count(0)
        expect(disabled_row).to_be_visible()

        main.get_by_role('searchbox', name='Search access history').fill('Pending sign-in label')
        pending_row = table.get_by_role('row').filter(has=page.get_by_role('cell', name='Credentialer', exact=True))
        expect(pending_row.locator('.badge.neutral')).to_have_text('No active invitation')
        expect(table.get_by_text('Pending', exact=True)).to_have_count(0)
    finally:
        context.close()


@pytest.mark.parametrize('role', ['operator', 'admin'])
def test_access_people_shows_only_the_sign_in_details_the_role_reads(browser, live_server, h, role):
    target = staff_identity(h)
    context, page = sign_in(browser, live_server, role)
    try:
        navigate(page, 'access/people')
        main = page.locator('#main')
        search = main.get_by_role('searchbox', name='Search people with access', exact=True)
        expect(search).to_have_attribute('placeholder', 'Name' if role == 'operator' else 'Name or sign-in')
        search.fill(target['display_name'])
        expected_name = f"{target['display_name']} · Test account" if role == 'admin' and target.get('is_test') else target['display_name']
        expect(main.get_by_role('cell', name=expected_name, exact=True)).to_be_visible()
        for label in ('Signs in with', 'Last sign-in'):
            expect(main.get_by_role('columnheader', name=label, exact=True)).to_have_count(int(role == 'admin'))
        if role == 'operator':
            row = main.get_by_role('row').filter(has_text=target['display_name'])
            expect(row.get_by_role('cell', name='Enabled', exact=True)).to_be_visible()
            row.get_by_role('button', name=f"More actions for {target['display_name']}", exact=True).click()
            expect(page.get_by_role('menuitem', name='Give a role', exact=True)).to_be_visible()
    finally:
        context.close()


@pytest.mark.parametrize('width,scheme', [(1440, 'light'), (390, 'dark')])
def test_give_a_role_offers_only_new_roles_and_its_message_undoes_it(browser, live_server, h, width, scheme):
    target = staff_identity(h)
    context, page = sign_in(browser, live_server, 'admin', viewport={'width': width, 'height': 900}, color_scheme=scheme)
    try:
        navigate(page, 'access/people')
        main = page.locator('#main')
        # Roles are neutral chips (hues mean duty types); no tagline or permanent server banner.
        chips = main.locator('.role-chip')
        expect(chips.first).to_be_visible()
        assert all('duty-slate' in c for c in chips.evaluate_all('cs => cs.map(c => c.className)'))
        expect(main.get_by_text('Who can sign in, and what each person can do.')).to_have_count(0)
        row = page.get_by_role('row').filter(has_text=target['display_name']).first
        page.get_by_role('button', name=f"More actions for {target['display_name']}", exact=True).first.click()
        page.get_by_role('menuitem', name='Give a role', exact=True).click()
        dialog = page.get_by_role('dialog', name='Give a role to ' + target['display_name'])
        # The role they hold already (Staff) is not offered again; the form has no preamble.
        options = dialog.get_by_label('Role', exact=True).locator('option')
        expect(options.filter(has_text='Credentialer')).to_have_count(1)
        expect(options.filter(has_text=re.compile('^Staff$'))).to_have_count(0)
        expect(dialog.locator('.dialog-head p')).to_have_count(0)
        dialog.get_by_label('Role', exact=True).select_option('credentialer')
        dialog.get_by_label('Reason', exact=True).fill('Fictional credential cover')
        dialog.get_by_role('button', name='Give role', exact=True).click()
        expect(dialog).to_have_count(0)
        toast = page.locator('.toast', has_text=f"Credentialer role given to {target['display_name']}.")
        expect(toast).to_be_visible()

        def held():
            return [b['role'] for b in h.get('admin', '/api/access')['bindings']
                    if b['identity_id'] == target['id'] and not b['revoked']]
        assert 'credentialer' in held()
        toast.get_by_role('button', name='Undo', exact=True).click()
        expect(page.locator('.toast', has_text='Undone')).to_be_visible()
        expect(row.locator('.role-chip', has_text='Credentialer')).to_have_count(0)
        assert 'credentialer' not in held()
    finally:
        context.close()


def test_link_a_sign_in_to_a_person_and_its_message_undoes_it(browser, live_server, h):
    target = identity(h, 'unlinked_access_staff', ['staff'])
    name = 'Fictional unlinked_access_staff'
    _, person, _ = h.seed['people']
    unranked = h.configure('people', {'display_name': 'Synthetic unranked staff'})['record']['id']

    def linked():
        return next(i for i in h.get('admin', '/api/access')['identities'] if i['id'] == target)['person_id']
    context, page = sign_in(browser, live_server, 'admin')
    try:
        navigate(page, 'access/people')
        page.get_by_role('button', name=re.compile('^More actions for ' + name)).first.click()
        page.get_by_role('menuitem', name='Link to a person', exact=True).click()
        dialog = page.get_by_role('dialog', name='Link a person to ' + name)
        picker = dialog.get_by_label('Their staff profile', exact=True)
        expect(picker.locator(f'option[value="{person}"]')).to_have_count(1)
        expect(picker.locator(f'option[value="{unranked}"]')).to_have_count(0)
        picker.select_option(person)
        dialog.get_by_label('Reason', exact=True).fill('Fictional invitation without a staff profile')
        dialog.get_by_role('button', name='Save', exact=True).click()
        expect(dialog).to_have_count(0)
        toast = page.locator('.toast', has_text='Person linked')
        expect(toast).to_be_visible()
        assert linked() == person
        toast.get_by_role('button', name='Undo', exact=True).click()
        expect(page.locator('.toast', has_text='Undone')).to_be_visible()
        assert linked() is None
        page.get_by_role('button', name=re.compile('^More actions for ' + name)).first.click()
        expect(page.get_by_role('menuitem', name='Link to a person', exact=True)).to_be_visible()
    finally:
        context.close()


def test_existing_unranked_sign_in_link_stays_selected_until_removed(browser, live_server, h):
    person = h.configure('people', {'display_name': 'Synthetic unranked staff'})['record']['id']
    target = identity(h, 'linked_access_staff', ['staff'], person=person)
    name = 'Fictional linked_access_staff'
    context, page = sign_in(browser, live_server, 'admin')
    try:
        navigate(page, 'access/people')
        page.get_by_role('button', name=re.compile('^More actions for ' + name)).first.click()
        page.get_by_role('menuitem', name='Change linked person', exact=True).click()
        dialog = page.get_by_role('dialog', name='Change the person linked to ' + name)
        picker = dialog.get_by_label('Their staff profile', exact=True)
        expect(picker).to_have_value(person)
        expect(picker.locator(f'option[value="{person}"]')).to_be_disabled()
        picker.select_option('')
        dialog.get_by_label('Reason', exact=True).fill('Remove the fictional link')
        dialog.get_by_role('button', name='Save', exact=True).click()
        expect(dialog).to_have_count(0)
        linked = next(i for i in h.get('admin', '/api/access')['identities'] if i['id'] == target)
        assert linked['person_id'] is None
    finally:
        context.close()


def test_access_tabs_share_one_read_until_a_save(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'admin')
    reads = []
    page.on('request', lambda r: reads.append(r.url) if r.url.endswith('/api/access') and r.method == 'GET' else None)
    try:
        navigate(page, 'access/people')
        tabs = page.get_by_role('tablist', name='Access & approvals')
        main = page.locator('#main')
        expect(main).to_have_attribute('data-loaded-tab', 'people')
        for tab, key in [('Role history', 'history'), ('Review routes', 'routes'), ('People & roles', 'people'),
                         ('Role history', 'history')]:
            tabs.get_by_role('tab', name=re.compile(f'^{re.escape(tab)}')).click()
            expect(main).to_have_attribute('data-loaded-tab', key)
        expect(main.locator('tbody tr').first).to_be_visible()
        assert len(reads) == 1, reads
        # A save reads it again (the new grant shows).
        tabs.get_by_role('tab', name=re.compile('^People & roles')).click()
        expect(main).to_have_attribute('data-loaded-tab', 'people')
        target = staff_identity(h)
        page.get_by_role('button', name=f"More actions for {target['display_name']}", exact=True).first.click()
        page.get_by_role('menuitem', name='Give a role', exact=True).click()
        dialog = page.get_by_role('dialog')
        dialog.get_by_label('Role', exact=True).select_option('credentialer')
        dialog.get_by_label('Reason', exact=True).fill('Fictional cover')
        dialog.get_by_role('button', name='Give role', exact=True).click()
        expect(page.get_by_role('row').filter(has_text=target['display_name']).first.locator(
            '.role-chip', has_text='Credentialer')).to_be_visible()
        assert len(reads) == 2, reads
    finally:
        context.close()


def sign_out(page):
    """Sign out to a sign-in form for any account: a remembered account (app.ts showLogin, "Continue as") hides the
    Username field, so "Use another account" is pressed when it is offered."""
    page.get_by_role('button', name=re.compile(r'^Account menu, ')).click()
    page.get_by_role('menuitem', name='Sign out', exact=True).click()
    expect(page.get_by_role('button', name='Continue', exact=True)).to_be_visible()  # shown either way
    another = page.get_by_role('button', name='Use another account', exact=True)
    if another.count():
        another.click()
    expect(page.get_by_label('Username or email', exact=True)).to_be_visible()


def access_read(r):
    return r.url.endswith('/api/access') and r.request.method == 'GET'


def sign_in_onto_access(page, username):
    """Sign in, then open Access explicitly. Observed from before the sign-in: boot may restore the Access address
    left at sign-out and read it then, so the read is caught wherever it happens. It must be a fresh 200 read."""
    with page.expect_response(access_read) as read:
        page.get_by_label('Username or email', exact=True).fill(username)
        page.get_by_role('button', name='Continue', exact=True).click()
        page.get_by_label('Password', exact=True).fill(TEST_PASSWORD)
        page.get_by_role('button', name='Sign in', exact=True).click()
        expect(page.get_by_role('button', name=re.compile(r'^Account menu, '))).to_be_visible(timeout=20000)
        navigate(page, 'access/people')
    assert read.value.status == 200, read.value.status
    return read.value.json()


def open_access_reading(page):
    """Open Access explicitly and return the GET /api/access it makes: a fresh, authorised read (200)."""
    with page.expect_response(access_read) as read:
        navigate(page, 'access/people')
    assert read.value.status == 200, read.value.status
    return read.value.json()


def test_signing_in_again_reads_access_afresh_not_the_last_sessions(browser, live_server, h):
    """Review maintenance item 3: the Access read is the signed-in account's. After sign-out and sign-in, opening Access reads
    /api/access again and shows what changed meanwhile, never the previous session's copy."""
    target = staff_identity(h)
    context, page = sign_in(browser, live_server, 'admin')
    try:
        open_access_reading(page)
        row = page.get_by_role('row').filter(has_text=target['display_name']).first
        expect(row).to_be_visible()
        expect(row.locator('.role-chip', has_text='Credentialer')).to_have_count(0)
        # Changed while this session's copy is held (another admin elsewhere).
        h.command('admin', 'role.grant', {'identity_id': target['id'], 'role': 'credentialer', 'starts_on': '2020-01-01',
                                          'reason': 'Fictional cover from another session'})
        sign_out(page)
        sign_in_onto_access(page, 'admin')
        expect(page.get_by_role('row').filter(has_text=target['display_name']).first.locator(
            '.role-chip', has_text='Credentialer')).to_be_visible()
    finally:
        context.close()


def test_another_organisations_admin_never_sees_the_last_accounts_access(browser, live_server, h):
    """Review maintenance item 3 (security): sign out of account A, sign in as another organisation's admin (B) in the same
    tab, open Access: B's own read is made and drawn, and none of A's identities or role bindings appear."""
    with transaction(h.app.state.engine, write=True) as db:
        org = m.Organisation(name='Other hospital', timezone='Etc/GMT-2', week_start=6)
        db.add(org); db.flush()
        dept = m.Department(organisation_id=org.id, name='Elsewhere')
        db.add(dept); db.flush()
        dept_id = dept.id
    identity(h, 'other_admin', ['admin'], department=dept_id)
    a_access = h.get('admin', '/api/access')
    a_names = sorted({i['display_name'] for i in a_access['identities']})
    assert a_names and 'Fictional other_admin' not in a_names
    context, page = sign_in(browser, live_server, 'admin')
    try:
        open_access_reading(page)
        expect(page.get_by_role('row').filter(has_text=a_names[0]).first).to_be_visible()  # A's data was drawn
        sign_out(page)
        b_access = sign_in_onto_access(page, 'other_admin')
        assert {i['display_name'] for i in b_access['identities']}.isdisjoint(a_names)
        main = page.locator('#main')
        expect(main).to_have_attribute('data-loaded-tab', 'people')
        expect(page.get_by_role('row').filter(has_text='Fictional other_admin').first).to_be_visible()
        for name in a_names:
            expect(main).not_to_contain_text(name)
        for tab, key in [('Role history', 'history'), ('Review routes', 'routes')]:  # bindings and routes too
            page.get_by_role('tablist', name='Access & approvals').get_by_role('tab', name=re.compile(f'^{re.escape(tab)}')).click()
            expect(main).to_have_attribute('data-loaded-tab', key)
            for name in a_names:
                expect(main).not_to_contain_text(name)
    finally:
        context.close()


def test_access_people_phone_toolbar_tabs_and_saved_view_fit_without_clipping(users_file, browser, live_server, h):
    """Phone (390x844) Access & approvals: secondary header actions keep visible labels, all three tabs and their count
    badges fit unclipped inside the tab bar, the saved-view trigger shows 'Default view' untruncated, and nothing scrolls
    the page sideways."""
    context, page = sign_in(browser, live_server, 'admin', viewport={'width': 390, 'height': 844})
    try:
        navigate(page, 'access/people')
        main = page.locator('#main')
        expect(main).to_have_attribute('data-loaded-tab', 'people')
        actions = page.locator('.topbar .page-actions')
        expect(actions).to_have_attribute('data-fitted', '1')
        fonts_ready(page)
        page.wait_for_function('() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(() => r(true))))')

        # Secondary add action stays visibly labelled (never collapsed to a bare + icon) with 44px phone targets.
        add_btn = actions.get_by_role('button', name='Add institutional sign-in', exact=True)
        invite_btn = actions.get_by_role('button', name='Invite person', exact=True)
        for btn in (add_btn, invite_btn):
            expect(btn).to_be_visible()
            metrics = btn.evaluate("""b => {
                const r = b.getBoundingClientRect();
                const label = b.querySelector('.label') || b;
                const lr = label.getBoundingClientRect();
                return {text: (label.textContent || '').trim(), width: r.width, height: r.height, right: r.right,
                        labelWidth: lr.width, clipPath: getComputedStyle(label).clipPath, innerWidth: window.innerWidth};
            }""")
            assert metrics['text'], metrics
            assert metrics['labelWidth'] > 1 and metrics['clipPath'] == 'none', metrics
            assert metrics['height'] >= 43.5 and metrics['width'] >= 43.5, metrics
            assert metrics['right'] <= metrics['innerWidth'] + 1, metrics

        # All three tabs and the third tab's count badge fit unclipped inside the tab bar and viewport.
        tablist = page.get_by_role('tablist', name='Access & approvals')
        expect(tablist.get_by_role('tab')).to_have_count(3)
        third_badge = tablist.get_by_role('tab', name=re.compile('^Role history')).locator('.tab-count')
        expect(third_badge).to_be_visible()
        tab_metrics = tablist.evaluate("""list => {
            const lr = list.getBoundingClientRect();
            const badge = list.querySelectorAll('[role=tab]')[2].querySelector('.tab-count').getBoundingClientRect();
            return {scrollWidth: list.scrollWidth, clientWidth: list.clientWidth,
                    listRight: lr.right, badgeRight: badge.right, innerWidth: window.innerWidth};
        }""")
        assert tab_metrics['scrollWidth'] <= tab_metrics['clientWidth'] + 1, tab_metrics
        assert tab_metrics['badgeRight'] <= tab_metrics['listRight'] + 1, tab_metrics
        assert tab_metrics['badgeRight'] <= tab_metrics['innerWidth'] + 1, tab_metrics

        # Saved-view control shows 'Default view' untruncated without overflowing the toolbar.
        saved_label = main.locator('.dt-toolbar .dt-saved .dt-tool-label')
        expect(saved_label).to_have_text('Default view')
        toolbar_metrics = main.locator('.dt-toolbar').evaluate("""bar => {
            const label = bar.querySelector('.dt-saved .dt-tool-label');
            return {barScroll: bar.scrollWidth, barClient: bar.clientWidth,
                    labelScroll: label.scrollWidth, labelClient: label.clientWidth,
                    docScroll: document.documentElement.scrollWidth, innerWidth: window.innerWidth};
        }""")
        assert toolbar_metrics['labelScroll'] <= toolbar_metrics['labelClient'] + 1, toolbar_metrics
        assert toolbar_metrics['barScroll'] <= toolbar_metrics['barClient'] + 1, toolbar_metrics
        assert toolbar_metrics['docScroll'] <= toolbar_metrics['innerWidth'], toolbar_metrics
    finally:
        context.close()


def test_access_phone_tabs_show_scroll_cue_and_reveal_role_history_with_wide_counts(browser, live_server, h):
    """Issue 1395: at 390x844 (and 320x844) with 3-digit tab counts, Access & approvals never clips Role history and its
    count badge without a scroll cue: overflowing strips show fade-end, and opening Role history brings the tab and its
    badge fully inside the strip with fade-start active."""
    def wide_counts(route):
        reply = route_fetch(route)
        body = reply.json()
        base_identity = body['identities'][0]
        base_binding = body['bindings'][0]
        identities = list(body['identities']) + [
            {**base_identity, 'id': f'synth-id-{i}', 'display_name': f'Synthetic Account {i:03d}'}
            for i in range(max(0, 150 - len(body['identities'])))
        ]
        bindings = list(body['bindings']) + [
            {**base_binding, 'id': f'synth-bind-{i}'}
            for i in range(max(0, 250 - len(body['bindings'])))
        ]
        route.fulfill(response=reply, json={**body, 'identities': identities, 'bindings': bindings})

    context, page = sign_in(browser, live_server, 'admin', viewport={'width': 390, 'height': 844})
    try:
        page.route(re.compile(r'.*/api/access$'), wide_counts)
        navigate(page, 'access/people')
        main = page.locator('#main')
        expect(main).to_have_attribute('data-loaded-tab', 'people')
        tablist = page.get_by_role('tablist', name='Access & approvals')
        expect(tablist.get_by_role('tab')).to_have_count(3)
        history_tab = tablist.get_by_role('tab', name=re.compile('^Role history'))
        expect(history_tab.locator('.tab-count')).to_have_text('250')
        fonts_ready(page)

        # Synchronous predicate: wait until the strip has settled either without overflow or with its fade-end cue.
        page.wait_for_function("""() => {
            const list = document.querySelector('#main .page-tabs');
            if (!list) return false;
            const overflows = list.scrollWidth > list.clientWidth + 1;
            return overflows ? list.classList.contains('fade-end') : !list.classList.contains('fade-end');
        }""")
        start_state = tablist.evaluate("""list => {
            const lr = list.getBoundingClientRect();
            const tab = list.querySelectorAll('[role=tab]')[2];
            const badge = tab.querySelector('.tab-count').getBoundingClientRect();
            const cs = getComputedStyle(list);
            return {
                scrollWidth: list.scrollWidth, clientWidth: list.clientWidth, scrollLeft: list.scrollLeft,
                listLeft: lr.left, listRight: lr.right, badgeRight: badge.right, innerWidth: window.innerWidth,
                fadeStart: list.classList.contains('fade-start'), fadeEnd: list.classList.contains('fade-end'),
                maskImage: cs.maskImage || cs.webkitMaskImage || 'none',
                docScroll: document.documentElement.scrollWidth,
            };
        }""")
        assert start_state['docScroll'] <= start_state['innerWidth'] + 1, start_state
        if start_state['scrollWidth'] > start_state['clientWidth'] + 1:
            assert start_state['fadeEnd'] and not start_state['fadeStart'], start_state
            assert start_state['maskImage'] != 'none', start_state
        else:
            assert start_state['badgeRight'] <= start_state['listRight'] + 1, start_state
            assert start_state['badgeRight'] <= start_state['innerWidth'] + 1, start_state

        # Selecting Role history brings the whole tab and its count badge cleanly inside the strip and viewport.
        navigate(page, 'access/history')
        expect(main).to_have_attribute('data-loaded-tab', 'history')
        expect(tablist.get_by_role('tab', name=re.compile('^Role history'))).to_have_attribute('aria-selected', 'true')
        page.wait_for_function("""() => {
            const list = document.querySelector('#main .page-tabs');
            const tab = document.querySelector('#page-tab-history');
            const badge = tab?.querySelector('.tab-count');
            if (!list || !tab || !badge) return false;
            const lr = list.getBoundingClientRect(), tr = tab.getBoundingClientRect(), br = badge.getBoundingClientRect();
            return tr.left >= lr.left - 1 && br.right <= lr.right + 1 && br.right <= window.innerWidth + 1;
        }""")
        history_state = tablist.evaluate("""list => {
            const lr = list.getBoundingClientRect();
            const tab = document.querySelector('#page-tab-history');
            const tr = tab.getBoundingClientRect();
            const br = tab.querySelector('.tab-count').getBoundingClientRect();
            return {
                scrollWidth: list.scrollWidth, clientWidth: list.clientWidth, scrollLeft: list.scrollLeft,
                listLeft: lr.left, listRight: lr.right, tabLeft: tr.left, badgeRight: br.right,
                innerWidth: window.innerWidth,
                fadeStart: list.classList.contains('fade-start'), fadeEnd: list.classList.contains('fade-end'),
            };
        }""")
        assert history_state['tabLeft'] >= history_state['listLeft'] - 1, history_state
        assert history_state['badgeRight'] <= history_state['listRight'] + 1, history_state
        assert history_state['badgeRight'] <= history_state['innerWidth'] + 1, history_state
        if history_state['scrollWidth'] > history_state['clientWidth'] + 1:
            assert history_state['fadeStart'] and not history_state['fadeEnd'], history_state

        # Narrow to 320px to guarantee horizontal overflow and verify both edge fade cues and active-tab reveal.
        page.set_viewport_size({'width': 320, 'height': 844})
        navigate(page, 'access/people')
        expect(main).to_have_attribute('data-loaded-tab', 'people')
        expect(tablist).to_have_class(re.compile(r'\bfade-end\b'))
        navigate(page, 'access/history')
        expect(main).to_have_attribute('data-loaded-tab', 'history')
        expect(tablist).to_have_class(re.compile(r'\bfade-start\b'))
        expect(tablist).not_to_have_class(re.compile(r'\bfade-end\b'))
    finally:
        context.close()


def test_review_routes_urgent_card_matches_full_width_at_desktop(browser, live_server, h):
    """Desktop (1440x1000) Review routes: the Urgent approval card aligns to the same width and right edge as the
    full-width cards above and below it."""
    context, page = sign_in(browser, live_server, 'admin', viewport={'width': 1440, 'height': 1000})
    try:
        navigate(page, 'access/routes')
        main = page.locator('#main')
        expect(main).to_have_attribute('data-loaded-tab', 'routes')
        above = main.locator('.route-default, .route-card').first
        urgent = main.locator('.urgent-route-state')
        below = main.locator('.panel:has([data-table="self-approval"])')
        expect(above).to_be_visible()
        expect(urgent).to_be_visible()
        expect(below).to_be_visible()
        fonts_ready(page)

        a_box = above.bounding_box()
        u_box = urgent.bounding_box()
        b_box = below.bounding_box()
        assert a_box and u_box and b_box
        assert abs(u_box['width'] - a_box['width']) <= 2, (u_box, a_box)
        assert abs((u_box['x'] + u_box['width']) - (a_box['x'] + a_box['width'])) <= 2, (u_box, a_box)
        assert abs((u_box['x'] + u_box['width']) - (b_box['x'] + b_box['width'])) <= 2, (u_box, b_box)
    finally:
        context.close()
