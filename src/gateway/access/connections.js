// The Connections page: one row per service, with its accounts and what each one shares.
'use strict';

let csrf = '';
const groups = document.querySelector('#groups');
const POOL = '/api/web-search/tokens';
const PROVIDERS = ['tavily', 'firecrawl', 'exa', 'linkup'];
const SECTIONS = [
  { title: 'Google Workspace', note: 'Sign in per service, or connect one account to all four.',
    slugs: ['gmail', 'calendar', 'drive', 'tasks'], bundle: 'google' },
  { title: 'Money', note: 'From your Apex workspaces.', slugs: ['apex', 'apex-wealth', 'apex-sandbox', 'horizon-research'] },
  { title: 'Your other services', note: 'Each uses your own bot, key or data.',
    slugs: ['telegram', 'fitness', 'recipes'] },
  { title: 'Shared with everyone', note: 'The same data for every signed-in user. No account needed.',
    slugs: ['finance', 'web'] }
];

const api = (method, url, body) => request(method, url, csrf, body);

async function act(label, fn) {
  toast(`${label}…`);
  try {
    await fn();
    toast(`${label}: done.`);
    await load();
  } catch (error) {
    toast(error.message, true);
  }
}

function copyUrl(url) {
  return el('button', { type: 'button', class: 'copy', 'aria-label': `Copy the address ${url}`,
    onclick: async () => {
      try { await navigator.clipboard.writeText(url); toast('Address copied.'); }
      catch { toast('Copy failed.', true); }
    } }, new URL(url).pathname, icon('copy', 15));
}

function stateOf(c) {
  const count = `${c.tool_count} ${c.tool_count === 1 ? 'tool' : 'tools'}`;
  const extra = c.read_only ? ', read only' : '';
  if (c.status === 'connected' && c.action) return ['on', `Connected, ${count}${extra}`];
  if (c.status === 'connected' || c.status === 'available') return ['on', `Ready, ${count}${extra}`];
  if (c.status === 'reauth_required') return ['warn', `Sign-in expired, ${count}${extra}`];
  if (c.status === 'not_configured') return ['off', `Not set up on this gateway, ${count}`];
  return ['off', `Not connected, ${count}${extra}`];
}

// --- Google accounts -----------------------------------------------------------------------

const oauthStart = product => `/oauth/google/start?product=${encodeURIComponent(product)}`;
const connectionUrl = a => `/oauth/google/connections/${encodeURIComponent(a.id)}`;

function sharingLine(a, c) {
  if (a.status === 'reauth_required') {
    return el('div', { class: 'account-share warn', text: `Google ended this sign-in, so ${c.name.replace('Google ', '')} is paused.` });
  }
  const sharing = a.sharing;
  if (!sharing) return null;
  const line = el('div', { class: 'account-share' });
  const strong = names => el('strong', { text: names.join(', ') });
  if (a.sharing_kind === 'drive') {
    if (sharing.mode !== 'folders') line.append('Shares the whole Drive');
    else if (sharing.folders.length) line.append('Shares folders ', strong(sharing.folders.map(f => f.name)));
    else line.append('Shares nothing: no folder chosen');
  } else if (sharing.mode === 'all') line.append('Shares all mail');
  else line.append(sharing.labels.length > 1 ? 'Shares labels ' : 'Shares label ', strong(sharing.labels));
  return line;
}

