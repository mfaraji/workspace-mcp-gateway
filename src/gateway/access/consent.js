const form = document.querySelector('#consent-form');
const status = document.querySelector('#status');
const allow = document.querySelector('#allow');
const deny = document.querySelector('#deny');
const params = new URLSearchParams(window.location.search);
let clerk, config, context, busy = false;
function fail(error) {
  status.textContent = error.message || 'Unable to load this connection. Return to your client and try again.';
  status.classList.add('error');
}
async function api(path, body) {
  const token = await clerk.session.getToken();
  const response = await fetch(path, {method:'POST', headers:{
    'Content-Type':'application/json', 'Authorization':`Bearer ${token}`
  }, body:JSON.stringify(body)});
  if (!response.ok) throw Error('Unable to validate this permission request. Return to your client and reconnect.');
  return response.json();
}
// What is switched on. Includes tools that are not shown, so an earlier choice is not lost.
let selected = new Set();
let clientName = 'This client';
const open = new Set();
const BUCKETS = [['read','Read'],['change','Change'],['delete','Delete']];
const personal = () => context.connectors.filter(c => c.access_mode !== 'authenticated_shared' && c.tools.length);
// Posting to Telegram is set for each channel on the Connections page, so only reading is asked here.
const offered = c => (c.slug === 'telegram' ? c.tools.filter(t => t.bucket === 'read') : c.tools);

