"""Single effective legend mark registry (apps/web/src/dom.ts): immutable shipped defaults, configurable session
overrides (short, label, colour, order, visibility) consumed uniformly by marks and legends, and clean session reset."""
import json
import re
import subprocess
from pathlib import Path

import pytest

from .test_client_autoschedule_live import FAKE_DOM, GLOBALS

SRC = Path(__file__).resolve().parents[1] / 'apps' / 'web' / 'src'
DOM_FILE = SRC / 'dom.ts'


def run_node(script: str):
    result = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout)


def test_default_effective_marks_preserve_shipped_abbreviations_and_immutability(client_modules):
    dom_uri = (client_modules / 'dom.js').as_uri()
    out = run_node(
        GLOBALS + FAKE_DOM
        + f"const d = await import({json.dumps(dom_uri)});"
        + """
        const defaults = d.LEGEND_MARK_DEFAULTS;
        const effective = d.legendMarks();
        let frozeList = false, frozeItem = false;
        try { defaults.push({}); } catch { frozeList = true; }
        try { defaults[0].short = 'X'; } catch { frozeItem = true; }
        effective[0].short = 'MUTATED';
        const copy = d.legendMark('tr');
        copy.label = 'Mutated';
        const tags = ['tr', 'sup', 'lead', 'ot'].map(k => {
          const n = d.markTag(k);
          return {
            key: k,
            tag: n.tag,
            cls: n.className,
            text: n.textContent,
            tip: n.dataset.tip,
          };
        });
        console.log(JSON.stringify({
          defaults,
          afterMutation: d.legendMarks(),
          trAfterCopyMutation: d.legendMark('tr'),
          frozeList,
          frozeItem,
          tags,
        }));
        """
    )
    expected_meta = [
        {'kind': 'mark', 'key': 'tr', 'short': 'TR', 'label': 'Trainee', 'on': True, 'order': 0},
        {'kind': 'mark', 'key': 'sup', 'short': 'SUP', 'label': 'Supervisor', 'on': True, 'order': 1},
        {'kind': 'mark', 'key': 'lead', 'short': 'TL', 'label': 'Team lead', 'on': True, 'order': 2},
        {'kind': 'mark', 'key': 'ot', 'short': 'OT', 'label': 'Overtime', 'on': True, 'order': 3},
    ]
    assert [{k: m[k] for k in m if k != 'colour'} for m in out['defaults']] == expected_meta
    assert all(isinstance(m['colour'], str) and m['colour'] for m in out['defaults'])
    assert len({m['colour'] for m in out['defaults']}) == 4
    assert out['afterMutation'] == out['defaults']
    assert out['trAfterCopyMutation'] == out['defaults'][0]
    assert out['frozeList'] is True and out['frozeItem'] is True
    assert out['tags'] == [
        {'key': 'tr', 'tag': 'abbr', 'cls': 'wk-tag tr', 'text': 'TR', 'tip': 'Trainee'},
        {'key': 'sup', 'tag': 'abbr', 'cls': 'wk-tag sup', 'text': 'SUP', 'tip': 'Supervisor'},
        {'key': 'lead', 'tag': 'abbr', 'cls': 'wk-tag lead', 'text': 'TL', 'tip': 'Team lead'},
        {'key': 'ot', 'tag': 'abbr', 'cls': 'wk-tag ot', 'text': 'OT', 'tip': 'Overtime'},
    ]


