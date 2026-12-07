"""Unit and static checks for Issue #3002: bundled Arabic webfont, SVG data-URL font inlining,
deterministic RTL export detection, <bdi> isolation, and UTF-8 Arabic export filenames."""
import io
import json
from pathlib import Path
import re
import shutil
import subprocess
from urllib.parse import unquote
import zipfile

import pytest

from apps.api import models as m
from apps.api.db import transaction
from packages.web_assets import bundle_directory

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / 'apps/web'
FONTS = WEB / 'public/assets/fonts'


def _node(client_modules, body, payload=None):
    node = shutil.which('node')
    script = (
        f"const rtl=await import({json.dumps((client_modules / 'export_rtl.js').as_uri())});"
        f"const exp=await import({json.dumps((client_modules / 'schedule_export.js').as_uri())});"
        f"const dom=await import({json.dumps((client_modules / 'dom.js').as_uri())});"
        f"const api=await import({json.dumps((client_modules / 'api.js').as_uri())});"
        f"const zip=await import({json.dumps((client_modules / 'zip.js').as_uri())});"
        f"const input=JSON.parse(process.argv[1]);"
        f"const out=await (async()=>{{{body}}})();"
        f"console.log(JSON.stringify(out));"
    )
    out = subprocess.run([node, '--input-type=module', '-e', script, json.dumps(payload)],
                         capture_output=True, text=True, check=True, timeout=20)
    return json.loads(out.stdout)


def test_bundled_arabic_font_license_css_and_service_worker_precache():
    ofl = FONTS / 'OFL-NotoSansArabic.txt'
    assert ofl.is_file()
    assert not (FONTS / 'NotoSansArabic-Variable.woff2').exists()
    assert 'SIL OPEN FONT LICENSE Version 1.1' in ofl.read_text(encoding='utf-8')

    pkg = json.loads((ROOT / 'package.json').read_text(encoding='utf-8'))
    lock = json.loads((ROOT / 'package-lock.json').read_text(encoding='utf-8'))
    font_pkg = '@fontsource-variable/noto-sans-arabic'
    assert pkg['devDependencies'][font_pkg] == lock['packages'][f'node_modules/{font_pkg}']['version']
    assert lock['packages'][f'node_modules/{font_pkg}']['integrity'].startswith('sha512-')
    build_script = (ROOT / 'scripts/build_web.py').read_text(encoding='utf-8')
    dockerfile = (ROOT / 'infra/Dockerfile').read_text(encoding='utf-8')
    font_rel = 'node_modules/@fontsource-variable/noto-sans-arabic/files/noto-sans-arabic-arabic-wght-normal.woff2'
    assert font_rel in build_script and 'NotoSansArabic-Variable.woff2' in build_script
    assert font_rel in dockerfile and 'apps/web/dist/assets/fonts/NotoSansArabic-Variable.woff2' in dockerfile

    app_css = (WEB / 'public/assets/app.css').read_text(encoding='utf-8')
    face = re.search(r'@font-face\{font-family:"Noto Sans Arabic"[^}]*\}', app_css)
    assert face, 'Missing @font-face for Noto Sans Arabic in app.css'
    face_css = face.group(0)
    assert 'url(fonts/NotoSansArabic-Variable.woff2)' in face_css
    assert 'unicode-range:' in face_css and 'U+0600-06FF' in face_css and 'U+FB50-FDFF' in face_css and 'U+FE70-FEFF' in face_css
    assert 'http://' not in face_css and 'https://' not in face_css
    assert '--font:Geist,"Noto Sans Arabic",' in app_css
    assert '.export-page[dir="rtl"]{direction:rtl;text-align:start}' in app_css
    assert '.export-page[dir="rtl"] .sp-team.tree>.tm-kids{' in app_css
    assert 'border-inline-start:1px solid var(--control-line)' in app_css

    print_css = (WEB / 'public/assets/print.css').read_text(encoding='utf-8')
    assert 'NotoSansArabic-Variable.woff2' in print_css
    assert 'text-align:start' in print_css

    # Built web bundle copies and precaches the Arabic webfont under the versioned asset graph.
    dist = WEB / 'dist'
    bundle = bundle_directory(dist)
    built_woff2 = bundle / 'fonts/NotoSansArabic-Variable.woff2'
    assert built_woff2.is_file()
    raw = built_woff2.read_bytes()
    assert raw[:4] == b'wOF2'
    assert 20_000 <= len(raw) <= 250_000, len(raw)
    sw = (dist / 'sw.js').read_text(encoding='utf-8')
    assert f'/assets/{bundle.name}/fonts/NotoSansArabic-Variable.woff2' in sw


