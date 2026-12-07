"""System › Audit log: rows read as sentences; the reference is one Copy button, not read out on every row."""
import re
from datetime import datetime, timezone

import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from .test_browser import TEST_PASSWORD, browser, live_server, navigate, sign_in  # noqa: F401

pytestmark = pytest.mark.browser


@pytest.mark.parametrize('width,scheme', [(1440, 'light'), (390, 'dark')])
def test_audit_rows_fold_sign_ins_and_copy_their_reference(browser, live_server, h, width, scheme):
    # Three sign-ins in a row by one person fold into one row (counted as sign-ins, not devices).
    from fastapi.testclient import TestClient
    for _ in range(3):  # three browsers (signing in again in one browser ends its earlier session)
        client = TestClient(h.app, base_url=h.settings.public_origin, headers={'origin': h.settings.public_origin})
        reply = client.post('/auth/login', json={'username': 'approver', 'password': TEST_PASSWORD})
        assert reply.status_code == 200, reply.text
    context, page = sign_in(browser, live_server, 'auditor', viewport={'width': width, 'height': 900},
                            color_scheme=scheme)
    try:
        context.grant_permissions(['clipboard-read', 'clipboard-write'], origin=live_server)
        navigate(page, 'system/audit')
        row = page.locator('.audit-row').filter(has_text=re.compile(r'signed in 3 times'))
        expect(row).to_have_count(1)
        # "Signed in" only repeats the change: no reason line.
        expect(page.locator('.audit-row small').filter(has_text='Signed in')).to_have_count(0)
        # The time is plain text: not a tab stop, and no account or correlation id read out with it.
        time = row.locator('.audit-time')
        assert time.get_attribute('tabindex') is None
        expect(time).not_to_contain_text('Reference')
        copy = row.get_by_role('button', name=re.compile(r'^Copy reference for \d\d:\d\d(–\d\d:\d\d)? change, '))
        copy.click()
        expect(page.locator('.toast', has_text='Reference copied.')).to_be_visible()
        copied = page.evaluate('navigator.clipboard.readText()')
        assert copied.startswith('Account ') and ' · Reference ' in copied and copied.endswith('auth.sign_in')
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    finally:
        context.close()


def test_audit_reloads_do_not_reread_the_people_list(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'auditor')
    reads = []
    page.on('request', lambda r: reads.append(r.url) if '/api/audit?' in r.url else None)
    try:
        navigate(page, 'system/audit')
        expect(page.locator('.audit-row').first).to_be_visible()
        assert len(reads) == 1 and 'people=false' not in reads[0]
        with page.expect_response(lambda r: '/api/audit?' in r.url and 'q=approver' in r.url):
            page.get_by_label('Search history', exact=True).fill('approver')
        assert 'people=false' in reads[-1]
        # The Person filter still offers the people read on opening.
        page.get_by_role('button', name=re.compile('^Filter')).click()
        person = page.get_by_label('Person', exact=True)
        expect(person.locator('option')).not_to_have_count(1)
    finally:
        context.close()


def test_audit_feed_keeps_the_upgrade_separate_from_the_holders_actions(browser, live_server, h):
    holder_id = h.seed['identities']['coordinator']
    with transaction(h.app.state.engine, write=True) as db:
        holder_name = db.get(m.Identity, holder_id).display_name
        fields = dict(department_id=h.seed['department_id'], actor_id=holder_id, action='role.grant',
                      target_id=None, created_at=datetime(2026, 10, 4, 9, tzinfo=timezone.utc),
                      reason='Grant the installation role')
        db.add_all([
            m.AuditEvent(**fields, detail={'source': 'migration'}, correlation_id='synthetic-upgrade-grant'),
            m.AuditEvent(**fields, detail={}, correlation_id='synthetic-manual-grant'),
        ])

    context, page = sign_in(browser, live_server, 'auditor')
    try:
        navigate(page, 'system/audit')
        grants = page.locator('.audit-row').filter(has_text='Grant the installation role')
        expect(grants).to_have_count(2)
        expect(grants.locator('strong').filter(has_text='The upgrade')).to_be_visible()
        expect(grants.locator('strong').filter(has_text=holder_name)).to_be_visible()
    finally:
        context.close()


