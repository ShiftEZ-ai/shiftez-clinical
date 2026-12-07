import {request} from './api.js';
import {button, byLabel, el, select, type Choice} from './dom.js';
import {showDay} from './date_picker.js';
import {selectSearch} from './picker.js';
import type {PeoplePickerPage} from './generated.js';

type SharedPick = {id: string; name: string};

/** Other departments' matches for a search. The person saved in this field stays choosable after picking someone else:
 *  the server keeps a saved reference in its own slot, so a same-name namesake never blocks it. */
export function searchChoices(people: PeoplePickerPage['people'], saved?: string): Choice[] {
  return people.map(({id, name, ambiguous}) => ({
    value: id, label: name, disabled: ambiguous !== false && id !== saved,
    hint: ambiguous === false ? 'Other department' : 'Other department · More than one person has this name',
  }));
}

/** `settled` runs after each people list for the current day finishes loading or fails, including a retry, so the form
 *  can check its draft again. */
export function peoplePickerScope(workspace?: string, localChoices?: (day?: string) => Choice[], shift?: string,
  settled?: () => void) {
  const fields = new Set<{draw: () => void; sharedPick: () => SharedPick | undefined}>();
  const message = el('span', {role: 'status'});
  const retry = button('Retry people list', () => load(day), 'link-button');
  const status = el('div', {class: 'hint span-2'}, message, retry);
  let day: string | undefined, state: 'empty' | 'loading' | 'ready' | 'failed' = 'empty';
  let choices: Choice[] = [], sharing = false, pending: AbortController | undefined;
  let retained = new Map<string, string>(), savedNames: Record<string, string> = {};

  function draw() {
    message.textContent = state === 'failed' ? 'Could not load people.' : state === 'loading' ? 'Loading people…' : '';
    retry.hidden = state !== 'failed';
    status.hidden = !message.textContent;
    for (const field of fields) field.draw();
  }

  const url = (offset: number, q = '') => {
    const params = new URLSearchParams({offset: String(offset)});
    if (workspace && day) { params.set('workspace_id', workspace); params.set('day', day); }
    if (q) params.set('q', q);
    else if (shift && !offset) params.set('shift_id', shift);
    return '/api/people-picker?' + params;
  };

  async function load(on?: string) {
    if (day === on && (state === 'loading' || state === 'ready')) return;
    day = on;
    pending?.abort();
    if (workspace && !day) { state = 'empty'; draw(); settled?.(); return; }
    const load = new AbortController();
    pending = load;
    state = 'loading';
    draw();
    try {
      const readPage = (offset: number, q = '') => request<PeoplePickerPage>(url(offset, q), {signal: load.signal});
      const local = new Map((localChoices?.(on) || []).map(choice => [choice.value, choice]));
      const loaded: Choice[] = [];
      let page: PeoplePickerPage;
      do {
        page = await readPage(loaded.length);
        if (load.signal.aborted) return;
        if (page.saved_people) savedNames = page.saved_people;
        loaded.push(...page.people.map(({id, name}) => ({...local.get(id), value: id, label: name})));
      } while (page.has_more);

      // Reuse the scoped name search for existing picks, without adding an ID lookup.
      const selected = new Map<string, string>();
      if (page.sharing) {
        const localIds = new Set(loaded.map(choice => choice.value));
        for (const field of fields) {
          const pick = field.sharedPick();
          if (pick && !localIds.has(pick.id)) selected.set(pick.id, pick.name);
        }
      }
      const fresh = new Map<string, string>();
      await Promise.all([...selected].map(async ([id, name]) => {
        let offset = 0;
        while (!load.signal.aborted) {
          const result = await readPage(offset, name);
          const match = result.people.find(person => person.id === id);
          if (match) {
            if (match.ambiguous === false) fresh.set(id, match.name);
            return;
          }
          if (!result.has_more) return;
          offset += result.people.length;
        }
      }));
      if (load.signal.aborted) return;
      choices = loaded.sort(byLabel);
      retained = fresh;
      sharing = page.sharing;
      state = 'ready';
    } catch {
      if (load.signal.aborted) return;
      state = 'failed';
    }
    draw();
    settled?.();
  }

  function picker(label: string, {value = '', saved, required = true, emptyLabel}: {
    value?: string; saved?: Choice; required?: boolean; emptyLabel?: string;
  } = {}) {
    const field = select(label, saved ? [saved] : [], value, required, emptyLabel);
    let current = value, cleared = '';
    let sharedPick: SharedPick | undefined;
    const warning = el('small', {class: 'hint', id: field.input.id + '-membership', 'aria-live': 'polite'});
    field.wrap.append(warning);
    field.input.setAttribute('aria-describedby', warning.id);
    const explain = () => {
      warning.textContent = cleared || (state === 'ready' && day && current && current === saved?.value && !choices.some(c => c.value === current)
        ? `Not a current department member on ${showDay(day)}.` : '');
      warning.hidden = !warning.textContent;
    };
    const closePicker = selectSearch(field.input, () => state === 'ready' && sharing ? async query => {
      const {people, has_more} = await request<PeoplePickerPage>(url(0, query));
      return {choices: searchChoices(people, saved?.value), more: has_more};
    } : undefined);
    const drawField = () => {
      closePicker();
      field.input.disabled = state !== 'ready';
      if (state === 'ready') {
        const before = field.input.value;
        const nameBefore = field.input.selectedOptions[0]?.label;
        const next = select(label, choices, current, required, emptyLabel).input;
        const remoteName = sharedPick && retained.get(current);
        const keptName = saved && current === saved.value ? savedNames[current] || saved.label : remoteName;
        if (keptName && !Array.from(next.options).some(option => option.value === current)) {
          const option = new Option(keptName, current);
          option.dataset.searchOnly = '';
          next.add(option);
        }
        const selected = current;
        if (current && !Array.from(next.options).some(option => option.value === current)) {
          current = '';
          sharedPick = undefined;
        }
        if (required && !current && !Array.from(next.options).some(option => option.value === ''))
          next.prepend(el('option', {value: '', disabled: true, hidden: true}, 'Choose…'));
        if (sharedPick) sharedPick.name = remoteName || choices.find(choice => choice.value === current)?.label || sharedPick.name;
        field.input.replaceChildren(...Array.from(next.children));
        field.input.value = current;
        const renamed = current && nameBefore !== field.input.selectedOptions[0]?.label;
        if ((before !== current || renamed) && field.input.isConnected)
          field.input.dispatchEvent(new Event('change', {bubbles: true}));
        if (selected && !current && day)
          cleared = `${nameBefore || 'The selected person'} is unavailable on ${showDay(day)}. The selection was cleared.`;
      }
      explain();
    };
    field.input.addEventListener('change', () => {
      current = field.input.value;
      const option = field.input.selectedOptions[0];
      if (option?.dataset.searchOnly !== undefined && current !== saved?.value) sharedPick = {id: current, name: option.label};
      else if (sharedPick?.id !== current) sharedPick = undefined;
      cleared = '';
      explain();
    });
    const tracked = {draw: drawField, sharedPick: () => sharedPick};
    fields.add(tracked);
    drawField();
    return {...field, dispose: () => { closePicker(); fields.delete(tracked); }};
  }

  const ready = (on?: string) => state === 'ready' && on === day;

  function requireReady(on?: string) {
    if (!ready(on)) throw new Error(state === 'failed' ? 'Retry the people list before saving.' : 'Load the people list before saving.');
  }

  draw();
  return {picker, load, status, ready, requireReady};
}
