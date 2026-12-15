/* SupplyIQ UI — consolidation workspace, planning assistant, plan summary. */
'use strict';
const $ = id => document.getElementById(id);
const XL = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet';
let runId = null, rgFiles = [], pmFile = null, busy = false, dataInfo = null;
let latestRun = null;   // the newest finished plan: what the assistant answers from when no run is open

/* ---------- formatting ---------- */
const money = n => '$' + Number(n || 0).toLocaleString('en-US', {maximumFractionDigits: 0});
const usd2 = n => '$' + Number(n || 0).toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2});
const pct = n => (Number(n || 0) * 100).toFixed(1) + '%';
const kmoney = n => { n = Number(n || 0); const a = Math.abs(n);
  return '$' + (a >= 1e6 ? (n / 1e6).toFixed(2) + 'M' : a >= 1e3 ? Math.round(n / 1e3) + 'K' : n.toFixed(0)); };
const numf = n => Number(n || 0).toLocaleString('en-US');
const size = b => b > 1048576 ? (b / 1048576).toFixed(1) + ' MB' : Math.max(1, Math.round(b / 1024)) + ' KB';
const esc = s => String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
const icon = n => '<svg><use href="#i-' + n + '"/></svg>';

/* ---------- status + run pill ---------- */
function status(text, err) { const s = $('st'); s.textContent = text; s.classList.toggle('err', !!err); }
function setRun(state, text) { const p = $('runpill'); p.className = 'runpill ' + state; $('runtxt').textContent = text; }
function setDownload(on) {
  $('dl').disabled = !on; $('dl').title = on ? 'Download the consolidated plan: Excel, PDF, CSV, JSON or ODS' : 'Run a consolidation first';
  $('dl2').style.display = on ? '' : 'none';
}
// Download: pick the format (Excel workbook, PDF report, CSV, JSON, OpenDocument)
function download(e, fmt) {
  if (e) e.preventDefault(); const id = runId || (latestRun && latestRun.run_id); if (!id) return;
  window.location.href = 'download?run_id=' + encodeURIComponent(id) + '&format=' + (fmt || 'xlsx');
}
function dlMenu(open) { $('dlmenu').hidden = !open; $('dl').setAttribute('aria-expanded', open); }
$('dl').addEventListener('click', e => { e.stopPropagation(); dlMenu($('dlmenu').hidden); });
$('dl2').addEventListener('click', e => { e.preventDefault(); e.stopPropagation(); $('dl').scrollIntoView({block: 'nearest'}); dlMenu(true); });
$('dlmenu').addEventListener('click', e => { const b = e.target.closest('[data-fmt]'); if (!b) return; dlMenu(false); download(null, b.dataset.fmt); });
document.addEventListener('click', e => { if (!e.target.closest('#dlwrap')) dlMenu(false); });
document.addEventListener('keydown', e => { if (e.key === 'Escape') dlMenu(false); });

/* ---------- agent fleet ---------- */
async function loadAgents() {
  try {
    const j = await (await fetch('agents')).json(); const a = j.agents || [];
    const on = a.filter(x => x.online).length;
    $('agdot').className = 'dot ' + (on === a.length ? 'ok' : 'bad');
    $('agtxt').textContent = on + '/' + a.length + ' agents online';
    return a;
  } catch (e) { $('agdot').className = 'dot bad'; $('agtxt').textContent = 'Agents unreachable'; return []; }
}
function agentRow(x) {
  return '<div class="arow"><span class="d ' + (x.online ? 'on' : 'off') + '"></span><span class="t"><b>' + esc(x.name) + '</b>'
    + '<small>' + esc(x.role) + '</small></span>'
    + '<span class="s' + (x.online ? '' : ' off') + '">' + (x.online ? 'Online' : 'Offline') + '</span></div>';
}
let agentsBusy = false;
async function refreshAgents() {
  if (agentsBusy) return; agentsBusy = true; $('arefresh').disabled = true; $('arefresh').textContent = 'Checking…';
  if (!$('alist').querySelector('.arow')) $('alist').innerHTML = '<div class="ahint">Checking agents… an idle agent can take a few seconds to wake up.</div>';
  const a = await loadAgents();
  const on = a.filter(x => x.online).length;
  $('asub').textContent = a.length ? on + ' of ' + a.length + ' agents online' : 'Agent status unavailable';
  $('alist').innerHTML = a.length ? a.map(agentRow).join('') : '<div class="ahint">Could not load agent status. Try Refresh.</div>';
  agentsBusy = false; $('arefresh').disabled = false; $('arefresh').textContent = 'Refresh';
}
let navBeforeAgents = null;
function openAgents(e) {
  if (e) e.preventDefault();
  navBeforeAgents = document.querySelector('.nav a.active');
  document.querySelectorAll('.nav a').forEach(a => a.classList.remove('active')); $('agentslink').classList.add('active');
  $('amodal').style.display = 'flex';
  refreshAgents();
}
function closeAgents() {
  $('amodal').style.display = 'none'; $('agentslink').classList.remove('active');
  (navBeforeAgents && navBeforeAgents !== $('agentslink') ? navBeforeAgents : $('navcons')).classList.add('active');
}
$('agentslink').addEventListener('click', openAgents); $('online').addEventListener('click', openAgents);
$('arefresh').addEventListener('click', refreshAgents);
$('aclose').addEventListener('click', closeAgents);
$('amodal').addEventListener('click', e => { if (e.target === $('amodal')) closeAgents(); });
document.addEventListener('keydown', e => { if (e.key === 'Escape' && $('amodal').style.display !== 'none') closeAgents(); });

/* ---------- navigation: Plan / Architecture tabs + the assistant pop-up ---------- */
const TITLES = {plan: 'Demand & supply plan', dash: 'Dashboard', data: 'Data in BigQuery', assist: 'Planning assistant', arch: 'System architecture'};
function showView(v) {
  if (!TITLES[v]) v = 'plan';
  for (const k of ['plan', 'dash', 'data', 'assist', 'arch']) {
    $('view' + k).hidden = k !== v;
    if ($('tab' + k)) { $('tab' + k).classList.toggle('active', k === v); $('tab' + k).setAttribute('aria-selected', String(k === v)); }
  }
  document.querySelectorAll('.nav a').forEach(a => a.classList.remove('active'));
  $({plan: 'navcons', dash: 'navdash', data: 'navdata', assist: 'navassist', arch: 'navarch'}[v]).classList.add('active');
  if (v === 'data') loadData();
  if (v === 'dash' && window.SupplyDashboard) SupplyDashboard.load(runId);
  if (v === 'assist') { loadChats(); setTimeout(() => $('q').focus(), 0); }
  $('pagetitle').textContent = TITLES[v];
  try { history.replaceState(null, '', '#' + v); } catch (e) { /* ignore */ }
  if (v === 'arch') showArch();
}
function openAI() { showView('assist'); }        // the assistant is its own tab now
function closeAI() { /* nothing to close */ }
$('navcons').addEventListener('click', e => { e.preventDefault(); showView('plan'); });
document.addEventListener('click', e => { const g = e.target.closest('#sumbody [data-goto]'); if (g) showView(g.dataset.goto); });
$('navassist').addEventListener('click', e => { e.preventDefault(); showView('assist'); });
$('navdash').addEventListener('click', e => { e.preventDefault(); showView('dash'); });
$('navdata').addEventListener('click', e => { e.preventDefault(); showView('data'); });
$('tabplan').addEventListener('click', () => showView('plan'));
$('tabassist').addEventListener('click', () => showView('assist'));
$('tabarch').addEventListener('click', () => showView('arch'));
$('gotoplan').addEventListener('click', e => { e.preventDefault(); showView('plan'); });

/* ---------- architecture: live diagram with dotted connectors ---------- */
const LINKS = [['n-ui', 'n-gw', 'http'],
  ['n-orch', 'n-ds', 'mcp'], ['n-orch', 'n-fc', 'mcp'], ['n-orch', 'n-sp', 'mcp'], ['n-orch', 'n-co', 'mcp'],
];
function drawArch() {
  const box = $('arch'), svg = $('archlinks'); if (!box || $('viewarch').hidden) return;
  if (getComputedStyle(svg).display === 'none') { svg.innerHTML = ''; return; }
  const b = box.getBoundingClientRect(); svg.setAttribute('width', b.width); svg.setAttribute('height', b.height);
  const P = (id, side) => { const r = $(id).getBoundingClientRect(), x = r.left - b.left, y = r.top - b.top;
    return side === 'b' ? [x + r.width / 2, y + r.height] : side === 't' ? [x + r.width / 2, y]
         : side === 'r' ? [x + r.width, y + r.height / 2] : [x, y + r.height / 2]; };
  let out = '';
  for (const [a, c, kind] of LINKS) {
    let p1, p2, d;
    if (kind === 'side') { p1 = P(a, 'r'); p2 = P(c, 'l'); d = `M${p1[0]},${p1[1]} H${p2[0]}`; }
    else if (kind === 'ai') { p1 = P(a, 'b'); p2 = P(c, 't'); d = `M${p1[0]},${p1[1]} V${p2[1]}`; p2 = [p1[0], p2[1]]; }
    else { p1 = P(a, 'b'); p2 = P(c, 't'); const my = (p1[1] + p2[1]) / 2; d = `M${p1[0]},${p1[1]} V${my} H${p2[0]} V${p2[1]}`; }
    out += `<path class="lk ${kind}" d="${d}"/><circle class="dt ${kind}" cx="${p1[0]}" cy="${p1[1]}" r="3.5"/><circle class="dt ${kind}" cx="${p2[0]}" cy="${p2[1]}" r="3.5"/>`;
  }
  svg.innerHTML = out;
}
async function showArch() {
  requestAnimationFrame(drawArch);
  const a = await loadAgents(), on = a.filter(x => x.online).length;
  document.querySelectorAll('#arch .st').forEach(el => {
    const x = a.find(g => (g.name || '').toLowerCase().replace(/[\s-]/g, '_') === el.dataset.agent);
    el.className = 'st ' + (x ? (x.online ? 'on' : 'off') : '');
    el.title = x ? (x.online ? 'Online' : 'Offline') : 'Unknown';
  });
  $('archnote').textContent = a.length ? on + ' of ' + a.length + ' agents online · '
    + ($('runtxt').textContent || 'No run yet') : 'Could not reach the agents.';
  drawArch();
}
window.addEventListener('resize', () => requestAnimationFrame(drawArch));
// steps: highlight the services a step uses; Play walks through all seven
let archTimer = null;
function archStep(i) {
  const items = [...document.querySelectorAll('#archsteps li')];
  items.forEach((li, k) => li.classList.toggle('on', k === i));
  const hl = i >= 0 && items[i] ? items[i].dataset.hl.split(' ') : [];
  $('arch').classList.toggle('focus', hl.length > 0);
  document.querySelectorAll('#arch .node').forEach(n => n.classList.toggle('hl', hl.includes(n.id)));
}
function archStop() { clearInterval(archTimer); archTimer = null; $('archplay').lastChild.textContent = 'Play'; }
$('archsteps').addEventListener('click', e => {
  const li = e.target.closest('li'); if (!li) return; archStop();
  const i = [...li.parentNode.children].indexOf(li);
  archStep(li.classList.contains('on') ? -1 : i);
});
$('archplay').addEventListener('click', () => {
  if (archTimer) { archStop(); archStep(-1); return; }
  let i = 0; archStep(0); $('archplay').lastChild.textContent = 'Stop';
  archTimer = setInterval(() => { i += 1; if (i > 6) { archStop(); archStep(-1); } else archStep(i); }, 2600);
});

