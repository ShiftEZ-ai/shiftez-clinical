"""Layout guard for the other roles (tests/test_browser_overflow.py has the checks and the planners)."""
import json

import pytest

from .test_browser import browser, live_server, new_context  # noqa: F401
from .test_browser_overflow import GUARD, sweep
from .test_home import big_department

pytestmark = pytest.mark.browser


def test_week_grid_overflow_reports_geometry_and_route_state(browser):
    context = new_context(browser)
    try:
        page = context.new_page()
        page.set_content("""
          <style>
            .wk { animation: enter 1s paused }
            @keyframes enter { from { transform: translateY(4px) } }
            .wk-scroller { width: 120px; overflow: auto }
            .wk-grid { display: grid; width: 200px; grid-template-columns: 200px }
            .wk-grid::after { content: ''; width: 205px; height: 20px }
          </style>
          <main id="main" data-loaded-view="schedule" aria-busy="true">
            <div class="wk"><div class="wk-scroller"><div class="wk-grid"></div></div></div>
          </main>""")
        page.evaluate("() => { location.hash = 'schedule/week?draft=synthetic'; }")
        failure, = page.evaluate(GUARD, {'allow': [], 'focus': False})
        assert failure['kind'] == 'overflow'
        assert failure['where'].endswith('div.wk-grid')
        detail, separator, state = failure['detail'].partition(' | Week grid state ')
        assert detail.startswith('205 > 200') and separator
        assert json.loads(state) == {
            'grid': {'clientWidth': 200, 'scrollWidth': 205, 'columns': '200px'},
            'scroller': {'clientWidth': 120, 'scrollWidth': 205, 'scrollLeft': 0},
            'route': 'schedule', 'loadedView': 'schedule', 'busy': True,
            'animations': [{'name': 'enter', 'state': 'paused'}],
        }
    finally:
        context.close()


@pytest.mark.parametrize('role', ['credentialer', 'programme', 'auditor', 'staff', 'operator'])
def test_no_page_overflows_overlaps_or_clips(browser, live_server, h, role):
    sweep(browser, live_server, h, role)


def test_department_scale(browser, live_server, h):
    """160 people, a year of publications (~540 sessions a month), requests and audit history, plus the long names."""
    big_department(h)
    sweep(browser, live_server, h, 'coordinator')
