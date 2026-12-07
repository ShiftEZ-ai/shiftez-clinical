"""Shared duty-span and department time-zone formatting (dom.ts): same-day stays short, overnight and multi-day
duties name both dates, and the department zone appears only when it differs from the viewer's own."""
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / 'apps/web/src'


@pytest.fixture(scope='module')
def run(client_modules):
    node, module = shutil.which('node'), (client_modules / 'dom.js').as_uri()

    def call(expr, *args):
        script = f"const d=await import({json.dumps(module)});const a=JSON.parse(process.argv[1]);console.log(JSON.stringify({expr}));"
        out = subprocess.run([node, '--input-type=module', '-e', script, json.dumps(args)], capture_output=True, text=True, check=True, timeout=30)
        return json.loads(out.stdout)
    return call


def test_format_duty_span_handles_same_day_overnight_multiday_and_cross_year(run):
    same_start, same_end = '2026-10-04T08:00:00+03:00', '2026-10-04T16:00:00+03:00'
    night_start, night_end = '2026-10-04T19:00:00+03:00', '2026-10-05T07:00:00+03:00'
    multi_start, multi_end = '2026-10-04T08:00:00+03:00', '2026-10-06T16:00:00+03:00'
    year_start, year_end = '2026-12-31T19:00:00+03:00', '2027-01-01T07:00:00+03:00'
    same_zone = {'viewerZone': 'Asia/Riyadh'}

    # Calendar-date form (exchange wording)
    assert run('d.formatDutySpan(a[0],a[1],a[2],a[3])', same_start, same_end, 'Asia/Riyadh', same_zone) == '4 Oct 2026 08:00–16:00'
    assert run('d.formatDutySpan(a[0],a[1],a[2],a[3])', night_start, night_end, 'Asia/Riyadh', same_zone) == '4 Oct 2026 19:00 – 5 Oct 2026 07:00'
    assert run('d.formatDutySpan(a[0],a[1],a[2],a[3])', multi_start, multi_end, 'Asia/Riyadh', same_zone) == '4 Oct 2026 08:00 – 6 Oct 2026 16:00'

    # Weekday form (session panels and duty headers)
    wk = {'weekday': True, 'viewerZone': 'Asia/Riyadh'}
    assert run('d.formatDutySpan(a[0],a[1],a[2],a[3])', same_start, same_end, 'Asia/Riyadh', wk) == 'Sun 4 Oct 08:00–16:00'
    assert run('d.formatDutySpan(a[0],a[1],a[2],a[3])', same_start, same_end, 'Asia/Riyadh', {**wk, 'sameDaySep': ' · '}) == 'Sun 4 Oct · 08:00–16:00'
    assert run('d.formatDutySpan(a[0],a[1],a[2],a[3])', same_start, same_end, 'Asia/Riyadh', {**wk, 'omitSameDayDate': True}) == '08:00–16:00'
    assert run('d.formatDutySpan(a[0],a[1],a[2],a[3])', night_start, night_end, 'Asia/Riyadh', {**wk, 'omitSameDayDate': True}) == 'Sun 4 Oct 19:00 – Mon 5 Oct 07:00'
    assert run('d.formatDutySpan(a[0],a[1],a[2],a[3])', multi_start, multi_end, 'Asia/Riyadh', wk) == 'Sun 4 Oct 08:00 – Tue 6 Oct 16:00'
    assert run('d.formatDutySpan(a[0],a[1],a[2],a[3])', year_start, year_end, 'Asia/Riyadh', wk) == 'Thu 31 Dec 2026 19:00 – Fri 1 Jan 2027 07:00'

    # Heading day range helper
    assert run('d.formatDutyDays(a[0],a[1],a[2])', same_start, same_end, 'Asia/Riyadh') == 'Sun 4 Oct'
    assert run('d.formatDutyDays(a[0],a[1],a[2])', night_start, night_end, 'Asia/Riyadh') == 'Sun 4 Oct – Mon 5 Oct'
    assert run('d.formatDutyDays(a[0],a[1],a[2])', multi_start, multi_end, 'Asia/Riyadh') == 'Sun 4 Oct – Tue 6 Oct'
    assert run('d.formatDutyDays(a[0],a[1],a[2])', year_start, year_end, 'Asia/Riyadh') == 'Thu 31 Dec 2026 – Fri 1 Jan 2027'


def test_format_duty_span_and_timezone_label_distinguish_viewer_from_department_zone(run):
    same_start, same_end = '2026-10-04T08:00:00+03:00', '2026-10-04T16:00:00+03:00'
    night_start, night_end = '2026-10-04T19:00:00+03:00', '2026-10-05T07:00:00+03:00'

    # Matching zones (including canonical aliases) show no extra zone text.
    assert run('d.timeZoneLabel(a[0],a[1])', 'Asia/Riyadh', 'Asia/Riyadh') == ''
    assert run('d.timeZoneLabel(a[0],a[1])', 'UTC', 'Etc/UTC') == ''
    assert run('d.timeZoneLabel(a[0],a[1])', '', 'Europe/London') == ''

    # Differing viewer zone surfaces the department zone explicitly.
    assert run('d.timeZoneLabel(a[0],a[1])', 'Asia/Riyadh', 'Europe/London') == 'Times in Asia/Riyadh'
    assert run('d.formatDutySpan(a[0],a[1],a[2],a[3])', same_start, same_end, 'Asia/Riyadh', {'viewerZone': 'Europe/London'}) == '4 Oct 2026 08:00–16:00 (Asia/Riyadh)'
    assert run('d.formatDutySpan(a[0],a[1],a[2],a[3])', night_start, night_end, 'Asia/Riyadh', {'weekday': True, 'viewerZone': 'Europe/London'}) == 'Sun 4 Oct 19:00 – Mon 5 Oct 07:00 (Asia/Riyadh)'
    assert run('d.formatDutySpan(a[0],a[1],a[2],a[3])', same_start, same_end, 'Asia/Riyadh', {'weekday': True, 'omitSameDayDate': True, 'viewerZone': 'Europe/London'}) == '08:00–16:00 (Asia/Riyadh)'
    assert run('d.formatDutySpan(a[0],a[1],a[2],a[3])', night_start, night_end, 'Asia/Riyadh', {'weekday': True, 'viewerZone': None}) == 'Sun 4 Oct 19:00 – Mon 5 Oct 07:00'


def test_duty_details_and_navigator_reuse_the_shared_formatter_without_tooltip_only_zone():
    for name in ('governance.ts', 'app.ts', 'planner_week.ts', 'published_changes.ts', 'home.ts', 'person_card.ts', 'planner_rules.ts'):
        assert 'formatDutySpan(' in (SRC / name).read_text(encoding='utf-8'), name
    schedule = (SRC / 'schedule.ts').read_text(encoding='utf-8')
    assert 'timeZoneLabel(' in schedule
    assert "setAttribute('title'" not in schedule
