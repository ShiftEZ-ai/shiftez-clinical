"""D-057 (a redraw never loses what the person has open), for Numbers… on a rule's page: the bar's popover stays open
when its list draws the selection bar again for the same lines (the page's own line check answering just after the
press, which closed it under the person's first key press), with what they typed; a changed or cleared selection, or
another page's bar, closes it. Real compiled selection_bar.ts, dom.ts and rule_catalogue.ts in Node with a small fake DOM."""
import json
import subprocess

from .test_client_menu_keep import DESCENDANTS, SELECTORS
from .test_client_toast_save import FAKE_DOM


def test_numbers_stays_open_when_its_bar_is_drawn_again_for_the_same_lines(client_modules):
    script = FAKE_DOM + SELECTORS + DESCENDANTS + f"""
globalThis.CSS={{escape:s=>s}};globalThis.Element=N;
Object.defineProperty(N.prototype,'value',{{get(){{return this._v??'';}},set(v){{this._v=String(v);}}}});
const sb=await import({json.dumps((client_modules / 'selection_bar.js').as_uri())});
const dom=await import({json.dumps((client_modules / 'dom.js').as_uri())});
const rc=await import({json.dumps((client_modules / 'rule_catalogue.js').as_uri())});
const e={{id:'duties_per_month',name:'Duties per month',numbers:{{max:{{}}}},levels:{{}}}};
const draft={{on:true,settings:{{}},lines:[{{id:'l1',numbers:{{max:{{value:5,level:'mandatory'}}}}}},{{id:'l2',numbers:{{}}}}]}};
// As table_view.ts draws it: the list's selection, keyed by what is selected, with Numbers… acting on those lines.
const state=ids=>({{count:ids.length,noun:['line','lines'],key:[ids.length,...ids].join(),clear(){{}},
  actions:[{{label:'Numbers…',icon:'edit',primary:true,run:()=>rc.numbersPopover(rc.barButton('Numbers…'),[{{e,draft,ids:new Set(ids)}}],()=>{{}})}}]}});
let bar=sb.selectionBar({{label:'Bulk actions'}});body.append(bar.root);
const numbers=()=>bar.root.querySelector('button[aria-label="Numbers…"]'),pop=()=>body.querySelector('.rc-numbers-pop');
const max=()=>pop()?.querySelector('input');
// The list drawing again (a check answering): the bar is drawn anew, then the page's orphan sweep runs (table_view.ts draw).
const redraw=ids=>{{bar.show(ids?state(ids):null);dom.closeOrphanPopover();}};
const out={{}};

bar.show(state(['l1']));numbers().click();const panel=pop();max().value='6';
out.opened={{open:!!panel,expanded:numbers().getAttribute('aria-expanded')}};
const first=numbers();redraw(['l1']);
out.sameLines={{open:pop()===panel,connected:!!panel?.isConnected,typed:max()?.value??null,newButton:numbers()!==first,
  expanded:numbers().getAttribute('aria-expanded')}};
// Escape (closePopover) after the hand-over names the new button closed.
dom.closePopover();out.closed={{open:!!pop(),expanded:numbers().getAttribute('aria-expanded')}};

// Another line ticked meanwhile: the popover is for lines no longer the selection, so it closes.
numbers().click();redraw(['l1','l2']);out.otherLines={{open:!!pop()}};
// The selection cleared: closed.
numbers().click();redraw(null);out.cleared={{open:!!pop()}};
// The page drawn again (a new list and bar for the same lines): its done() belongs to the old page, so it closes.
bar.show(state(['l1']));numbers().click();bar.root.remove();bar=sb.selectionBar({{label:'Bulk actions'}});body.append(bar.root);redraw(['l1']);
out.newPage={{open:!!pop()}};
console.log(JSON.stringify(out));process.exit(0);
"""
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    assert got['opened'] == {'open': True, 'expanded': 'true'}
    # The same panel, still on the page with the number typed in it, now on the bar's new Numbers… button.
    assert got['sameLines'] == {'open': True, 'connected': True, 'typed': '6', 'newButton': True, 'expanded': 'true'}
    assert got['closed'] == {'open': False, 'expanded': 'false'}
    assert got['otherLines'] == {'open': False}
    assert got['cleared'] == {'open': False}
    assert got['newPage'] == {'open': False}
