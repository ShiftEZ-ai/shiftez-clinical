"""Single-pointer resize actions for table columns and docked side panels (WCAG 2.2 SC 2.5.7):
compiled table_menu.js and side_panel.js in Node verify shared width clamping, persistence,
min/max disabled states, focus hand-off, reset behaviour, and polite screen-reader announcements."""
import json
import subprocess

from .test_client_menu_keep import DESCENDANTS, SELECTORS
from .test_client_toast_save import FAKE_DOM

UNIT_SHIM = r"""
N.prototype.hasAttribute=function(k){return k in this.attrs;};
N.prototype.removeAttribute=function(k){delete this.attrs[k];};
N.prototype.hasPointerCapture=()=>false;
N.prototype.setPointerCapture=()=>{};
N.prototype.releasePointerCapture=()=>{};
N.prototype.focus=function(){if(!this.disabled)document.activeElement=this;};
document.getElementById=id=>body.querySelector('#'+id);
const storage=new Map();
globalThis.localStorage={
  getItem:k=>storage.has(k)?storage.get(k):null,
  setItem:(k,v)=>storage.set(k,String(v)),
  removeItem:k=>storage.delete(k),
  get length(){return storage.size;},
  key:i=>[...storage.keys()][i]??null,
};
Object.defineProperty(globalThis,'innerWidth',{value:1440,configurable:true,writable:true});
globalThis.CSS={escape:s=>String(s)};
const origCreate=document.createElement.bind(document);
document.createElement=tag=>{
  const node=origCreate(tag);
  const props=node.style._props||(node.style._props={});
  const baseSet=node.style.setProperty?.bind(node.style);
  const baseRem=node.style.removeProperty?.bind(node.style);
  node.style.setProperty=(k,v)=>{props[k]=String(v);if(baseSet)baseSet(k,v);};
  node.style.removeProperty=k=>{delete props[k];if(baseRem)baseRem(k);};
  node.style.getPropertyValue=k=>props[k]||'';
  return node;
};
"""


def test_column_menu_widen_narrow_and_reset_share_clamp_and_persistence(client_modules):
    script = FAKE_DOM + SELECTORS + DESCENDANTS + UNIT_SHIM + f"""
const tm=await import({json.dumps((client_modules / 'table_menu.js').as_uri())});
const table=document.createElement('table');
const thead=document.createElement('thead');
const tr=document.createElement('tr');
const th=document.createElement('th');
th.setAttribute('data-col','status');
let natural=96;
let stored=undefined;
th.getBoundingClientRect=()=>({{width:stored??natural,height:32,left:0,top:0,right:stored??natural,bottom:32}});
const grip=tm.columnGrip({{
  label:'status column',
  width:()=>stored,
  size:w=>tm.sized(th,w),
  keep:w=>{{stored=w;}},
}});
const btn=tm.columnHeader({{
  label:'status',
  wrap:{{on:false,set(){{}}}},
  get resetWidth(){{return stored?()=>{{stored=undefined;tm.sized(th,undefined);}}:undefined;}},
}});
th.append(btn,grip);
tr.append(th);thead.append(tr);table.append(thead);body.append(table);
const pop=()=>body.querySelector('.dt-col-pop');
const item=name=>[...(pop()?.querySelectorAll('[role=menuitem]')||[])].find(x=>x.textContent===name);
const out={{clamped:[tm.clampColumnWidth(10),tm.clampColumnWidth(120.4),tm.clampColumnWidth(9999)]}};

btn.click();
out.initial={{
  widenDisabled:!!item('Widen')?.disabled,
  narrowDisabled:!!item('Narrow')?.disabled,
  hasReset:!!item('Reset width'),
}};

item('Widen').click();
out.afterWiden={{
  stored,
  open:!!pop(),
  ariaNow:grip.getAttribute('aria-valuenow'),
  ariaText:grip.getAttribute('aria-valuetext'),
  cssVar:th.style.getPropertyValue('--dt-w'),
  hasReset:!!item('Reset width'),
  focus:document.activeElement?.textContent,
}};

// Narrow twice to reach COL_MIN (64): Narrow disables and focus moves to Widen.
item('Narrow').click();
item('Narrow').click();
out.atMin={{
  stored,
  narrowDisabled:!!item('Narrow')?.disabled,
  widenDisabled:!!item('Widen')?.disabled,
  focus:document.activeElement?.textContent,
}};

// Jump near COL_MAX (800) via stored width, then Widen clamps at 800 and disables Widen.
stored=784;
item('Widen').click();
out.atMax={{
  stored,
  widenDisabled:!!item('Widen')?.disabled,
  narrowDisabled:!!item('Narrow')?.disabled,
  focus:document.activeElement?.textContent,
}};

// Reset width clears stored width and closes the menu.
item('Reset width').click();
out.afterReset={{
  stored:stored??null,
  closed:!pop(),
  cssVar:th.style.getPropertyValue('--dt-w'),
}};

// Wait for polite live announcement timer (30ms).
await new Promise(r=>setTimeout(r,50));
out.live=body.querySelector('#sr-live-polite')?.textContent||'';
console.log(JSON.stringify(out));process.exit(0);
"""
    run = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    got = json.loads(run.stdout)
    assert got['clamped'] == [64, 120, 800]
    assert got['initial'] == {'widenDisabled': False, 'narrowDisabled': False, 'hasReset': False}
    assert got['afterWiden'] == {
        'stored': 128,
        'open': True,
        'ariaNow': '128',
        'ariaText': '128 pixels',
        'cssVar': '128px',
        'hasReset': True,
        'focus': 'Widen',
    }
    assert got['atMin'] == {'stored': 64, 'narrowDisabled': True, 'widenDisabled': False, 'focus': 'Widen'}
    assert got['atMax'] == {'stored': 800, 'widenDisabled': True, 'narrowDisabled': False, 'focus': 'Narrow'}
    assert got['afterReset'] == {'stored': None, 'closed': True, 'cssVar': ''}
    assert got['live'] == 'status column width reset'


