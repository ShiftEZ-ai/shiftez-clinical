"""What's new in a real browser: the Developer writes notes and moves a rollout, an administrator uses the feature,
everyone reads the notes. RELEASES_SHOTS=<folder> keeps a picture of each state for review."""
import os
from pathlib import Path

import pytest
from playwright.sync_api import expect

from apps.api.version import __version__
from .conftest import grant_branding_editor
from .test_browser import browser, live_server, navigate, pick, save_dialog, sign_in  # noqa: F401

pytestmark = pytest.mark.browser


def shot(page, name):
    if folder := os.getenv('RELEASES_SHOTS'):
        Path(folder).mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(Path(folder) / f'{name}.png'), full_page=True)


def test_notes_are_written_published_and_read(browser, live_server, h):
    context, page = sign_in(browser, live_server, 'operator', viewport={'width': 1440, 'height': 900})
    navigate(page, 'releases')
    page.get_by_role('button', name='Write notes', exact=True).click()
    dialog = page.get_by_role('dialog', name='Write release notes')
    expect(dialog.get_by_label('Version', exact=True)).to_have_value(__version__)
    dialog.get_by_label('Title', exact=True).fill('Synthetic winter release')
    dialog.get_by_label('Summary (optional)').fill('Shared views and faster checks.')
    dialog.get_by_label('New: one change per line').fill('Shared views\nRelease notes in the app')
    dialog.get_by_label('Fixed: one change per line').fill('A night over the clock change')
    shot(page, 'write-notes')
    save_dialog(dialog, 'Save')
    card = page.locator(f'.rel-note[data-version="{__version__}"]')
    expect(card.get_by_text('Draft', exact=True)).to_be_visible()

    card.get_by_role('button', name=f'Edit the notes for {__version__}').click()
    dialog = page.get_by_role('dialog', name=f'Notes for {__version__}')
    dialog.get_by_label('Published', exact=True).check()
    save_dialog(dialog, 'Save')
    expect(card.get_by_text('Draft', exact=True)).to_have_count(0)
    context.close()

    context, page = sign_in(browser, live_server, 'staff', viewport={'width': 390, 'height': 844})
    navigate(page, 'releases')
    expect(page.locator('.rel-note li')).to_have_count(3)
    expect(page.get_by_text('This version', exact=True)).to_be_visible()
    expect(page.get_by_role('button', name='Write notes')).to_have_count(0)
    expect(page.get_by_role('heading', name='Optional features')).to_have_count(0)
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    shot(page, 'staff-phone')
    context.close()


def test_a_rollout_offers_the_feature_and_the_organisation_turns_it_off(browser, live_server, h):
    grant_branding_editor(h)
    organisation = h.get('admin', '/api/me')['organisation']['name']
    context, page = sign_in(browser, live_server, 'operator', viewport={'width': 1440, 'height': 900})
    navigate(page, 'releases')
    page.get_by_role('button', name='Add feature', exact=True).click()
    dialog = page.get_by_role('dialog', name='Add a feature')
    dialog.get_by_label('Key in the code').fill('shared_views')
    dialog.get_by_label('Name', exact=True).fill('Shared views')
    dialog.get_by_label('Description (optional)').fill('One set of views for the whole department.')
    expect(dialog.get_by_label('Share of all organisations (%)')).to_be_hidden()
    dialog.locator('select[name="Who gets it"]').select_option('gradual', force=True)
    pick(dialog, 'Always include', [organisation])
    shot(page, 'rollout')
    save_dialog(dialog, 'Save')
    row = page.locator('.rel-row[data-feature=shared_views]')
    expect(row).to_contain_text('1 of 1 organisation')
    shot(page, 'operator')

    # Undo brings back what an edit replaced, and takes back a new rollout.
    row.get_by_role('button', name='Change the rollout of Shared views').click()
    dialog = page.get_by_role('dialog', name='Rollout of Shared views')
    expect(dialog.get_by_text('loses it until')).to_be_hidden()
    dialog.locator('select[name="Who gets it"]').select_option('off', force=True)
    save_dialog(dialog, 'Save')
    expect(row).to_contain_text('0 of 1 organisation')
    page.locator('.toast', has_text='Shared views reaches 0').get_by_role('button', name='Undo', exact=True).click()
    expect(row).to_contain_text('1 of 1 organisation')
    page.get_by_role('button', name='Add feature', exact=True).click()
    dialog = page.get_by_role('dialog', name='Add a feature')
    expect(dialog.get_by_text('loses it until')).to_be_visible()
    dialog.get_by_label('Key in the code').fill('second_feature')
    dialog.get_by_label('Name', exact=True).fill('Second feature')
    shot(page, 'takes-over')
    save_dialog(dialog, 'Save')
    second = page.locator('.rel-row[data-feature=second_feature]')
    expect(second).to_be_visible()
    page.locator('.toast', has_text='Second feature').get_by_role('button', name='Undo', exact=True).click()
    expect(second).to_have_count(0)
    expect(row).to_be_visible()
    context.close()

    context, page = sign_in(browser, live_server, 'admin', viewport={'width': 1440, 'height': 900})
    navigate(page, 'releases')
    expect(page.get_by_role('heading', name='Feature rollouts')).to_have_count(0)
    page.get_by_role('button', name='Turn off Shared views').click()
    expect(page.get_by_role('button', name='Turn on Shared views')).to_be_visible()
    assert h.get('admin', '/api/me')['features'] == []
    shot(page, 'admin')
    page.locator('.sidebar button[aria-haspopup]').last.click()
    expect(page.get_by_role('menuitem', name='What’s new')).to_be_visible()
    context.close()