function accountRow(c, a, body) {
  const name = a.email || 'Unknown account';
  const row = el('div', { class: 'account' }, el('div', { class: 'account-who' },
    el('div', { class: 'account-mail' }, name,
      a.is_default && c.accounts.length > 1 ? el('span', { class: 'pill', text: 'Default' }) : null),
    sharingLine(a, c)));
  if (a.status === 'reauth_required') {
    row.append(el('a', { class: 'btn primary', href: oauthStart(c.slug), text: 'Sign in again' }));
  }
  if (!a.is_default && a.status === 'connected' && c.accounts.length > 1) {
    row.append(button('Make default', 'quiet', () =>
      act('Changing the default account', () => api('POST', `${connectionUrl(a)}/default`))));
  }
  if (a.sharing && a.status === 'connected') {
    const open = button('Sharing', '', () => (a.sharing_kind === 'drive'
      ? driveSharing(a) : gmailSharing(a, open, body)), { 'aria-expanded': 'false' });
    row.append(open);
  }
  row.append(button('Disconnect', 'quiet-danger', async () => {
    const yes = await confirmDialog({
      title: `Disconnect ${name} from ${c.name}?`,
      body: 'Assistants lose access to it straight away. Nothing in the account is touched, and you can connect again later.',
      confirm: 'Disconnect', cancel: 'Keep connected', danger: true
    });
    if (yes) act('Disconnecting', () => api('POST', `${connectionUrl(a)}/disconnect`));
  }, { 'aria-label': `Disconnect ${name}` }));
  return row;
}

function radio(name, checked, title, note) {
  const input = el('input', { type: 'radio', name, checked });
  return { input, node: el('label', { class: 'choice' }, input,
    el('span', {}, el('strong', { text: title }), el('small', { text: note }))) };
}

function chipList(entries, remove) {
  return entries.map(([key, label]) => el('span', { class: 'chip' }, label,
    el('button', { type: 'button', 'aria-label': `Remove ${label}`, onclick: () => remove(key) }, icon('x', 16))));
}

async function gmailSharing(a, open, body) {
  const existing = body.querySelector(`[data-for="${a.id}"]`);
  if (existing) { existing.remove(); open.setAttribute('aria-expanded', 'false'); return; }
  const url = `${connectionUrl(a)}/gmail-sharing`;
  let data;
  try { data = await api('GET', url); }
  catch { toast('Could not load Gmail labels. Try connecting Gmail again.', true); return; }
  const chosen = new Set(data.sharing.labels);
  const name = `gmail-${a.id}`;
  const some = radio(name, data.sharing.mode !== 'all', 'Only mail with these labels',
    'Everything else stays invisible, as if it did not exist.');
  const all = radio(name, data.sharing.mode === 'all', 'All mail', 'Every message in this account.');
  const chips = el('div', { class: 'chips' });
  const search = el('input', { type: 'search', class: 'field', 'aria-label': 'Search labels',
    placeholder: `Search ${data.labels.length} labels` });
  const list = el('ul', { class: 'checks' });
  const draw = () => {
    chips.replaceChildren(...chipList([...chosen].map(x => [x, x]), key => { chosen.delete(key); draw(); }));
    const words = search.value.trim().toLowerCase();
    const shown = data.labels.filter(x => x.toLowerCase().includes(words));
    list.replaceChildren(...shown.map(label => el('li', {}, el('label', {},
      el('input', { type: 'checkbox', checked: chosen.has(label), onchange: event => {
        if (event.target.checked) chosen.add(label); else chosen.delete(label);
        chips.replaceChildren(...chipList([...chosen].map(x => [x, x]), key => { chosen.delete(key); draw(); }));
      } }), label))));
    if (!shown.length) {
      list.append(el('li', { class: 'muted', text: data.labels.length ? 'No label matches.' : 'No labels yet. Create one in Gmail first.' }));
    }
  };
  search.addEventListener('input', draw);
  const picker = el('div', { class: 'indent' }, chips, search, list);
  const sync = () => { picker.hidden = all.input.checked; };
  some.input.addEventListener('change', sync);
  all.input.addEventListener('change', sync);
  const panel = el('div', { class: 'sharing' },
    el('h3', { text: `What can assistants read in ${a.email || 'this account'}?` }),
    some.node, picker, all.node,
    el('div', { class: 'row-buttons' },
      button('Save', 'primary', async () => {
        if (all.input.checked) {
          const yes = await confirmDialog({
            title: `Share all mail in ${a.email || 'this account'}?`,
            body: 'Assistants with Gmail access will be able to read every message, not just labelled ones.',
            confirm: 'Share all mail', cancel: 'Keep my labels'
          });
          if (yes) act('Saving sharing', () => api('PUT', url, { mode: 'all', confirm: true }));
          return;
        }
        if (!chosen.size) { toast('Choose at least one label.', true); return; }
        act('Saving sharing', () => api('PUT', url, { mode: 'labels', labels: [...chosen] }));
      }),
      button('Cancel', 'quiet', () => { panel.remove(); open.setAttribute('aria-expanded', 'false'); })));
  panel.dataset.for = a.id;
  draw();
  sync();
  body.append(panel);
  open.setAttribute('aria-expanded', 'true');
}

