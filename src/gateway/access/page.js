// The Permissions page: pick a client, then switch each service's tools on or off for it.
'use strict';

let data;
let current;            // client id being edited
let slug;               // service shown
let note = '';          // last thing that happened, shown in the save bar
const open = { read: false, change: true, delete: true };
const draft = new Map();  // client id -> Set of tool names switched on
const saved = new Map();  // client id -> Set as stored on the gateway
const $ = selector => document.querySelector(selector);
const api = (method, url, body) => request(method, url, data?.csrf, body);
const BUCKETS = [['read', 'Read'], ['change', 'Change'], ['delete', 'Delete']];
const plural = (n, word) => `${n} ${n === 1 ? word : `${word}s`}`;

const personal = () => data.connectors.filter(c => c.access_mode !== 'authenticated_shared');
const service = () => personal().find(c => c.slug === slug);
const telegramTools = () => new Set((data.connectors.find(c => c.slug === 'telegram')?.tools || []).map(t => t.name));
const clientName = id => data.grants.find(g => g.client_id === id)?.name || (id === data.target && data.target_name) || id;
const on = () => draft.get(current);

function differences(id) {
  const a = draft.get(id), b = saved.get(id);
  return [...a].filter(x => !b.has(x)).length + [...b].filter(x => !a.has(x)).length;
}
const pending = () => [...draft.keys()].reduce((sum, id) => sum + differences(id), 0);

function set(names, value) {
  note = '';
  for (const name of names) if (value) on().add(name); else on().delete(name);
  render();
}

function clientTabs() {
  const ids = [...draft.keys()];
  const box = $('#clients');
  box.hidden = !ids.length;
  box.replaceChildren(...ids.map(id => el('button', { type: 'button', text: clientName(id),
    'aria-pressed': String(id === current), onclick: () => { current = id; note = ''; render(); } })));
}

const countLine = c => (c.slug === 'telegram' ? 'per channel'
  : `${c.tools.filter(t => on().has(t.name)).length} of ${c.tools.length}`);

function serviceList() {
  $('#services').replaceChildren(...personal().map(c => el('button', { type: 'button',
    'aria-pressed': String(c.slug === slug), onclick: () => pick(c.slug) },
    el('span', { text: c.name }), el('span', { text: countLine(c) }))));
  const select = $('#service');
  select.replaceChildren(...personal().map(c => el('option', { value: c.slug,
    text: `${c.name} (${c.slug === 'telegram' ? countLine(c) : `${countLine(c)} on`})` })));
  select.value = slug;
}

function pick(next) {
  slug = next;
  $('#search').value = '';
  render();
}

function tierSelect(tool) {
  const value = data.risk[tool.name] || tool.default_tier;
  const select = el('select', { class: `mode ${value === 'medium' ? 'ask' : ''}`, 'aria-label': `When ${tool.title} runs` },
    el('option', { value: 'medium', text: 'Asks me first' }), el('option', { value: 'low', text: 'Runs directly' }));
  select.value = value;
  select.addEventListener('change', async () => {
    select.disabled = true;
    try {
      await api('PUT', '/api/tool-risk', { tool: tool.name, tier: select.value });
      data.risk[tool.name] = select.value;
      note = `${tool.title} ${select.value === 'medium' ? 'will ask you first' : 'will run directly'}.`;
    } catch { toast('Could not change that. Refresh and try again.', true); }
    render();
  });
  return select;
}

function toolRow(tool) {
  const selected = on().has(tool.name);
  return el('div', { class: 'tool' },
    el('div', { class: 'tool-copy' }, el('strong', { text: tool.title }),
      el('small', { text: tool.summary || tool.description })),
    el('div', { class: 'tool-controls' }, tool.default_tier ? tierSelect(tool) : null,
      toggle(selected, tool.title, () => set([tool.name], !selected))));
}

function groups(connector) {
  const words = $('#search').value.trim().toLowerCase();
  return BUCKETS.map(([key, label]) => {
    const all = connector.tools.filter(t => t.bucket === key);
    const hit = all.filter(t => !words || `${t.title} ${t.summary} ${t.name}`.toLowerCase().includes(words));
    if (!hit.length) return null;
    const count = all.filter(t => on().has(t.name)).length;
    const shown = Boolean(words) || open[key];
    const head = el('button', { type: 'button', class: 'kind-toggle', 'aria-expanded': String(shown),
      'data-kind': key, onclick: () => { open[key] = !open[key]; render(); } },
      icon('right', 18), el('span', { text: label }), el('span', { class: 'count', text: `${count} of ${all.length} on` }));
    const state = count === all.length ? true : count ? 'mixed' : false;
    return el('div', { class: 'kind' },
      el('div', { class: 'kind-head' }, head,
        toggle(state, `Allow every tool in ${label}`, () => set(all.map(t => t.name), count !== all.length))),
      shown ? hit.map(toolRow) : null);
  }).filter(Boolean);
}

function panel() {
  const connector = service();
  const telegram = connector.slug === 'telegram';
  $('#title').textContent = connector.name;
  const count = connector.tools.filter(t => on().has(t.name)).length;
  $('#sub').textContent = telegram ? `Set channel by channel for ${clientName(current)}`
    : `${count} of ${plural(connector.tools.length, 'tool')} on for ${clientName(current)}`;
  for (const id of ['#bulk', '#search', '#note', '#save-bar']) $(id).hidden = telegram;
  if (telegram) {
    $('#save-bar').hidden = !pending();
    $('#tools').replaceChildren(el('div', { class: 'panel-body' },
      el('p', { text: `Choose channel by channel whether ${clientName(current)} can read, send, edit, delete and react. New channels start as read only.` }),
      button('Set channel permissions', 'primary', openChannels)));
    return;
  }
  const list = groups(connector);
  $('#tools').replaceChildren(...list);
  if (!list.length) {
    $('#tools').append(el('p', { class: 'panel-note',
      text: `No tool in ${connector.name} matches “${$('#search').value.trim()}”.` }));
  }
}

