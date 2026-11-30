// Installed only by browser-test contexts. Event targets are read before app handlers can replace them.
({record, phoneQuery, phoneWidth, desktopWidth}) => {
  const native = 'button,a[href],area[href],input:not([type=hidden]),select,textarea,summary,[contenteditable=true]';
  const focusable = '[tabindex]:not([tabindex^="-"]),[data-action],[onclick],audio[controls],video[controls],iframe,object,embed';
  const roles = 'button link menuitem menuitemcheckbox menuitemradio tab textbox searchbox combobox listbox option checkbox radio switch slider spinbutton scrollbar treeitem'.split(' ');
  const controls = [native, focusable, ...roles.map(role => `[role~=${role}]`)].join(',');
  const hasClick = node => typeof node.onclick === 'function';
  const isControl = node => node.matches(controls) || hasClick(node);
  const overlays = 'dialog[open],[role=dialog],.popover';
  const hidden = node => node.matches('[hidden],[inert],[aria-hidden=true]') ||
    getComputedStyle(node).display === 'none' || getComputedStyle(node).visibility === 'hidden';
  const visible = node => node.checkVisibility({visibilityProperty: true}) &&
    !node.closest('[inert],[aria-hidden=true],dialog:not([open])');
  const clean = text => text.replace(/\s+/g, ' ').trim();
  function words(node, includeHidden = false) {
    if (node.nodeType === Node.TEXT_NODE) return node.textContent;
    if (!(node instanceof Element) || node.matches('script,style') || (!includeHidden && hidden(node))) return '';
    return node.getAttribute('aria-label') || node.getAttribute('alt') ||
      [...node.childNodes].map(child => words(child, includeHidden)).join('');
  }
  function name(node) {
    const label = (node.getAttribute('aria-labelledby') || '').split(/\s+/).map(id => document.getElementById(id))
      .filter(Boolean).map(ref => words(ref, hidden(ref))).join(' ');
    const associated = [...(node.labels || [])].map(label => words(label)).join(' ');
    const valueLabel = node.matches('input:is([type=button],[type=submit],[type=reset])');
    const fromContent = !node.matches('input,select,textarea,[contenteditable=true]') &&
      rolesFromContent.has(role(node));
    return clean(label || node.getAttribute('aria-label') || associated || node.getAttribute('alt') ||
      (fromContent ? words(node) : '') || (valueLabel ? node.value : '') ||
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
  const signIn = () => document.querySelector('.login-form')?.checkVisibility({visibilityProperty: true});
  function surface() {
    const main = document.querySelector('#main[data-loaded-view]');
    const width = widthBucket();
    if (signIn()) return {page:'sign-in', tab:document.querySelector('.login-form input[type=password]')?.checkVisibility() ? 'password' : '', width};
    if (!main) return null;
    const loaded = main.dataset.loadedView;
    const route = location.hash.slice(1).split('?')[0].split('/');
    const page = loaded === 'desktop-only' ? route[0] : loaded;
    const tab = loaded === 'desktop-only' ? 'desktop notice' : routetabs.has(page) ? main.dataset.loadedTab || '' : '';
    return {page, tab, width};
  }
  function scope(node) {
    const overlay = node.closest('dialog,[role=dialog],[role=menu],.popover');
    const panel = node.closest('[role=tabpanel]:not(#page-tab-panel)');
    return {region:overlay ? name(overlay) : '', panel:panel ? name(panel) : ''};
  }
  const describe = node => ({control_role:role(node), name:name(node), ...scope(node)});
  function inventory() {
    const nodes = [...document.querySelectorAll('*')];
    const found = new Set(nodes.filter(node => isControl(node) && visible(node)));
    const missed = nodes.filter(node => (node.tabIndex >= 0 || hasClick(node) || node.hasAttribute('data-action')) &&
      !found.has(node) && visible(node));
    return {controls: [...found].map(describe), missed: missed.map(node => ({tag:node.localName, ...describe(node)}))};
  }
  const tabs = () => [...document.querySelectorAll('[role=tab][aria-selected=true]:not([id^=page-tab-])')]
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
  window.__uiCoverage = {surface, describe, inventory, tabs, openers, popups, visible, key, probe};
  if (!record) return;

  let rolesHeld = [];
  const logged = new Set();
  let lastSurface;
  let accountRead = Promise.resolve();
  let pending = Promise.resolve();
  const send = (kind, location, detail) => {
    const entry = {...location, ...detail, roles:location.page === 'sign-in' ? [] : rolesHeld};
    const identity = JSON.stringify([kind, entry]);
    if (logged.has(identity)) return;
    logged.add(identity);
    pending = window.__recordUiCoverage(kind, entry);
  };
  function visit() {
    const location = surface();
    if (!location) return;
    lastSurface = location;
    send('visits', location, {tabs:tabs()});
  }
  // Observe the same account read as the app, including contexts restored from storage state.
  const fetch = window.fetch;
  window.fetch = function (...args) {
    const response = fetch.apply(this, args);
    if (typeof args[0] === 'string' && args[0].split('?')[0] === '/api/me') {
      accountRead = response.then(reply => {
        if (reply.ok) return reply.clone().json().then(account => { rolesHeld = account.roles || []; visit(); });
      }).catch(() => {});
    }
    return response;
  };
  new MutationObserver(visit).observe(document, {subtree:true, childList:true, attributes:true,
    attributeFilter:['data-loaded-view','data-loaded-tab','aria-selected','hidden']});
  window.addEventListener('resize', visit);
  for (const type of ['click', 'input', 'change', 'keydown']) window.addEventListener(type, event => {
    // Playwright selectOption and fill on non-text fields dispatch input/change themselves.
    if ((type === 'click' || type === 'keydown') && !event.isTrusted) return;
    const node = event.composedPath().find(node => node instanceof Element && isControl(node));
    const location = surface() || (lastSurface && {...lastSurface, width:widthBucket()});
    if (node && location && visible(node)) send('actions', location, describe(node));
  }, true);
  window.__uiCoverage.flush = async () => { await accountRead; await pending; };
}