/* ---------- file inputs (read into memory at attach time) ---------- */
async function snap(f) { return new File([await f.arrayBuffer()], f.name, {type: f.type || XL}); }
async function snapAll(list) {
  const ok = [], bad = [];
  for (const f of list) {
    if (!INPUT_OK.test(f.name)) { bad.push(f.name + ' (unsupported type)'); continue; }
    try { ok.push(await snap(f)); } catch (e) { bad.push(f.name); }
  }
  return [ok, bad];
}
function renderFiles() {
  const box = $('files');
  if (!rgFiles.length) { box.innerHTML = ''; return; }
  box.innerHTML = rgFiles.map((f, i) => '<div class="frow"><span class="fi">' + icon('sheet') + '</span><span class="fn"><b>' + esc(f.name)
    + '</b><small>' + size(f.size) + ' · ready</small></span><button class="rm" data-i="' + i + '" title="Remove">' + icon('x') + '</button></div>').join('')
    + '<div class="fsum">' + rgFiles.length + ' regional sheet' + (rgFiles.length > 1 ? 's' : '') + ' attached</div>';
  box.querySelectorAll('.rm').forEach(b => b.addEventListener('click', () => { rgFiles.splice(+b.dataset.i, 1); renderFiles(); readyText(); onFilesChanged(); }));
}
function renderGuide() {
  if (!$('guide')) return;                       // results are showing instead
  const g = (id, done, text) => { $(id).classList.toggle('done', done); $(id + 's').textContent = text; };
  g('g1', rgFiles.length > 0, rgFiles.length ? rgFiles.length + ' sheet' + (rgFiles.length > 1 ? 's' : '') + ' attached' : 'one file per region: Excel, CSV, JSON or ODS');
  g('g2', !!pmFile, pmFile ? pmFile.name : bqMaster() ? 'optional: the one in BigQuery is used' : (rgFiles.length ? 'missing: supply risk will be skipped' : 'needed for supply risk'));
  $('g2').classList.toggle('warn', rgFiles.length > 0 && !pmFile && !bqMaster());
  $('g3').classList.toggle('next', rgFiles.length > 0);
}
function readyText() {
  renderGuide();
  $('consolidate').disabled = busy || !rgFiles.length;
  $('consolidate').title = rgFiles.length ? 'Run all four agents on these sheets' : 'Attach the regional sheets first';
  document.querySelector('.pmrow').classList.toggle('need', rgFiles.length > 0 && !pmFile && !bqMaster());
  const bqn = bqRegions();
  status(!rgFiles.length ? (bqn ? 'Attach new regional sheets; regions you do not upload are taken from BigQuery (' + bqn + ' there now).' : 'Attach the regional forecast sheets to begin.')
    : (pmFile ? rgFiles.length + ' sheet(s) + product master ready.' : bqMaster() ? rgFiles.length + ' sheet(s) ready; the product master comes from BigQuery.'
       : rgFiles.length + ' sheet(s) ready. Without a product master, supply risk is skipped.')
      + (bqn ? ' Other regions come from BigQuery; your sheets are saved there.' : '') + ' Click Run all agents (▾ to run only some).');
}
const IS_MASTER = /(product[\s_-]*master|master[\s_-]*data|^master|reference)/i;   // by file name
const INPUT_OK = /\.(xlsx|xlsm|xls|ods|csv|tsv|json|parquet|pdf)$/i;   // structured data only; converted to Excel on upload
async function addFiles(list) {
  // Sort what was dropped: Excel temp/lock files and unsupported file types are skipped,
  // a file named like a product master goes to its own slot, the rest are regional sheets.
  const all = Array.from(list), skipped = [], sheets = [];
  let master = null;
  for (const f of all) {
    if (/^~\$|^\./.test(f.name) || !INPUT_OK.test(f.name)) { skipped.push(f.name); continue; }
    if (IS_MASTER.test(f.name) && !master) master = f; else sheets.push(f);
  }
  const [ok, bad] = await snapAll(sheets);
  for (const f of ok) { const i = rgFiles.findIndex(x => x.name === f.name); if (i >= 0) rgFiles[i] = f; else rgFiles.push(f); }
  let pmNote = '';
  if (master) {
    const [pok, pbad] = await snapAll([master]);
    if (pok[0]) { pmFile = pok[0]; renderPm(); pmNote = 'Recognised ' + master.name + ' as the product master. '; } else bad.push(...pbad);
  }
  renderFiles(); if (ok.length || pmNote) onFilesChanged();
  if (bad.length) { status('Could not read ' + bad.join(', ') + '. Close it in Excel and attach it again.', true); return; }
  readyText();
  const extra = pmNote + (skipped.length ? 'Skipped ' + skipped.length + ' file(s) that are not regional sheets ('
    + skipped.slice(0, 3).join(', ') + (skipped.length > 3 ? ', …' : '') + '). ' : '');
  if (extra) status(extra + $('st').textContent);
}
// a dropped folder: walk it (and its subfolders) and collect every file inside
function entryFiles(entry) {
  return new Promise(res => {
    if (entry.isFile) { entry.file(f => res([f]), () => res([])); return; }
    if (!entry.isDirectory) { res([]); return; }
    const reader = entry.createReader(), out = [];
    const next = () => reader.readEntries(async batch => {
      if (!batch.length) { res(out); return; }
      for (const e of batch) out.push(...await entryFiles(e));
      next();
    }, () => res(out));
    next();
  });
}
$('rg').addEventListener('change', async e => { await addFiles(e.target.files); e.target.value = ''; });
$('rgdir').addEventListener('change', async e => { await addFiles(e.target.files); e.target.value = ''; });
const drop = $('drop');
['dragenter', 'dragover'].forEach(t => drop.addEventListener(t, e => { e.preventDefault(); drop.classList.add('over'); }));
['dragleave', 'drop'].forEach(t => drop.addEventListener(t, e => { e.preventDefault(); drop.classList.remove('over'); }));
drop.addEventListener('drop', async e => {
  const items = Array.from(e.dataTransfer.items || []).map(i => i.webkitGetAsEntry && i.webkitGetAsEntry()).filter(Boolean);
  if (items.some(x => x.isDirectory)) {
    const files = []; for (const it of items) files.push(...await entryFiles(it));
    addFiles(files);
  } else addFiles(e.dataTransfer.files);
});

function renderPm() {
  const row = document.querySelector('.pmrow'); row.classList.toggle('has', !!pmFile);
  $('pmname').textContent = pmFile ? pmFile.name + ' · ' + size(pmFile.size) : bqMaster() ? 'Using the one in BigQuery; attach to replace it' : 'Needed for supply risk: stock, capacity, expiry';
  row.classList.toggle('need', rgFiles.length > 0 && !pmFile && !bqMaster());
  $('pmbtn').textContent = pmFile ? 'Replace' : 'Attach'; $('pmclear').hidden = !pmFile;
}
$('pm').addEventListener('change', async e => {
  const [ok, bad] = await snapAll(e.target.files); e.target.value = '';
  if (ok[0]) { pmFile = ok[0]; onFilesChanged(); } renderPm();
  if (bad.length) status('Could not read ' + bad.join(', ') + '. Close it in Excel and attach it again.', true); else readyText();
});
$('pmclear').addEventListener('click', () => { pmFile = null; renderPm(); readyText(); onFilesChanged(); });

/* ---------- streaming helper ---------- */
async function readStream(resp, onMsg) {
  const rd = resp.body.getReader(), dec = new TextDecoder(); let buf = '';
  for (;;) {
    const {done, value} = await rd.read(); if (done) break;
    buf += dec.decode(value, {stream: true}); let i;
    while ((i = buf.indexOf('\n')) >= 0) { const ln = buf.slice(0, i).trim(); buf = buf.slice(i + 1); if (ln) { try { onMsg(JSON.parse(ln)); } catch (e) {} } }
  }
  if (buf.trim()) { try { onMsg(JSON.parse(buf)); } catch (e) {} }
}