function summary() {
  const tools = new Map(personal().flatMap(c => c.tools).map(t => [t.name, t]));
  const chosen = [...selected].map(name => tools.get(name)).filter(Boolean);
  const reads = chosen.filter(t => t.bucket === 'read').length, writes = chosen.length - reads;
  document.querySelector('#summary').textContent =
    `${reads} read ${reads === 1 ? 'tool' : 'tools'} and ${writes} write ${writes === 1 ? 'tool' : 'tools'} selected`;
}
function choose(tools, value) {
  for (const tool of tools) if (value) selected.add(tool.name); else selected.delete(tool.name);
  renderTools();
}
function toolRow(tool) {
  const on = selected.has(tool.name);
  return el('div', {class:'tool'},
    el('div', {class:'tool-copy'}, el('strong', {text:tool.title}), el('small', {text:tool.summary || tool.description})),
    el('div', {class:'tool-controls'}, toggle(on, tool.title, () => choose([tool], !on))));
}
function bucket(connector, key, label) {
  const tools = offered(connector).filter(t => t.bucket === key);
  if (!tools.length) return null;
  const count = tools.filter(t => selected.has(t.name)).length;
  const id = `${connector.slug}:${key}`;
  const state = count === tools.length ? true : count ? 'mixed' : false;
  const many = personal().length > 1;
  const details = el('details', {open: open.has(id)},
    el('summary', {text: count && count < tools.length ? `${count} of ${tools.length} on. Choose tools`
      : `Choose from ${tools.length} ${tools.length === 1 ? 'tool' : 'tools'}`}),
    tools.map(toolRow));
  details.addEventListener('toggle', () => { if (details.open) open.add(id); else open.delete(id); });
  return el('div', {class:'ask-kind'},
    el('div', {class:'ask-head'},
      el('div', {}, el('strong', {text:label}), el('p', {class:'muted', text:connector.about[key]})),
      toggle(state, many ? `${label} in ${connector.name}` : label, () => choose(tools, count !== tools.length))),
    details);
}
function renderTools() {
  const root = document.querySelector('#tools');
  const focused = document.activeElement?.getAttribute('aria-label');
  const many = personal().length > 1;
  const cards = context.connectors.map(connector => {
    const shared = connector.access_mode === 'authenticated_shared';
    const rows = shared ? [el('div', {class:'ask-kind muted', text:'Open to every signed-in user. There is nothing to choose.'})]
      : BUCKETS.map(([key, label]) => bucket(connector, key, label));
    return el('section', {class:'card'},
      el('div', {class:'card-title', text: many || shared ? connector.name : 'What may it do?'}), rows);
  });
  root.replaceChildren(...cards);
  root.setAttribute('aria-busy','false');
  if (focused) root.querySelector(`[aria-label="${CSS.escape(focused)}"]`)?.focus();
  summary();
}
function cable(slug) {
  const end = (name, mark) => el('div', {class:'cable-end'}, el('span', {}, icon(mark, 28)), name);
  const line = svg('svg', {viewBox:'0 0 200 64', preserveAspectRatio:'none', 'aria-hidden':'true'},
    svg('path', {d:'M4 32C60 32 60 56 100 56S140 32 196 32', fill:'none', stroke:'#F0AE1E', 'stroke-width':'5',
      'stroke-linecap':'round', 'vector-effect':'non-scaling-stroke'}));
  const one = personal().length === 1 ? personal()[0] : null;
  document.querySelector('#cable').replaceChildren(end(clientName, 'chat'), line,
    end(one ? one.name : 'Workspace', CONNECTOR_ICONS[one?.slug || slug] || 'plus'));
}
async function start() {
  for (const key of ['client_id','redirect_uri','scope','resource','state','code_challenge','code_challenge_method']) {
    if (params.getAll(key).length > 1) throw Error('Duplicate OAuth parameters. Return to your client and reconnect.');
  }
  const clientId=params.get('client_id'), redirect=params.get('redirect_uri');
  if (!clientId || !redirect) throw Error('Start this connection from your MCP client.');
  const response=await fetch('/oauth/consent/config',{cache:'no-store'});
  if (!response.ok) throw Error('Connector consent is not configured.');
  config=await response.json();
  await new Promise((resolve,reject)=>{
    const sdk=document.createElement('script');sdk.src=config.sdk_url;sdk.crossOrigin='anonymous';
    sdk.setAttribute('data-clerk-publishable-key',config.publishable_key);
    sdk.onload=resolve;sdk.onerror=()=>reject(Error('Unable to load secure sign-in. Please try again.'));
    document.head.append(sdk);
  });
  const requestedResource=params.get('resource');
  const sharedOnly=config.shared_resources.includes(requestedResource);
  const useNativeUI=sharedOnly || clientId===config.browser_client_id || !requestedResource || !(requestedResource===config.resource_root || requestedResource.startsWith(config.resource_root+'/'));
  if (useNativeUI) {
    await new Promise((resolve,reject)=>{
      const ui=document.createElement('script');ui.src=config.ui_url;ui.crossOrigin='anonymous';
      ui.onload=resolve;ui.onerror=()=>reject(Error('Unable to load secure consent. Please try again.'));
      document.head.append(ui);
    });
  }
  clerk=window.Clerk;await clerk.load({telemetry:{disabled:true}, ...(useNativeUI?{ui:{ClerkUI:window.__internal_ClerkUICtor}}:{})});
  if (!clerk.session || !clerk.user) {
    await clerk.redirectToSignIn({redirectUrl:window.location.href});return;
  }
  const info=await clerk.oauthApplication.getConsentInfo({oauthClientId:clientId,redirectUri:redirect,scope:params.get('scope')||undefined});
  clientName=info.oauthApplicationName;
  document.querySelector('#app-name').textContent=clientName;
  document.querySelector('#account').textContent=clerk.user.primaryEmailAddress?.emailAddress||clerk.user.username||clerk.user.id;
  document.querySelector('#redirect-domain').textContent=info.redirectDomain||new URL(redirect).hostname;
  document.querySelector('#redirect-url').textContent=redirect;
  const resource=params.get('resource');
  if (sharedOnly || clientId===config.browser_client_id || !resource || !(resource===config.resource_root || resource.startsWith(config.resource_root+'/'))) {
    if (!sharedOnly && clientId!==config.browser_client_id && (params.get('scope')||'').split(' ').includes('mcp:tools')) throw Error('The client must request a connector resource. Reconnect using its MCP endpoint.');
    // Unrelated OAuth applications keep Clerk's prebuilt consent and organization handling.
    form.hidden=true;document.querySelector('#cable').hidden=true;
    document.querySelector('#title').textContent=sharedOnly?`${clientName} wants to use shared data`:'Review account access';
    clerk.mountOAuthConsent(document.querySelector('#native-consent'));return;
  }
  if (info.scopes.some(s=>s.scope==='user:org:read')) throw Error('Organization access must use the standard Clerk consent flow.');
  const scopes=document.querySelector('#scopes');
  for (const scope of info.scopes) {
    const item=document.createElement('li');item.textContent=scope.description?`${scope.description} (${scope.scope})`:scope.scope;scopes.append(item);
  }
  context=await api('/api/consent/context',{client_id:clientId,redirect_uri:redirect,resource,scope:params.get('scope')||''});
  const name=context.connectors.length===1?context.connectors[0].name:'connected services';
  document.querySelector('#title').textContent=`${clientName} wants to use your ${name}`;
  selected=new Set(context.tools);
  if (context.new) personal().flatMap(c=>c.tools).filter(t=>t.bucket==='read').forEach(t=>selected.add(t.name));
  cable(requestedResource.split('/').pop());
  renderTools();allow.disabled=false;deny.disabled=false;
}
function submitToClerk(consented) {
  const action=clerk.oauthApplication.buildConsentActionUrl({clientId:params.get('client_id')});
  const expected=new URL(config.sdk_url).origin;
  if (new URL(action).origin!==expected) throw Error('Unexpected authorization destination.');
  form.action=action;
  for (const [key,value] of params.entries()) {
    if (['consented','organization_id','_clerk_session_id','__clerk_db_jwt'].includes(key)) continue;
    const field=document.createElement('input');field.type='hidden';field.name=key;field.value=value;form.append(field);
  }
  const decision=document.createElement('input');decision.type='hidden';decision.name='consented';decision.value=String(consented);form.append(decision);
  HTMLFormElement.prototype.submit.call(form);
}
form.addEventListener('submit',async event=>{
  event.preventDefault();if (busy || !context) return;
  busy=true;allow.disabled=true;deny.disabled=true;status.textContent='';
  const consented=event.submitter===allow;
  try {
    if (consented) {
      status.textContent='Saving permissions and returning to your client…';
      await api('/api/consent/approve',{intent:context.intent,tools:[...selected].filter(name=>personal().some(c=>c.tools.some(t=>t.name===name)))});
    }
    submitToClerk(consented);
  } catch(error) {fail(error);busy=false;allow.disabled=false;deny.disabled=false;}
});
document.querySelector('#brand').replaceWith(brand());
start().catch(fail);
