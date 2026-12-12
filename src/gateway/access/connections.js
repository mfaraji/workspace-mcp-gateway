let csrf = '';
const cards = document.querySelector('#cards');
const statusLine = document.querySelector('#status');
const noticeLine = document.querySelector('#notice');
const labels = {
  connected: 'Connected',
  not_connected: 'Not connected',
  reauth_required: 'Needs reauthorization',
  available: 'Available',
  not_configured: 'Not configured'
};

function message(text, error = false) {
  statusLine.textContent = text;
  statusLine.classList.toggle('error', error);
}

function el(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children);
  return node;
}

async function call(method, url, body) {
  return (await request(method, url, body)).json().catch(() => ({}));
}

async function request(method, url, body) {
  const response = await fetch(url, {
    method,
    headers: { 'X-CSRF-Token': csrf, ...(body ? { 'Content-Type': 'application/json' } : {}) },
    body: body ? JSON.stringify(body) : undefined
  });
  if (!response.ok) {
    let detail = '';
    try {
      const d = (await response.json()).detail;
      detail = typeof d === 'string' ? d : Array.isArray(d) ? d.map(x => x.msg).join('; ') : '';
    } catch { /* ignore */ }
    throw Error(detail || `Request failed (${response.status})`);
  }
  return response;
}

async function act(label, fn) {
  message(`${label}…`);
  try {
    await fn();
    message(`${label} done.`);
    await load();
  } catch (error) {
    message(error.message, true);
  }
}

function inputRow(c, placeholder, send) {
  const input = el('input', { type: 'password', placeholder, autocomplete: 'off' });
  const row = el('div', { className: 'inline-form' }, input,
    el('button', { className: 'primary', textContent: 'Save' }),
    el('button', { className: 'text-button', textContent: 'Cancel' }));
  const [save, cancel] = row.querySelectorAll('button');
  save.onclick = () => input.value.trim() && act(`Saving ${c.name}`, () => send(input.value.trim()));
  cancel.onclick = () => row.remove();
  return row;
}

const POOL = '/api/web-search/tokens';
const PROVIDERS = ['tavily', 'firecrawl', 'exa', 'linkup'];

function poolNote(panel, text, error = false) {
  const note = panel.querySelector('.pool-note');
  note.textContent = text;
  note.classList.toggle('error', error);
}

// Runs a pool action, refreshes only the pool list (the panel stays open) and reports inline.
async function poolAct(panel, label, fn) {
  poolNote(panel, `${label}…`);
  try {
    await fn();
    await refreshPool(panel);
    poolNote(panel, `${label} done.`);
    return true;
  } catch (error) {
    poolNote(panel, error.message, true);
    return false;
  }
}

function poolRow(t, panel) {
  const group = t.source === 'env' ? (t.backup ? 'set in .env · backup' : 'set in .env') : 'added here';
  const budget = t.limit ? `${t.used} / ${t.limit} ${t.unit}` : `${t.used} ${t.unit}`;
  const until = t.until ? ` until ${t.until.slice(0, 16).replace('T', ' ')}Z` : '';
  const row = el('li', { className: 'pool-row' },
    el('span', { className: 'pool-name', textContent: `${t.provider} · ${t.nickname}` }),
    el('span', { className: 'muted', textContent: group }),
    el('span', { className: `pill ${t.status === 'working' ? 'available' : 'reauth_required'}`,
      textContent: t.status.replace(/_/g, ' ') + until }),
    el('span', { className: 'muted', textContent: `${budget} this month` }));
  const path = `${POOL}/${encodeURIComponent(t.provider)}/${encodeURIComponent(t.nickname)}`;
  if (t.status !== 'working') {
    row.append(el('button', { type: 'button', className: 'secondary', textContent: 'Reset',
      onclick: () => poolAct(panel, 'Resetting token', () => call('POST', `${path}/reset`)) }));
  }
  if (t.source === 'ui') {
    row.append(el('button', { type: 'button', className: 'secondary danger', textContent: 'Remove',
      onclick: () => confirm(`Remove ${t.provider} token ${t.nickname}?`)
        && poolAct(panel, 'Removing token', () => call('DELETE', path)) }));
  }
  return row;
}

async function refreshPool(panel) {
  const response = await fetch(POOL, { cache: 'no-store' });
  if (!response.ok) throw Error('Could not load tokens.');
  const { tokens } = await response.json();
  panel.querySelector('.pool-list').replaceChildren(...(tokens.length
    ? tokens.map(t => poolRow(t, panel))
    : [el('li', { className: 'muted', textContent: 'No tokens yet.' })]));
}

