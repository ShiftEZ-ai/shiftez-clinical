"""A duty type's trainee cap per supervisor can be left empty in the form: it saves as no cap and opens empty again."""
import pytest
from playwright.sync_api import expect

from .test_browser import browser, live_server, navigate, save_dialog, sign_in  # noqa: F401

pytestmark = pytest.mark.browser
PHONE = {'width': 390, 'height': 844}
CAP = 'Maximum trainees per qualified supervisor'


@pytest.mark.parametrize('viewport', [None, PHONE], ids=['desktop', 'phone'])
def test_admin_clears_the_trainee_cap_and_it_reads_back_empty(browser, live_server, h, viewport):
    supervision = {'trainee_category_ids': [h.seed['trainee_category']], 'capability_id': h.seed['supervisor_capability'],
                   'trainees_per_supervisor': 2, 'require_pairing': True}
    duty = h.configure('assignment_types', {'name': 'Capped training duty', 'starts_on': '2020-01-01',
                                            'definition': {'supervision': supervision}})['record']
    context, page = sign_in(browser, live_server, 'admin', viewport)
    try:
        navigate(page, f"configuration/assignment_types?open={duty['id']}")
        dialog = page.get_by_role('dialog', name='Edit duty type', exact=True)
        cap = dialog.get_by_label(CAP, exact=True)
        expect(cap).to_have_value('2')
        cap.fill('')
        dialog.get_by_label('Change reason', exact=True).fill('Fictional browser acceptance configuration')
        save_dialog(dialog)
        saved = next(t for t in h.get('admin', '/api/catalogues')['assignment_types'] if t['id'] == duty['id'])
        assert saved['definition']['supervision']['trainees_per_supervisor'] is None, saved['definition']
        assert saved['definition']['supervision']['require_pairing'] is True
        navigate(page, f"configuration/assignment_types?open={duty['id']}")
        reopened = page.get_by_role('dialog', name='Edit duty type', exact=True)
        expect(reopened.get_by_label(CAP, exact=True)).to_have_value('')
        expect(reopened.get_by_label(CAP, exact=True)).to_have_attribute('placeholder', 'No limit')
        expect(reopened.get_by_label('Require a named supervisor for each trainee', exact=True)).to_be_checked()
    finally:
        context.close()