def test_capture_inlines_bundled_arabic_font_as_data_url_once_and_blocks_external_urls(client_modules):
    app_css = (WEB / 'public/assets/app.css').read_text(encoding='utf-8')
    teams_css = (WEB / 'public/assets/schedule_teams.css').read_text(encoding='utf-8')
    injected_external = app_css + '\n@font-face{font-family:"External";src:url(https://cdn.example/ext.woff2) format("woff2")}'
    stub = """
import fs from 'node:fs';
const i=JSON.parse(fs.readFileSync(0,'utf8'));
const sheets=i.sheets,asked=[];
globalThis.location={href:'https://rota.test/schedule',origin:'https://rota.test'};
globalThis.document={querySelectorAll:q=>q==='link[rel=stylesheet]'?Object.keys(sheets).map(h=>({href:'https://rota.test'+h})):[]};
globalThis.FileReader=class{readAsDataURL(b){b.text().then(t=>{this.result='data:font/woff2;base64,'+Buffer.from(t).toString('base64');this.onload();});}};
globalThis.fetch=async(url,o)=>{const u=String(url);asked.push([u,o?.credentials]);
  const path=new URL(u).pathname;return {ok:true,text:async()=>sheets[path],blob:async()=>new Blob(['wOF2:'+path])};};
"""
    script = (
        f"{stub}"
        f"const m=await import({json.dumps((client_modules / 'feedback_capture.js').as_uri())});"
        "const a=await m.appStyles(),b=await m.appStyles();"
        "console.log(JSON.stringify({same:a===b,asked,faces:m.fontFaces(a),hasLocalFontUrl:/url\\(\\s*fonts\\//.test(a)}));"
    )
    data = {'sheets': {'/assets/schedule_teams.css': teams_css, '/assets/app.css': injected_external}}
    out = subprocess.run([shutil.which('node'), '--input-type=module', '-e', script],
                         input=json.dumps(data), capture_output=True, text=True, check=True, timeout=20)
    got = json.loads(out.stdout)
    assert got['same'] is True
    assert got['hasLocalFontUrl'] is False
    # Warmed once per session: every bundled font is fetched exactly once over same-origin, external CDN URL never fetched.
    urls = [u for u, _ in got['asked']]
    assert len(urls) == len(set(urls))
    assert all(u.startswith('https://rota.test/') for u in urls)
    assert all(cred == 'same-origin' for _, cred in got['asked'])
    assert 'https://rota.test/assets/fonts/NotoSansArabic-Variable.woff2' in urls
    assert not any('cdn.example' in u for u in urls)
    by_family = {f['family']: f['inlined'] for f in got['faces']}
    assert by_family['Geist'] is True
    assert by_family['Geist Mono'] is True
    assert by_family['Noto Sans Arabic'] is True
    assert by_family['External'] is False


