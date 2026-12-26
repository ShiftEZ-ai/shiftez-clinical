"""Real compiled client helper in Node (logic only): a control's accessible name holds the words it shows, in the order
shown, then what they leave out (WCAG 2.5.3 Label in Name). Fictional names only."""
import re

import pytest
from tests.test_client_codes_and_credentials import run


@pytest.mark.parametrize('shown,more,name', [
    (['Filter', '1 from the view'], '', 'Filter, 1 from the view'),
    (['Filter: Leave', 3], '2 active, 1 from the view', 'Filter: Leave, 3: 2 active, 1 from the view'),
    (['Sort', '2 active'], 'Name, ascending, then Date, descending', 'Sort, 2 active: Name, ascending, then Date, descending'),
    (['SAO'], 'short code for Staff One', 'SAO: short code for Staff One'),
    (['Ward block', '4 wk'], 'Ward block, 4 Oct – 31 Oct 2026', 'Ward block, 4 wk: 4 Oct – 31 Oct 2026'),  # not said twice
    (['Ward', '4 wk'], 'Wards A and B, 4 Oct 2026', 'Ward, 4 wk: Wards A and B, 4 Oct 2026'),  # another word, so it stays
    ([2], '2 sessions, Mon', '2 sessions, Mon'),
    (['Staff One', None, '', '—', 'Year 1'], 'open', 'Staff One, Year 1: open'),  # parts that are not drawn
    ([], 'open', 'open'),
])
def test_a_name_holds_every_visible_word_in_order_then_the_rest(client_modules, shown, more, name):
    got = run(client_modules, 'dom.js', 'm.shownName(input.shown,input.more)', {'shown': shown, 'more': more})
    assert got == name
    words = re.findall(r'\w+', ' '.join(str(part) for part in shown if part and part != '—'))
    assert re.findall(r'\w+', got)[:len(words)] == words, 'a visible word is missing or out of order'


@pytest.mark.parametrize('parts,more,whole,name', [
    (['13'], '13 Oct 2026, 1 session', None, '13 Oct 2026, 1 session'),  # its own words begin with what is shown
    (['13', '1'], '13 Oct 2026, 1 to fix', None, '13, 1: 13 Oct 2026, 1 to fix'),  # a number is never cut out of a date
    (['Sun', '27'], '27 Sep 2026', {'parts': 2, 'words': 'Sun 27 Sep 2026'}, 'Sun 27 Sep 2026'),
    (['Tue', '13', '0/1'], '13 Oct 2026, 0 of 1 places filled', {'parts': 2, 'words': 'Tue 13 Oct 2026, 0 of 1 places filled'},
     'Tue 13, 0/1: 13 Oct 2026, 0 of 1 places filled'),
    (['Wk 42', '11–17 Oct'], 'Wk 42, 11–17 Oct. Open the week', None, 'Wk 42, 11–17 Oct. Open the week'),
    (['4', ' · ', '32 h'], 'Duties: 4, Hours: 32 h', None, '4, 32 h: Duties: 4, Hours: 32 h'),
    ([], 'Continuity clinic', None, 'Continuity clinic'),
])
def test_a_control_is_named_by_what_is_written_on_it(client_modules, parts, more, whole, name):
    said = """(()=>{const text=words=>({textContent:words,childNodes:[],before(){}}),
        n={childNodes:input.parts.map(text),attrs:{},setAttribute(k,v){this.attrs[k]=v;}};
        globalThis.document??={};document.createTextNode??=words=>words;
        return m.nameByShown(n,input.more,input.whole??undefined).attrs['aria-label'];})()"""
    assert run(client_modules, 'dom.js', said, {'parts': parts, 'more': more, 'whole': whole}) == name