async function driveSharing(a) {
  const base = connectionUrl(a);
  let data;
  try { data = await api('GET', `${base}/drive-sharing`); }
  catch { toast('Could not load Drive sharing. Connect Google Drive again and retry.', true); return; }
  const max = data.max_folders || 25;
  const chosen = new Map(data.sharing.folders.map(f => [f.id, f.name]));
  const name = `drive-${a.id}`;
  const some = radio(name, data.sharing.mode === 'folders', 'Only these folders', '');
  const whole = radio(name, data.sharing.mode !== 'folders', 'Whole Drive', 'Every file this account can open.');
  const counter = some.node.querySelector('small');
  const chips = el('div', { class: 'chips' });
  const search = el('input', { type: 'search', class: 'field', 'aria-label': 'Search folders', placeholder: 'Search folders' });
  const location = el('select', { class: 'field', 'aria-label': 'Where to look' },
    el('option', { value: '', text: 'All locations' }));
  const crumbs = el('div', { class: 'crumbs' });
  const list = el('ul', { class: 'checks' });
  const note = el('p', { class: 'muted' });
  let trail = [];
  let turn = 0;

  const drawChosen = () => {
    counter.textContent = `Subfolders are included. ${chosen.size} of ${max} folders chosen.`;
    chips.replaceChildren(...chipList([...chosen], id => { chosen.delete(id); drawChosen(); show(); }));
  };
  const listing = (parent, words) => api('GET',
    `${base}/drive-folders?parent=${encodeURIComponent(parent)}&q=${encodeURIComponent(words)}`);
  const crumb = (label, path) => button(label, 'quiet', () => { search.value = ''; location.value = ''; trail = path; show(); });

  // Draws the folder being browsed, or the search results. A late answer is dropped.
  async function show() {
    const mine = ++turn;
    const words = search.value.trim();
    const parent = words ? location.value : (trail.length ? trail[trail.length - 1].id : '');
    crumbs.replaceChildren(crumb('All locations', []));
    if (words) crumbs.append('/', el('span', { text: 'Search results' }));
    else trail.forEach((step, i) => crumbs.append('/', crumb(step.name, trail.slice(0, i + 1))));
    list.replaceChildren(el('li', { class: 'muted', text: 'Loading folders…' }));
    note.textContent = '';
    let result;
    try { result = await listing(parent, words); }
    catch (error) {
      if (mine === turn) list.replaceChildren(el('li', { class: 'error-text', text: error.message }));
      return;
    }
    if (mine !== turn) return;
    const folders = result.folders || [];
    list.replaceChildren(...folders.map(folder => {
      const box = folder.choosable ? el('input', { type: 'checkbox', checked: chosen.has(folder.id), onchange: event => {
        if (event.target.checked && chosen.size >= max) {
          event.target.checked = false;
          toast(`Choose at most ${max} folders.`, true);
          return;
        }
        if (event.target.checked) chosen.set(folder.id, folder.name); else chosen.delete(folder.id);
        drawChosen();
      } }) : null;
      return el('li', {}, el('label', { class: 'folder-name' }, box, icon('folder', 18), folder.name),
        el('button', { type: 'button', class: 'open-folder', 'aria-label': `Open ${folder.name}`, onclick: () => {
          trail = words ? [folder] : [...trail, folder];
          search.value = '';
          show();
        } }, icon('right', 18)));
    }));
    if (!folders.length) list.append(el('li', { class: 'muted', text: words ? 'No folder matches.' : 'No subfolders.' }));
    if (result.truncated) note.textContent = 'Only the first 200 folders are shown. Search to find others.';
  }

  let timer;
  search.addEventListener('input', () => { clearTimeout(timer); timer = setTimeout(show, 300); });
  location.addEventListener('change', () => {
    const picked = location.options[location.selectedIndex];
    trail = location.value ? [{ id: location.value, name: picked.textContent }] : [];
    show();
  });
  const picker = el('div', { class: 'indent' }, chips, el('div', { class: 'filters' }, search, location),
    el('div', { class: 'browser' }, crumbs, list), note);
  const sync = () => { picker.hidden = whole.input.checked; };
  some.input.addEventListener('change', sync);
  whole.input.addEventListener('change', sync);

  openDialog('Which files can assistants see?', close => [
    el('h2', { text: 'Which files can assistants see?' }),
    el('p', { class: 'muted', text: `Google Drive for ${a.email || 'this account'}` }),
    some.node, picker, whole.node,
    el('div', { class: 'row-buttons' },
      button('Save', 'primary', async () => {
        if (whole.input.checked) {
          const yes = await confirmDialog({
            title: `Share the whole Drive of ${a.email || 'this account'}?`,
            body: 'Assistants with Drive access will be able to see every file, not just chosen folders.',
            confirm: 'Share whole Drive', cancel: 'Keep my folders'
          });
          if (!yes) return;
          close();
          act('Saving sharing', () => api('PUT', `${base}/drive-sharing`, { mode: 'all', confirm: true }));
          return;
        }
        if (!chosen.size) { toast('Choose at least one folder.', true); return; }
        close();
        act('Saving sharing', () => api('PUT', `${base}/drive-sharing`, { mode: 'folders', folders: [...chosen.keys()] }));
      }),
      button('Cancel', 'quiet', close))
  ]);
  drawChosen();
  sync();
  await show();
  if (!location.isConnected) return;
  try {
    const roots = await listing('', '');
    location.append(...(roots.folders || []).map(f => el('option', { value: f.id, text: f.name })));
  } catch { /* the filter stays at all locations */ }
}