def test_arabic_script_and_rtl_export_direction_detection(client_modules):
    got = _node(client_modules, """
return {
  hasAr1: rtl.hasArabicScript('طبيب 3'),
  hasAr2: rtl.hasArabicScript('Staff 01'),
  locAr: rtl.isRtlLocale('ar-SA'),
  locHe: rtl.isRtlLocale('he'),
  locEn: rtl.isRtlLocale('en-GB'),
  dirAr: rtl.detectScriptDirection('طبيب 3 · 08:00–16:00'),
  dirArDigitsOnly: rtl.detectScriptDirection('\\u0661\\u0662\\u0663\\u0664 08:00'),
  dirMixedAr: rtl.detectScriptDirection('عيادة ب طبيب 3 R2'),
  dirMixedEn: rtl.detectScriptDirection('Morning Clinic Staff 01 عيادة'),
  dirEn: rtl.detectScriptDirection('Morning Clinic Staff 01'),
  explicitRtl: rtl.exportDirection({dir:'rtl', department:'Clinic A', title:'Week', documentDir:'', locale:'en'}),
  explicitLtr: rtl.exportDirection({dir:'ltr', department:'عيادة ب', title:'Week', documentDir:'rtl', locale:'ar'}),
  docRtl: rtl.exportDirection({department:'Clinic A', title:'Week', documentDir:'rtl', locale:'en'}),
  localeRtl: rtl.exportDirection({department:'Clinic A', title:'Week', documentDir:'', locale:'ar-SA'}),
  arabicPrintData: rtl.exportDirection({
    title: 'Week',
    department: 'عيادة ب',
    documentDir: '',
    locale: 'en',
    data: {
      mode: 'week', days: ['2026-10-05'], week_start: 0, weekend_days: [5, 6], timezone: 'UTC',
      label: {form: 'full'}, group_by: 'service', then_by: 'none', sort_by: 'time', colour_by: 'type', properties: [],
      people: {p1: {id: 'p1', display_name: 'سنبلة الجبلي'}, p2: {id: 'p2', display_name: 'خزامى النخلي'}},
      sessions: [{
        id: 's1', day: '2026-10-05', start: '2026-10-05T08:00:00Z', end: '2026-10-05T16:00:00Z',
        time: '08:00–16:00', hours: '8 h', type_id: 't1', type_name: 'عطلة 2', type_code: 'R2',
        service_ids: ['sv1'], service_name: 'فريق-1', location_id: 'l1', location_name: 'مستشفى',
        colour: 'teal', participants: [{id: 'a1', person_id: 'p1', start: '', end: ''}, {id: 'a2', person_id: 'p2', start: '', end: ''}]
      }]
    }
  }),
  englishPrintDataWithOneArabicName: rtl.exportDirection({
    title: 'Week',
    department: 'General Medicine',
    documentDir: '',
    locale: 'en',
    data: {
      mode: 'week', days: ['2026-10-05'], week_start: 0, weekend_days: [5, 6], timezone: 'UTC',
      label: {form: 'full'}, group_by: 'service', then_by: 'none', sort_by: 'time', colour_by: 'type', properties: [],
      people: {p1: {id: 'p1', display_name: 'طبيب 3'}, p2: {id: 'p2', display_name: 'Clinician Two'}},
      sessions: [{
        id: 's1', day: '2026-10-05', start: '2026-10-05T08:00:00Z', end: '2026-10-05T16:00:00Z',
        time: '08:00–16:00', hours: '8 h', type_id: 't1', type_name: 'Morning Clinic', type_code: 'MC',
        service_ids: ['sv1'], service_name: 'Outpatient Service', location_id: 'l1', location_name: 'North Wing',
        colour: 'teal', participants: [{id: 'a1', person_id: 'p1', start: '', end: ''}, {id: 'a2', person_id: 'p2', start: '', end: ''}]
      }]
    }
  }),
  reExported: exp.exportDirection === rtl.exportDirection && exp.detectScriptDirection === rtl.detectScriptDirection,
};
""")
    assert got == {
        'hasAr1': True,
        'hasAr2': False,
        'locAr': True,
        'locHe': True,
        'locEn': False,
        'dirAr': 'rtl',
        'dirArDigitsOnly': 'ltr',
        'dirMixedAr': 'rtl',
        'dirMixedEn': 'ltr',
        'dirEn': 'ltr',
        'explicitRtl': 'rtl',
        'explicitLtr': 'ltr',
        'docRtl': 'rtl',
        'localeRtl': 'rtl',
        'arabicPrintData': 'rtl',
        'englishPrintDataWithOneArabicName': 'ltr',
        'reExported': True,
    }