/* ---------- agents: run all (orchestrator) or any one on its own (direct A2A) ---------- */
const STEPS = [['data_steward', 'Data Steward', 'Validate & normalise the regional sheets', ''],
               ['forecaster', 'Forecaster', 'Consensus forecast & forecast value added', ''],
               ['stock_planner', 'Stock Planner', 'Stock, capacity & supply risk', 'parallel'],
               ['cost', 'Cost', 'Drug cost + freight → landed cost & margin', 'parallel'],
               ['workbook', 'Workbook', 'Assemble workbook & executive narrative', '']];
const AGENT_KEYS = STEPS.filter(s => s[0] !== 'workbook').map(s => s[0]);
const NAME = Object.fromEntries(STEPS.map(s => [s[0], s[1]]));
const DESC = Object.fromEntries(STEPS.map(s => [s[0], s[2]]));
const NEEDS = {data_steward: [], forecaster: ['data_steward'], stock_planner: ['forecaster'], cost: ['data_steward', 'forecaster']};
const pipe = {t0: {}, tick: null, start: 0, text: {}, filesDirty: false};
const names = ks => ks.map(k => NAME[k] || k).join(' and ');
const hhmm = t => new Date(t * 1000).toLocaleTimeString('en-US', {hour: '2-digit', minute: '2-digit'});

function renderPipeline() {
  const p = $('pipeline'); p.hidden = false;
  p.innerHTML = '<div class="ptitle"><b id="ptitle">Agents</b><span class="phint">Run all with <i>Run all agents</i>, or run any agent on its own</span><span id="ptime"></span></div>'
    + STEPS.map(([k, l, d, tag]) => '<div class="pstep wait" data-k="' + k + '"><span class="pi"></span><span class="pl"><b>' + l
      + (tag ? ' <em class="ptag" title="In a full run, Stock Planner and Cost run at the same time">parallel</em>' : '')
      + '</b><small>' + d + '</small></span><span class="pt"></span>'
      + (k !== 'workbook' ? '<button class="prun" type="button" data-agent="' + k + '" title="Run ' + l
        + ' on its own, directly over A2A">' + icon('play') + 'Run</button>' : '') + '</div>').join('');
}
function startTimer(title) {
  if ($('pipeline').hidden || !$('pipeline').innerHTML) renderPipeline();
  $('ptitle').textContent = title; pipe.t0 = {}; pipe.start = Date.now();
  $('pipeline').querySelectorAll('.pt').forEach(el => el.textContent = '');
  clearInterval(pipe.tick); $('pipeline').classList.add('busy');
  pipe.tick = setInterval(() => {
    const t = $('ptime'); if (t) t.textContent = Math.round((Date.now() - pipe.start) / 1000) + 's';
    $('pipeline').querySelectorAll('.pstep.running').forEach(el => { const s = pipe.t0[el.dataset.k]; if (s) el.querySelector('.pt').textContent = Math.round((Date.now() - s) / 1000) + 's'; });
  }, 1000);
}
function stopTimer() { clearInterval(pipe.tick); $('pipeline').classList.remove('busy'); }
function setStep(k, state, text, via) {
  const el = $('pipeline').querySelector('[data-k="' + k + '"]'); if (!el) return;
  if (via) {
    let v = el.querySelector('.pvia');
    if (!v) { v = document.createElement('span'); v.className = 'pvia'; el.querySelector('.pt').before(v); }
    v.textContent = via.toUpperCase(); v.classList.toggle('llm', via === 'a2a');
    v.title = via === 'mcp' ? 'Direct tool call over MCP: no AI model, no tokens' : 'Called over A2A: the agent\u2019s Gemini model chose the tool';
  }
  if (state === 'running' && !pipe.t0[k]) pipe.t0[k] = Date.now();
  if (state === 'done' && pipe.t0[k]) el.querySelector('.pt').textContent = Math.round((Date.now() - pipe.t0[k]) / 1000) + 's';
  if (state === 'done' && text && k !== 'workbook') pipe.text[k] = text;
  el.className = 'pstep ' + state; if (text) el.querySelector('small').textContent = text;
}
function rowState(k, cls, text, canRun, why) {
  const el = $('pipeline').querySelector('[data-k="' + k + '"]'); if (!el) return;
  el.className = 'pstep ' + cls; el.querySelector('small').textContent = text;
  const b = el.querySelector('.prun');
  if (b) { b.disabled = !canRun; b.title = canRun ? 'Run ' + NAME[k] + ' on its own, directly over A2A' : why; }
}
/* Paint each agent's state: done, out of date, ready, or blocked on an earlier agent.
   st = /run_status for the current run, or null when the attached files are not uploaded yet. */
function applyStatus(st) {
  if (!rgFiles.length && !runId) { $('pipeline').hidden = true; return; }
  if ($('pipeline').hidden || !$('pipeline').innerHTML) renderPipeline();
  $('ptitle').textContent = 'Agents';
  const a = (st && st.agents) || {};
  for (const k of AGENT_KEYS) {
    const s = a[k] || {done: false, stale: false, ready: k === 'data_steward' && rgFiles.length > 0,
                       missing: NEEDS[k], changed: []};
    const ready = s.ready || (k === 'data_steward' && rgFiles.length > 0);
    if (s.done && s.stale) rowState(k, 'stale', 'Out of date: ' + names(s.changed) + ' ran again after it. Run it to update.', ready, '');
    else if (s.done) rowState(k, 'done', (pipe.text[k] || 'Done') + ' · ' + hhmm(s.updated), ready, '');
    else if (ready) rowState(k, 'wait ready', DESC[k] + ' · ready to run', true, '');
    else rowState(k, 'wait', 'Needs ' + names(s.missing.length ? s.missing : NEEDS[k]) + ' first', false,
                  'Run ' + names(s.missing.length ? s.missing : NEEDS[k]) + ' first');
  }
  pipe.last = st;
  markSelection();
  const wb = st ? st.workbook : 'none';
  if (wb === 'fresh') rowState('workbook', 'done', 'Workbook and summary are up to date', false, '');
  else if (wb === 'stale') rowState('workbook', 'stale', 'Out of date: rebuilds when every agent above is up to date', false, '');
  else rowState('workbook', 'wait', 'Builds automatically once all four agents have run', false, '');
  setDownload(wb !== 'none');
}
async function refreshStatus() {
  if (!runId || pipe.filesDirty) { applyStatus(null); return null; }
  try { const st = await (await fetch('run_status?run_id=' + encodeURIComponent(runId))).json(); applyStatus(st); return st; }
  catch (e) { return null; }
}
function onFilesChanged() { if (runId) pipe.filesDirty = true; pipe.text = {}; applyStatus(null); updatePick(); schedulePreview(); }

/* Read one NDJSON stream from a run endpoint into the agent rows. */
async function streamRun(url, init) {
  let ok = false, err = '', workbook = false, hint = '', ai = null;
  try {
    const r = await fetch(url, init);
    if (!r.ok) { let t = await r.text(); try { const j = JSON.parse(t); t = j.error || j.detail || t; } catch (e) {} throw new Error(String(t).slice(0, 200)); }
    await readStream(r, m => {
      if (m.type === 'start') {
        runId = m.run_id;
        const conv = (m.converted || []).length ? ' Converted ' + m.converted.length + ' file(s) to Excel.' : '';
        if (m.source === 'BigQuery') status('Running on the current data in BigQuery (' + m.files + ' regions)…');
        else if (conv && !(m.bq_regions || []).length) status('Running on your upload.' + conv);
        else if ((m.bq_regions || []).length) status('Your upload + ' + m.bq_regions.length + ' region(s) from BigQuery: ' + m.bq_regions.join(', ').replace(/_/g, ' ') + (m.pm_from_bq ? ' (and the product master)' : '') + '…' + conv);
      }
      else if (m.type === 'step') setStep(m.key, m.state, m.text, m.via);
      else if (m.type === 'done') { runId = m.run_id; ok = true; workbook = !!m.workbook; hint = m.text || ''; ai = m.ai_calls || null; }
      else if (m.type === 'error') err = m.text;
    });
  } catch (e) { err = e.message; }
  return {ok, err, workbook, hint, ai};
}
function lockUi(on, pill) {
  busy = on; $('consolidate').disabled = on || !rgFiles.length; $('demo') && ($('demo').disabled = on);
  if (pill) setRun('running', pill); updatePick();
}

/* Full run: the orchestrator runs every agent by dependency (Stock Planner || Cost). */
$('consolidate').addEventListener('click', () => {
  if (busy) return;
  if (!rgFiles.length) { status('Attach the regional forecast sheets first.', true); return; }
  const fd = new FormData(); for (const f of rgFiles) fd.append('regions', f, f.name); if (pmFile) fd.append('product_master', pmFile, pmFile.name);
  fullRun('consolidate_stream', {method: 'POST', body: fd}, rgFiles.length + ' regional sheet(s)');
});
async function fullRun(url, init, what) {
  $('runmenu').hidden = true;
  lockUi(true, 'Consolidating…'); status('Orchestrator running all agents: direct tool calls over MCP…'); setDownload(false);
  pipe.text = {}; renderPipeline(); startTimer('Full run · ' + what);
  const r = await streamRun(url, init);
  stopTimer();
  if (r.ok) pipe.filesDirty = false;
  await refreshStatus();
  lockUi(false);
  if (r.ok) {
    setRun('done', 'Completed · ' + new Date().toLocaleTimeString('en-US', {hour: '2-digit', minute: '2-digit'}));
    status('Consolidation complete.' + aiNote(r.ai) + ' Review the summary, download the workbook, or ask the assistant.');
    fetchChanges(runId).then(d => { if (d && !d.first && !d.error) status('Consolidation complete. vs the previous plan: ' + d.headline); });
    sysMessage('Plan consolidated (' + what + '). Ask about demand vs supply, freight and drug costs, stock-outs, reorders, expiry, usage history or margins.');
    loadSummary();
  } else { setRun('error', 'Failed'); status('Consolidation failed: ' + (r.err || 'see the agents above') + '.', true); }
}

