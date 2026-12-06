from scripts.ui_coverage_map import join, markdown, result_checks


def test_coverage_join_keeps_role_width_tab_and_popup_separate():
    surface = {'page': 'people', 'tab': '', 'role': 'admin', 'width': 1440}
    control = {'control_role': 'button', 'name': 'Edit | details', 'region': 'Actions', 'panel': ''}
    other = {**control, 'region': 'Other actions'}
    phone = {**surface, 'width': 390}
    local = {'group': 'Details', 'name': 'History', 'region': '', 'panel': ''}
    filename = 'tests/test_browser_people_forms.py'
    node = filename + '::test_edit[desktop]'
    report = join([
        {'node': 'inventory', 'actions': [], 'visits': [], 'inventory': [
            {**surface, 'controls': [control, control, other], 'tabs': [local]},
            {**phone, 'controls': [control], 'tabs': []},
        ]},
        {'node': node, 'actions': [{**surface, **control}], 'inventory': [], 'visits': [{**surface, 'tabs': []}]},
    ], {filename: 'def test_edit(): pass', 'tests/test_browser_extra.py': ''})
    assert report['counts'] == report['pages']['people']['counts'] == {'total': 3, 'covered': 1}
    assert [c['tests'] for c in report['pages']['people']['controls']] == [[], [node], []]
    assert report['unopened_screens'] == [{**phone, 'tests': []}]
    assert report['unopened_tabs'] == [{**surface, **local, 'tests': []}]
    assert report['test_files'][filename]['journeys'] == ['J1 People']
    assert report['unmapped_test_files'] == ['tests/test_browser_extra.py']
    text = markdown(report)
    assert '## people (1/3)' in text and 'Edit &#124; details' in text and 'Not covered' in text


def test_result_checks_require_post_action_assertions_on_the_read():
    source = '''
def test_click_only(page, h):
    prior = h.get('staff', '/api/people')
    page.get_by_role('button').click()
    assert prior['people']
    h.get('staff', '/api/people')
    expect(page.get_by_role('dialog')).to_be_visible()
    with page.expect_download() as pending:
        page.get_by_text('Download').click()
    assert pending.value.suggested_filename

def test_result(page, h, db):
    page.get_by_role('button').click()
    saved = h.get('staff', '/api/people')
    assert saved['people']
    assert db.get(Person, key).active
    assert h.get('staff', '/api/publications/latest')['published']
    page.reload()
    expect(page.get_by_text('Saved')).to_be_visible()
    with page.expect_download() as pending:
        page.get_by_text('Download').click()
    contents = Path(pending.value.path()).read_bytes()
    assert contents.startswith(b'Id,Name')
'''
    checks = result_checks(source)
    assert {check['test'] for check in checks} == {'test_result'}
    assert {check['kind'] for check in checks} == {
        'API read', 'database read', 'published rota', 'reload and read', 'download contents',
    }