// --- keys, bot and search tokens -------------------------------------------------------------

function secretDialog({ title, note, label, save, action }) {
  const input = el('input', { type: 'password', class: 'field', autocomplete: 'off', id: 'secret' });
  const problem = el('p', { class: 'error-text', role: 'alert' });
  openDialog(title, close => {
    const submit = button(action, 'primary', null, { type: 'submit' });
    const form = el('form', { class: 'dialog-form', noValidate: true },
      el('label', { class: 'labelled', for: 'secret' }, label), input, problem,
      el('div', { class: 'row-buttons' }, submit, button('Cancel', 'quiet', close)));
    form.addEventListener('submit', async event => {
      event.preventDefault();
      const value = input.value.trim();
      if (!value) return;
      submit.disabled = true;
      try {
        await save(value);
        close();
        toast(`${title}: done.`);
        await load();
      } catch (error) {
        input.classList.add('bad');
        problem.textContent = error.message;
        submit.textContent = 'Try again';
        submit.disabled = false;
      }
    });
    return [el('h2', { text: title }), el('p', { class: 'muted', text: note }), form];
  }, 'small');
  input.focus();
}

function connectBot(replacing) {
  secretDialog({
    title: replacing ? 'Replace the Telegram bot' : 'Connect Telegram',
    note: 'Paste the token BotFather gave you for your bot. It is stored encrypted and never shown to an assistant.',
    label: 'Bot token', action: replacing ? 'Replace bot' : 'Connect Telegram',
    save: token => api('PUT', '/api/telegram/connection', { bot_token: token })
  });
}

function connectKey(c) {
  secretDialog({
    title: `Connect ${c.name}`,
    note: 'Paste the API key from your wger account settings. It is stored encrypted and never shown to an assistant.',
    label: 'API key', action: `Connect ${c.name}`,
    save: key => api('PUT', `/api/${encodeURIComponent(c.slug)}/connection`, { api_key: key })
  });
}