/* "AI calls: 0 in the pipeline · 1 for the written summary" from the run's done line. */
function aiNote(ai) {
  if (!ai) return '';
  const p = ai.pipeline || 0, n = ai.narrative || 0;
  return ' AI calls: ' + p + ' in the pipeline' + (p ? '' : ' (tool calls only)') + (n ? ' \u00b7 ' + n + ' for the written summary' : '') + '.';
}

/* Single agent: upload the attached files if needed, then call that agent directly (no orchestrator). */
async function ensureRun() {
  if (runId && !pipe.filesDirty) return;
  if (!rgFiles.length) throw new Error('Attach the regional forecast sheets first');
  const fd = new FormData(); for (const f of rgFiles) fd.append('regions', f, f.name); if (pmFile) fd.append('product_master', pmFile, pmFile.name);
  const r = await fetch('upload', {method: 'POST', body: fd});
  if (!r.ok) throw new Error('Upload failed: HTTP ' + r.status);
  runId = (await r.json()).run_id; pipe.filesDirty = false; pipe.text = {};
  showEmpty();
}
/* Run the chosen agents: one -> called directly over A2A (no orchestrator);
   several -> the orchestrator runs just those, by dependency. */
async function runAgents(keys) {
  if (busy || !keys.length) return;
  const label = keys.map(k => NAME[k]).join(', ');
  const one = keys.length === 1;
  lockUi(true, 'Running ' + (one ? NAME[keys[0]] : keys.length + ' agents') + '…');
  status(one ? 'Calling ' + label + ' directly over A2A (no orchestrator)…'
             : 'Orchestrator running ' + label + ' by dependency…');
  let r;
  try {
    await ensureRun(); await refreshStatus();
    startTimer(one ? label + ' · run on its own' : 'Selected agents · ' + label);
    const first = AGENT_KEYS.filter(k => keys.includes(k) && NEEDS[k].every(n => !keys.includes(n)));
    first.forEach(k => setStep(k, 'running', DESC[k]));
    r = await streamRun('agent_run_stream', {method: 'POST', headers: {'Content-Type': 'application/json'},
                                             body: JSON.stringify({run_id: runId, agents: keys})});
  } catch (err) { r = {ok: false, err: err.message}; }
  stopTimer();
  await refreshStatus();
  lockUi(false);
  const t = new Date().toLocaleTimeString('en-US', {hour: '2-digit', minute: '2-digit'});
  if (r.ok) {
    setRun('done', (one ? label : keys.length + ' agents') + ' done · ' + t);
    if (r.workbook) { status(label + ' ran. Every agent is up to date, so the summary and workbook were rebuilt.'); loadSummary(); }
    else status(label + ' ran. ' + (r.hint || ''));
  } else {
    setRun('error', 'Failed');
    keys.forEach(k => { const el = $('pipeline').querySelector('[data-k="' + k + '"]'); if (el && /running|wait/.test(el.className)) setStep(k, 'error', r.err || 'Failed'); });
    status('Could not run ' + label + ': ' + (r.err || 'see the agents above') + '.', true);
  }
}
$('pipeline').addEventListener('click', e => {
  const b = e.target.closest('.prun'); if (!b || b.disabled) return;
  runAgents([b.dataset.agent]);
});

/* ---------- sidebar: choose which agents run ---------- */
const PICK_KEY = 'supplyiq.agents';
const picks = () => [...document.querySelectorAll('#agpick input')];
const selected = () => picks().filter(i => i.checked).map(i => i.value);
try {
  const saved = JSON.parse(localStorage.getItem(PICK_KEY) || 'null');
  if (Array.isArray(saved)) picks().forEach(i => { i.checked = saved.includes(i.value); });
} catch (e) {}
function markSelection() {
  const sel = selected();
  AGENT_KEYS.forEach(k => { const el = $('pipeline').querySelector('[data-k="' + k + '"]');
    if (el) el.classList.toggle('unsel', !sel.includes(k) && !/running/.test(el.className)); });
}
/* What would stop the selection from running: needs that are neither selected nor already done. */
function pickProblems(sel) {
  const done = k => !!(pipe.last && !pipe.filesDirty && pipe.last.agents[k] && pipe.last.agents[k].done);
  return sel.flatMap(k => {
    const lacking = NEEDS[k].filter(n => !sel.includes(n) && !done(n));
    return lacking.length ? [NAME[k] + ' needs ' + names(lacking)] : [];
  });
}
function updatePick() {
  const sel = selected(), hint = $('pickhint'), btn = $('runsel');
  $('runseln').textContent = sel.length ? ' (' + sel.length + ')' : '';
  const haveInputs = rgFiles.length > 0 || (runId && !pipe.filesDirty);
  const probs = pickProblems(sel);
  let msg = '', bad = false;
  if (!haveInputs) msg = 'Attach the regional sheets first.';
  else if (!sel.length) msg = 'Tick at least one agent.';
  else if (probs.length) { msg = probs.join('; ') + ': tick it too, or run it first.'; bad = true; }
  else if (sel.length === 1) msg = 'Runs ' + NAME[sel[0]] + ' on its own, directly over A2A.';
  else if (sel.length === AGENT_KEYS.length) msg = 'Runs all four by dependency (Stock Planner and Cost in parallel).';
  else msg = 'Runs these ' + sel.length + ' by dependency; the others keep their last results.';
  hint.textContent = msg; hint.classList.toggle('bad', bad);
  btn.disabled = busy || !haveInputs || !sel.length || probs.length > 0;
}
picks().forEach(i => i.addEventListener('change', () => {
  try { localStorage.setItem(PICK_KEY, JSON.stringify(selected())); } catch (e) {}
  markSelection(); updatePick();
}));
$('runsel').addEventListener('click', () => { if (!$('runsel').disabled) { $('runmenu').hidden = true; runAgents(selected()); } });
$('runmore').addEventListener('click', e => {
  e.stopPropagation(); const m = $('runmenu'); m.hidden = !m.hidden; $('runmore').setAttribute('aria-expanded', String(!m.hidden));
});
document.addEventListener('click', e => { if (!$('runmenu').hidden && !e.target.closest('.runsplit')) $('runmenu').hidden = true; });
updatePick();