def test_configured_overrides_drive_marks_and_legends_uniformly(client_modules):
    dom_uri = (client_modules / 'dom.js').as_uri()
    out = run_node(
        GLOBALS + FAKE_DOM
        + f"const d = await import({json.dumps(dom_uri)});"
        + """
        d.configureLegendMarks([
          {key: 'ot', short: 'EXT', label: 'Extra session', colour: 'coral', order: 0},
          {key: 'lead', short: 'LD', label: 'Lead clinician', colour: 'teal', order: 1},
          {key: 'sup', on: false},
          {key: 'tr', order: 2},
          {key: 'vis', short: 'VIS', label: 'Visiting clinician', colour: 'pink', order: 3},
        ]);

        const visible = d.legendMarks();
        const all = d.legendMarks({includeHidden: true});

        const tagLead = d.markTag('lead');
        const tagOt = d.markTag('ot');
        const tagSup = d.markTag('sup');
        const tagVis = d.markTag('vis');

        const symLead = d.legendSymbol(d.LEGEND_MARK_DEFAULTS[2], 'icons');
        const symOtLetters = d.legendSymbol(d.LEGEND_MARK_DEFAULTS[3], 'letters');

        const reg = d.registryKey([...d.LEGEND_MARK_DEFAULTS, d.legendMark('vis')]);
        const regItems = reg.querySelectorAll('.li').map(li => ({
          cls: li.kids[0].className,
          short: li.kids[0].textContent,
          aria: li.kids[0].attrs['aria-label'],
          label: li._t,
        }));

        const key = d.legend('Tags');
        // Add in reverse order to verify effective registry order governs painted legend order.
        const drawnLead = key.tag('lead');
        const drawnSup = key.tag('sup');
        const drawnOt = key.tag('ot');
        await Promise.resolve();
        const legendRows = key.root.kids.map(li => ({
          k: li.dataset.lgK,
          swCls: li.kids[0].className,
          swText: li.kids[0].textContent,
          words: li.kids[1].textContent,
        }));

        // legend().entry also resolves effective mark overrides and omits hidden marks.
        const entryKey = d.legend('Entries');
        const supHost = d.el('span', {}, 'sup');
        const leadHost = d.el('span', {}, 'lead');
        const otHost = d.el('span', {}, 'ot');
        entryKey.entry(supHost, d.LEGEND_MARK_DEFAULTS[1]);
        entryKey.entry(leadHost, d.LEGEND_MARK_DEFAULTS[2]);
        entryKey.entry(otHost, d.LEGEND_MARK_DEFAULTS[3]);
        await Promise.resolve();
        const entryRows = entryKey.root.kids.map(li => ({
          k: li.dataset.lgK,
          swCls: li.kids[0].className,
          swText: li.kids[0].textContent,
          words: li.kids[1].textContent,
        }));

        console.log(JSON.stringify({
          visibleKeys: visible.map(m => m.key),
          allHidden: all.filter(m => !m.on).map(m => m.key),
          tagLead: {cls: tagLead.className, text: tagLead.textContent, tip: tagLead.dataset.tip},
          tagOt: {cls: tagOt.className, text: tagOt.textContent, tip: tagOt.dataset.tip},
          tagSup,
          tagVis: {cls: tagVis.className, text: tagVis.textContent, tip: tagVis.dataset.tip},
          symLead: {cls: symLead.className, text: symLead.textContent, aria: symLead.attrs['aria-label']},
          symOtLetters: {cls: symOtLetters.className, text: symOtLetters.textContent, aria: symOtLetters.attrs['aria-label']},
          regItems,
          drawnLead: {cls: drawnLead.className, text: drawnLead.textContent, lg: drawnLead.dataset.lg},
          drawnSup,
          drawnOt: {cls: drawnOt.className, text: drawnOt.textContent, lg: drawnOt.dataset.lg},
          legendRows,
          supStamped: supHost.dataset.lg ?? null,
          leadStamped: leadHost.dataset.lg ?? null,
          entryRows,
          trColour: d.legendMark('tr').colour,
        }));
        """
    )
    assert out['visibleKeys'] == ['ot', 'lead', 'tr', 'vis']
    assert out['allHidden'] == ['sup']
    assert out['tagLead'] == {'cls': 'wk-tag lead duty-teal', 'text': 'LD', 'tip': 'Lead clinician'}
    assert out['tagOt'] == {'cls': 'wk-tag ot duty-coral', 'text': 'EXT', 'tip': 'Extra session'}
    assert out['tagSup'] is None
    assert out['tagVis'] == {'cls': 'wk-tag vis duty-pink', 'text': 'VIS', 'tip': 'Visiting clinician'}
    assert out['symLead'] == {'cls': 'mi duty-teal', 'text': 'LD', 'aria': 'Lead clinician'}
    assert out['symOtLetters'] == {'cls': 'ml duty-coral', 'text': 'EXT', 'aria': 'Extra session'}
    assert out['regItems'] == [
        {'cls': 'mi duty-coral', 'short': 'EXT', 'aria': 'Extra session', 'label': 'Extra session'},
        {'cls': 'mi duty-teal', 'short': 'LD', 'aria': 'Lead clinician', 'label': 'Lead clinician'},
        {'cls': f"mi duty-{out['trColour']}", 'short': 'TR', 'aria': 'Trainee', 'label': 'Trainee'},
        {'cls': 'mi duty-pink', 'short': 'VIS', 'aria': 'Visiting clinician', 'label': 'Visiting clinician'},
    ]
    assert out['drawnSup'] is None
    assert out['drawnLead']['text'] == 'LD' and out['drawnLead']['lg'].endswith(':tag:lead')
    assert out['drawnOt']['text'] == 'EXT' and out['drawnOt']['lg'].endswith(':tag:ot')
    assert out['legendRows'] == [
        {'k': 'tag:ot', 'swCls': 'wk-tag ot duty-coral', 'swText': 'EXT', 'words': 'Extra session'},
        {'k': 'tag:lead', 'swCls': 'wk-tag lead duty-teal', 'swText': 'LD', 'words': 'Lead clinician'},
    ]
    assert out['supStamped'] is None
    assert out['leadStamped'] and out['leadStamped'].endswith(':mark:lead')
    assert out['entryRows'] == [
        {'k': 'mark:ot', 'swCls': 'mi duty-coral', 'swText': 'EXT', 'words': 'Extra session'},
        {'k': 'mark:lead', 'swCls': 'mi duty-teal', 'swText': 'LD', 'words': 'Lead clinician'},
    ]