function searchTokens() {
  const rows = el('tbody');
  const note = el('p', { class: 'status', role: 'status' });
  const say = (text, error = false) => { note.textContent = text; note.classList.toggle('error', error); };
  const run = async (label, fn) => {
    say(`${label}…`);
    try { await fn(); await refresh(); say(`${label}: done.`); return true; }
    catch (error) { say(error.message, true); return false; }
  };
  const refresh = async () => {
    const { tokens } = await api('GET', POOL);
    rows.replaceChildren(...tokens.map(t => {
      const path = `${POOL}/${encodeURIComponent(t.provider)}/${encodeURIComponent(t.nickname)}`;
      const source = t.source === 'env' ? (t.backup ? 'Set in .env, backup' : 'Set in .env') : 'Added here';
      const kind = t.status === 'working' ? 'blue' : t.status === 'invalid' ? 'red' : 'amber';
      const status = t.status === 'invalid' ? 'Token refused' : t.status.replace(/_/g, ' ').replace(/^./, c => c.toUpperCase());
      const until = t.until ? ` until ${t.until.slice(0, 16).replace('T', ' ')}Z` : '';
      return el('tr', {},
        el('td', {}, el('div', { text: `${t.provider}, ${t.nickname}` }), el('div', { class: 'muted', text: source })),
        el('td', {}, el('span', { class: `pill ${kind}`, text: status + until })),
        el('td', { text: t.limit ? `${t.used} of ${t.limit} ${t.unit}` : `${t.used} ${t.unit}` }),
        el('td', {}, el('div', { class: 'row-buttons' },
          t.status !== 'working' ? button('Reset', '', () => run('Resetting token', () => api('POST', `${path}/reset`))) : null,
          t.source === 'ui' ? button('Remove', 'quiet-danger', async () => {
            const yes = await confirmDialog({ title: `Remove the ${t.provider} token ${t.nickname}?`,
              body: 'Searches stop using it.', confirm: 'Remove', danger: true });
            if (yes) run('Removing token', () => api('DELETE', path));
          }) : null)));
    }));
    if (!tokens.length) rows.append(el('tr', {}, el('td', { class: 'muted', colSpan: 4, text: 'No tokens yet.' })));
  };
  const provider = el('select', { class: 'field' }, PROVIDERS.map(p => el('option', { value: p, text: p })));
  const nickname = el('input', { type: 'text', class: 'field', placeholder: 'second', autocomplete: 'off', maxLength: 64 });
  const token = el('input', { type: 'password', class: 'field', autocomplete: 'new-password', maxLength: 512 });
  const form = el('form', { class: 'token-form', noValidate: true },
    el('label', { class: 'labelled' }, 'Provider', provider),
    el('label', { class: 'labelled' }, 'Nickname', nickname),
    el('label', { class: 'labelled' }, 'API token', token),
    button('Add token', 'primary', null, { type: 'submit' }));
  form.addEventListener('submit', async event => {
    event.preventDefault();
    const name = nickname.value.trim().toLowerCase();
    const secret = token.value.trim();
    if (!name || secret.length < 10) { say('Enter a nickname and a full API token.', true); return; }
    if (await run('Adding token', () => api('POST', POOL, { provider: provider.value, nickname: name, token: secret }))) {
      nickname.value = '';
      token.value = '';
    }
  });
  openDialog('Web Search tokens', close => [
    el('h2', { text: 'Web Search tokens' }),
    el('p', { class: 'muted', text: 'Searches move to the next token when one runs out. Only administrators see this.' }),
    el('table', { class: 'tokens' }, el('thead', {}, el('tr', {},
      ['Token', 'Status', 'Used this month', 'Actions'].map(h => el('th', { scope: 'col', text: h })))), rows),
    el('h3', { text: 'Add a token' }), form,
    el('p', { class: 'muted', text: 'Use a key from a separate account, because the quota is per account.' }),
    note, el('div', { class: 'row-buttons' }, button('Close', '', close))
  ], 'wide');
  refresh().catch(error => say(error.message, true));
}

// --- Telegram channels -----------------------------------------------------------------------

const PERMISSIONS = [['read', 'Read posts'], ['send', 'Send posts'], ['edit', 'Edit own posts'],
  ['delete', 'Delete own posts'], ['react', 'React to posts']];
const MODES = [['off', 'Not allowed'], ['direct', 'Runs directly'], ['ask', 'Asks me first']];

