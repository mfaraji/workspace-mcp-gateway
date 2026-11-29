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
    try { detail = (await response.json()).detail || ''; } catch { /* ignore */ }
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

function poolRow(t) {
  const group = t.source === 'env' ? (t.backup ? 'env · backup' : 'env') : 'added here';
  const budget = t.limit ? `${t.used} / ${t.limit} ${t.unit}` : `${t.used} ${t.unit}`;
  const until = t.until ? ` until ${t.until.slice(0, 16).replace('T', ' ')}Z` : '';
  const row = el('li', { className: 'pool-row' },
    el('span', { className: 'pool-name', textContent: `${t.provider} · ${t.nickname}` }),
    el('span', { className: 'muted', textContent: group }),
    el('span', { className: `pill ${t.status === 'working' ? 'available' : 'reauth_required'}`,
      textContent: t.status.replace('_', ' ') + until }),
    el('span', { className: 'muted', textContent: `${budget} this month` }));
  const path = `${POOL}/${encodeURIComponent(t.provider)}/${encodeURIComponent(t.nickname)}`;
  if (t.status !== 'working') {
    row.append(el('button', { className: 'secondary', textContent: 'Reset',
      onclick: () => act('Resetting token', () => call('POST', `${path}/reset`)) }));
  }
  if (t.source === 'ui') {
    row.append(el('button', { className: 'secondary danger', textContent: 'Remove',
      onclick: () => confirm(`Remove ${t.provider} token ${t.nickname}?`)
        && act('Removing token', () => call('DELETE', path)) }));
  }
  return row;
}

async function openPool(card) {
  const existing = card.querySelector('.pool');
  if (existing) { existing.remove(); return; }
  const response = await fetch(POOL, { cache: 'no-store' });
  if (!response.ok) { message('Could not load tokens.', true); return; }
  const { tokens } = await response.json();
  const list = el('ul', { className: 'pool-list' }, ...tokens.map(poolRow));
  if (!tokens.length) list.append(el('li', { className: 'muted', textContent: 'No tokens yet.' }));
  const provider = el('select', {}, ...PROVIDERS.map(p => el('option', { value: p, textContent: p })));
  const nickname = el('input', { type: 'text', placeholder: 'Nickname (e.g. main)', autocomplete: 'off' });
  const token = el('input', { type: 'password', placeholder: 'API token', autocomplete: 'off' });
  const add = el('button', { className: 'primary', textContent: 'Add token',
    onclick: () => nickname.value.trim() && token.value.trim() && act('Adding token', () =>
      call('POST', POOL, { provider: provider.value, nickname: nickname.value.trim(), token: token.value.trim() })) });
  card.append(el('div', { className: 'pool' }, list,
    el('div', { className: 'inline-form' }, provider, nickname, token, add)));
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

function sharingSummary(sharing) {
  if (!sharing) return '';
  return sharing.mode === 'all' ? 'Sharing: all mail' : `Sharing: ${sharing.labels.join(', ')}`;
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
      row.append(el('span', { className: 'muted account-sharing', textContent: sharingSummary(a.sharing) }));
      if (a.status === 'connected') {
        row.append(el('button', {
          className: 'secondary', textContent: 'Sharing…',
          onclick: () => openSharing(c, a, row)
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
