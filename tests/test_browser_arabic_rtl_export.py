"""Playwright Chromium verification for Issue #3002: bundled Noto Sans Arabic webfont in print/preview and
client-side SVG-to-PNG export, dir="rtl" mirrored .export-page layout (header, footer/key, table flow,
supervision tree indentation, zero overlap/clipping) on desktop (1440px) and phone (390px)."""
import re
from urllib.parse import urlparse

from PIL import Image
import pytest
from playwright.sync_api import expect

from apps.api import models as m
from apps.api.db import transaction
from .test_browser import browser, live_server, sign_in, navigate, fonts_ready  # noqa: F401
from .test_browser_export_display import format_as
from .test_browser_qa_planner import checked_rota, settled
from .test_browser_schedule_export import open_export

pytestmark = pytest.mark.browser

AR_DEPT = 'عيادة ب'
AR_SERVICE = 'فريق-1'
AR_LOCATION = 'مستشفى'
AR_DUTY = 'عطلة 2'
AR_SUP = 'سنبلة الجبلي'
AR_TRAINEE = 'خزامى النخلي'
AR_MIXED = 'طبيب 3 · R2'
START, END = '2026-10-05T08:00:00+02:00', '2026-10-05T16:00:00+02:00'


def seed_arabic_supervised_rota(h):
    """Seed a synthetic Arabic-labelled rota with a supervision pair and mixed-script clinician label."""
    trainee, supervisor, other = h.seed['people']
    with transaction(h.app.state.engine, write=True) as db:
        dept = db.get(m.Department, h.seed['department_id'])
        dept.name = AR_DEPT
        for pid, label in ((supervisor, AR_SUP), (trainee, AR_TRAINEE), (other, AR_MIXED)):
            db.get(m.Person, pid).display_name = label
        db.get(m.Service, h.seed['services'][0]).name = AR_SERVICE
        db.get(m.Location, h.seed['locations'][0]).name = AR_LOCATION
    typ = h.configure('assignment_types', {
        'name': AR_DUTY,
        'starts_on': '2020-01-01',
        'definition': {
            'supervision': {
                'trainee_category_ids': [h.seed['trainee_category']],
                'capability_id': h.seed['supervisor_capability'],
                'trainees_per_supervisor': 1,
            },
        },
    })['record']['id']
    w = h.workspace('فريق')
    people = [
        {'person_id': supervisor, 'start': START, 'end': END, 'participation': 'supervisor'},
        {'person_id': trainee, 'start': START, 'end': END, 'participation': 'trainee', 'supervisor_person_id': supervisor},
        {'person_id': other, 'start': START, 'end': END},
    ]
    w = h.shift(w, start=START, end=END, typ=typ, people=people)['workspace']
    h.lifecycle(w, 'validate')
    return w


RECORD_SVG = """() => {
  window.__exportSvgs = [];
  const decode = HTMLImageElement.prototype.decode;
  HTMLImageElement.prototype.decode = async function () {
    await decode.call(this);
    if (this.src.startsWith('data:image/svg+xml;')) {
      const raw = decodeURIComponent(this.src.split(',').slice(1).join(','));
      const xml = new DOMParser().parseFromString(raw, 'image/svg+xml');
      const css = xml.querySelector('style')?.textContent || '';
      const faces = (css.match(/@font-face\\s*\\{[^}]*\\}/g) || []).map(face => ({
        family: (face.match(/font-family:\\s*(["']?)([^;"'}]+)\\1/) || [])[2] || '',
        inlined: !/url\\(\\s*(?!["']?data:)/.test(face),
        hasExternal: /url\\(\\s*["']?https?:/i.test(face),
      }));
      const pageEl = xml.querySelector('.export-page');
      window.__exportSvgs.push({
        dir: pageEl?.getAttribute('dir') || null,
        faces,
        text: xml.documentElement.textContent || '',
        bdiCount: xml.querySelectorAll('bdi').length,
      });
    }
  };
}"""