async function openPool(card) {
  const existing = card.querySelector('.pool');
  if (existing) { existing.remove(); return; }
  const provider = el('select', { required: true },
    ...PROVIDERS.map(p => el('option', { value: p, textContent: p })));
  const nickname = el('input', { type: 'text', placeholder: 'Nickname (e.g. second)',
    autocomplete: 'off', maxLength: 64 });
  const token = el('input', { type: 'password', placeholder: 'API token',
    autocomplete: 'new-password', maxLength: 512 });
  const form = el('form', { className: 'inline-form', noValidate: true }, provider, nickname, token,
    el('button', { type: 'submit', className: 'primary', textContent: 'Add token' }));
  const panel = el('div', { className: 'pool' },
    el('ul', { className: 'pool-list' }, el('li', { className: 'muted', textContent: 'Loading…' })),
    el('p', { className: 'pool-note', role: 'status' }),
    form,
    el('p', { className: 'muted pool-hint',
      textContent: 'Nickname: lowercase letters, digits, - or _, starting with a letter. '
        + 'Use a key from a separate account: quota is per account.' }));
  form.onsubmit = async event => {
    event.preventDefault();
    const name = nickname.value.trim().toLowerCase();
    const secret = token.value.trim();
    if (!name || !secret) { poolNote(panel, 'Enter a nickname and an API token.', true); return; }
    if (secret.length < 10) { poolNote(panel, 'That token looks too short.', true); return; }
    const added = await poolAct(panel, 'Adding token', () =>
      call('POST', POOL, { provider: provider.value, nickname: name, token: secret }));
    if (added) { nickname.value = ''; token.value = ''; }
  };
  card.append(panel);
  panel.scrollIntoView?.({ block: 'nearest' });
  try { await refreshPool(panel); } catch (error) { poolNote(panel, error.message, true); }
}

function actions(c, card) {
  const box = el('div', { className: 'card-actions' });
  const connected = c.status === 'connected';
  if (c.action === 'oauth') {
    const product = encodeURIComponent(c.oauth_product || c.slug);
    box.append(el('a', {
      className: 'primary link-button',
      href: `/oauth/google/start?product=${product}`,
      textContent: c.bundle ? 'Connect an account to all'
        : (c.accounts && c.accounts.length ? 'Add account' : 'Connect')
    }));
  } else if (c.action === 'bot_token') {
    box.append(el('button', {
      className: 'secondary', textContent: connected ? 'Replace bot' : 'Connect bot',
      onclick: () => card.append(inputRow(c, 'Paste bot token',
        token => call('PUT', '/api/telegram/connection', { bot_token: token })))
    }));
    if (connected) {
      box.append(el('button', {
        className: 'text-button', textContent: 'Disconnect',
        onclick: () => act('Disconnecting Telegram', () => call('DELETE', '/api/telegram/connection'))
      }));
    }
  } else if (c.action === 'token_pool') {
    box.append(el('button', { className: 'secondary', textContent: 'Manage search tokens',
      onclick: () => openPool(card) }));
  } else if (c.action === 'api_key') {
    const path = `/api/${encodeURIComponent(c.slug)}/connection`;
    box.append(el('button', {
      className: 'secondary', textContent: connected ? 'Replace API key' : 'Connect',
      onclick: () => card.append(inputRow(c, 'Paste API key',
        key => call('PUT', path, { api_key: key })))
    }));
    if (connected) {
      box.append(el('button', {
        className: 'text-button', textContent: 'Disconnect',
        onclick: () => act(`Disconnecting ${c.name || c.slug}`, () => call('DELETE', path))
      }));
    }
  }
  return box;
}

function sharingSummary(sharing, kind) {
  if (!sharing) return '';
  if (kind === 'drive') {
    if (sharing.mode !== 'folders') return 'Sharing: whole Drive';
    return sharing.folders.length
      ? `Sharing folders: ${sharing.folders.map(f => f.name).join(', ')}`
      : 'Sharing: nothing (no folder chosen)';
  }
  return sharing.mode === 'all' ? 'Sharing: all mail' : `Sharing: ${sharing.labels.join(', ')}`;
}