@pytest.mark.parametrize('import_order', ['api_first', 'dom_first'])
def test_session_reset_restores_defaults_without_circular_tdz(client_modules, import_order):
    api_uri = (client_modules / 'api.js').as_uri()
    dom_uri = (client_modules / 'dom.js').as_uri()
    imports = (
        f"const a = await import({json.dumps(api_uri)}); const d = await import({json.dumps(dom_uri)});"
        if import_order == 'api_first'
        else f"const d = await import({json.dumps(dom_uri)}); const a = await import({json.dumps(api_uri)});"
    )
    out = run_node(
        GLOBALS + FAKE_DOM + imports
        + """
        d.configureLegendMarks([
          {key: 'lead', short: 'LD', label: 'Lead clinician', colour: 'teal', order: 0},
          {key: 'ot', on: false},
        ]);
        const overridden = {
          lead: d.legendMark('lead'),
          otTag: d.markTag('ot'),
          keys: d.legendMarks().map(m => m.key),
        };
        a.clearSessionState();
        const restored = {
          lead: d.legendMark('lead'),
          otTag: d.markTag('ot')?.textContent ?? null,
          keys: d.legendMarks().map(m => m.key),
        };
        // Re-configuring after a session reset still resets cleanly on the next sign-out.
        d.configureLegendMarks([{key: 'tr', short: 'FEL', label: 'Fellow'}]);
        const secondOverride = d.legendMark('tr').short;
        a.clearSessionState();
        const secondRestored = d.legendMark('tr').short;
        console.log(JSON.stringify({overridden, restored, secondOverride, secondRestored}));
        """
    )
    assert out['overridden']['lead'] == {
        'kind': 'mark', 'key': 'lead', 'short': 'LD', 'label': 'Lead clinician', 'colour': 'teal', 'on': True, 'order': 0,
    }
    assert out['overridden']['otTag'] is None
    assert out['overridden']['keys'] == ['tr', 'lead', 'sup']
    assert out['restored'] == {
        'lead': {'kind': 'mark', 'key': 'lead', 'short': 'TL', 'label': 'Team lead', 'colour': 'indigo', 'on': True, 'order': 2},
        'otTag': 'OT',
        'keys': ['tr', 'sup', 'lead', 'ot'],
    }
    assert out['secondOverride'] == 'FEL'
    assert out['secondRestored'] == 'TR'