async function telegramChannels() {
  let data;
  const edits = {};  // client_id -> alias -> permissions, only where changed
  let current;
  const body = el('div', { class: 'dialog-in-body' });
  const problem = el('p', { class: 'error-text', role: 'alert' });
  const read = async () => {
    data = await api('GET', '/api/telegram/channels');
    if (!data.clients.some(c => c.client_id === current)) current = data.clients[0]?.client_id;
  };
  try { await read(); }
  catch (error) { toast(error.message, true); return; }

  const bot = data.bot?.username ? `@${data.bot.username}` : 'your bot';
  const dirty = () => Object.keys(edits).length > 0;
  const change = (alias, key, value) => {
    const client = data.clients.find(c => c.client_id === current);
    const next = { ...(edits[current]?.[alias] || client.channels[alias]), [key]: value };
    (edits[current] ||= {})[alias] = next;
    draw();
  };
  const reload = async () => { await read(); draw(); await load(); };
  const guarded = async fn => {
    problem.textContent = '';
    try { await fn(); } catch (error) { problem.textContent = error.message; }
  };

  function channel(d) {
    const client = data.clients.find(c => c.client_id === current);
    const head = el('div', { class: 'channel-head' }, el('div', {}, el('h3', { text: d.title }),
      el('div', { class: 'muted', text: `${d.username ? `@${d.username}` : d.chat_id}, called “${d.alias}” in chat` })),
      button('Remove', 'quiet-danger', async () => {
        const yes = await confirmDialog({ title: `Remove ${d.title}?`,
          body: 'No client can use this channel any more, and its stored posts are deleted. The channel itself is not touched.',
          confirm: 'Remove', danger: true });
        if (yes) guarded(async () => {
          await api('DELETE', `/api/telegram/destinations/${encodeURIComponent(d.alias)}`);
          Object.values(edits).forEach(x => delete x[d.alias]);
          await reload();
        });
      }));
    const node = el('div', { class: 'channel' }, head);
    if (!d.enabled) {
      node.append(el('div', { class: 'paused' },
        el('p', { text: `Paused: ${bot} is no longer an admin here. Make it an admin in Telegram, then check again.` }),
        button('Check again', '', () => guarded(async () => {
          await api('POST', `/api/telegram/destinations/${encodeURIComponent(d.alias)}/verify`);
          await reload();
        }))));
    } else if (client) {
      const value = edits[current]?.[d.alias] || client.channels[d.alias];
      node.append(el('div', { class: 'perms' }, PERMISSIONS.map(([key, label]) => {
        const reading = key === 'read';
        const options = reading ? [['direct', 'Allowed'], ['off', 'Not allowed']] : MODES;
        const now = reading ? (value.read ? 'direct' : 'off') : value[key];
        const select = el('select', { class: `mode ${now}`, onchange: event =>
          change(d.alias, key, reading ? event.target.value === 'direct' : event.target.value) },
          options.map(([v, text]) => el('option', { value: v, text })));
        select.value = now;
        return el('label', {}, label, select);
      })));
    }
    return node;
  }

  function addForm() {
    const target = el('input', { type: 'text', class: 'field', placeholder: '@channel', required: true, autocomplete: 'off' });
    const alias = el('input', { type: 'text', class: 'field', placeholder: 'family-news', required: true, autocomplete: 'off' });
    const form = el('form', { class: 'add-row' },
      el('label', { class: 'labelled' }, 'Channel name or ID', target),
      el('label', { class: 'labelled' }, 'Name to use in chat', alias),
      button('Check and add', 'primary', null, { type: 'submit' }));
    form.addEventListener('submit', event => {
      event.preventDefault();
      guarded(async () => {
        await api('POST', '/api/telegram/destinations', { alias: alias.value.trim().toLowerCase(), target: target.value.trim() });
        await reload();
      });
    });
    return el('div', { class: 'add-channel' }, el('h3', { text: 'Add a channel' }),
      el('p', { class: 'muted', text: `First make ${bot} an admin of the channel in Telegram. A new channel starts as read only for every client.` }),
      form);
  }

  function draw() {
    const tabs = data.clients.length ? el('div', { class: 'segmented', role: 'group', 'aria-label': 'Client' },
      data.clients.map(c => el('button', { type: 'button', text: c.name, 'aria-pressed': String(c.client_id === current),
        onclick: () => { current = c.client_id; draw(); } }))) : null;
    const warning = data.reading === 'in_use'
      ? 'Another program receives this bot’s updates, so new posts cannot be read here. Use a separate bot to read channels.'
      : data.reading === 'unavailable' ? 'Telegram could not be set up to deliver new posts. Reopen this to try again.' : '';
    body.replaceChildren(...[
      tabs,
      data.clients.length ? null : el('p', { class: 'muted', text: 'No client is connected yet. Connect one, then choose what it may do.' }),
      warning && data.destinations.length ? el('p', { class: 'notice', text: warning }) : null,
      data.destinations.length ? el('div', { class: 'channels' }, data.destinations.map(channel)) : null,
      addForm()
    ].filter(Boolean));
    save.disabled = !dirty();
  }

  const save = button('Save changes', 'primary', () => guarded(async () => {
    for (const [client_id, channels] of Object.entries(edits)) {
      await api('PUT', '/api/telegram/permissions', { client_id, channels });
      delete edits[client_id];
    }
    await reload();
    toast('Saved. Reconnect your client to refresh its tools.');
  }));
  openDialog('What can each client do in Telegram?', close => [
    el('div', {}, el('h2', { text: 'What can each client do in Telegram?' }),
      el('p', { class: 'muted', text: `Clients can only use ${bot} in the channels listed here. Reading covers posts made after you add the channel, kept for ${data.retention_days} days.` })),
    body, problem,
    el('div', { class: 'row-buttons' }, save, button('Back to Connections', 'quiet', async () => {
      if (dirty() && !await confirmDialog({ title: 'Leave without saving?', body: 'Your channel changes are not saved.',
        confirm: 'Leave', cancel: 'Stay' })) return;
      close();
    }))
  ], 'wide');
  draw();
}