function saveBar() {
  const changes = pending();
  $('#state').textContent = changes ? `${plural(changes, 'change')} not saved` : (note || 'Everything is saved.');
  $('#save').disabled = $('#discard').disabled = !changes;
}

function render() {
  if (!data) return;
  const list = personal();
  const notice = $('#notice');
  clientTabs();
  notice.hidden = Boolean(current && list.length);
  if (!list.length) {
    $('#clients').hidden = true;
    notice.textContent = 'These tools serve the same data to every signed-in user, so there is nothing to set.';
  } else if (!current) {
    notice.textContent = 'No client is connected yet. Open the permissions link from your MCP client to get started.';
  }
  const ready = Boolean(current && list.length);
  $('#editor').hidden = $('#remove').hidden = !ready;
  if (!ready) return;
  if (!service()) slug = list[0].slug;
  // Rebuilding moves focus to the page, so put it back on the same control.
  const active = document.activeElement;
  const label = active?.getAttribute('aria-label') || active?.getAttribute('data-kind');
  serviceList();
  panel();
  saveBar();
  if (label && !active.isConnected) {
    document.querySelector(`[aria-label="${CSS.escape(label)}"], [data-kind="${CSS.escape(label)}"]`)?.focus();
  }
  const where = data.scoped ? list[0].name : 'every service';
  $('#remove-text').textContent = `Stop using ${clientName(current)}? This switches off every tool it has in ${where}.`;
  $('#revoke').textContent = `Remove ${clientName(current)}`;
  $('#revoke').disabled = !data.grants.some(g => g.client_id === current && !g.revoked);
}

// Unsaved choices are kept across a reload, except for the client just saved or removed.
async function load(forget = []) {
  data = await request('GET', '/api/access');
  data.risk ||= {};
  const ids = new Set(data.grants.map(g => g.client_id));
  if (data.target) ids.add(data.target);
  for (const id of ids) {
    const stored = new Set(data.grants.find(g => g.client_id === id && !g.revoked)?.tools || []);
    if (forget.includes(id) || !draft.has(id) || !differences(id)) draft.set(id, new Set(stored));
    saved.set(id, stored);
  }
  for (const id of draft.keys()) if (!ids.has(id)) { draft.delete(id); saved.delete(id); }
  if (data.target) current = data.target;
  else if (!ids.has(current)) current = data.grants.find(g => !g.revoked)?.client_id || [...ids][0];
  renderHeader('Permissions', data.account);
  render();
}

async function save() {
  const changed = [...draft.keys()].filter(differences);
  // Telegram is set on its own screen: keep whatever is stored for it now.
  const fresh = await api('GET', '/api/access');
  const telegram = telegramTools();
  for (const id of changed) {
    const stored = fresh.grants.find(g => g.client_id === id && !g.revoked)?.tools || [];
    const tools = [...[...draft.get(id)].filter(t => !telegram.has(t)), ...stored.filter(t => telegram.has(t))];
    await api('PUT', `/api/access/${encodeURIComponent(id)}`, { tools });
    note = `Saved. Reconnect ${clientName(id)} to refresh its tools.`;
    await load([id]);
  }
}

async function openChannels() {
  // The channel screen lists approved clients, so approve this one first if it is new.
  if (!data.grants.some(g => g.client_id === current && !g.revoked)) {
    try { await api('PUT', `/api/access/${encodeURIComponent(current)}`, { tools: [...on()] }); }
    catch (error) { toast(error.message, true); return; }
    await load([current]);
  }
  window.location.href = '/connections#telegram';
}

const bulk = (value, filter = () => true) => set(service().tools.filter(filter).map(t => t.name), value);
$('#all-read').addEventListener('click', () => bulk(true, t => t.bucket === 'read'));
$('#all-on').addEventListener('click', () => bulk(true));
$('#all-off').addEventListener('click', () => bulk(false));
$('#search').addEventListener('input', render);
$('#service').addEventListener('change', event => pick(event.target.value));
$('#discard').addEventListener('click', () => {
  for (const id of draft.keys()) draft.set(id, new Set(saved.get(id)));
  note = '';
  render();
});
$('#save').addEventListener('click', async () => {
  $('#save').disabled = true;
  try { await save(); }
  catch (error) { toast(error.message, true); render(); }
});
$('#revoke').addEventListener('click', async () => {
  const id = current, name = clientName(id);
  const where = data.scoped ? personal()[0].name : 'every service';
  if (!await confirmDialog({ title: `Remove ${name}?`, body: `This switches off every tool it has in ${where}.`,
    confirm: `Remove ${name}`, cancel: 'Keep it', danger: true })) return;
  try {
    await api('DELETE', `/api/access/${encodeURIComponent(id)}`);
    note = `Access removed for ${name}.`;
    await load([id]);
  } catch (error) { toast(error.message, true); }
});
window.addEventListener('beforeunload', event => {
  if (data && pending()) event.preventDefault();
});

load().catch(error => {
  if (error.status === 401) { window.location.href = '/access/login'; return; }
  const notice = $('#notice');
  notice.textContent = error.status === 400 ? 'Open a fresh permissions link from your MCP client.'
    : 'Could not load permissions. Sign in again and retry.';
  notice.hidden = false;
});