def test_bidi_isolation_and_arabic_utf8_client_filenames_and_zip(client_modules):
    got = _node(client_modules, """
class FakeNode {}
globalThis.Node = FakeNode;
globalThis.document={
  createElement(tag){const n=new FakeNode();Object.assign(n,{tag,attrs:{},kids:[],setAttribute(k,v){this.attrs[k]=v;},append(...xs){this.kids.push(...xs);}});return n;},
  createTextNode(t){const n=new FakeNode();n.text=t;return n;}
};
const parts = rtl.bidiParts(['عيادة ب', 'Mon 5 Oct – Sun 11 Oct 2026', 'فريق-1 · R2']);
const pngName = dom.fileName('عطلة 2 / عيادة ب 5–11 Oct 2026.png');
const bundle = exp.bundleFiles([{view: 'عيادة ب', group: 'فريق-1', asked: ['2026-10-05', '2026-10-11'], shown: ['2026-10-05', '2026-10-11'], page: 1, pages: 2, draft: false, ext: 'png'}]);
const zName = exp.bundleName('عيادة ب', [{view: 'فريق-1', asked: ['2026-10-05', '2026-10-11'], shown: ['2026-10-05', '2026-10-11'], page: 1, pages: 1, draft: false, ext: 'png'}]);
const archive = Array.from(zip.zipStore([{name: bundle.names[0], data: new Uint8Array([1, 2, 3])}]));
const parsedUtf8 = api.dispositionFilename("attachment; filename=\\"decision-history-start-to-now.csv\\"; filename*=UTF-8''decision-history-%D8%B9%D9%8A%D8%A7%D8%AF%D8%A9%20%D8%A8-start-to-now.csv");
const parsedAscii = api.dispositionFilename('attachment; filename="rota-publication-1.csv"');
return {parts, pngName, bundleName: bundle.names[0], zipName: zName, archive, parsedUtf8, parsedAscii};
""")
    # Every mixed-script header part sits in its own <bdi> element with ' · ' separators outside.
    bdi_nodes = [n for n in got['parts'] if isinstance(n, dict) and n.get('tag') == 'bdi']
    seps = [n for n in got['parts'] if isinstance(n, str)]
    assert len(bdi_nodes) == 3 and seps == [' · ', ' · ']
    # Inner dot-separated part ('فريق-1 · R2') splits into isolated <bdi> runs too.
    assert [k.get('tag') for k in bdi_nodes[2]['kids'] if isinstance(k, dict) and 'tag' in k] == ['bdi', 'bdi']

    # Filenames sanitize illegal path separators while preserving Arabic UTF-8 characters.
    assert '/' not in got['pngName']
    assert 'عطلة 2' in got['pngName'] and 'عيادة ب' in got['pngName'] and got['pngName'].endswith('.png')
    assert 'فريق-1' in got['bundleName'] and 'عيادة ب' in got['bundleName']
    assert 'عيادة ب' in got['zipName'] and got['zipName'].endswith('.zip')

    # ZIP archive encodes Arabic filenames cleanly as UTF-8.
    with zipfile.ZipFile(io.BytesIO(bytes(got['archive']))) as zf:
        assert zf.namelist() == [got['bundleName']]
        assert zf.read(got['bundleName']) == b'\x01\x02\x03'

    # Content-Disposition RFC 5987 filename*=UTF-8'' parsing preserves Arabic characters.
    assert got['parsedUtf8'] == 'decision-history-عيادة ب-start-to-now.csv'
    assert got['parsedAscii'] == 'rota-publication-1.csv'


def test_server_audit_export_content_disposition_preserves_arabic_department_filename(h):
    with transaction(h.app.state.engine, write=True) as db:
        dept = db.get(m.Department, h.seed['department_id'])
        dept.name = 'عيادة ب'
    response = h.client('auditor').get('/api/audit.csv?from=2026-01-01&to=2099-12-31')
    assert response.status_code == 200
    disposition = response.headers['content-disposition']
    assert 'filename="decision-history-2026-01-01-to-2099-12-31.csv"' in disposition
    match = re.search(r"filename\*=UTF-8''([^;]+)", disposition)
    assert match, disposition
    assert unquote(match.group(1)) == 'decision-history-عيادة ب-2026-01-01-to-2099-12-31.csv'