// --- the page --------------------------------------------------------------------------------

function serviceAction(c) {
  if (c.status === 'not_configured' && c.action !== 'token_pool') return null;
  if (c.action === 'oauth') {
    const has = c.accounts && c.accounts.length;
    return el('a', { class: `btn ${has ? 'quiet' : 'primary'}`, href: oauthStart(c.oauth_product || c.slug) },
      has ? icon('plus', 18) : null, has ? 'Add account' : 'Connect');
  }
  if (c.action === 'bot_token' && c.status !== 'connected') return button('Connect', 'primary', () => connectBot(false));
  if (c.action === 'api_key' && c.status !== 'connected') return button('Connect', 'primary', () => connectKey(c));
  if (c.action === 'token_pool') return button('Search tokens', '', searchTokens);
  return null;
}

const EXPLAIN = {
  apex: 'Uses your Workspace sign-in. Nothing to connect.',
  'apex-wealth': 'Uses your Workspace sign-in. Nothing to connect.',
  'apex-sandbox': 'Simulated accounts. Uses your Workspace sign-in.',
  'horizon-research': 'Uses your Workspace sign-in. Nothing to connect.',
  recipes: 'Your own recipe book. Nothing to connect.',
  finance: 'Exchange rates from public sources.',
  web: 'Searches the web and reads public pages.'
};