def test_side_panel_resize_button_steps_clamps_persists_and_resets(client_modules):
    script = FAKE_DOM + SELECTORS + DESCENDANTS + UNIT_SHIM + f"""
const sp=await import({json.dumps((client_modules / 'side_panel.js').as_uri())});
const host=document.createElement('div');
host.getBoundingClientRect=()=>({{width:1440,height:900,left:0,top:0,right:1440,bottom:900}});
const aside=document.createElement('aside');
aside.getBoundingClientRect=()=>({{width:parseFloat(aside.style.getPropertyValue('--panel-w'))||0,height:900,left:0,top:0,right:0,bottom:900}});
host.append(aside);body.append(host);
sp.sidePanel(aside,{{key:'unit-panel',width:560,dock:true}});
const head=sp.panelHead({{title:'details',close(){{}}}});
aside.append(head);
const grip=aside.querySelector('.panel-grip');
const trigger=head.querySelector('.panel-resize-btn');
const menu=()=>body.querySelector('[role=menu]');
const item=name=>[...(menu()?.querySelectorAll('[role=menuitem]')||[])].find(x=>x.textContent===name);
const out={{step:sp.PANEL_ACTION_STEP}};

trigger.click();
out.initial={{
  hasMenu:!!menu(),
  widenDisabled:!!item('Widen')?.disabled,
  narrowDisabled:!!item('Narrow')?.disabled,
  resetDisabled:!!item('Reset width')?.disabled,
}};

item('Widen').click();
out.afterWiden={{
  open:!!menu(),
  cssVar:aside.style.getPropertyValue('--panel-w'),
  ariaNow:grip.getAttribute('aria-valuenow'),
  stored:localStorage.getItem('rota.panel.unit-panel'),
  resetDisabled:!!item('Reset width')?.disabled,
}};

// Step up to max (864 = 60% of 1440).
for(let i=0;i<10;i++)if(!item('Widen')?.disabled)item('Widen').click();
out.atMax={{
  cssVar:aside.style.getPropertyValue('--panel-w'),
  ariaNow:grip.getAttribute('aria-valuenow'),
  widenDisabled:!!item('Widen')?.disabled,
  narrowDisabled:!!item('Narrow')?.disabled,
  focus:document.activeElement?.textContent,
}};

// Step down to min (360).
for(let i=0;i<12;i++)if(!item('Narrow')?.disabled)item('Narrow').click();
out.atMin={{
  cssVar:aside.style.getPropertyValue('--panel-w'),
  ariaNow:grip.getAttribute('aria-valuenow'),
  narrowDisabled:!!item('Narrow')?.disabled,
  widenDisabled:!!item('Widen')?.disabled,
  focus:document.activeElement?.textContent,
  stored:localStorage.getItem('rota.panel.unit-panel'),
}};

// Reset width returns to 560, clears storage, and closes menu.
item('Reset width').click();
out.afterReset={{
  closed:!menu(),
  cssVar:aside.style.getPropertyValue('--panel-w'),
  ariaNow:grip.getAttribute('aria-valuenow'),
  stored:localStorage.getItem('rota.panel.unit-panel'),
}};

await new Promise(r=>setTimeout(r,50));
out.live=body.querySelector('#sr-live-polite')?.textContent||'';
console.log(JSON.stringify(out));process.exit(0);
"""
    run = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    got = json.loads(run.stdout)
    assert got['step'] == 64
    assert got['initial'] == {'hasMenu': True, 'widenDisabled': False, 'narrowDisabled': False, 'resetDisabled': True}
    assert got['afterWiden'] == {
        'open': True,
        'cssVar': '624px',
        'ariaNow': '624',
        'stored': '624',
        'resetDisabled': False,
    }
    assert got['atMax'] == {
        'cssVar': '864px',
        'ariaNow': '864',
        'widenDisabled': True,
        'narrowDisabled': False,
        'focus': 'Narrow',
    }
    assert got['atMin'] == {
        'cssVar': '360px',
        'ariaNow': '360',
        'narrowDisabled': True,
        'widenDisabled': False,
        'focus': 'Widen',
        'stored': '360',
    }
    assert got['afterReset'] == {
        'closed': True,
        'cssVar': '560px',
        'ariaNow': '560',
        'stored': None,
    }
    assert got['live'] == 'Panel width reset to 560 pixels'
