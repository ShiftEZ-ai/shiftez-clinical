"""A docked panel shown under a modal dialog (side_panel.ts focusWhenModalCloses) takes focus when that dialog closes, by
any path, after the dialog's own focus return; never into a panel that has gone, never out of a modal still open, never
from a dialog removed without closing (signing out), and always into the panel as drawn then (a same-key refresh).
Real compiled dom.ts and side_panel.ts in Node with the small fake DOM of test_client_form_answers.py, which here also
knows modality: `:modal` is an open dialog, focus cannot leave the top open dialog (the page under it is inert), and
close() fires `close` a task later, as browsers do."""
import json
import subprocess

from tests.test_client_form_answers import FORM_DOM


def test_a_panel_shown_under_a_modal_takes_focus_when_that_modal_closes(client_modules):
    script = FORM_DOM + r"""
globalThis.window=Object.assign(new EventTarget(),{setTimeout,clearTimeout,innerHeight:900,innerWidth:1440,scrollY:0});
const base=N.prototype.matches;
N.prototype.matches=function(s){return s.split(',').some(p=>{p=p.trim();
  if(/^h[1-6]$/.test(p))return this.tagName===p.toUpperCase();  // the base parser reads a tag as letters only
  if(p.includes(':modal'))return this.tagName==='DIALOG'&&this.open===true&&base.call(this,p.replace(':modal','')||'dialog');
  return [...p.matchAll(/\[([\w-]+)=([^\]]*)\]/g)].every(([,k,v])=>this.getAttribute(k)===v)&&base.call(this,p.replace(/\[[\w-]+=[^\]]*\]/g,''));});};
const shut=N.prototype.close;N.prototype.close=function(){shut.call(this);setTimeout(()=>this.dispatchEvent(new Event('close')),0);};
const top=()=>document.querySelectorAll('dialog').filter(d=>d.open).at(-1);
N.prototype.focus=function(){const m=top();if(m&&!m.contains(this))return;document.activeElement=this;};
const dom=await import(""" + json.dumps((client_modules / 'dom.js').as_uri()) + r""");
const {dockPanel,closeDock}=await import(""" + json.dumps((client_modules / 'side_panel.js').as_uri()) + r""");
const turn=async()=>{for(let i=0;i<5;i++)await new Promise(r=>setTimeout(r,0));};
const panel=()=>document.querySelector('.dock-panel');
const heading=()=>panel()?.querySelector('h2');
const where=()=>{const a=document.activeElement;return a===heading()?'panel':top()?.contains(a)?'modal':panel()?.contains(a)?'in-panel':a?.isConnected?'page':'detached';};
// The fake DOM lays nothing out, so a dialog's first focus is given by hand.
const modal=title=>{const r=dom.showDialog(title,'',b=>b.append(dom.button('Inside',()=>{},'secondary')));r.body.querySelector('button').focus();return r;};
const dock=(key,refresh=false)=>dockPanel({key,title:key,refresh,build:()=>{}});
const out={};

// 1. A form dialog still saving: the panel opens under it; focus stays in the dialog, then enters the panel.
let d=modal('Saving');dock('affected');out.under=where();d.close();await turn();out.closed=where();closeDock();

// 2. Signing out removes the dialog without closing it: nothing fires, then or in a later dialog's close.
d=modal('Session A');dock('affected');const a=d.dialog;a.remove();await turn();closeDock();
document.activeElement=document.body;const b=modal('Session B');dock('other');closeDock();b.close();await turn();
out.signedOut={fired:document.activeElement===heading()||!!document.activeElement?.closest?.('.dock-panel'),panel:!!panel()};

// 3. Nested modals: the inner one closing leaves focus in the outer one; the outer one closing gives it to the panel.
const outer=modal('Outer'),inner=modal('Inner');dock('nested');inner.close();await turn();out.innerClosed=where();
outer.close();await turn();out.outerClosed=where();closeDock();

// 4. A modal that is not a showDialog, closed by closeDialogs' fallback (as the palette and sign-in resume close).
const raw=document.createElement('dialog');document.body.append(raw);raw.showModal();raw.append(dom.button('Raw',()=>{},'secondary'));
raw.querySelector('button').focus();dock('raw');out.rawUnder=where();dom.closeDialogs();await turn();out.rawClosed=where();closeDock();

// 5. The same panel redrawn (refresh) under the modal: focus enters the panel as drawn then, never a detached node.
d=modal('Refresh');dock('same');const before=heading();dock('same',true);out.redrawn=heading()!==before&&!before.isConnected;
d.close();await turn();out.refreshed={where:where(),connected:document.activeElement.isConnected};closeDock();

// 6. The panel closed before the modal: the modal's own focus return stands; nothing moves focus to the gone panel.
d=modal('Gone');dock('gone');closeDock();d.close();await turn();out.gone={panel:!!panel(),inPanel:!!document.activeElement?.closest?.('.dock-panel')};
console.log(JSON.stringify(out));process.exit(0);"""
    run = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert run.returncode == 0, run.stderr
    got = json.loads(run.stdout)
    held = {
        'focus waits in the dialog, then enters the panel': (got['under'], got['closed']) == ('modal', 'panel'),
        'a dialog removed on sign-out fires nothing later': got['signedOut'] == {'fired': False, 'panel': False},
        # The fake DOM lays nothing out, so dom.ts returnFocus finds no shown opener: what matters is that the panel waits.
        'an outer modal still open keeps focus from the panel': got['innerClosed'] not in ('panel', 'in-panel')
        and got['outerClosed'] == 'panel',
        'a modal closed outside showDialog still hands focus over': (got['rawUnder'], got['rawClosed']) == ('modal', 'panel'),
        'a same-key refresh is focused as drawn then': got['redrawn']
        and got['refreshed'] == {'where': 'panel', 'connected': True},
        'a panel closed first takes nothing': got['gone'] == {'panel': False, 'inPanel': False},
    }
    assert all(held.values()), ([case for case, ok in held.items() if not ok], got)