def _assert_rtl_page_geometry(preview, expected_names, *, is_phone):
    """Check mirrored RTL geometry, supervision tree indentation, <bdi> isolation, and zero overlap/clipping."""
    page_el = preview.locator('.export-page').first
    expect(page_el).to_have_attribute('dir', 'rtl')
    metrics = page_el.evaluate("""p => {
      const pr = p.getBoundingClientRect();
      const box = el => {
        if (!el) return null;
        const r = el.getBoundingClientRect();
        return {l: r.left, r: r.right, t: r.top, b: r.bottom, w: r.width, h: r.height};
      };
      const overlaps = (a, b) => a && b && a.l < b.r - 1 && a.r > b.l + 1 && a.t < b.b - 1 && a.b > b.t + 1;
      const title = p.querySelector('.export-title');
      const status = p.querySelector('.export-status');
      const key = p.querySelector('.export-foot > .export-key');
      const footRight = p.querySelector('.export-foot-right');
      const pageNum = p.querySelector('.export-page-num');
      const corner = p.querySelector('.wk-head .wk-corner');
      const days = [...p.querySelectorAll('.wk-head .wk-day')].map(box);
      const agItem = p.querySelector('.ag-item');
      const agTime = agItem?.querySelector('.ag-time');
      const agWhat = agItem?.querySelector('.ag-what');
      const team = p.querySelector('.sp-team.tree, .team-box.tree');
      const supChip = team?.querySelector('.tm-sup .pchip');
      const kids = team?.querySelector('.tm-kids');
      const traineeChip = team?.querySelector('.tm-tr .pchip, .tm-kids .pchip');
      const branch = team?.querySelector('.sp-branch');
      const kidsCs = kids ? getComputedStyle(kids) : null;
      const branchCs = branch ? getComputedStyle(branch) : null;
      const checkedSelectors = '.export-title,.export-status,.sp-group-title strong,.sp-duty-pill,.sp-pchip,.ag-what>strong,.export-foot-meta,.export-page-num';
      const clipped = [...p.querySelectorAll(checkedSelectors)].filter(el => {
        const r = el.getBoundingClientRect();
        if (!r.width || !r.height) return false;
        return r.left < pr.left - 1.5 || r.right > pr.right + 1.5 || r.top < pr.top - 1.5 || r.bottom > pr.bottom + 1.5;
      }).map(el => ({cls: el.className, text: el.textContent, rect: box(el), page: box(p)}));
      const names = [...p.querySelectorAll('.pchip-name,.ag-what small')].map(n => {
        const r = n.getBoundingClientRect();
        if (!r.width || !r.height) return null;
        return {
          tag: n.tagName.toLowerCase(),
          text: n.textContent,
          fits: n.scrollWidth <= n.clientWidth + 1 && n.scrollHeight <= n.clientHeight + 1,
          relBox: [(r.left - pr.left) / pr.width, (r.top - pr.top) / pr.height,
                   (r.right - pr.left) / pr.width, (r.bottom - pr.top) / pr.height],
        };
      }).filter(Boolean);
      const ltrTimes = [...p.querySelectorAll('.wk-fact-time,.sp-time,.ag-time,.export-page-num')].map(n => ({
        text: n.textContent,
        dir: getComputedStyle(n).direction,
      }));
      return {
        direction: getComputedStyle(p).direction,
        fontFamily: getComputedStyle(p).fontFamily,
        title: box(title),
        status: box(status),
        headOverlap: overlaps(box(title), box(status)),
        key: box(key),
        footRight: box(footRight),
        pageNum: box(pageNum),
        footOverlap: overlaps(box(key), box(footRight)),
        corner: box(corner),
        days,
        agTime: box(agTime),
        agWhat: box(agWhat),
        hasTeam: !!team,
        hasBranch: !!branch,
        sup: box(supChip),
        trainee: box(traineeChip),
        teamOverlap: overlaps(box(supChip), box(traineeChip)),
        kidsBorderRight: kidsCs ? parseFloat(kidsCs.borderRightWidth) : 0,
        kidsPaddingRight: kidsCs ? parseFloat(kidsCs.paddingRight) : 0,
        branchTransform: branchCs ? branchCs.transform : '',
        clipped,
        names,
        headerBdis: p.querySelectorAll('.export-head bdi').length,
        ltrTimes,
      };
    }""")

    assert metrics['direction'] == 'rtl', metrics
    assert 'Noto Sans Arabic' in metrics['fontFamily'], metrics['fontFamily']
    assert metrics['headerBdis'] >= 2, metrics

    # Header mirrors: title on the right (inline-start), status on the left (inline-end), zero overlap.
    assert metrics['title'] and metrics['status']
    assert metrics['title']['r'] > metrics['status']['r'], metrics
    assert metrics['title']['l'] > metrics['status']['l'], metrics
    assert not metrics['headOverlap'], metrics

    # Footer mirrors: key on the right (inline-start), page number/meta on the left (inline-end), zero overlap.
    assert metrics['key'] and metrics['footRight'] and metrics['pageNum']
    assert metrics['key']['r'] > metrics['footRight']['r'], metrics
    assert not metrics['footOverlap'], metrics

    if is_phone:
        # Phone agenda mirrors right-to-left: time column sits at inline-start (right) of duty details.
        assert metrics['agTime'] and metrics['agWhat'], metrics
        assert metrics['agTime']['l'] >= metrics['agWhat']['r'] - 2, metrics
    else:
        # Desktop grid column flow mirrors right-to-left: corner at right edge, day 0 right of last day.
        assert metrics['corner'] and len(metrics['days']) >= 2
        assert metrics['corner']['l'] >= metrics['days'][0]['r'] - 2, metrics
        assert metrics['days'][0]['l'] > metrics['days'][-1]['l'], metrics

    # Supervision tree indents inward from inline-start (right edge) with border-inline-start.
    assert metrics['hasTeam'] and metrics['sup'] and metrics['trainee'], metrics
    assert metrics['kidsBorderRight'] >= 1, metrics
    assert metrics['kidsPaddingRight'] > 0, metrics
    assert metrics['trainee']['r'] < metrics['sup']['r'], metrics
    assert not metrics['teamOverlap'], metrics
    if metrics['hasBranch']:
        assert metrics['branchTransform'].startswith('matrix(-1,'), metrics['branchTransform']

    # Mixed-script names keep <bdi> isolation (on person chips), time/page-number labels stay left-to-right, and nothing clips.
    assert not metrics['clipped'], metrics['clipped']
    assert all(t['dir'] == 'ltr' for t in metrics['ltrTimes']), metrics['ltrTimes']
    for expected in expected_names:
        hit = [n for n in metrics['names'] if expected in n['text']]
        assert hit and all(n['fits'] for n in hit), (expected, metrics['names'])
        if expected in (AR_SUP, AR_TRAINEE):
            assert any(n['tag'] == 'bdi' for n in hit), (expected, hit)
    return metrics


