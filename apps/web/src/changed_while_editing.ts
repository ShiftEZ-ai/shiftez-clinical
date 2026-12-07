/** One shared "changed while editing" notice for open settings and configuration forms.
 *  Registers an open form's watched live scopes (and optional revision check) so deferred live pulses show the
 *  warning with Reload immediately while editing, and handles STALE_REVISION save refusals through the exact same
 *  notice without weakening overwrite protection. Unregisters automatically when detached or on sign-out. */
import {ApiError,onSessionReset} from './api.js';
import {button,note} from './dom.js';
import type {LiveChange,LiveScope} from './generated.js';

export interface ChangedWhileEditingOptions {
  /** Container for the shared warning notice. Once detached, the watcher unregisters automatically. */
  slot: HTMLElement;
  /** Plain-English name of the settings on screen (e.g. "department settings", "sign-in settings"). */
  what: string;
  /** Live pulse scopes whose server changes can move this form's backing state. */
  scopes: readonly LiveScope[];
  /** Optional record id filter when changes on the watched scope carry ids. */
  id?: string;
  /** Reloads fresh server state cleanly; returning false keeps the notice when a leave guard cancels. */
  reload: () => unknown;
  /** Optional async check confirming this form's specific server revision moved before showing the live notice. */
  check?: () => Promise<boolean>;
}

export interface ChangedWhileEditingWatcher {
  /** Show the shared notice immediately (`refused`: after a STALE_REVISION save refusal). */
  show: (refused?: boolean) => void;
  /** Clear any shown notice and cancel any in-flight live check. */
  clear: () => void;
  /** Handle a save refusal: on STALE_REVISION, show the shared notice and return true; else false. */
  refused: (e: unknown) => boolean;
  /** Unregister this form explicitly. */
  stop: () => void;
}

type ShownState = 'none' | 'live' | 'refused';
interface Entry {
  opts: ChangedWhileEditingOptions;
  shown: ShownState;
  checkId: number;
  show: (refused?: boolean) => void;
  clear: () => void;
}

const active = new Set<Entry>();
let generation = 0;

onSessionReset(() => {
  generation++;
  for (const entry of active) entry.clear();
  active.clear();
});

function matches(opts: ChangedWhileEditingOptions, changes: readonly LiveChange[] | null): boolean {
  if (changes === null) return true;
  return changes.some(c => opts.scopes.includes(c.scope) && (!opts.id || !c.id || c.id === opts.id));
}

/** Register an open settings/configuration form with the shared changed-while-editing notice. */
export function watchChangedWhileEditing(opts: ChangedWhileEditingOptions): ChangedWhileEditingWatcher {
  for (const existing of active) {
    if (existing.opts.slot === opts.slot) {
      existing.checkId++;
      active.delete(existing);
    }
  }
  const clear = () => {
    entry.shown = 'none';
    entry.checkId++;
    opts.slot.replaceChildren();
  };
  const show = (refused = false) => {
    if (!refused && entry.shown !== 'none' && opts.slot.children.length > 0) return;
    const message = refused
      ? `Someone else changed the ${opts.what}. Reload to see them; your changes here are not saved.`
      : `Someone else changed the ${opts.what} while you were editing. Reload to see the latest.`;
    const box = note(message, 'warning');
    box.setAttribute('role', refused ? 'alert' : 'status');
    const reload = button('Reload', async () => {
      const outcome = await opts.reload();
      if (outcome !== false) clear();
    }, 'secondary small');
    box.append(' ', reload);
    opts.slot.replaceChildren(box);
    if (typeof opts.slot.scrollIntoView === 'function') opts.slot.scrollIntoView({block: 'nearest'});
    entry.shown = refused ? 'refused' : 'live';
  };
  const entry: Entry = {opts, shown: 'none', checkId: 0, show, clear};
  active.add(entry);
  return {
    show,
    clear,
    refused(e: unknown) {
      if (!(e instanceof ApiError && e.code === 'STALE_REVISION')) return false;
      show(true);
      return true;
    },
    stop() {
      entry.checkId++;
      active.delete(entry);
    },
  };
}

/** Called when a live server pulse is deferred while the user is editing (`readerBusy` in app.ts).
 *  `changes === null` means an unscoped pulse (anything may have moved). */
export function notifyChangedWhileEditing(changes: readonly LiveChange[] | null): void {
  for (const entry of [...active]) {
    if (!entry.opts.slot.isConnected) {
      entry.checkId++;
      active.delete(entry);
      continue;
    }
    if (!matches(entry.opts, changes) || entry.shown !== 'none') continue;
    if (!entry.opts.check) {
      entry.show(false);
      continue;
    }
    const gen = generation, seq = ++entry.checkId;
    void Promise.resolve().then(() => entry.opts.check!()).then(moved => {
      if (!moved || !active.has(entry) || gen !== generation || entry.checkId !== seq || !entry.opts.slot.isConnected || entry.shown !== 'none') return;
      entry.show(false);
    }, () => { /* transient check error: a later pulse or STALE_REVISION on save still protects */ });
  }
}