async function openDriveSharing(a, row) {
  const existing = row.querySelector('.sharing-panel');
  if (existing) { existing.remove(); return; }
  const base = `/oauth/google/connections/${encodeURIComponent(a.id)}`;
  const response = await fetch(`${base}/drive-sharing`, { cache: 'no-store' });
  if (!response.ok) { message('Could not load Drive sharing. Reconnect Google Drive and try again.', true); return; }
  const data = await response.json();
  const chosen = new Map(data.sharing.folders.map(f => [f.id, f.name]));
  const panel = el('div', { className: 'sharing-panel' });
  const name = `drive-mode-${a.id}`;
  const specific = el('input', { type: 'radio', name, value: 'folders', checked: data.sharing.mode === 'folders' });
  const all = el('input', { type: 'radio', name, value: 'all', checked: data.sharing.mode !== 'folders' });
  const chosenList = el('ul', { className: 'folder-chosen' });
  const browser = el('div', { className: 'folder-browser' });
  const picker = el('div', { className: 'folder-picker' },
    el('p', { className: 'muted', textContent: 'Shared folders (subfolders included):' }), chosenList, browser);

  const renderChosen = () => {
    chosenList.replaceChildren();
    if (!chosen.size) chosenList.append(el('li', { className: 'muted', textContent: 'No folder chosen yet. Add one below.' }));
    for (const [id, label] of chosen) {
      chosenList.append(el('li', {},
        el('span', { textContent: label }),
        el('button', { className: 'text-button', textContent: 'Remove', onclick: () => { chosen.delete(id); renderChosen(); browse(trail); } })));
    }
  };

  let trail = [];  // [{id, name}] from a starting point down to the folder being shown
  const browse = async path => {
    trail = path;
    const parent = path.length ? path[path.length - 1].id : '';
    browser.replaceChildren(el('p', { className: 'muted', textContent: 'Loading folders…' }));
    let listing;
    try {
      listing = await call('GET', `${base}/drive-folders?parent=${encodeURIComponent(parent)}`);
    } catch (error) {
      browser.replaceChildren(el('p', { className: 'muted error', textContent: error.message }));
      return;
    }
    const crumbs = el('div', { className: 'folder-crumbs' },
      el('button', { className: 'text-button', textContent: 'Drive', onclick: () => browse([]) }));
    path.forEach((step, i) => crumbs.append(' / ',
      el('button', { className: 'text-button', textContent: step.name, onclick: () => browse(path.slice(0, i + 1)) })));
    const items = el('ul', { className: 'folder-list' });
    for (const f of listing.folders || []) {
      const li = el('li', {},
        el('button', { className: 'text-button folder-open', textContent: `📁 ${f.name}`, onclick: () => browse([...path, f]) }));
      if (f.choosable) {
        li.append(chosen.has(f.id)
          ? el('span', { className: 'pill connected', textContent: 'Shared' })
          : el('button', {
            className: 'secondary', textContent: 'Share',
            onclick: () => {
              if (chosen.size >= (data.max_folders || 25)) { message(`Choose at most ${data.max_folders || 25} folders.`, true); return; }
              chosen.set(f.id, f.name); renderChosen(); browse(trail);
            }
          }));
      }
      items.append(li);
    }
    if (!(listing.folders || []).length) items.append(el('li', { className: 'muted', textContent: 'No subfolders.' }));
    browser.replaceChildren(crumbs, items);
    if (listing.truncated) browser.append(el('p', { className: 'muted', textContent: 'Only the first 200 folders are shown.' }));
  };

  const sync = () => { picker.hidden = all.checked; };
  specific.onchange = sync; all.onchange = sync; sync();
  renderChosen();
  browse([]);
  panel.append(
    el('label', { className: 'mode-choice' }, specific, ' Only these folders'),
    picker,
    el('label', { className: 'mode-choice' }, all, ' Whole Drive (the assistant can see every file this account can open)'),
    el('div', { className: 'card-actions' },
      el('button', {
        className: 'primary', textContent: 'Save',
        onclick: () => {
          if (all.checked) {
            if (!confirm(`Share the WHOLE Drive of ${a.email || 'this account'} with the assistant? It will be able to see every file, not just chosen folders.`)) return;
            act('Saving sharing', () => call('PUT', `${base}/drive-sharing`, { mode: 'all', confirm: true }));
            return;
          }
          if (!chosen.size) { message('Choose at least one folder.', true); return; }
          act('Saving sharing', () => call('PUT', `${base}/drive-sharing`, { mode: 'folders', folders: [...chosen.keys()] }));
        }
      }),
      el('button', { className: 'secondary', textContent: 'Cancel', onclick: () => panel.remove() })));
  row.append(panel);
}

