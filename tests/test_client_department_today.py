"""The People list's "current member" reads today as departmentToday(): the browser's clock in the department's zone,
never the browser's own zone. The server reads its own clock in the same zone (packages/domain/fairness.py local_day,
as the people reads do), so the two give the same day for the same instant and can differ only while a request crosses
department midnight; a membership that ends on the new day reads as ended from that midnight on, in both."""
from datetime import datetime

import pytest

from packages.domain.fairness import local_day
from .test_client_autoschedule_live import FAKE_DOM, node

DEPARTMENT_ZONE = 'Etc/GMT-2'  # department midnight is 22:00 UTC
BROWSER_ZONE = 'Etc/GMT+5'  # the browser's own day turns 7 hours later
ENDS_ON = '2026-03-02'


@pytest.mark.parametrize(('instant', 'day', 'member'), [('2026-03-01T21:59:59Z', '2026-03-01', True),
                                                        ('2026-03-01T22:00:00Z', '2026-03-02', False)])
def test_current_membership_turns_at_department_midnight_as_the_server_day_does(client_modules, monkeypatch, instant,
                                                                                 day, member):
    monkeypatch.setenv('TZ', BROWSER_ZONE)
    forms = (client_modules/'forms.js').as_uri()
    result = node(client_modules, 'dom.js', FAKE_DOM + (
        f"const {{activeOn}}=await import('{forms}');const Real=Date,at=new Real('{instant}').getTime();"
        "globalThis.Date=class extends Real{constructor(...a){super(...(a.length?a:[at]));}static now(){return at;}};"
        f"m.setWeekStart(6,'{DEPARTMENT_ZONE}');const today=m.departmentToday();"
        f"console.log(JSON.stringify({{today,browser:new Date().toLocaleDateString('en-CA'),"
        f"member:activeOn({{starts_on:'2026-01-01',ends_on:'{ENDS_ON}'}},today)}}));process.exit(0);"))
    server = local_day(datetime.fromisoformat(instant.replace('Z', '+00:00')), DEPARTMENT_ZONE).isoformat()
    # The browser's own zone is on the old day either side; the department's day, and the server's, turns at 22:00 UTC.
    assert result == {'today': day, 'browser': '2026-03-01', 'member': member}
    assert server == day


@pytest.mark.parametrize(('instant', 'first', 'last'), [('2026-01-31T21:59:59Z', '2024-01-01', '2027-01-01'),
                                                        ('2026-01-31T22:00:00Z', '2024-02-01', '2027-02-01')])
def test_a_files_period_months_turn_at_department_midnight_not_utc(client_modules, monkeypatch, instant, first, last):
    """Score check offers a file's period as whole months two years back and one ahead of the department's month. The
    department reaches 1 February two hours before UTC does; reading the month off UTC's calendar kept January's window
    for those hours (and for hours after the turn of the month in a zone west of UTC)."""
    monkeypatch.setenv('TZ', BROWSER_ZONE)
    score = (client_modules/'score_check.js').as_uri()
    result = node(client_modules, 'dom.js', FAKE_DOM + (
        f"const {{periodChoices}}=await import('{score}');const Real=Date,at=new Real('{instant}').getTime();"
        "globalThis.Date=class extends Real{constructor(...a){super(...(a.length?a:[at]));}static now(){return at;}};"
        f"m.setWeekStart(6,'{DEPARTMENT_ZONE}');const c=periodChoices({{period_start:null,period_end:null}});"
        "console.log(JSON.stringify({utc:new Date().toISOString().slice(0,10),first:c[0].value.slice(0,10),"
        "last:c.at(-1).value.slice(0,10),count:c.length}));process.exit(0);"))
    server = local_day(datetime.fromisoformat(instant.replace('Z', '+00:00')), DEPARTMENT_ZONE).isoformat()
    # UTC is still on 31 January either side; the window follows the department's month, as the server's day does.
    assert result == {'utc': '2026-01-31', 'first': first, 'last': last, 'count': 37}
    assert (first, last) == (f'{int(server[:4]) - 2}{server[4:7]}-01', f'{int(server[:4]) + 1}{server[4:7]}-01')