def test_audit_account_and_invitation_sentences_read_grammatically(browser, live_server, h):
    """Account invitation, acceptance, resend and revoke rows read as natural sentences without 'an account' clutter."""
    inviter_id = h.seed['identities']['admin']
    invitee_id = h.seed['identities']['staff']
    with transaction(h.app.state.engine, write=True) as db:
        inviter = db.get(m.Identity, inviter_id).display_name
        invitee = db.get(m.Identity, invitee_id).display_name
        db.add_all([
            m.AuditEvent(department_id=h.seed['department_id'], actor_id=inviter_id, action='account.invite',
                         target_id=invitee_id, created_at=datetime(2026, 10, 4, 10, 0, tzinfo=timezone.utc),
                         reason='Initial account setup', detail={'target_label': f'{invitee} · Staff'},
                         correlation_id='synthetic-audit-invite'),
            m.AuditEvent(department_id=h.seed['department_id'], actor_id=inviter_id, action='account.resend',
                         target_id=invitee_id, created_at=datetime(2026, 10, 4, 10, 1, tzinfo=timezone.utc),
                         reason='Resent setup link', detail={'target_label': invitee},
                         correlation_id='synthetic-audit-resend'),
            m.AuditEvent(department_id=h.seed['department_id'], actor_id=invitee_id, action='account.invite_accepted',
                         target_id=invitee_id, created_at=datetime(2026, 10, 4, 10, 2, tzinfo=timezone.utc),
                         reason='Invitation accepted; password set', detail={'target_label': invitee},
                         correlation_id='synthetic-audit-accepted'),
        ])

    context, page = sign_in(browser, live_server, 'auditor')
    try:
        navigate(page, 'system/audit')
        invited = page.locator('.audit-row').filter(has_text='Initial account setup')
        expect(invited).to_have_count(1)
        expect(invited.locator('.audit-text > span')).to_have_text(f'{inviter} invited “{invitee} · Staff”')
        resent = page.locator('.audit-row').filter(has_text='Resent setup link')
        expect(resent).to_have_count(1)
        expect(resent.locator('.audit-text > span')).to_have_text(f'{inviter} resent an invitation for “{invitee}”')
        accepted = page.locator('.audit-row').filter(has_text='Invitation accepted; password set')
        expect(accepted).to_have_count(1)
        expect(accepted.locator('.audit-text > span')).to_have_text(f'{invitee} accepted their invitation')
    finally:
        context.close()


def test_audit_log_copy_buttons_use_roving_focus_and_distinct_names(browser, live_server, h):
    """Audit row copy buttons share one Tab stop with arrow-key roving focus and distinct accessible names even within
    the same minute."""
    actor_id = h.seed['identities']['coordinator']
    same_minute = datetime(2026, 10, 4, 10, 15, tzinfo=timezone.utc)
    with transaction(h.app.state.engine, write=True) as db:
        db.add_all([
            m.AuditEvent(department_id=h.seed['department_id'], actor_id=actor_id, action='workspace.create',
                         target_id=None, created_at=same_minute, reason='First same-minute rota',
                         detail={}, correlation_id='corr-same-min-aaa1'),
            m.AuditEvent(department_id=h.seed['department_id'], actor_id=actor_id, action='workspace.create',
                         target_id=None, created_at=same_minute, reason='Second same-minute rota',
                         detail={}, correlation_id='corr-same-min-bbb2'),
            m.AuditEvent(department_id=h.seed['department_id'], actor_id=actor_id, action='policy.create',
                         target_id=None, created_at=same_minute, reason='Same-minute rule change',
                         detail={}, correlation_id='corr-same-min-ccc3'),
        ])
    context, page = sign_in(browser, live_server, 'auditor')
    try:
        navigate(page, 'system/audit')
        copies = page.locator('.audit-feed .audit-ref')
        expect(copies.nth(2)).to_be_visible()
        # One Tab stop across all copy buttons in the feed.
        tab_indices = copies.evaluate_all('nodes => nodes.map(n => n.tabIndex)')
        assert tab_indices.count(0) == 1 and tab_indices[0] == 0 and all(t == -1 for t in tab_indices[1:]), tab_indices
        # Distinct accessible names across every row, including identical same-minute actions.
        names = copies.evaluate_all('nodes => nodes.map(n => n.getAttribute("aria-label") || "")')
        assert len(names) == len(set(names)), names
        assert all(n.startswith('Copy reference for ') for n in names), names
        # Arrow keys move focus and roving tabindex; Tab leaves the feed in one step.
        copies.first.focus()
        expect(copies.first).to_be_focused()
        page.keyboard.press('ArrowDown')
        expect(copies.nth(1)).to_be_focused()
        expect(copies.first).to_have_js_property('tabIndex', -1)
        expect(copies.nth(1)).to_have_js_property('tabIndex', 0)
        page.keyboard.press('End')
        expect(copies.last).to_be_focused()
        page.keyboard.press('Home')
        expect(copies.first).to_be_focused()
        page.keyboard.press('Tab')
        assert page.evaluate('() => !document.activeElement?.classList.contains("audit-ref")')
    finally:
        context.close()
