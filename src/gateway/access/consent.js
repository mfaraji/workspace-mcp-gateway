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
const TOOL_CHECKS='#tools input.tool-check';
function summary() {
  const selected = [...document.querySelectorAll(`${TOOL_CHECKS}:checked`)];
  const reads = selected.filter(i => i.dataset.risk === 'read').length;
  document.querySelector('#summary').textContent = `${reads} read tools · ${selected.length - reads} write tools selected`;
}
// Read / Write / Delete buckets; a tool is a delete when its action verb is delete or trash.
function bucketOf(tool) {
  if (tool.risk === 'read') return 'read';
  return /(^|_)(delete|trash)(_|$)/.test(tool.name) ? 'delete' : 'write';
}
const BUCKETS = [['read','Read'],['write','Write'],['delete','Delete']];
function syncAggregate(box, checks) {
  const on = checks.filter(c => c.checked).length;
  box.checked = checks.length > 0 && on === checks.length;
  box.indeterminate = on > 0 && on < checks.length;
}
function syncAggregates() {
  for (const box of document.querySelectorAll('#tools input.bucket-check')) {
    syncAggregate(box, [...box.closest('.bucket').querySelectorAll('input.tool-check')]);
  }
  const all = document.querySelector('#select-all');
  if (all) syncAggregate(all, [...document.querySelectorAll(TOOL_CHECKS)]);
  summary();
}
function aggregateBox(label, onToggle) {
  const row = document.createElement('label'); row.className = 'bucket-head';
  const box = document.createElement('input'); box.type = 'checkbox';
  box.onchange = () => { onToggle(box.checked); syncAggregates(); };
  const text = document.createElement('span'); text.textContent = label;
  row.append(box, text);
  return {row, box};
}
async function api(path, body) {
  const token = await clerk.session.getToken();
  const response = await fetch(path, {method:'POST', headers:{
    'Content-Type':'application/json', 'Authorization':`Bearer ${token}`
  }, body:JSON.stringify(body)});
  if (!response.ok) throw Error('Unable to validate this permission request. Return to your client and reconnect.');
  return response.json();
}
function renderTools() {
  const root = document.querySelector('#tools'); root.replaceChildren(); root.setAttribute('aria-busy','false');
  if (context.connectors.some(c => c.access_mode !== 'authenticated_shared' && c.tools.length)) {
    const {row, box} = aggregateBox('Select all permissions', on => {
      document.querySelectorAll(TOOL_CHECKS).forEach(i => { i.checked = on; });
    });
    box.id = 'select-all'; row.classList.add('select-all'); root.append(row);
  }
  for (const connector of context.connectors) {
    const group = document.createElement('fieldset');
    const legend = document.createElement('legend'); legend.textContent = connector.name; group.append(legend);
    if (connector.access_mode==='authenticated_shared') {
      const note=document.createElement('p');note.textContent='Available to signed-in users';
      group.append(note);root.append(group);continue;
    }
    for (const [key, title] of BUCKETS) {
      const tools = connector.tools.filter(t => bucketOf(t) === key);
      if (!tools.length) continue;
      const bucket = document.createElement('div'); bucket.className = `bucket bucket-${key}`;
      const {row, box} = aggregateBox(`${title} (${tools.length})`, on => {
        bucket.querySelectorAll('input.tool-check').forEach(i => { i.checked = on; });
      });
      box.classList.add('bucket-check'); bucket.append(row);
      for (const tool of tools) {
        const label=document.createElement('label');label.className='tool';
        const checkbox=document.createElement('input');checkbox.type='checkbox';checkbox.value=tool.name;checkbox.className='tool-check';
        checkbox.dataset.risk=tool.risk;checkbox.checked=context.tools.includes(tool.name);checkbox.onchange=syncAggregates;
        const copy=document.createElement('span');copy.className='tool-copy';
        const top=document.createElement('span');top.className='tool-top';
        const name=document.createElement('span');name.className='tool-name';
        name.textContent=tool.name.replace(/^(telegram_|google_calendar_|google_tasks_|google_gmail_|google_drive_|apex_wealth_|apex_transactions_|apex_|recipes_|finance_|fitness_|web_)/,'').replaceAll('_',' ').replace(/^./,c=>c.toUpperCase());
        const risk=document.createElement('span');risk.className=`risk${tool.risk==='read'?'':' write'}`;risk.textContent=key==='delete'?'Delete':tool.risk==='read'?'Read':'Write';
        const description=document.createElement('span');description.className='tool-description';description.textContent=tool.description;
        const code=document.createElement('span');code.className='tool-code';code.textContent=tool.name;
        top.append(name,risk);copy.append(top,description,code);label.append(checkbox,copy);bucket.append(label);
      }
      group.append(bucket);
    }
    root.append(group);
  }
  syncAggregates();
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
  document.querySelector('#app-name').textContent=info.oauthApplicationName;
  document.querySelector('#account').textContent=clerk.user.primaryEmailAddress?.emailAddress||clerk.user.username||clerk.user.id;
  document.querySelector('#redirect-domain').textContent=info.redirectDomain||new URL(redirect).hostname;
  document.querySelector('#redirect-url').textContent=redirect;
  const resource=params.get('resource');
  if (sharedOnly || clientId===config.browser_client_id || !resource || !(resource===config.resource_root || resource.startsWith(config.resource_root+'/'))) {
    if (!sharedOnly && clientId!==config.browser_client_id && (params.get('scope')||'').split(' ').includes('mcp:tools')) throw Error('The client must request a connector resource. Reconnect using its MCP endpoint.');
    // Unrelated OAuth applications keep Clerk's prebuilt consent and organization handling.
    form.hidden=true;document.querySelector('#title').textContent='Review account access.';
    if (sharedOnly) document.querySelector('#resource-name').textContent='shared data, available to signed-in users';
    clerk.mountOAuthConsent(document.querySelector('#native-consent'));return;
  }
  if (info.scopes.some(s=>s.scope==='user:org:read')) throw Error('Organization access must use the standard Clerk consent flow.');
  const scopes=document.querySelector('#scopes');
  for (const scope of info.scopes) {
    const item=document.createElement('li');item.textContent=scope.description?`${scope.description} (${scope.scope})`:scope.scope;scopes.append(item);
  }
  context=await api('/api/consent/context',{client_id:clientId,redirect_uri:redirect,resource,scope:params.get('scope')||''});
  const name=context.connectors.length===1?context.connectors[0].name:'Workspace connectors';
  document.querySelector('#title').textContent=`Choose your ${name} permissions.`;
  document.querySelector('#connection-name').textContent=name;
  document.querySelector('#resource-name').textContent=name;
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
      await api('/api/consent/approve',{intent:context.intent,tools:[...document.querySelectorAll(`${TOOL_CHECKS}:checked`)].map(i=>i.value)});
    }
    submitToClerk(consented);
  } catch(error) {fail(error);busy=false;allow.disabled=false;deny.disabled=false;}
});
start().catch(fail);