@pytest.mark.parametrize('viewport', [
    pytest.param({'width': 1440, 'height': 900}, id='desktop-1440'),
    pytest.param({'width': 390, 'height': 844}, id='phone-390'),
])
def test_arabic_rtl_export_uses_bundled_font_mirrors_layout_and_exports_png(browser, live_server, h, tmp_path, viewport):
    seed_arabic_supervised_rota(h)
    origin = f"{urlparse(live_server).scheme}://{urlparse(live_server).netloc}"
    external_requests = []
    context, page = sign_in(browser, live_server, 'coordinator', viewport=viewport)
    page.on('request', lambda req: external_requests.append(req.url)
            if req.url.startswith(('http://', 'https://')) and not req.url.startswith(origin) else None)
    try:
        navigate(page, 'schedule/week')
        settled(page)
        fonts_ready(page)
        # Bundled Arabic webfont loads automatically from same-origin when Arabic glyphs render.
        arabic_loaded = page.wait_for_function(
            """() => document.fonts.ready.then(() =>
              [...document.fonts].some(f => f.family.replace(/"/g, '') === 'Noto Sans Arabic' && f.status === 'loaded')
            )""",
            timeout=15000,
        ).json_value()
        assert arabic_loaded is True

        is_phone = viewport['width'] <= 720
        dialog, preview = open_export(page)
        dialog.get_by_label('Scale', exact=True).select_option('fit_page')
        expect(preview.locator('.export-page')).to_have_count(1)
        expect(preview.locator('.export-head')).to_contain_text(AR_DEPT)
        expect(preview).to_contain_text(AR_DUTY)
        if not is_phone:
            expect(preview).to_contain_text(AR_SERVICE)

        metrics = _assert_rtl_page_geometry(preview, (AR_SUP, AR_TRAINEE, AR_MIXED), is_phone=is_phone)

        # Switch to Image (PNG) and verify SVG font inlining + valid non-blank PNG pixels + Arabic filename.
        format_as(dialog, 'Image (PNG)')
        expect(dialog.get_by_role('status')).to_contain_text(re.compile(r'1 page · \d+ × \d+ px'))
        page.evaluate(RECORD_SVG)
        with page.expect_download() as saved:
            dialog.get_by_role('button', name='Save PNG', exact=True).click()
        dl = saved.value
        assert dl.suggested_filename.endswith('.png'), dl.suggested_filename

        svgs = page.evaluate('() => window.__exportSvgs')
        assert len(svgs) == 1
        assert svgs[0]['dir'] == 'rtl'
        assert svgs[0]['bdiCount'] >= 3
        by_family = {f['family']: f for f in svgs[0]['faces']}
        assert 'Noto Sans Arabic' in by_family and by_family['Noto Sans Arabic']['inlined'] is True, svgs[0]['faces']
        assert all(f['inlined'] and not f['hasExternal'] for f in svgs[0]['faces']), svgs[0]['faces']
        assert AR_SUP in svgs[0]['text'] and AR_TRAINEE in svgs[0]['text'] and AR_DUTY in svgs[0]['text']

        out_path = tmp_path / f"arabic-rtl-{viewport['width']}.png"
        dl.save_as(str(out_path))
        with Image.open(out_path) as img:
            assert img.format == 'PNG'
            img.load()
            w, h_px = img.size
            assert w > 400 and h_px > 400
            rgba = img.convert('RGBA')
            assert rgba.getchannel('A').getextrema() == (255, 255)
            rgb = rgba.convert('RGB')
            # Verify non-blank ink pixels inside each rendered Arabic name bounding box in the exported PNG.
            for expected in (AR_SUP, AR_TRAINEE, AR_MIXED):
                box_entry = next(n for n in metrics['names'] if expected in n['text'])
                x0, y0, x1, y1 = box_entry['relBox']
                crop = rgb.crop((max(0, round(x0 * w) - 2), max(0, round(y0 * h_px) - 2),
                                 min(w, round(x1 * w) + 2), min(h_px, round(y1 * h_px) + 2)))
                assert all(hi > lo for lo, hi in crop.getextrema()), (expected, box_entry, crop.getextrema())

        # Zero external network requests (including zero external font CDN calls).
        assert not external_requests, external_requests
    finally:
        context.close()


