"""Bundled single-page Control Web Console.

A dependency-free HTML/JS page served at `GET /` by the
`WebAdminServer`. It talks only to the JSON + websocket endpoints on
the same origin, so it works from any browser on the LAN with no build
step. Kept as a module-level string constant so the server can serve it
without touching the filesystem (the container ships no static dir).
"""
from __future__ import annotations

CONSOLE_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Otto Voice — Control Console</title>
<style>
  :root { color-scheme: light dark; }
  body { font-family: system-ui, sans-serif; margin: 0; background: #0f172a; color: #e2e8f0; }
  header { padding: 12px 20px; background: #1e293b; display: flex; align-items: center; gap: 16px; }
  header h1 { font-size: 18px; margin: 0; }
  #state-pill { font-size: 13px; padding: 3px 10px; border-radius: 999px; background: #334155; }
  main { display: grid; grid-template-columns: 520px 1fr; gap: 16px; padding: 16px; align-items: stretch; }
  .leftcol { display: flex; flex-direction: column; gap: 24px; }
  .leftcol > section:last-child { flex: 1 1 auto; }
  section { background: #1e293b; border-radius: 10px; padding: 14px; }
  h2 { font-size: 14px; text-transform: uppercase; letter-spacing: .05em; color: #94a3b8; margin: 0 0 10px; }
  .row { display: flex; align-items: center; gap: 8px; margin: 6px 0; }
  label { flex: 1; font-size: 13px; }
  input, select, button, textarea { font: inherit; background: #0f172a; color: inherit; border: 1px solid #334155; border-radius: 6px; padding: 4px 8px; }
  #tt-template { width: 100%; box-sizing: border-box; font-family: ui-monospace, monospace; font-size: 12px; }
  #tt-result { margin-top: 8px; font-size: 13px; color: #94a3b8; }
  code { background: #0f172a; padding: 1px 4px; border-radius: 4px; }
  button { cursor: pointer; background: #2563eb; border-color: #2563eb; }
  button.secondary { background: #334155; border-color: #334155; }
  #params { display: grid; grid-template-columns: repeat(auto-fill, minmax(460px, 1fr)); gap: 16px 28px; align-content: start; }
  .prow { display: flex; flex-direction: column; gap: 5px; }
  .pname { display: flex; align-items: center; gap: 6px; }
  .plabel { font-size: 13px; color: #cbd5e1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .prov { flex: 0 0 auto; font-size: 10px; text-transform: uppercase; letter-spacing: .03em; padding: 1px 6px; border-radius: 4px; color: #fff; }
  .prov.openclaw { background: #7c3aed; }
  .prov.hermes { background: #0891b2; }
  .help { flex: 0 0 auto; cursor: help; width: 16px; height: 16px; line-height: 16px; text-align: center; border-radius: 50%; background: #334155; font-size: 11px; color: #cbd5e1; }
  .pctl { display: flex; align-items: center; gap: 8px; }
  .pctl input, .pctl select { flex: 1 1 auto; min-width: 0; box-sizing: border-box; }
  .pctl button { flex: 0 0 auto; padding: 4px 10px; }
  .pctl .eye { background: #334155; border-color: #334155; padding: 4px 8px; }
  #params-section { margin: 0 16px 16px; }
  /* Card tabs — used by the Live controls / Test message box and the
     Configuration section. The active tab takes the card body colour so
     it reads as connected to the panel below. */
  .lctabs { display: flex; flex-wrap: wrap; gap: 4px; border-bottom: 1px solid #334155; margin-bottom: 14px; }
  .lctab { padding: 8px 18px; color: #94a3b8; cursor: pointer; font-size: 13px; user-select: none; border: 1px solid transparent; border-bottom: none; border-radius: 7px 7px 0 0; margin-bottom: -1px; }
  .lctab:hover { color: #cbd5e1; }
  .lctab.active { background: #1e293b; color: #e2e8f0; font-weight: 600; border-color: #334155; }
  details { margin-top: 10px; }
  summary { cursor: pointer; color: #cbd5e1; font-size: 13px; margin-bottom: 6px; }
  @media (max-width: 760px) { main { grid-template-columns: 1fr; } #logs { height: 45vh; } }
  #logs { font-family: ui-monospace, monospace; font-size: 12px; height: 50vh; overflow: auto; background: #020617; border-radius: 8px; padding: 8px; }
  .log { white-space: pre-wrap; padding: 1px 0; }
  .lvl-WARNING { color: #fbbf24; } .lvl-ERROR, .lvl-CRITICAL { color: #f87171; } .lvl-DEBUG { color: #64748b; }
  .sub { color: #38bdf8; }
  .toolbar { display:flex; gap:8px; margin-bottom:8px; flex-wrap: wrap; }
  small { color:#94a3b8; }
  #status .srow { display: flex; align-items: center; gap: 8px; margin: 5px 0; font-size: 13px; }
  #status .dot { width: 9px; height: 9px; border-radius: 50%; flex: 0 0 auto; background: #64748b; }
  #status .dot.ok { background: #22c55e; }
  #status .dot.bad { background: #ef4444; }
  #status .dot.warn { background: #fbbf24; }
  #status .slabel { flex: 0 0 165px; color: #94a3b8; }
  #status .sval { min-width: 0; color: #e2e8f0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  #status-extra { display: block; margin-top: 10px; line-height: 1.6; }
</style>
</head>
<body>
<header>
  <h1>Otto Voice — Control Console</h1>
  <span id="state-pill">connecting…</span>
  <small id="uptime"></small>
</header>
<main>
  <div class="leftcol">
    <section>
      <h2>Status</h2>
      <div id="status"></div>
      <small id="status-extra"></small>
    </section>
    <section>
      <div class="lctabs" id="lc-tabs">
        <div class="lctab active" data-lc="controls" onclick="lcTab('controls')">Live controls</div>
        <div class="lctab" data-lc="test" onclick="lcTab('test')">Test message</div>
      </div>
      <div id="lc-controls">
        <div class="row"><label>Mute</label><input type="checkbox" id="mute"></div>
        <div class="row"><label>Volume</label><input type="range" id="volume" min="0" max="100"><span id="volume-v"></span></div>
        <div class="row"><label>Profile</label><select id="profile"></select></div>
        <div class="row"><label>Output device</label><select id="device"></select></div>
        <div class="row">
          <button class="secondary" onclick="ctl('reload',{})">Reload</button>
          <button class="secondary" onclick="ctl('restart',{})">Restart</button>
        </div>
        <div class="row"><button onclick="ctl('test_announcement',{text:'Otto announcement test.'})">Test announcement</button></div>
      </div>
      <div id="lc-test" style="display:none">
        <div class="row">
          <input id="testmsg" placeholder="Type a message…" style="flex:1">
          <button onclick="sendTest()">Send turn</button>
        </div>
        <small>Injected as if speech detection produced it — runs the full state machine (wake/capture/AU bypassed).</small>
        <div id="tt-result"></div>
        <details>
          <summary>Detection format</summary>
          <small>JSON the analyzer returns; <code>[text]</code> is replaced by your message. Edit only to change tone, directedness, speaker, etc.</small>
          <textarea id="tt-template" rows="10" spellcheck="false"></textarea>
        </details>
        <hr style="border:none;border-top:1px solid #334155;margin:14px 0">
        <div class="row" style="align-items:stretch">
          <div style="display:flex;flex-direction:column;gap:6px;flex:1">
            <label style="font-size:13px;color:#94a3b8">Effective AU prompt</label>
            <textarea id="au-preview" rows="12" readonly spellcheck="false" style="width:100%;box-sizing:border-box;font-family:ui-monospace,monospace;font-size:12px;resize:vertical;background:#020617"></textarea>
          </div>
          <div style="display:flex;flex-direction:column;gap:6px;justify-content:flex-start">
            <button class="secondary" onclick="loadPromptPreview()">Refresh preview</button>
            <small style="max-width:160px">Shows the exact prompt Gemini receives now, including the routing history.</small>
          </div>
        </div>
        <div class="row">
          <button id="mic-btn" onclick="toggleMic()">🎤 Speak (use mic)</button>
          <div style="display:flex;flex-direction:column;gap:4px">
            <label style="flex:0 0 auto;font-size:13px"><input type="checkbox" id="mic-wake"> use wake word detection</label>
            <label style="flex:0 0 auto;font-size:13px"><input type="checkbox" id="mic-force" checked> reply even if not addressed to Otto</label>
          </div>
          <span id="mic-status" style="font-size:13px;color:#94a3b8"></span>
        </div>
        <small>Streams your microphone into the pipeline. Default: starts capturing immediately (wake word bypassed). Tick <b>use wake word detection</b> to instead run the frames through the wake engine — say the wake phrase to trigger the real end-to-end turn (capture → understanding → agent → TTS → cast). Click again to stop.</small>
      </div>
    </section>
  </div>
  <section>
    <h2>Subsystem logs</h2>
    <div class="toolbar">
      <select id="f-sub"><option value="">all subsystems</option></select>
      <select id="f-lvl">
        <option value="0">all levels</option>
        <option value="10">DEBUG+</option>
        <option value="20">INFO+</option>
        <option value="30">WARNING+</option>
        <option value="40">ERROR+</option>
      </select>
      <button class="secondary" onclick="loadLogs()">Refresh</button>
      <label><input type="checkbox" id="follow" checked> follow</label>
    </div>
    <div id="logs"></div>
  </section>
</main>
<section id="params-section">
  <div class="lctabs" id="param-tabs"></div>
  <small style="display:block; margin-bottom:12px">Configuration — pick a subsystem; changes are saved and survive a restart.</small>
  <div id="params"></div>
</section>
<script>
const $ = (id) => document.getElementById(id);
let cursor = 0;

async function getJSON(u){ const r = await fetch(u); return r.json(); }
async function postJSON(u, b){ const r = await fetch(u,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)}); return r.json(); }

function ctl(name, body){ return postJSON('/api/control/'+name, body).then(loadState); }

function lcTab(which){
  document.querySelectorAll('#lc-tabs .lctab').forEach(t=>t.classList.toggle('active', t.dataset.lc===which));
  $('lc-controls').style.display = which==='controls' ? '' : 'none';
  $('lc-test').style.display = which==='test' ? '' : 'none';
}
async function loadTestTemplate(){
  try { const r = await getJSON('/api/test_template'); $('tt-template').value = r.template; } catch(e){}
}
async function loadPromptPreview(){
  try { const r = await getJSON('/api/effective_prompt_preview'); $('au-preview').value = r.effective_prompt || r.prompt || ''; } catch(e){ $('au-preview').value = 'preview unavailable'; }
}
async function sendTest(){
  const t = $('testmsg').value.trim(); if(!t) return;
  $('tt-result').textContent = 'sending…';
  const res = await postJSON('/api/control/test_turn', {text:t, prompt_template:$('tt-template').value});
  $('tt-result').textContent = res.accepted ? ('accepted — '+res.detail) : ('not accepted — '+res.detail);
}

// --- microphone injection -------------------------------------------------
let micWS=null, micCtx=null, micNode=null, micSrc=null, micStream=null, micActive=false;
function micStatus(t){ $('mic-status').textContent = t; }
function downsample(buf, inRate, outRate){
  if(outRate>=inRate) return buf;
  const ratio=inRate/outRate, newLen=Math.round(buf.length/ratio), out=new Float32Array(newLen);
  let pos=0;
  for(let i=0;i<newLen;i++){ const next=Math.round((i+1)*ratio); let sum=0,c=0; for(let j=pos;j<next&&j<buf.length;j++){sum+=buf[j];c++;} out[i]=c?sum/c:0; pos=next; }
  return out;
}
function floatTo16(buf){
  const dv=new DataView(new ArrayBuffer(buf.length*2));
  for(let i=0;i<buf.length;i++){ let s=Math.max(-1,Math.min(1,buf[i])); dv.setInt16(i*2, s<0?s*0x8000:s*0x7fff, true); }
  return dv.buffer;
}
async function toggleMic(){
  if(micActive){ stopMic('stopped'); return; }
  if(!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia){
    micStatus('mic needs https or http://localhost (secure context)'); return; }
  try { micStream = await navigator.mediaDevices.getUserMedia({audio:{channelCount:1, echoCancellation:true, noiseSuppression:true}}); }
  catch(e){ micStatus('mic permission denied'); return; }
  const force = $('mic-force').checked ? '1' : '0';
  const wake = $('mic-wake').checked ? '1' : '0';
  micWS = new WebSocket((location.protocol==='https:'?'wss':'ws')+'://'+location.host+'/api/mic?force='+force+'&wake='+wake);
  micWS.binaryType='arraybuffer';
  micWS.onmessage=(m)=>{ let msg; try{ msg=JSON.parse(m.data); }catch(e){ return; }
    if(msg.type==='started'){ micStatus(wake==='1' ? 'listening for wake word… say it, then speak' : 'listening… speak, then Stop'); }
    else if(msg.type==='error'){ stopMic(msg.detail); } };
  micWS.onclose=()=>{ if(micActive) stopMic('disconnected'); };
  micWS.onopen=()=>{
    micCtx = new (window.AudioContext||window.webkitAudioContext)();
    micSrc = micCtx.createMediaStreamSource(micStream);
    micNode = micCtx.createScriptProcessor(4096,1,1);
    micNode.onaudioprocess=(e)=>{ if(!micWS || micWS.readyState!==1) return;
      micWS.send(floatTo16(downsample(e.inputBuffer.getChannelData(0), micCtx.sampleRate, 16000))); };
    micSrc.connect(micNode); micNode.connect(micCtx.destination);
    micActive=true; $('mic-btn').textContent='■ Stop';
  };
}
function stopMic(reason){
  micActive=false; $('mic-btn').textContent='🎤 Speak (use mic)';
  try{ if(micWS && micWS.readyState===1){ micWS.send('stop'); micWS.close(); } }catch(e){}
  try{ if(micNode){ micNode.disconnect(); micNode.onaudioprocess=null; } }catch(e){}
  try{ if(micSrc) micSrc.disconnect(); }catch(e){}
  try{ if(micCtx) micCtx.close(); }catch(e){}
  try{ if(micStream) micStream.getTracks().forEach(t=>t.stop()); }catch(e){}
  micWS=micNode=micCtx=micSrc=micStream=null;
  if(reason) micStatus(reason);
}

function renderState(s){
  $('state-pill').textContent = s.state + (s.degraded ? ' (degraded)' : '');
  $('uptime').textContent = 'up ' + s.uptime_seconds + 's · ' + (s.satellite_connected ? 'sat ✓' : 'sat ✗');
  $('mute').checked = !!s.muted;
  $('volume').value = s.volume; $('volume-v').textContent = s.volume;
  const dev = $('device');
  const devs = (s.discovered_devices||[]).slice();
  if (s.output_device && !devs.includes(s.output_device)) devs.push(s.output_device);
  dev.innerHTML = devs.map(d=>`<option ${d===s.output_device?'selected':''}>${d}</option>`).join('');
  $('profile').value = s.volume_profile;
  renderStatus(s);
}

function statusItems(s){
  const st = (s.state||'').toUpperCase();
  const capturing = st==='WAKE_HIT' || st==='CAPTURING';
  const inTurn = capturing || st==='PROCESSING' || st==='RESPONDING';
  const castFound = !!s.output_device && (s.discovered_devices||[]).includes(s.output_device);
  const items = [
    {label:'State machine', val:(s.state||'?')+(s.degraded?' (degraded)':''),
     cls:(st==='ERROR'||st==='UNCONFIGURED')?'bad':(inTurn?'warn':'ok')},
  ];
  if ('ha_connected' in s) items.push({label:'Home Assistant', val:s.ha_connected?'connected':'disconnected', cls:s.ha_connected?'ok':'bad'});
  items.push({label:'Microphone (satellite)', val:s.satellite_connected?'streaming':'offline', cls:s.satellite_connected?'ok':'bad'});
  items.push({label:'Audio capture', val:capturing?'capturing':'idle', cls:capturing?'warn':''});
  // Prefer the server's reachability signal (from cast discovery); fall
  // back to membership in the discovered list when it is absent.
  const available = ('cast_available' in s) ? s.cast_available : castFound;
  let castVal, castCls;
  if (!s.output_device){ castVal='none selected'; castCls=''; }
  else if (available){ castVal=s.output_device+' — available'; castCls='ok'; }
  else { castVal=s.output_device+' — unavailable'; castCls='bad'; }
  items.push({label:'Cast device', val:castVal, cls:castCls});
  items.push({label:'Configured', val:s.configured?'yes':'no', cls:s.configured?'ok':'bad'});
  items.push({label:'Muted', val:s.muted?'yes':'no', cls:s.muted?'warn':'ok'});
  return items;
}

function renderStatus(s){
  const box=$('status'); box.innerHTML='';
  for (const it of statusItems(s)){
    const row=document.createElement('div'); row.className='srow';
    const dot=document.createElement('span'); dot.className='dot'+(it.cls?(' '+it.cls):'');
    const lab=document.createElement('span'); lab.className='slabel'; lab.textContent=it.label;
    const val=document.createElement('span'); val.className='sval'; val.textContent=it.val; val.title=it.val;
    row.appendChild(dot); row.appendChild(lab); row.appendChild(val); box.appendChild(row);
  }
  const b=s.selected_backends||{};
  $('status-extra').textContent =
    'AU: '+(b.audio_understanding||'—')+' · TTS: '+(b.tts||'—')+
    ' · profile: '+(s.volume_profile||'—')+' · vol '+(s.volume??'—')+
    ' · cast scan: '+((s.discovered_devices||[]).length)+' found'+
    ' · conv depth '+(s.conversation_depth??0)+' · up '+(s.uptime_seconds??0)+'s';
}

async function loadState(){ renderState(await getJSON('/api/state')); }

let allParams = [], paramConfig = {}, activeTab = null;

async function loadParams(){
  allParams = (await getJSON('/api/parameters')).parameters;
  paramConfig = (await getJSON('/api/config')).config || {};
  // One tab per top-level config section (subsystem), in first-seen order.
  const groups = [];
  for (const p of allParams){ const g = p.path.split('.')[0]; if (!groups.includes(g)) groups.push(g); }
  if (!groups.includes(activeTab)) activeTab = groups[0] || null;
  renderParamTabs(groups);
  renderParamsForTab();
}

function renderParamTabs(groups){
  const tabs = $('param-tabs'); tabs.innerHTML = '';
  for (const g of groups){
    const b = document.createElement('div');
    b.className = 'lctab' + (g === activeTab ? ' active' : '');
    b.textContent = g;
    b.onclick = () => { activeTab = g; renderParamTabs(groups); renderParamsForTab(); };
    tabs.appendChild(b);
  }
}

function renderParamsForTab(){
  const get = (p) => p.split('.').reduce((o,k)=> (o||{})[k], paramConfig);
  const box = $('params'); box.innerHTML = '';
  for (const p of allParams){
    if (p.path.split('.')[0] !== activeTab) continue;
    if (p.hidden) continue;
    const row = document.createElement('div'); row.className = 'prow';
    // Drop the leading "<subsystem>." from the displayed name; the full
    // dotted path is kept for the API call and the hover tooltip.
    const shortName = p.path.substring(p.path.indexOf('.') + 1);
    const name = document.createElement('div'); name.className = 'pname';
    const lab = document.createElement('span'); lab.className = 'plabel'; lab.textContent = shortName; lab.title = p.path; name.appendChild(lab);
    if (p.provider){ const chip=document.createElement('span'); chip.className='prov '+p.provider; chip.textContent=p.provider; chip.title='Only used by the '+p.provider+' gateway'; name.appendChild(chip); }
    if (p.help){ const q=document.createElement('span'); q.className='help'; q.textContent='?'; q.title=p.help; name.appendChild(q); }
    row.appendChild(name);
    if (p.widget === 'hermes_session'){ renderHermesSession(row, p); box.appendChild(row); continue; }
    const ctl = document.createElement('div'); ctl.className = 'pctl';
    let inp;
    if (p.widget==='textarea'){ inp=document.createElement('textarea'); inp.rows=14; inp.spellcheck=false; inp.style.flex='1 1 auto'; inp.style.minWidth='0'; inp.style.fontFamily='ui-monospace,monospace'; inp.style.fontSize='12px'; }
    else if (p.type==='enum'){ inp=document.createElement('select'); inp.innerHTML=p.options.map(o=>`<option>${o}</option>`).join(''); }
    else if (p.type==='bool'){ inp=document.createElement('input'); inp.type='checkbox'; }
    else { inp=document.createElement('input'); inp.type=(p.type==='int'||p.type==='float')?'number':'text'; }
    const cur = get(p.path);
    if (p.secret){
      // Secrets arrive masked ("***"); never prefill that. An empty box
      // means "leave unchanged"; the eye reveals the real value on demand.
      inp.type='password'; inp.placeholder='•••• (set to change)';
    } else if (p.type==='bool'){ inp.checked=!!cur; }
    else if (cur!=null){ inp.value=cur; }
    ctl.appendChild(inp);

    if (p.secret){
      const eye=document.createElement('button'); eye.className='eye'; eye.textContent='👁'; eye.title='show / hide';
      eye.onclick = async ()=>{
        if (inp.type==='password'){
          if (!inp.dataset.loaded){
            try { const r=await getJSON('/api/secret?path='+encodeURIComponent(p.path)); inp.value=r.value||''; } catch(e){}
            inp.dataset.loaded='1';
          }
          inp.type='text'; eye.textContent='🙈';
        } else { inp.type='password'; eye.textContent='👁'; }
      };
      ctl.appendChild(eye);
    }

    const btn=document.createElement('button'); btn.textContent='set';
    btn.onclick = async ()=>{
      if (p.secret && inp.value===''){ return; }  // empty secret = unchanged
      let v = p.type==='bool'? inp.checked : inp.value;
      if (p.type==='int') v=parseInt(v,10); if (p.type==='float') v=parseFloat(v);
      await postJSON('/api/config',{path:p.path, value:v}); await loadParams();
    };
    ctl.appendChild(btn); row.appendChild(ctl); box.appendChild(row);
  }
}

// Format a session's last_active timestamp compactly for the dropdown.
function fmtWhen(v){ const d=new Date(v); return isNaN(d) ? String(v) : d.toLocaleString(); }

// Hermes live-session picker: load sessions from the gateway by name and
// persist the chosen session's id + title together (no id typing).
function renderHermesSession(row, p){
  const cur = p.path.split('.').reduce((o,k)=>(o||{})[k], paramConfig);
  const ctl = document.createElement('div'); ctl.className = 'pctl';
  const sel = document.createElement('select');
  sel.innerHTML = '<option value="">— not set —</option>';
  let titleById = {};
  if (cur){ const o=document.createElement('option'); o.value=cur; o.selected=true; o.textContent='(saved) '+cur; sel.appendChild(o); }
  const load = document.createElement('button'); load.className='secondary'; load.textContent='↻'; load.title='Load sessions from Hermes';
  const set = document.createElement('button'); set.textContent='set';
  const status = document.createElement('small'); status.style.display='block';
  load.onclick = async ()=>{
    status.textContent = 'loading…';
    let r; try { r = await getJSON('/api/hermes/sessions'); } catch(e){ status.textContent='error: '+e; return; }
    if (r.error){ status.textContent = 'error: '+(r.error.detail||r.error.code); return; }
    titleById = {}; sel.innerHTML = '<option value="">— select a session —</option>';
    for (const s of (r.sessions||[])){
      const o=document.createElement('option'); o.value=s.id;
      o.textContent = s.label + (s.last_active ? '  ·  '+fmtWhen(s.last_active) : '');
      if (s.id===r.selected) o.selected=true;
      titleById[s.id] = (s.title!=null ? s.title : s.label);
      sel.appendChild(o);
    }
    status.textContent = (r.sessions||[]).length+' live session(s), newest first. '
      + 'Optional: if gateway.session_key is a telegram chat key the group resolves '
      + 'automatically — picking here is a manual fallback for a specific conversation.';
  };
  set.onclick = async ()=>{
    const id = sel.value; if(!id) return;
    const title = (titleById[id]!==undefined) ? titleById[id] : null;
    await postJSON('/api/config', {gateway:{hermes_session_id:id, hermes_session_title:title}});
    await loadParams();
  };
  ctl.appendChild(sel); ctl.appendChild(load); ctl.appendChild(set);
  row.appendChild(ctl); row.appendChild(status);
}

function lvlName(n){ return n; }
function appendLogs(entries){
  const box=$('logs');
  for (const e of entries){
    const d=document.createElement('div'); d.className='log lvl-'+e.level;
    d.innerHTML = `<span class="sub">[${e.subsystem}]</span> ${e.level} ${e.message}`;
    box.appendChild(d); cursor=e.seq;
  }
  if ($('follow').checked) box.scrollTop = box.scrollHeight;
}

async function loadLogs(){
  $('logs').innerHTML=''; cursor=0;
  const sub=$('f-sub').value, lvl=$('f-lvl').value;
  const {logs} = await getJSON(`/api/logs?subsystem=${sub}&level=${lvl}&limit=400`);
  appendLogs(logs);
}

async function initSubs(){
  const {subsystems} = await getJSON('/api/subsystems');
  $('f-sub').innerHTML = '<option value="">all subsystems</option>' + subsystems.map(s=>`<option>${s}</option>`).join('');
}
async function initProfiles(){
  const {parameters} = await getJSON('/api/parameters');
  const prof = parameters.find(p=>p.path==='playback.default_profile');
  // profile control uses live profile names from /api/state options if present
  $('profile').innerHTML = ['silent','quiet','normal','loud'].map(o=>`<option>${o}</option>`).join('');
}

$('mute').onchange = e => ctl('mute',{muted:e.target.checked});
$('volume').onchange = e => ctl('volume',{volume:parseInt(e.target.value,10)});
$('profile').onchange = e => ctl('profile',{profile:e.target.value});
$('device').onchange = e => ctl('output_device',{device:e.target.value});

function connectWS(){
  const ws = new WebSocket((location.protocol==='https:'?'wss':'ws')+'://'+location.host+'/api/ws');
  ws.onmessage = (m)=>{ const msg=JSON.parse(m.data);
    if (msg.type==='state') renderState(msg.payload);
    else if (msg.type==='logs') appendLogs(msg.payload.filter(e=>e.seq>cursor)); };
  ws.onclose = ()=> setTimeout(connectWS, 2000);
}

(async function(){ await initSubs(); await initProfiles(); await loadTestTemplate(); await loadState(); await loadParams(); await loadPromptPreview(); await loadLogs(); connectWS(); })();
</script>
</body>
</html>
"""