async function openSharing(c, a, row) {
  const existing = row.querySelector('.sharing-panel');
  if (existing) { existing.remove(); return; }
  const url = `/oauth/google/connections/${encodeURIComponent(a.id)}/gmail-sharing`;
  const response = await fetch(url, { cache: 'no-store' });
  if (!response.ok) { message('Could not load Gmail labels. Is the Gmail API enabled?', true); return; }
  const data = await response.json();
  const panel = el('div', { className: 'sharing-panel' });
  const name = `mode-${a.id}`;
  const specific = el('input', { type: 'radio', name, value: 'labels', checked: data.sharing.mode !== 'all' });
  const all = el('input', { type: 'radio', name, value: 'all', checked: data.sharing.mode === 'all' });
  const boxes = data.labels.map(label => {
    const box = el('input', { type: 'checkbox', value: label, checked: data.sharing.labels.includes(label) });
    return { label, box, node: el('label', { className: 'label-choice' }, box, ` ${label}`) };
  });
  const list = el('div', { className: 'label-list' }, ...boxes.map(b => b.node));
  if (!boxes.length) list.append(el('p', { className: 'muted', textContent: 'No labels yet. Create one in Gmail first.' }));
  const sync = () => { list.hidden = all.checked; };
  specific.onchange = sync; all.onchange = sync; sync();
  panel.append(
    el('label', { className: 'mode-choice' }, specific, ' Only messages with these labels'),
    list,
    el('label', { className: 'mode-choice' }, all, ' All mail (the assistant can read everything in this account)'),
    el('div', { className: 'card-actions' },
      el('button', {
        className: 'primary', textContent: 'Save',
        onclick: () => {
          const body = all.checked
            ? { mode: 'all', confirm: true }
            : { mode: 'labels', labels: boxes.filter(b => b.box.checked).map(b => b.label) };
          if (all.checked && !confirm(`Share ALL mail in ${a.email || 'this account'} with the assistant? It will be able to read every message, not just labelled ones.`)) return;
          if (!all.checked && !body.labels.length) { message('Choose at least one label.', true); return; }
          act('Saving sharing', () => call('PUT', url, body));
        }
      }),
      el('button', { className: 'secondary', textContent: 'Cancel', onclick: () => panel.remove() })));
  row.append(panel);
}

function accountRows(c) {
  const list = el('ul', { className: 'accounts' });
  for (const a of c.accounts || []) {
    const row = el('li', { className: `account ${a.status}` });
    row.append(el('span', { className: 'account-email', textContent: a.email || 'Unknown account' }));
    if (a.sharing) {
      row.append(el('span', { className: 'muted account-sharing', textContent: sharingSummary(a.sharing, a.sharing_kind) }));
      if (a.status === 'connected') {
        row.append(el('button', {
          className: 'secondary', textContent: 'Sharing…',
          onclick: () => a.sharing_kind === 'drive' ? openDriveSharing(a, row) : openSharing(c, a, row)
        }));
      }
    }
    if (a.is_default && (c.accounts || []).length > 1) {
      row.append(el('span', { className: 'pill connected', textContent: 'Default' }));
    }
    if (a.status === 'reauth_required') {
      row.append(el('a', {
        className: 'secondary',
        href: `/oauth/google/start?product=${encodeURIComponent(c.slug)}`,
        textContent: 'Reconnect'
      }));
    }
    if (!a.is_default && a.status === 'connected') {
      row.append(el('button', {
        className: 'secondary', textContent: 'Make default',
        onclick: () => act('Updating default', () =>
          call('POST', `/oauth/google/connections/${encodeURIComponent(a.id)}/default`))
      }));
    }
    row.append(el('button', {
      className: 'secondary danger', textContent: 'Disconnect',
      onclick: () => confirm(`Disconnect ${a.email || 'this account'} from ${c.name}?`)
        && act('Disconnecting', () =>
          call('POST', `/oauth/google/connections/${encodeURIComponent(a.id)}/disconnect`))
    }));
    list.append(row);
  }
  return list;
}

function card(c) {
  const node = el('article', { className: `card ${c.status}` });
  node.append(
    el('div', { className: 'card-top' },
      el('h2', { textContent: c.name }),
      el('span', { className: `pill ${c.status}`, textContent: labels[c.status] || c.status })),
    el('span', {
      className: `scope ${c.scope}`,
      textContent: c.scope === 'universal' ? 'Universal · same data for everyone' : 'Personal · your own account',
      title: c.scope === 'universal'
        ? 'Shared connector: no per-user credentials, available to every signed-in user.'
        : 'Uses your own connected account or data.'
    }),
    c.accounts && c.accounts.length
      ? accountRows(c)
      : el('p', { className: 'muted', textContent: c.account ? `Account: ${c.account}` : ' ' }),
    el('p', { className: 'muted', textContent: `${c.tool_count} ${c.tool_count === 1 ? 'tool' : 'tools'}` }),
    el('div', { className: 'url-row' },
      el('code', { textContent: c.mcp_url }),
      el('button', {
        className: 'text-button', textContent: 'Copy',
        onclick: async () => {
          try { await navigator.clipboard.writeText(c.mcp_url); message('MCP URL copied.'); }
          catch { message('Copy failed.', true); }
        }
      })),
    actions(c, node)
  );
  return node;
}

async function load() {
  const response = await fetch('/api/connections', { cache: 'no-store' });
  if (response.status === 401) { location.href = '/access/login'; return; }
  if (!response.ok) { message('Could not load connections.', true); return; }
  const data = await response.json();
  csrf = data.csrf;
  if (data.notice?.message) {
    noticeLine.textContent = data.notice.message;
    noticeLine.hidden = false;
  }
  cards.replaceChildren(...data.connectors.map(card));
  cards.setAttribute('aria-busy', 'false');
}

load();
