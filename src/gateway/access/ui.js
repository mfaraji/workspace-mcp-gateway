// Shared by the permission pages: elements, icons, the header, requests and dialogs.
// Everything from the server is placed with textContent; no HTML strings are parsed.
'use strict';

const SVG_NS = 'http://www.w3.org/2000/svg';
const ICONS = {
  mail: 'M3 7a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2zM3.5 7l8.5 6 8.5-6',
  calendar: 'M4 7a2 2 0 0 1 2-2h12a2 2 0 0 1 2 2v11a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2zM4 10h16M8 3v4M16 3v4',
  folder: 'M3 7a2 2 0 0 1 2-2h4l2 2.5h8a2 2 0 0 1 2 2V17a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z',
  tasks: 'M4 7l1.8 1.8L9 5.5M4 16l1.8 1.8L9 14.5M12 7.5h8M12 16.5h8',
  bill: 'M6 3h12v18l-3-2-3 2-3-2-3 2zM9.5 8h5M9.5 12h5',
  trend: 'M4 17l5.5-6 4 3.5L20 7M15 7h5v5',
  send: 'M21 4L3 11l6.5 2.5L12 20zM21 4L9.5 13.5',
  gym: 'M7 7v10M4 9.5v5M17 7v10M20 9.5v5M7 12h10',
  book: 'M5 4h11a3 3 0 0 1 3 3v13H8a3 3 0 0 1-3-3zM9 8.5h6M9 12h6',
  swap: 'M4 9h15l-4-4M20 15H5l4 4',
  search: 'M4.5 11a6.5 6.5 0 1 0 13 0a6.5 6.5 0 1 0-13 0M16 16l4.5 4.5',
  copy: 'M9 11a2 2 0 0 1 2-2h7a2 2 0 0 1 2 2v7a2 2 0 0 1-2 2h-7a2 2 0 0 1-2-2zM15 9V6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v7a2 2 0 0 0 2 2h3',
  x: 'M6 6l12 12M18 6L6 18',
  right: 'M9 5l7 7-7 7',
  plus: 'M12 5v14M5 12h14',
  chat: 'M4 5h16v11H9l-5 4z'
};
const CONNECTOR_ICONS = {
  gmail: 'mail', calendar: 'calendar', drive: 'folder', tasks: 'tasks', apex: 'bill',
  'apex-wealth': 'trend', 'apex-sandbox': 'trend', 'horizon-research': 'trend', telegram: 'send', fitness: 'gym', recipes: 'book', finance: 'swap',
  web: 'search'
};

function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (value === undefined || value === null || value === false) continue;
    if (key === 'class') node.className = value;
    else if (key === 'text') node.textContent = value;
    else if (key.startsWith('on')) node.addEventListener(key.slice(2), value);
    else if (key.startsWith('aria-') || key === 'role' || key === 'for' || key === 'form') node.setAttribute(key, value);
    else node[key] = value;
  }
  node.append(...children.flat().filter(child => child !== null && child !== undefined && child !== false));
  return node;
}

function svg(tag, attrs, ...children) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
  node.append(...children);
  return node;
}

function icon(name, size = 20) {
  return svg('svg', { class: 'icon', width: size, height: size, viewBox: '0 0 24 24', fill: 'none',
    stroke: 'currentColor', 'stroke-width': '1.8', 'stroke-linecap': 'round',
    'stroke-linejoin': 'round', 'aria-hidden': 'true' }, svg('path', { d: ICONS[name] || ICONS.chat }));
}