function serviceBody(c) {
  const body = el('div', { class: 'service-body' });
  if (c.accounts && c.accounts.length) {
    body.append(...c.accounts.map(a => accountRow(c, a, body)));
  } else if (c.action === 'bot_token' && c.status === 'connected') {
    const active = (c.channels || []).filter(x => x.enabled);
    const paused = (c.channels || []).length - active.length;
    const line = el('div', { class: 'account-share' });
    if (active.length) line.append('Channels ', el('strong', { text: active.map(x => x.title).join(', ') }));
    else line.append('No channel added yet');
    if (paused) line.append(`, ${paused} paused`);
    body.append(el('div', { class: 'account' },
      el('div', { class: 'account-who' }, el('div', { class: 'account-mail', text: c.account || 'Bot connected' }), line),
      button('Channels', '', telegramChannels),
      button('Replace bot', 'quiet', () => connectBot(true)),
      button('Disconnect', 'quiet-danger', async () => {
        const yes = await confirmDialog({ title: 'Disconnect the Telegram bot?',
          body: 'Assistants can no longer use it. Your channels, their permissions and stored posts are deleted here; nothing in Telegram is touched.',
          confirm: 'Disconnect', cancel: 'Keep connected', danger: true });
        if (yes) act('Disconnecting Telegram', () => api('DELETE', '/api/telegram/connection'));
      })));
  } else if (c.action === 'api_key' && c.status === 'connected') {
    const path = `/api/${encodeURIComponent(c.slug)}/connection`;
    body.append(el('div', { class: 'account' },
      el('div', { class: 'account-who' }, el('div', { class: 'account-mail', text: c.account || 'API key' })),
      button('Replace key', 'quiet', () => connectKey(c)),
      button('Disconnect', 'quiet-danger', async () => {
        const yes = await confirmDialog({ title: `Disconnect ${c.name}?`, body: 'The stored key is deleted.',
          confirm: 'Disconnect', cancel: 'Keep connected', danger: true });
        if (yes) act(`Disconnecting ${c.name}`, () => api('DELETE', path));
      })));
  } else {
    const text = c.action === 'bot_token' ? 'Needs your own bot from BotFather.'
      : c.action === 'api_key' ? 'Needs the API key from your wger account.'
        : c.status === 'not_connected' && c.account ? c.account
          : EXPLAIN[c.slug] || (c.action === 'oauth' ? 'No account connected.' : '');
    body.append(el('p', { class: 'muted', text }));
  }
  return body;
}

function service(c) {
  const [state, line] = stateOf(c);
  return el('div', { class: 'service' },
    el('div', { class: 'service-id' }, jack(state), el('div', {},
      el('h3', {}, icon(CONNECTOR_ICONS[c.slug], 18), c.name),
      el('div', { class: 'service-state', text: line }), copyUrl(c.mcp_url))),
    serviceBody(c),
    el('div', { class: 'service-action' }, serviceAction(c)));
}

function render(connectors) {
  const bySlug = new Map(connectors.map(c => [c.slug, c]));
  const used = new Set();
  const sections = SECTIONS.map(section => {
    const items = section.slugs.map(s => bySlug.get(s)).filter(Boolean);
    items.forEach(c => used.add(c.slug));
    return { ...section, items, all: section.bundle ? bySlug.get(section.bundle) : null };
  });
  const rest = connectors.filter(c => !used.has(c.slug) && !c.bundle);
  if (rest.length) sections.push({ title: 'More', note: '', items: rest });
  groups.replaceChildren(...sections.filter(s => s.items.length).map(s => el('section', { class: 'group' },
    el('div', { class: 'group-head' },
      el('div', {}, el('h2', { text: s.title }), el('p', { class: 'muted', text: s.note }),
        s.all ? el('p', { class: 'muted' }, 'All four on one address ', copyUrl(s.all.mcp_url)) : null),
      s.all ? el('a', { class: 'btn', href: oauthStart(s.all.oauth_product), text: 'Connect an account to all' }) : null),
    el('div', { class: 'rows' }, s.items.map(service)))));
  groups.setAttribute('aria-busy', 'false');
}

async function load() {
  let data;
  try { data = await api('GET', '/api/connections'); }
  catch (error) {
    if (error.status === 401) { window.location.href = '/access/login'; return; }
    toast('Could not load connections.', true);
    return;
  }
  csrf = data.csrf;
  renderHeader('Connections', data.account);
  if (data.notice?.message) {
    const notice = document.querySelector('#notice');
    notice.textContent = data.notice.message;
    notice.hidden = false;
  }
  render(data.connectors);
}

load().then(() => {
  // The Permissions page links here to set channel permissions.
  if (window.location.hash === '#telegram' && csrf) {
    window.history.replaceState(null, '', window.location.pathname);
    telegramChannels();
  }
});