/* ---------- planning assistant ---------- */
const chat = $('chat'), q = $('q'), send = $('send');
function bubble(cls, html) {
  $('chatempty').style.display = 'none';
  const d = document.createElement('div'); d.className = 'msg ' + cls; d.innerHTML = html; chat.appendChild(d);
  chat.scrollTop = chat.scrollHeight; return d;
}
function sysMessage(text) { bubble('sys', esc(text)); }
function renderMd(t) {
  const lines = esc(t).split('\n'), out = []; let i = 0;
  while (i < lines.length) {
    if (/^\s*\|.*\|\s*$/.test(lines[i]) && i + 1 < lines.length && /^\s*\|[\s:|-]+\|\s*$/.test(lines[i + 1])) {
      const hd = lines[i].trim().replace(/^\||\|$/g, '').split('|').map(s => s.trim()); i += 2; const rows = [];
      while (i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i])) { rows.push(lines[i].trim().replace(/^\||\|$/g, '').split('|').map(s => s.trim())); i++; }
      out.push('<table class="md"><tr>' + hd.map(h => '<th>' + h + '</th>').join('') + '</tr>' + rows.map(r => '<tr>' + r.map(c => '<td>' + c + '</td>').join('') + '</tr>').join('') + '</table>');
    } else if (/^\s*([*\-•]|\d+[.)])\s+/.test(lines[i])) {
      const ordered = /^\s*\d+[.)]\s+/.test(lines[i]), items = [];
      while (i < lines.length && /^\s*([*\-•]|\d+[.)])\s+/.test(lines[i])) { items.push(lines[i].replace(/^\s*([*\-•]|\d+[.)])\s+/, '')); i++; }
      const tag = ordered ? 'ol' : 'ul';
      out.push('<' + tag + ' class="mdl">' + items.map(x => '<li>' + x + '</li>').join('') + '</' + tag + '>');
    } else if (/^\s*#{1,6}\s+/.test(lines[i])) { out.push('<b class="mdh">' + lines[i].replace(/^\s*#{1,6}\s+/, '') + '</b>'); i++; }
    else { out.push(lines[i]); i++; }
  }
  return out.join('\n').replace(/\n+(<table|<ul|<ol|<b class="mdh")/g, '\n$1').replace(/(<\/table>|<\/ul>|<\/ol>|<\/b>(?=\n))\n+/g, '$1')
    .replace(/^\n+|\n+$/g, '').replace(/\*\*(.+?)\*\*/g, '<b>$1</b>').replace(/`([^`]+)`/g, '$1');
}
async function ask(text) {
  if (!text || send.disabled) return;
  bubble('u', esc(text)); q.value = ''; q.style.height = 'auto'; send.disabled = true;
  const w = bubble('a', '<div class="live"><span class="spin"></span><span class="ltxt">Analyst agent is reading your question</span><span class="lt"></span></div>');
  const ltxt = w.querySelector('.ltxt'), lt = w.querySelector('.lt'), t0 = Date.now();
  const tick = setInterval(() => { lt.textContent = Math.round((Date.now() - t0) / 1000) + 's'; }, 1000);
  try {
    const r = await fetch('ask_stream', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({question: text, run_id: convRun || runId || (latestRun && latestRun.run_id), conversation_id: convId})});
    if (!r.ok) { let t = 'HTTP ' + r.status; try { const j = await r.json(); t = j.detail || j.error || t; } catch (e) {} throw new Error(t); }
    let ans = null, used = [];
    await readStream(r, m => {
      if (m.type === 'status') { ltxt.textContent = m.text + '…'; chat.scrollTop = chat.scrollHeight; }
      else if (m.type === 'answer') {
        ans = m.text; used = m.tools || []; if (m.run_id) convRun = m.run_id;
        if (m.conversation_id && m.conversation_id !== convId) { convId = m.conversation_id; $('convtitle').textContent = text.slice(0, 80); }
      }
      else if (m.type === 'error') ans = 'Sorry — the assistant hit an error: ' + m.text;
    });
    const names = {query_planning_data: 'consolidated plan', query_demand_supply: 'demand vs supply lookup'};
    w.innerHTML = renderMd(ans || '(no answer)') + (used.length ? '<div class="used">Sources: ' + used.map(u => names[u] || u).join(', ')
      + ' · ' + Math.round((Date.now() - t0) / 1000) + 's</div>' : '');
    if (ans) addCopy(w, ans);
  } catch (e) { w.innerHTML = '<div class="msgerr" role="alert">The assistant could not answer (' + esc(e.message) + '). Please try again.</div>'; }
  clearInterval(tick); send.disabled = false; chat.scrollTop = chat.scrollHeight;
  loadChats();
}
send.addEventListener('click', () => ask(q.value.trim()));
q.addEventListener('keydown', e => {   // Enter sends, Shift+Enter breaks the line; never send mid IME composition
  if (e.key !== 'Enter' || e.shiftKey || e.ctrlKey || e.metaKey || e.altKey) return;
  e.preventDefault(); if (e.isComposing || e.keyCode === 229 || e.repeat) return; ask(q.value.trim());
});
function addCopy(w, text) {   // a Copy action under each answer, for pasting into a deck or email
  const b = document.createElement('button'); b.type = 'button'; b.className = 'msgcopy'; b.textContent = 'Copy answer';
  b.addEventListener('click', async () => {
    try { await navigator.clipboard.writeText(text); b.textContent = 'Copied'; } catch (e) { b.textContent = 'Copy failed'; }
    setTimeout(() => { b.textContent = 'Copy answer'; }, 1600);
  });
  w.appendChild(b);
}
q.addEventListener('input', () => { q.style.height = 'auto'; q.style.height = Math.min(q.scrollHeight, 140) + 'px'; });
const sugmenu = $('sugmenu');
$('sugbtn').addEventListener('click', e => { e.stopPropagation(); sugmenu.hidden = !sugmenu.hidden; });
document.addEventListener('click', e => { if (!sugmenu.hidden && !sugmenu.contains(e.target)) sugmenu.hidden = true; });
sugmenu.querySelectorAll('a').forEach(a => a.addEventListener('click', () => { q.value = a.textContent; q.dispatchEvent(new Event('input')); sugmenu.hidden = true; q.focus(); }));
document.querySelectorAll('#sugchips button').forEach(b => b.addEventListener('click', () => {
  if (runId || latestRun) ask(b.textContent); else { q.value = b.textContent; q.dispatchEvent(new Event('input')); q.focus(); }
}));
function clearChat() { chat.querySelectorAll('.msg').forEach(m => m.remove()); $('chatempty').style.display = ''; }

/* ---------- chat history: conversations listed on the left ---------- */
let convId = null, convRun = null, convCache = [];
function newConv() { convId = null; convRun = null; clearChat(); $('convtitle').textContent = 'New chat'; renderConvs(); q.focus(); }
function renderConvs(list) {
  if (list) convCache = list;
  const box = $('convlist');
  if (!convCache.length) { box.innerHTML = '<div class="muted">No chats yet. Ask something to start one.</div>'; return; }
  box.innerHTML = convCache.map(c => '<button class="convitem' + (c.conversation_id === convId ? ' active' : '') + '" type="button" title="' + esc(c.title || 'Chat') + '" data-conv="'
    + esc(c.conversation_id) + '"' + (c.conversation_id === convId ? ' aria-current="true"' : '') + '><b>' + esc(c.title || 'Chat') + '</b><small>'
    + [c.cycle ? monthName(c.cycle) + ' plan' : '', c.last ? ago(c.last) : ''].filter(Boolean).join(' · ') + '</small></button>').join('');
}
async function loadChats() {
  try { renderConvs((await (await fetch('api/chats')).json()).chats || []); } catch (e) { /* keep the last list */ }
}
async function openConv(id) {
  try {
    const j = await (await fetch('api/chats/' + encodeURIComponent(id))).json(); if (j.error) return;
    clearChat(); convId = id; convRun = j.run_id; $('convtitle').textContent = j.title || 'Chat';
    setContext('Continuing this chat, about the plan it was asked on.', true);
    for (const m of j.messages || []) { const d = bubble(m.role === 'user' ? 'u' : 'a', m.role === 'user' ? esc(m.content) : renderMd(m.content)); if (m.role !== 'user') addCopy(d, m.content); }
    renderConvs(); chat.scrollTop = chat.scrollHeight;
  } catch (e) { /* ignore */ }
}
$('clearchat').addEventListener('click', newConv);
$('newconv').addEventListener('click', newConv);
$('convlist').addEventListener('click', e => { const b = e.target.closest('.convitem'); if (b) openConv(b.dataset.conv); });

/* ---------- plan summary ---------- */
/* KPI numbers count up from 0 (about 0.7 s); skipped when the user prefers reduced motion */
function countUp(els) {
  if (window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches) return;
  els.forEach(el => {
    const txt = el.textContent, m = txt.match(/-?[\d,]*\.?\d+/); if (!m) return;
    const target = parseFloat(m[0].replace(/,/g, '')), dec = (m[0].split('.')[1] || '').length;
    const pre = txt.slice(0, m.index), post = txt.slice(m.index + m[0].length), t0 = performance.now(), dur = 700;
    const fmt = v => pre + v.toLocaleString('en-US', {minimumFractionDigits: dec, maximumFractionDigits: dec}) + post;
    const step = now => { const k = Math.min(1, (now - t0) / dur), e = 1 - Math.pow(1 - k, 3);
      el.textContent = k < 1 ? fmt(target * e) : txt; if (k < 1) requestAnimationFrame(step); };
    el.textContent = fmt(0); requestAnimationFrame(step);
  });
}

const EMPTY = $('sumbody').innerHTML;   // the empty state written in index.html

/* ---------- start screen: demo, upload preview, recent runs, the cycle month ---------- */
const MON = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
const monthName = ym => { const [y, m] = String(ym || '').split('-'); return m ? MON[+m - 1] + ' ' + y : ''; };
function setCycle(ym) { $('cycle').textContent = ym ? monthName(ym) + ' cycle' : 'S&OP cycle'; }
function showEmpty() {
  $('sumbody').innerHTML = EMPTY; $('summeta').textContent = 'No consolidation yet';
  renderGuide(); renderPreview(); loadRuns(); loadData();
}
let previewTimer = null, previewData = null;
function schedulePreview() { clearTimeout(previewTimer); previewData = null; renderPreview(); if (rgFiles.length) previewTimer = setTimeout(loadPreview, 500); }
async function loadPreview() {
  const fd = new FormData(); for (const f of rgFiles) fd.append('regions', f, f.name); if (pmFile) fd.append('product_master', pmFile, pmFile.name);
  try { previewData = await (await fetch('api/preview', {method: 'POST', body: fd})).json(); } catch (e) { previewData = null; }
  renderPreview();
  if (previewData && previewData.cycle && !runId) setCycle(previewData.cycle);
}
function renderPreview() {
  const box = $('preview'); if (!box) return;
  if (!rgFiles.length) { box.hidden = true; return; }
  box.hidden = false;
  const p = previewData;
  if (!p) { box.className = 'preview'; box.innerHTML = '<span class="spin"></span> Reading your sheets…'; return; }
  if (!p.ok) {
    box.className = 'preview bad';
    box.innerHTML = '<b>These sheets can\'t be used yet</b>' + (p.issues || []).map(i => '<div>· ' + esc(i) + '</div>').join('');
    return;
  }
  const chips = [(p.converted || []).length ? p.converted.length + ' converted to Excel' : null, p.regions + ' regions', p.skus + ' products', monthName(p.first) + ' – ' + monthName(p.last),
                 p.forecast_months + '-month forecast from ' + monthName(p.cycle),
                 pmFile ? 'product master ✓' : 'no product master'];
  const probs = p.errors + p.warnings;
  box.className = 'preview ' + (p.errors ? 'bad' : probs ? 'warn' : 'ok');
  box.innerHTML = '<b>' + (p.errors ? 'Problems found in the sheets' : 'Ready: the Data Steward understood your sheets') + '</b>'
    + '<div class="chips">' + chips.filter(Boolean).map(c => '<span class="chip">' + esc(c) + '</span>').join('') + '</div>'
    + (probs ? '<div class="pi">' + p.errors + ' error(s), ' + p.warnings + ' warning(s)' + ((p.issues || []).length ? ': ' + esc(p.issues[0]) : '') + '</div>' : '');
}
function ago(iso) {
  const s = (Date.now() - new Date(iso).getTime()) / 1000;
  return s < 90 ? 'just now' : s < 3600 ? Math.round(s / 60) + ' min ago' : s < 86400 ? Math.round(s / 3600) + ' h ago' : Math.round(s / 86400) + ' days ago';
}
function when(iso) {   // "9 Dec, 16:55" so runs of the same cycle can be told apart
  const d = new Date(iso); if (isNaN(d)) return '';
  return d.getDate() + ' ' + MON[d.getMonth()] + ', ' + String(d.getHours()).padStart(2, '0') + ':' + String(d.getMinutes()).padStart(2, '0');
}
function runItems(list) {
  if (!list.length) return '<div class="muted">No finished runs yet. Try the demo data to see one.</div>';
  return list.map((r, i) => '<button class="runitem' + (r.run_id === runId ? ' current' : '') + '" type="button" data-run="' + esc(r.run_id) + '" data-cycle="' + esc(r.cycle || '') + '"'
    + (r.run_id === runId ? ' aria-current="true"' : '') + '>'
    + '<b>' + (r.version ? '<em class="ver">v' + r.version + '</em> ' : '') + esc(monthName(r.cycle) || 'Plan') + ' cycle' + (i === 0 ? ' <em class="latest">Latest</em>' : '') + '</b>'
    + '<span>' + [r.regions && r.regions + ' regions', r.skus && r.skus + ' products'].filter(Boolean).join(' · ') + '</span>'
    + (r.high ? '<em class="badge High">' + r.high + ' high risk' + (r.high > 1 ? 's' : '') + '</em>' : '<em class="badge Low">no high risks</em>')
    + '<small title="' + esc(r.run_id) + '">' + (r.built_at ? when(r.built_at) + ' · ' + ago(r.built_at) : '') + '</small>'
    + (r.headline ? '<p class="rchg">' + (r.base ? 'vs the plan before: ' : '') + esc(r.headline) + '</p>' : '') + '</button>').join('');
}
async function loadRuns(target) {
  const box = target || $('runs'); if (!box) return;
  try {
    const j = await (await fetch('api/runs')).json(); box.innerHTML = runItems(j.runs || []);
    const latest = (j.runs || [])[0];
    if (latest && !runId) {
      // a plan exists: header, download and the empty-chat hint all say so (not "No run yet")
      latestRun = latest; const cyc = latest.cycle ? monthName(latest.cycle) + ' cycle' : '';
      if (!convRun) setContext('Answering from your latest plan' + (cyc ? ' (' + cyc + ')' : '') + '.', true);
      if (!busy) { setRun('done', 'Latest plan' + (latest.built_at ? ' · ' + ago(latest.built_at) : '')); setCycle(latest.cycle); setDownload(true); }
      $('aihint').textContent = 'Ask about demand vs supply, freight and drug costs, stock-outs, reorder timing, expiry, usage history and margins in your '
        + (cyc || 'latest') + ' plan. Every figure comes from the agents.';
    }
  }
  catch (e) { box.innerHTML = '<div class="muted">Could not load recent runs.</div>'; }
}
async function openRun(id, cycle) {
  if (busy) return;
  runId = id; rgFiles = []; pmFile = null; pipe.filesDirty = false; pipe.text = {}; renderFiles(); renderPm(); readyText();
  setCycle(cycle); setDownload(true); setRun('done', 'Opened earlier run');
  $('hmodal').style.display = 'none'; showView('plan');
  await loadSummary(); await refreshStatus();
}
document.addEventListener('click', e => {
  const it = e.target.closest('.runitem'); if (it) { openRun(it.dataset.run, it.dataset.cycle); return; }
  if (e.target.closest('#demo')) {
    if (busy) return;
    rgFiles = []; pmFile = null; renderFiles(); renderPm();
    fullRun('demo_stream', {method: 'POST', body: ''}, dataInfo && dataInfo.rows ? 'current data in BigQuery' : 'demo data: 6 regional sheets + product master');
  }
});
/* ---------- Data page: what is in BigQuery ---------- */
function bqMaster() { return !!(dataInfo && dataInfo.product_master); }
function bqRegions() { return (dataInfo && dataInfo.regions || []).length; }
async function loadData() {
  try {
    dataInfo = await (await fetch('api/data')).json();
  } catch (e) { $('databody').innerHTML = '<div class="muted">Could not reach BigQuery.</div>'; return; }
  const d = dataInfo, regs = d.regions || [];
  if ($('demolabel')) {                                   // the start screen's button says where it runs
    $('demolabel').textContent = d.rows ? 'Run on BigQuery data' : 'Try with demo data';
    $('startsub').textContent = d.rows ? 'Attach new regional sheets on the right, or run the analysis on the ' + regs.length + ' regions already in BigQuery.'
                                       : 'Attach the regional sheets on the right, or see a full run first.';
  }
  if (!busy) { renderPm(); readyText(); }
  if (!$('databody')) return;
  loadQuality();
  $('datasub').textContent = d.enabled ? 'Dataset ' + d.dataset + ' · ' + (d.rows || 0).toLocaleString('en-US') + ' rows across ' + regs.length + ' regions' : 'BigQuery is not connected here.';
  $('datarun').disabled = busy || !d.rows;
  if (!regs.length) { $('databody').innerHTML = '<div class="muted">No data in BigQuery yet. Upload the regional sheets on the Plan page and run them; they are stored here.</div>'; return; }
  const pm = d.product_master;
  $('databody').innerHTML = '<table class="sum datatable"><tr><th>Region</th><th class="v">Rows</th><th class="v">Products</th><th>Months</th><th>From file</th><th>Updated</th></tr>'
    + regs.map(r => '<tr><td><b>' + esc(r.region.replace(/_/g, ' ')) + '</b></td><td class="v">' + r.row_count.toLocaleString('en-US') + '</td><td class="v">' + r.products
      + '</td><td>' + esc(monthName(r.first_month)) + ' – ' + esc(monthName(r.last_month)) + '</td><td>' + esc(r.source_file || '') + '</td><td>' + (r.updated ? ago(r.updated) : '') + '</td></tr>').join('')
    + '<tr class="pmline"><td><b>Product master</b></td><td class="v">' + (pm ? pm.products : '–') + '</td><td class="v">' + (pm ? pm.products : '–') + '</td><td>stock, capacity, expiry, costs</td><td></td><td>'
    + (pm && pm.updated ? ago(pm.updated) : 'none yet') + '</td></tr></table>';
}
/* Data quality: what the Data Steward loaded, set aside and flagged for the latest (or open) plan. */
async function loadQuality() {
  const box = $('dq'); if (!box) return;
  let q; try { const r = await fetch('api/quality' + (runId ? '?run_id=' + encodeURIComponent(runId) : '')); if (!r.ok) return; q = await r.json(); } catch (e) { return; }
  const n = v => (v || 0).toLocaleString('en-US');
  $('dqsub').textContent = n(q.rows_loaded) + ' rows loaded · ' + n(q.rows_set_aside) + ' set aside · ' + q.errors + ' error(s), ' + q.warnings
    + ' warning(s). Errors skip a file; warnings mean a value was fixed or assumed. Rows are never guessed.';
  $('dqbody').innerHTML = '<table class="sum datatable dqtable"><tr><th>File</th><th class="v">Rows loaded</th><th class="v">Set aside</th><th>Checks</th></tr>'
    + q.files.map(f => '<tr><td><b>' + esc(f.file) + '</b></td><td class="v">' + n(f.rows_loaded) + '</td><td class="v">' + n(f.rows_set_aside) + '</td><td>'
      + (f.issues.length ? '<ul>' + f.issues.map(i => '<li><em class="sev ' + esc(i.severity.toLowerCase()) + '">' + esc(i.severity) + '</em>' + esc(i.message) + '</li>').join('') + '</ul>' : '<span class="ok">All checks passed</span>')
      + '</td></tr>').join('') + '</table>';
  box.hidden = false;
}
$('datarun').addEventListener('click', () => { if (busy) return; showView('plan'); rgFiles = []; pmFile = null; renderFiles(); renderPm();
  fullRun('demo_stream', {method: 'POST', body: ''}, 'current data in BigQuery'); });
$('dataupload').addEventListener('click', () => { showView('plan'); $('rg').click(); });
$('navhist') && $('navhist').addEventListener('click', e => { e.preventDefault(); $('hmodal').style.display = 'flex'; $('hlist').textContent = 'Loading…'; loadRuns($('hlist')); loadChanges(); });

/* What changed: the latest plan (or the open one) against the plan before it. Built in code (/api/diff), no AI. */
async function fetchChanges(id) {
  try { const r = await fetch('api/diff' + (id ? '?run_id=' + encodeURIComponent(id) : '')); return r.ok ? await r.json() : null; }
  catch (e) { return null; }
}
async function loadChanges() {
  const box = $('hchanged'); box.hidden = true;
  const d = await fetchChanges(runId || (latestRun && latestRun.run_id));
  if (!d || d.error) return;
  if (d.first) { box.innerHTML = '<h4>What changed</h4><p class="muted">' + esc(d.headline) + '</p>'; box.hidden = false; return; }
  const k = d.kpis || {}, money = v => (v < 0 ? '−$' : '+$') + Math.abs(Math.round(v)).toLocaleString('en-US');
  const kp = (label, x, fmt) => x && x.delta != null ? '<span><small>' + label + '</small><b class="' + (x.delta < 0 ? 'dn' : x.delta > 0 ? 'up' : '') + '">' + fmt(x.delta) + '</b></span>' : '';
  const items = (d.items || []).slice(0, 6);
  box.innerHTML = '<h4>What changed since the previous plan</h4><p>' + esc(d.headline) + '</p>'
    + '<div class="hkpis">' + kp('Units', k.units, v => (v >= 0 ? '+' : '−') + Math.abs(Math.round(v)).toLocaleString('en-US'))
    + kp('Revenue', k.revenue, money) + kp('Freight', k.freight, money) + kp('Net margin', k.net_margin, money) + '</div>'
    + (items.length ? '<ul>' + items.map(i => '<li><em class="sev ' + i.severity + '">' + i.severity + '</em>' + esc(i.text) + '</li>').join('') + '</ul>' : '')
    + (d.total_items > items.length ? '<p class="muted">' + (d.total_items - items.length) + ' more: ask the assistant “what changed since the last plan?”</p>' : '');
  box.hidden = false;
}
$('navarch').addEventListener('click', e => { e.preventDefault(); showView('arch'); });
$('hclose').addEventListener('click', () => { $('hmodal').style.display = 'none'; });
$('hmodal').addEventListener('click', e => { if (e.target === $('hmodal')) $('hmodal').style.display = 'none'; });
function setContext(text, ready) {        // the assistant's "answering about" bar
  $('actxt').textContent = text; $('actx').classList.toggle('ready', !!ready); $('gotoplan').hidden = !!ready;
}
/* ---------- summary charts: pies (Chart.js doughnuts), meter, stacked bars; every chart has a Table view ----------
   Colours: the validated categorical palette in fixed order (blue, orange, aqua, yellow, magenta, green);
   a region always keeps its own colour; "Other" is neutral grey. */
const SER = ['#257de0', '#f47230', '#00b894', '#f2a600', '#ee7fac', '#008a17'];
const SER_LIGHT = '#b6d5f8', OTHER = '#aab4c3', GRID = '#eef0f3', AXIS = '#6b7280', INK2 = '#374151';
const REGION_ORDER = ['North America', 'Europe', 'APAC', 'Greater China', 'LATAM', 'MEA'];
const regionColor = r => { const i = REGION_ORDER.indexOf(r); return i >= 0 ? SER[i] : OTHER; };
const kfmt = n => { n = Number(n || 0); return n >= 1e6 ? (n / 1e6).toFixed(2) + 'M' : n >= 1e4 ? (n / 1e3).toFixed(1) + 'K' : numf(n); };
let sumCharts = {};
const tipStyle = extra => Object.assign({backgroundColor: '#111827', padding: 10, cornerRadius: 8, titleFont: {weight: '600', size: 12}, bodyFont: {size: 12}, boxPadding: 4}, extra || {});
const chartBase = extra => Object.assign({responsive: true, maintainAspectRatio: false, animation: {duration: 500}}, extra || {});
const legend = (items, isColor) => '<div class="clg">' + items.map(i => '<span><i style="background:' + i[1] + '"></i>' + esc(i[0]) + '</span>').join('') + '</div>';
const tbl = (head, rows) => '<table class="sum"><tr>' + head.map((x, i) => '<th' + (i ? ' class="v"' : '') + '>' + esc(x) + '</th>').join('') + '</tr>'
  + rows.map(r => '<tr>' + r.map((x, i) => '<td' + (i ? ' class="v"' : '') + '>' + esc(x) + '</td>').join('') + '</tr>').join('') + '</table>';
function panel(title, sub, chart, table) {
  return '<div class="sec vsec panel"><div class="vhd"><div><h3>' + esc(title) + '</h3><p>' + esc(sub) + '</p></div>'
    + '<button class="stoggle" type="button" aria-pressed="false">Table</button></div><div class="vchart">' + chart + '</div><div class="vtable" hidden>' + table + '</div></div>';
}
function donutPanel(id, title, sub, centre, centreSub, slices, total, later) {
  const legendHtml = '<ul class="dlegend">' + slices.map((x, i) => '<li data-i="' + i + '"><i style="background:' + x.color + '"></i><span>' + esc(x.label)
    + '</span><b>' + esc(x.text) + '</b><em>' + (x.value / total * 100).toFixed(1) + '%</em></li>').join('') + '</ul>';
  later.push([id, {type: 'doughnut', data: {labels: slices.map(x => x.label), datasets: [{data: slices.map(x => x.value),
      backgroundColor: slices.map(x => x.color), borderColor: '#fff', borderWidth: 2, hoverOffset: 6}]},
    options: chartBase({cutout: '66%', layout: {padding: 6}, plugins: {legend: {display: false}, tooltip: tipStyle({callbacks: {
      label: it => ' ' + it.label + ': ' + slices[it.dataIndex].text + ' (' + (it.raw / total * 100).toFixed(1) + '%)'}})}})}]);
  return panel(title, sub, '<div class="donut"><canvas id="' + id + '"></canvas><div class="dcenter"><b>' + esc(centre) + '</b><small>' + esc(centreSub) + '</small></div></div>' + legendHtml,
    tbl(['', 'Value', 'Share'], slices.map(x => [x.label, x.text, (x.value / total * 100).toFixed(1) + '%'])));
}
document.addEventListener('click', e => {
  const b = e.target.closest('.stoggle'); if (!b) return;
  const sec = b.closest('.vsec'), on = b.getAttribute('aria-pressed') !== 'true';
  b.setAttribute('aria-pressed', on); b.textContent = on ? 'Chart' : 'Table';
  sec.querySelector('.vchart').hidden = on; sec.querySelector('.vtable').hidden = !on;
});
// hovering a pie's legend row highlights its slice
document.addEventListener('mouseover', e => {
  const li = e.target.closest('.dlegend li'); if (!li) return;
  const c = sumCharts[li.closest('.vsec').querySelector('canvas').id]; if (!c) return;
  c.setActiveElements([{datasetIndex: 0, index: +li.dataset.i}]); c.tooltip.setActiveElements([{datasetIndex: 0, index: +li.dataset.i}], {x: 0, y: 0}); c.update();
});
const ctip = document.createElement('div'); ctip.className = 'ctip'; ctip.hidden = true; document.body.appendChild(ctip);
document.addEventListener('mouseover', e => { const t = e.target.closest('[data-tip]'); if (!t || !t.closest('#sumbody')) { ctip.hidden = true; return; } ctip.textContent = t.dataset.tip; ctip.hidden = false; });
document.addEventListener('mousemove', e => { if (!ctip.hidden) { ctip.style.left = Math.min(e.clientX + 14, innerWidth - ctip.offsetWidth - 8) + 'px'; ctip.style.top = (e.clientY + 16) + 'px'; } });
const kv = (k, v) => '<div class="kv"><span>' + k + '</span><b>' + v + '</b></div>';
async function loadSummary() {
  if (!runId) return;
  try {
    const s = await (await fetch('summary?run_id=' + encodeURIComponent(runId))).json(); if (!s || !s.skus) return;
    $('summeta').textContent = s.regions + ' regions · ' + s.skus + ' products · ' + s.months + '-mo horizon · ' + (s.history_months || 0) + '-mo history';
    setCycle(s.cycle); $('newchat').hidden = false; if (window.SupplyDashboard) SupplyDashboard.reset(); loadData();
    setContext('Answering from the current plan: ' + s.regions + ' regions · ' + s.skus + ' products · ' + s.months + '-month horizon.', true);
    // The Plan summary is a WRITTEN report of the run (the Dashboard has the charts):
    // a one-paragraph lede, key figures as a fact table, the Gemini executive narrative,
    // supply risks, the largest planner adjustments, regions, what each agent reported, data quality.
    const adj = s.adj_pct || 0, d = s.demand_supply || {}, later = [];
    const addMonths = (ym, k) => { const [y, m] = String(ym).split('-').map(Number); const t = y * 12 + (m - 1) + k; return Math.floor(t / 12) + '-' + String(t % 12 + 1).padStart(2, '0'); };
    const span = s.cycle ? monthName(s.cycle) + ' – ' + monthName(addMonths(s.cycle, (s.months || 1) - 1)) : 'the plan horizon';
    const gap = Math.max(0, (d.demand || 0) - (d.supply || 0));
    const sec = (title, body, sub) => '<section class="rsec"><h3>' + esc(title) + '</h3>' + (sub ? '<p class="rsub">' + sub + '</p>' : '') + body + '</section>';
    let h = '<article class="report">';
    h += '<p class="lede">The plan for <b>' + esc(span) + '</b> asks for <b>' + numf(s.consensus_units) + ' units</b> across ' + s.regions + ' regions and ' + s.skus
      + ' products — ' + (adj >= 0 ? '+' : '') + pct(adj) + ' against the statistical forecast. It is worth <b>' + money(s.revenue) + '</b> in revenue at a <b>'
      + pct(s.net_pct) + ' net margin</b>. ' + (d.demand ? 'Planned supply covers <b>' + pct(Math.min(1, d.fill_rate || 0)) + '</b> of demand'
      + (gap ? ' (' + numf(gap) + ' units short)' : '') + '. ' : '')
      + (s.high_risk ? '<b class="neg">' + s.high_risk + ' product' + (s.high_risk === 1 ? ' needs' : 's need') + ' action</b> before the plan is approved.' : 'No product is at high supply risk.') + '</p>';
    if ((s.data_warnings || []).length) {          // data the plan could not fully use: never silent
      h += '<div class="dwarn" role="status"><b>⚠ Check the data</b><ul>' + s.data_warnings.map(w => '<li>' + esc(w) + '</li>').join('') + '</ul></div>';
    }
    // key figures: a plain fact table (label · value · how it is made up)
    const fact = (k, v, note) => '<tr><th>' + esc(k) + '</th><td class="v">' + v + '</td><td class="fnote">' + (note || '') + '</td></tr>';
    h += sec('Key figures', '<table class="facts">'
      + fact('Consensus demand', numf(s.consensus_units) + ' units', (adj >= 0 ? '+' : '') + pct(adj) + ' vs the statistical forecast (' + numf(s.baseline_units) + ')')
      + fact('Revenue', money(s.revenue), 'planned units × each product\'s selling price')
      + fact('Landed cost', money(s.landed), 'drug cost ' + money(s.goods) + ' + freight ' + money(s.commute))
      + fact('Gross margin', pct(s.gross_pct), 'after drug cost')
      + fact('Net margin', money(s.net_margin) + ' · ' + pct(s.net_pct), 'after drug cost and freight')
      + (d.demand ? fact('Demand covered', pct(Math.min(1, d.fill_rate || 0)), gap ? numf(gap) + ' units short across ' + d.short_months + ' product-months' : 'no shortfall') : '')
      + fact('High-risk products', String(s.high_risk || 0), s.high_risk ? 'see Supply risks below' : 'none')
      + (s.writeoff ? fact('Expiry write-off risk', money(s.writeoff), 'stock likely to expire before it is used') : '')
      + '</table>');
    // executive narrative written by Gemini from the agents' results (saved with the run)
    const nv = s.narrative || {};
    if (nv.text) {
      let body = '', list = [];
      const flush = () => { if (list.length) { body += '<ul>' + list.map(x => '<li>' + esc(x) + '</li>').join('') + '</ul>'; list = []; } };
      nv.text.split('\n').map(x => x.trim()).filter(Boolean).forEach(ln => {
        const head = ln.replace(/\s*\(.*\)\s*$/, '');
        if (/^[A-Z][A-Z &/-]{3,}:?$/.test(head)) { flush(); body += '<h4>' + esc(head.replace(/:$/, '').toLowerCase().replace(/^./, c => c.toUpperCase())) + '</h4>'; }
        else if (/^[*•-]\s+/.test(ln)) list.push(ln.replace(/^[*•-]\s+/, ''));
        else { flush(); body += '<p>' + esc(ln) + '</p>'; }
      });
      flush();
      h += sec('Executive narrative', '<div class="narr">' + body + '</div>',
        nv.used_gemini ? 'Written by Gemini' + (nv.model ? ' (' + esc(nv.model) + ')' : '') + ' from the agents\' results · every number comes from the agents, not the model' : 'Written from the agents\' results');
    }
    // supply risks and what to do
    h += sec('Supply risks', (s.top_risks && s.top_risks.length)
      ? '<table class="sum rtable"><tr><th>Product</th><th>Risk</th><th>What the Stock Planner found</th></tr>' + s.top_risks.map(r => '<tr><td><b>' + esc(r.product) + '</b></td><td><span class="badge '
        + esc(r.level) + '">' + esc(r.level) + '</span></td><td>' + esc(r.issues) + '</td></tr>').join('') + '</table>'
      : '<p>No material supply risks: every product is within capacity, safety stock and shelf life.</p>');
    // largest manual adjustments to challenge in the S&OP meeting
    if ((s.adjustments || []).length) {
      h += sec('Largest planner adjustments', '<table class="sum rtable"><tr><th>Region</th><th>Product</th><th>Month</th><th class="v">Statistical</th><th class="v">Team plan</th><th class="v">Change</th></tr>'
        + s.adjustments.map(a => '<tr><td>' + esc(a.region) + '</td><td>' + esc(a.product) + '</td><td>' + esc(monthName(a.month)) + '</td><td class="v">' + numf(a.baseline)
          + '</td><td class="v">' + numf(a.forecast) + '</td><td class="v ' + (a.pct >= 0 ? 'pos' : 'neg') + '">' + (a.pct >= 0 ? '+' : '') + pct(a.pct) + '</td></tr>').join('') + '</table>',
        'Lines where a region\'s team moved furthest from the statistical forecast · ask for the demand driver before approving');
    }
    // regions
    if ((s.by_region || []).length) {
      const tot = s.by_region.reduce((a, r) => a + r.units, 0);
      h += sec('Demand by region', '<table class="sum rtable"><tr><th>Region</th><th class="v">Planned units</th><th class="v">Share</th></tr>'
        + s.by_region.map(r => '<tr><td>' + esc(r.region) + '</td><td class="v">' + numf(r.units) + '</td><td class="v">' + pct(tot ? r.units / tot : 0) + '</td></tr>').join('')
        + '<tr class="tot"><td>Total</td><td class="v">' + numf(tot) + '</td><td class="v">100%</td></tr></table>');
    }
    // what each agent reported
    if ((s.agent_notes || []).length) {
      h += sec('What each agent reported', '<dl class="anotes">' + s.agent_notes.filter(a => a.notes.length).map(a => '<dt>' + esc(a.agent) + '</dt>'
        + a.notes.map(n => '<dd>' + esc(n) + '</dd>').join('')).join('') + '</dl>');
    }
    // data quality
    const iss = s.issues || [];
    h += sec('Data quality', '<p>' + (s.files || []).length + ' file' + ((s.files || []).length === 1 ? '' : 's') + ' read: '
      + (s.files || []).map(f => '<span class="fname">' + esc(f.replace(/^region_(\d+_)?/, '').replace(/\.xlsx$/, '')) + '</span>').join(', ') + '.</p>'
      + (iss.length ? '<ul class="issues">' + iss.map(i => '<li><b>' + esc(i.Severity) + '</b> ' + esc(i.Source.replace(/^region_(\d+_)?/, '')) + ': ' + esc(i.Message) + '</li>').join('') + '</ul>'
                    : '<p>No errors or warnings: every row was used.</p>'));
    h += '</article>';
    h += '<div class="nextsteps"><div><b>See it as charts</b><span>The Dashboard shows the same plan visually: trends vs last year, region and product breakdowns with filters, '
      + 'demand vs supply by month, forecast accuracy, unit economics and usage volatility.</span></div>'
      + '<div class="nsbtns"><button class="btn primary" type="button" data-goto="dash">' + icon('chart') + 'Open dashboard</button>'
      + '<button class="btn" type="button" data-goto="assist">' + icon('chat') + 'Ask the assistant</button></div></div>';
    Object.values(sumCharts).forEach(c => c.destroy()); sumCharts = {};
    $('sumbody').innerHTML = h;
    if (window.Chart) later.forEach(([id, cfg]) => { const c = $(id); if (c) sumCharts[id] = new Chart(c, cfg); });
  } catch (e) { /* summary is best-effort */ }
}

/* ---------- new consolidation ---------- */
$('newchat').addEventListener('click', e => {
  e.preventDefault(); if (busy) return;
  runId = null; rgFiles = []; pmFile = null; pipe.filesDirty = false; pipe.text = {}; pipe.last = null; renderFiles(); renderPm(); clearChat(); updatePick();
  $('pipeline').hidden = true; $('pipeline').innerHTML = ''; setDownload(false); setRun('idle', 'No run yet');
  showEmpty(); readyText(); setCycle(''); $('newchat').hidden = true;
  setContext('No plan yet. The assistant answers once a plan is consolidated.', false); closeAI(); showView('plan');
});


/* ---------- sidebar: collapse to icons (desktop, remembered) / drawer (phone) ---------- */
const SIDE_KEY = 'supplyiq.sidebar', narrow = window.matchMedia('(max-width:820px)');
function sideOpen() { return narrow.matches ? document.body.classList.contains('nav-open') : !document.body.classList.contains('side-collapsed'); }
function setSide(open, remember) {
  if (narrow.matches) { document.body.classList.toggle('nav-open', open); $('scrim').hidden = !open; }
  else {
    document.body.classList.toggle('side-collapsed', !open);
    if (remember) { try { localStorage.setItem(SIDE_KEY, open ? 'open' : 'collapsed'); } catch (e) { /* ignore */ } }
  }
  $('hamb').setAttribute('aria-expanded', String(open));
  $('hamb').title = open ? 'Hide menu' : 'Show menu';
}
function initSide() {
  if (narrow.matches) { setSide(false); return; }
  let saved = null; try { saved = localStorage.getItem(SIDE_KEY); } catch (e) { /* ignore */ }
  setSide(saved !== 'collapsed');
}
$('hamb').addEventListener('click', () => setSide(!sideOpen(), true));
$('scrim').addEventListener('click', () => setSide(false));
document.addEventListener('keydown', e => { if (e.key === 'Escape' && narrow.matches && sideOpen()) setSide(false); });
$('side').addEventListener('click', e => { if (narrow.matches && e.target.closest('.nav a')) setSide(false); });
if (narrow.addEventListener) narrow.addEventListener('change', () => { document.body.classList.remove('nav-open'); $('scrim').hidden = true; initSide(); });
initSide();

/* a link to one plan (?run=<id>, from the AskAI Stock Forecasting Agent via /dashboard/<id>) opens that run;
   &solo=1 shows the dashboard on its own, without the side menu */
const QS = new URLSearchParams(location.search);
const deepRun = /^[A-Za-z0-9_-]{1,40}$/.test(QS.get('run') || '') ? QS.get('run') : null;
if (deepRun) runId = deepRun;
const SOLO = !!deepRun && QS.get('solo') === '1';      // only the dashboard: nothing else is loaded or reachable
if (SOLO) { document.body.classList.add('solo'); document.title = 'Plan dashboard'; }

/* open the view named in the address (#assistant), so refresh keeps your place */
showView({'#arch': 'arch', '#dash': 'dash', '#data': 'data', '#assist': 'assist', '#assistant': 'assist'}[location.hash] || 'plan');

renderGuide();
readyText();
if (!SOLO) { loadAgents(); loadData(); }
/* first visit: open the newest finished plan, so the Plan page shows its report instead of an empty start screen.
   "New run" (top bar) still starts a fresh plan. */
(async () => {
  const view = {'#arch': 'arch', '#dash': 'dash', '#data': 'data', '#assist': 'assist', '#assistant': 'assist'}[location.hash] || 'plan';
  if (SOLO) return;                 // showView above already loaded this plan's dashboard
  await loadRuns();
  if (deepRun) {
    await openRun(deepRun);
    setRun('done', 'Plan ' + deepRun);
    showView(view);
    return;
  }
  if (!runId && latestRun && !busy) {
    await openRun(latestRun.run_id, latestRun.cycle);
    setRun('done', 'Latest plan' + (latestRun.built_at ? ' · ' + ago(latestRun.built_at) : ''));
    if (view !== 'plan') showView(view);
  }
})();