// A connection's state drawn as a socket: plugged, loose or empty.
function jack(state) {
  const color = { on: '#2340D0', warn: '#F0AE1E', off: '#8490AB' }[state];
  const ring = { cx: 13, cy: 13, r: 11, stroke: color, 'stroke-width': 2.2 };
  if (state === 'off') ring['stroke-dasharray'] = '3 3.2';
  const node = svg('svg', { class: 'icon', width: 26, height: 26, viewBox: '0 0 26 26', fill: 'none',
    'aria-hidden': 'true' }, svg('circle', ring));
  if (state === 'on') node.append(svg('circle', { cx: 13, cy: 13, r: 6, fill: color }));
  if (state === 'warn') node.append(svg('path', { d: 'M13 7a6 6 0 0 1 0 12z', fill: color }));
  return node;
}

function brand() {
  return el('div', { class: 'brand' }, svg('svg', { class: 'icon', width: 30, height: 30,
    viewBox: '0 0 30 30', 'aria-hidden': 'true' },
    svg('rect', { width: 30, height: 30, rx: 8, fill: '#111A33' }),
    svg('path', { d: 'M9 11v4a6 6 0 0 0 12 0v-4', fill: 'none', stroke: '#F0AE1E',
      'stroke-width': 2.6, 'stroke-linecap': 'round' }),
    svg('circle', { cx: 9, cy: 9.5, r: 2.8, fill: '#fff' }),
    svg('circle', { cx: 21, cy: 9.5, r: 2.8, fill: '#fff' })), 'Workspace');
}

function renderHeader(current, account) {
  const link = (name, href) => el('a', { href, text: name, 'aria-current': current === name ? 'page' : undefined });
  document.querySelector('#top').replaceChildren(el('div', { class: 'top-in' }, brand(),
    el('nav', { 'aria-label': 'Main' }, link('Connections', '/connections'), link('Permissions', '/access')),
    account ? el('span', { class: 'who-am-i', text: account }) : null));
}

function button(label, kind, onclick, extra = {}) {
  return el('button', { type: 'button', class: `btn${kind ? ` ${kind}` : ''}`, onclick, ...extra }, label);
}

function toggle(state, label, onclick) {
  return el('button', { type: 'button', class: 'switch', role: 'switch', 'aria-label': label,
    'aria-checked': String(state), onclick }, el('span'));
}

let toastTimer;
function toast(text, error = false) {
  const node = document.querySelector('#status');
  node.textContent = text;
  node.className = `toast${error ? ' error' : ''}`;
  clearTimeout(toastTimer);
  if (text && !error) toastTimer = setTimeout(() => { node.textContent = ''; }, 5000);
}

async function request(method, url, csrf, body) {
  const response = await fetch(url, {
    method,
    cache: 'no-store',
    headers: { ...(csrf ? { 'X-CSRF-Token': csrf } : {}), ...(body ? { 'Content-Type': 'application/json' } : {}) },
    body: body ? JSON.stringify(body) : undefined
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) {
    const detail = typeof data.detail === 'string' ? data.detail
      : Array.isArray(data.detail) ? data.detail.map(x => x.msg).join('; ') : '';
    const error = Error(detail || data.error || `Request failed (${response.status})`);
    error.status = response.status;
    throw error;
  }
  return data;
}

// A modal. `build(close)` returns its content; closing removes it.
function openDialog(label, build, size = '', onEscape = null) {
  const node = el('dialog', { class: size, 'aria-label': label });
  const close = () => { node.close(); node.remove(); };
  node.addEventListener('cancel', event => { event.preventDefault(); close(); if (onEscape) onEscape(); });
  node.append(el('div', { class: 'dialog-in' }, build(close)));
  document.body.append(node);
  node.showModal();
  return { node, close };
}

function confirmDialog({ title, body, confirm, cancel = 'Cancel', danger = false }) {
  return new Promise(resolve => {
    openDialog(title, close => {
      const done = value => { close(); resolve(value); };
      return [el('h2', { text: title }), el('p', { class: 'muted', text: body }),
        el('div', { class: 'row-buttons' },
          button(confirm, danger ? 'danger' : 'primary', () => done(true)),
          button(cancel, '', () => done(false), { autofocus: true }))];
    }, 'small', () => resolve(false));
  });
}
