// Installed only by browser-test contexts. Event targets are read before app handlers can replace them.
({record, phoneQuery, phoneWidth, desktopWidth}) => {
  if (record && window !== window.top) return;
  const native = 'button,a[href],area[href],input:not([type=hidden]),select,textarea,summary,[contenteditable=true]';
  const focusable = '[tabindex]:not([tabindex^="-"]),[data-action],[onclick],audio[controls],video[controls],iframe,object,embed';
  const roles = 'button link menuitem menuitemcheckbox menuitemradio tab textbox searchbox combobox listbox option checkbox radio switch slider spinbutton scrollbar treeitem'.split(' ');
  const controls = [native, focusable, ...roles.map(role => `[role~=${role}]`)].join(',');
  const hasClick = node => typeof node.onclick === 'function';
  const isControl = node => node.matches(controls) || hasClick(node);
  const overlays = 'dialog[open],[role=dialog],.popover';
  const concealed = '[hidden],[inert],[aria-hidden=true],dialog:not([open])';
  const hiddenInMarkup = node => node.matches(concealed) ||
    node.style?.display === 'none' || node.style?.visibility === 'hidden';
  const hidden = node => hiddenInMarkup(node) ||
    getComputedStyle(node).display === 'none' || getComputedStyle(node).visibility === 'hidden';
  const visible = node => node.checkVisibility({visibilityProperty: true}) && !node.closest(concealed);
  const clean = text => text.replace(/\s+/g, ' ').trim();
  function words(node, isHidden, includeHidden = false) {
    if (node.nodeType === Node.TEXT_NODE) return node.textContent;
    if (!(node instanceof Element) || node.matches('script,style') || (!includeHidden && isHidden(node))) return '';
    return node.getAttribute('aria-label') || node.getAttribute('alt') ||
      [...node.childNodes].map(child => words(child, isHidden, includeHidden)).join('');
  }
  function name(node, isHidden = hidden) {
    const label = (node.getAttribute('aria-labelledby') || '').split(/\s+/).map(id => document.getElementById(id))
      .filter(Boolean).map(ref => words(ref, isHidden, isHidden(ref))).join(' ');
    const associated = [...(node.labels || [])].map(label => words(label, isHidden)).join(' ');
    const valueLabel = node.matches('input:is([type=button],[type=submit],[type=reset])');
    const fromContent = !node.matches('input,select,textarea,[contenteditable=true]') &&
      rolesFromContent.has(role(node));
    return clean(label || node.getAttribute('aria-label') || associated || node.getAttribute('alt') ||
      (fromContent ? words(node, isHidden) : '') || (valueLabel ? node.value : '') ||
      node.getAttribute('title') || node.getAttribute('placeholder') || '');
  }
  const rolesFromContent = new Set(['button', 'link', 'tab', 'menuitem', 'menuitemradio', 'menuitemcheckbox', 'radio', 'checkbox', 'switch', 'option', 'treeitem']);
  function role(node) {
    const declared = (node.getAttribute('role') || '').trim().split(/\s+/)[0];
    if (declared) return declared;
    if (node.matches('a[href],area[href]')) return 'link';
    if (node.matches('button,summary')) return 'button';
    if (node.matches('select')) return node.multiple || node.size > 1 ? 'listbox' : 'combobox';
    if (node.matches('textarea,[contenteditable=true]')) return 'textbox';
    if (!node.matches('input')) return {IMG:'img', TD:'cell', TH:node.scope === 'row' ? 'rowheader' : 'columnheader'}[node.tagName] || 'generic';
    if (node.matches('input[list]')) return 'combobox';
    return {button:'button', submit:'button', reset:'button', image:'button', file:'button',
      checkbox:'checkbox', radio:'radio', search:'searchbox', range:'slider', number:'spinbutton'}[node.type] || 'textbox';
  }
  const routetabs = new Set(['access', 'configuration', 'insights', 'system']);
  const phone = matchMedia(phoneQuery);
  const widthBucket = () => phone.matches ? phoneWidth : desktopWidth;
  function surface(isVisible = visible) {
    const main = document.getElementById('main');
    const login = document.querySelector('.login-form');
    const width = widthBucket();
    if (login && isVisible(login)) {
      const password = login.querySelector('input[type=password]');
      return {page:'sign-in', tab:password && isVisible(password) ? 'password' : '', width};
    }
    if (!main?.hasAttribute('data-loaded-view')) return null;
    const loaded = main.dataset.loadedView;
    const route = location.hash.slice(1).split('?')[0].split('/');
    const page = loaded === 'desktop-only' ? route[0] : loaded;
    const tab = loaded === 'desktop-only' ? 'desktop notice' : routetabs.has(page) ? main.dataset.loadedTab || '' : '';
    return {page, tab, width};
  }
  function scope(node, isHidden = hidden) {
    const overlay = node.closest('dialog,[role=dialog],[role=menu],.popover');
    const panel = node.closest('[role=tabpanel]:not(#page-tab-panel)');
    return {region:overlay ? name(overlay, isHidden) : '', panel:panel ? name(panel, isHidden) : ''};
  }
  const describeWith = (node, isHidden) => ({control_role:role(node), name:name(node, isHidden), ...scope(node, isHidden)});
  const describe = node => describeWith(node, hidden);
  function inventory() {
    const nodes = [...document.querySelectorAll('*')];
    const found = new Set(nodes.filter(node => isControl(node) && visible(node)));
    const missed = nodes.filter(node => (node.tabIndex >= 0 || hasClick(node) || node.hasAttribute('data-action')) &&
      !found.has(node) && visible(node));
    return {controls: [...found].map(describe), missed: missed.map(node => ({tag:node.localName, ...describe(node)}))};
  }
  const selectedTab = '[role=tab][aria-selected=true]:not([id^=page-tab-])';
  const tabs = () => [...document.querySelectorAll(selectedTab)]
    .filter(visible).map(node => ({name:name(node), group:name(node.closest('[role=tablist]') || node), ...scope(node)}));
  const declared = '[aria-haspopup]:not([aria-haspopup=false]),.mobile-menu,.search-trigger';
  const openers = (root = document, extra = '') => [...root.querySelectorAll(extra ? `${declared},${extra}` : declared)]
    .filter(node => visible(node) && !node.matches(':disabled,[aria-disabled=true],[aria-expanded=true]') &&
      (root !== document || !node.closest(overlays)));
  const popups = () => [...document.querySelectorAll(overlays)].filter(visible);
  const key = node => JSON.stringify(describe(node));
  async function probe(node) {
    const old = new Set(popups());
    // Toolbar and row commands may load a dialog's data before drawing it.
    const fetch = window.fetch;
    const reads = [];
    window.fetch = function (...args) {
      const reply = fetch.apply(this, args);
      reads.push(reply.then(response => response.clone().arrayBuffer()).catch(() => {}));
      return reply;
    };
    try {
      node.focus({preventScroll:true});
      node.click();
      for (const read of reads) await read;
      await new Promise(resolve => requestAnimationFrame(resolve));
      return popups().find(popup => !old.has(popup)) || null;
    } finally {
      window.fetch = fetch;
    }
  }
  window.__uiCoverage = {surface, describe, inventory, tabs, openers, popups, visible, key};
  if (!record) window.__uiCoverage.probe = probe;
  if (!record) return;

  let lastSurface;
  let scheduled = false;
  let pending = Promise.resolve();
  let rows = [];
  const send = (kind, location, detail) => rows.push([kind, {...location, ...detail}]);
  function deliver() {
    if (!rows.length) return pending;
    const batch = rows;
    rows = [];
    const recorded = window.__recordUiCoverage(batch);
    pending = Promise.all([pending, recorded]).then(() => {});
    return pending;
  }
  let visitOwed = false;
  function collect() {
    scheduled = false;
    if (visitOwed) {
      visitOwed = false;
      const location = surface();
      if (location) {
        lastSurface = location;
        send('visits', location, {tabs:tabs()});
      }
    }
    return deliver();
  }
  function schedule() {
    if (scheduled) return;
    scheduled = true;
    // Background tasks keep Playwright's virtual clock out of recorder scheduling.
    void scheduler.postTask(() => { if (scheduled) return collect(); }, {priority:'background'});
  }
  function scheduleVisit() {
    visitOwed = true;
    schedule();
  }
  const marker = '#main,.login-form,' + selectedTab;
  const hasMarker = node => node instanceof Element && (node.matches(marker) || node.querySelector(marker));
  function affectsVisit({target, type, attributeName, addedNodes, removedNodes}) {
    if (type === 'attributes') {
      return attributeName.startsWith('data-loaded-') ||
        target.matches('[role=tab],.login-form,.login-form *') || hasMarker(target);
    }
    return (target instanceof Element && target.closest('.login-form,[role=tab]')) ||
      [...addedNodes, ...removedNodes].some(hasMarker);
  }
  new MutationObserver(records => {
    if (records.some(affectsVisit)) scheduleVisit();
  }).observe(document, {subtree:true, childList:true, attributes:true,
    attributeFilter:['data-loaded-view','data-loaded-tab','aria-selected','hidden','open']});
  phone.addEventListener('change', scheduleVisit);
  scheduleVisit();

  const actionVisible = node => !hiddenInMarkup(node) && !node.closest(concealed);
  for (const type of ['click', 'input', 'change', 'keydown']) window.addEventListener(type, event => {
    // Playwright selectOption and fill on non-text fields dispatch input/change themselves.
    if ((type === 'click' || type === 'keydown') && !event.isTrusted) return;
    const node = event.composedPath().find(target => target instanceof Element && isControl(target));
    if (!node || !actionVisible(node)) return;
    // Capture markup before handlers can replace it. Style and layout reads would run ahead of those handlers.
    const location = surface(actionVisible) || (lastSurface && {...lastSurface, width:widthBucket()});
    if (location) {
      send('actions', location, describeWith(node, hiddenInMarkup));
      schedule();
    }
  }, {capture:true, passive:true});

  // A full navigation may leave before the next idle callback. Deliver only already captured rows on exit.
  window.addEventListener('pagehide', deliver);
  window.__uiCoverage.flush = collect;
}