def test_explicit_document_rtl_mirrors_export_page_without_arabic_content(browser, live_server, h):
    checked_rota(h)
    context, page = sign_in(browser, live_server, 'coordinator', viewport={'width': 1440, 'height': 900})
    try:
        navigate(page, 'schedule/week')
        settled(page)
        fonts_ready(page)
        page.evaluate("() => document.documentElement.setAttribute('dir', 'rtl')")
        dialog, preview = open_export(page)
        page_el = preview.locator('.export-page').first
        expect(page_el).to_have_attribute('dir', 'rtl')
        geo = page_el.evaluate("""p => {
          const title = p.querySelector('.export-title')?.getBoundingClientRect();
          const status = p.querySelector('.export-status')?.getBoundingClientRect();
          const corner = p.querySelector('.wk-head .wk-corner')?.getBoundingClientRect();
          const days = [...p.querySelectorAll('.wk-head .wk-day')].map(d => d.getBoundingClientRect());
          return {
            dir: getComputedStyle(p).direction,
            titleRightOfStatus: !!(title && status && title.right > status.right),
            cornerRightOfFirstDay: !!(corner && days[0] && corner.left >= days[0].right - 2),
            daysFlowRtl: days.length >= 2 && days[0].left > days[days.length - 1].left,
          };
        }""")
        assert geo == {'dir': 'rtl', 'titleRightOfStatus': True, 'cornerRightOfFirstDay': True, 'daysFlowRtl': True}, geo
        dialog.get_by_role('button', name='Cancel', exact=True).click()
    finally:
        context.close()