def test_schedule_item_consumer_reads_effective_registry_overrides(client_modules):
    api_uri = (client_modules / 'api.js').as_uri()
    dom_uri = (client_modules / 'dom.js').as_uri()
    item_uri = (client_modules / 'schedule_item.js').as_uri()
    out = run_node(
        GLOBALS + FAKE_DOM
        + f"const a = await import({json.dumps(api_uri)});"
        + f"const d = await import({json.dumps(dom_uri)});"
        + f"const si = await import({json.dumps(item_uri)});"
        + """
        const ctx = {catalogues: {locations: [], services: [], assignment_types: []}};
        const shift = {
          id: 's1',
          start: '2026-10-20T08:00:00Z',
          end: '2026-10-20T12:00:00Z',
          assignment_type_id: 't1',
          type_snapshot: {name: 'Clinic'},
          participants: [{person_id: 'p1', team_lead: true, overtime: true}],
        };
        const props = [{key: 'lead', on: true, form: 'chip'}, {key: 'overtime', on: true, form: 'text'}];

        d.configureLegendMarks([
          {key: 'lead', short: 'LD', label: 'Lead clinician', colour: 'teal', order: 1},
          {key: 'ot', short: 'OVR', label: 'Extra hours', on: false},
        ]);
        const hiddenOtParts = si.itemParts(ctx, shift, 'p1', 'UTC', props);
        const hiddenOtWords = si.itemWords(hiddenOtParts);
        const key1 = d.legend('Item key');
        const hiddenOtNodes = si.itemNodes(hiddenOtParts, key1, () => 'it');
        await Promise.resolve();

        d.configureLegendMarks([
          {key: 'lead', short: 'LD', label: 'Lead clinician', colour: 'teal', order: 1},
          {key: 'ot', short: 'OVR', label: 'Extra hours', order: 0, on: true},
        ]);
        const bothParts = si.itemParts(ctx, shift, 'p1', 'UTC', props);
        const bothWords = si.itemWords(bothParts);
        const key2 = d.legend('Item key 2');
        const bothNodes = si.itemNodes(bothParts, key2, () => 'it');
        await Promise.resolve();

        a.clearSessionState();
        const resetParts = si.itemParts(ctx, shift, 'p1', 'UTC', props);
        const resetWords = si.itemWords(resetParts);
        console.log(JSON.stringify({
          hiddenOtParts: hiddenOtParts.map(p => [p.key, p.text]),
          hiddenOtWords,
          hiddenOtNodes: hiddenOtNodes.map(n => [n.dataset.part, n.className, n.textContent]),
          key1Rows: key1.root.kids.map(li => [li.dataset.lgK, li.kids[1].textContent]),
          bothParts: bothParts.map(p => [p.key, p.text]),
          bothWords,
          bothNodes: bothNodes.map(n => [n.dataset.part, n.className, n.textContent]),
          key2Rows: key2.root.kids.map(li => [li.dataset.lgK, li.kids[1].textContent]),
          resetParts: resetParts.map(p => [p.key, p.text]),
          resetWords,
        }));
        """
    )
    assert out['hiddenOtParts'] == [['lead', 'LD']]
    assert out['hiddenOtWords'] == ['Lead clinician']
    assert out['hiddenOtNodes'] == [['lead', 'wk-tag lead duty-teal', 'LD']]
    assert out['key1Rows'] == [['tag:lead', 'Lead clinician']]
    assert out['bothParts'] == [['lead', 'LD'], ['overtime', 'OVR']]
    assert out['bothWords'] == ['Lead clinician', 'Extra hours']
    assert out['bothNodes'] == [['lead', 'wk-tag lead duty-teal', 'LD'], ['overtime', 'it', 'OVR']]
    assert out['key2Rows'] == [['x:ot', 'Extra hours'], ['tag:lead', 'Lead clinician']]
    assert out['resetParts'] == [['lead', 'TL'], ['overtime', 'OT']]
    assert out['resetWords'] == ['Team lead', 'Overtime']


def test_dom_ts_legend_mark_shortcut_marker_and_stale_placeholder_are_removed():
    text = DOM_FILE.read_text(encoding='utf-8')
    assert not re.search(r'\bMARK_DEFAULTS\b', text)
    assert not re.search(r'shortcut:.*(?:LEGEND_KINDS|mark defaults|/api/legend)', text, re.I)
    assert 'export const LEGEND_MARK_DEFAULTS' in text
    assert 'export function configureLegendMarks(' in text
    assert 'export function resetLegendMarks(' in text
    assert 'export function legendMarks(' in text
    assert 'export function legendMark(' in text
