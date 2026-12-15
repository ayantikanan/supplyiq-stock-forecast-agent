/* A local look-alike of the AskAI chat, and sample code for its UI team. It uses ONLY the endpoints in
   docs/ASKAI_INTEGRATION.md. In AskAI these calls go through the AskAI backend, which adds the API key.
   Open with ?user=<id> to be someone else, ?key=<ASKAI_API_KEY> when the service has a key. */
const API = 'askai', QS = new URLSearchParams(location.search);
const USER = QS.get('user') || 'john.smith@example.com', KEY = QS.get('key') || '';
const $ = id => document.getElementById(id), log = $('log');
const el = (tag, cls, text) => { const n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; };
const icon = id => { const s = document.createElementNS('http://www.w3.org/2000/svg', 'svg'), u = document.createElementNS('http://www.w3.org/2000/svg', 'use'); u.setAttribute('href', '#i-' + id); s.append(u); return s; };
const u = encodeURIComponent(USER);

let sid = null, picked = false, busy = false, pending = [], poll = null, shown = 0;

/* ------------------------------------------------------------------ API */
async function api(path, opt = {}) {
  opt.headers = {...(opt.headers || {}), ...(KEY ? {'X-API-Key': KEY} : {})};
  if (opt.json) { opt.method = 'POST'; opt.headers['Content-Type'] = 'application/json'; opt.body = JSON.stringify(opt.json); }
  const r = await fetch(API + path, opt);
  if (!r.ok) { let d = ''; try { d = (await r.json()).detail; } catch (e) { /* not JSON */ } throw new Error(typeof d === 'string' && d ? d : 'Request failed (' + r.status + ')'); }
  return r;
}

/* Server-Sent Events over POST: EventSource can't POST, so read the body and split on blank lines.
   Lines that start with ":" are keep-alives and are skipped. */
async function stream(message, onReply, onLive) {
  const r = await api('/query/stream', {json: {user_id: USER, session_id: sid, message, stream_text: true}});
  const reader = r.body.getReader(), dec = new TextDecoder(); let buf = '', finished = false;
  for (;;) {
    const {value, done} = await reader.read(); if (done) break;
    buf += dec.decode(value, {stream: true});
    let i; while ((i = buf.indexOf('\n\n')) >= 0) {
      const data = buf.slice(0, i).split('\n').filter(l => l.startsWith('data:')).map(l => l.slice(5).trim()).join('\n'); buf = buf.slice(i + 2);
      if (!data) continue;
      const e = JSON.parse(data);
      if (e.type === 'ai_response') onReply(e.content);
      else if (e.type === 'text_delta' || e.type === 'activity') onLive(e);
      else if (e.type === 'error') throw new Error(e.content);
      else if (e.type === 'complete') finished = true;
    }
  }
  if (!finished) throw new Error('lost');          // the connection dropped: the agent is still working, read the chat again
}

/* ------------------------------------------------------------------ Markdown (small and safe: text is escaped first) */
const esc = s => String(s).replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
const inline = s => esc(s)
  .replace(/`([^`]+)`/g, '<code>$1</code>')
  .replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, '<a href="$2" target="_blank" rel="noopener">$1</a>')
  .replace(/\*\*(.+?)\*\*/g, '<b>$1</b>').replace(/(^|[\s(])[*_]([^*_\s][^*_]*)[*_](?=[\s).,!?]|$)/g, '$1<i>$2</i>');
function md(text) {
  const L = text.split('\n'), out = []; let i = 0;
  const cells = l => l.trim().replace(/^\||\|$/g, '').split('|').map(c => c.trim());
  while (i < L.length) {
    const l = L[i];
    if (!l.trim()) { i++; continue; }
    if (l.includes('|') && /^\s*\|?[\s:|-]+\|[\s:|-]*$/.test(L[i + 1] || '')) {
      let h = '<div class="tw"><table><thead><tr>' + cells(l).map(c => '<th>' + inline(c) + '</th>').join('') + '</tr></thead><tbody>';
      for (i += 2; i < L.length && L[i].includes('|'); i++) h += '<tr>' + cells(L[i]).map(c => '<td>' + inline(c) + '</td>').join('') + '</tr>';
      out.push(h + '</tbody></table></div>'); continue;
    }
    const li = /^(\s*)([-*•]|\d+\.)\s+(.*)$/;
    if (li.test(l)) {
      const tag = /\d/.test(l.match(li)[2]) ? 'ol' : 'ul'; let h = '<' + tag + '>';
      while (i < L.length && li.test(L[i])) {
        h += '<li>' + inline(L[i].match(li)[3]); i++;
        let sub = ''; while (i < L.length && /^\s{2,}/.test(L[i]) && li.test(L[i])) { sub += '<li>' + inline(L[i].match(li)[3]) + '</li>'; i++; }
        h += (sub ? '<ul>' + sub + '</ul>' : '') + '</li>';
      }
      out.push(h + '</' + tag + '>'); continue;
    }
    const head = l.match(/^#{1,6}\s+(.*)$/); if (head) { out.push('<p><b>' + inline(head[1]) + '</b></p>'); i++; continue; }
    const p = []; while (i < L.length && L[i].trim() && !li.test(L[i]) && !(L[i].includes('|') && /^\s*\|?[\s:|-]+\|/.test(L[i + 1] || ''))) p.push(inline(L[i++]));
    out.push('<p>' + p.join('<br>') + '</p>');
  }
  return out.join('');
}

/* ------------------------------------------------------------------ Showing replies */
const atEnd = () => log.scrollHeight - log.scrollTop - log.clientHeight < 120;
function add(node) { const stick = atEnd() || node.className === 'me'; log.append(node); if (stick) log.scrollTop = log.scrollHeight; return node; }
function bubble() { const n = el('div', 'ai'), w = el('div', 'who'); w.append(icon('bot'), 'Stock Forecasting Agent'); n.append(w); return n; }
const showUser = text => add(el('div', 'me', text));

const STEPS = [['data_steward', 'Data Steward'], ['forecaster', 'Forecaster'], ['stock_planner', 'Stock Planner'], ['cost', 'Cost'], ['workbook', 'Summary and workbook']];
function stepList(list, rows) {
  const by = Object.fromEntries(rows.map(s => [s.step, s]));
  list.replaceChildren(...STEPS.map(([k, label]) => {
    const s = by[k] || {state: 'wait'}, li = el('li', s.state), t = el('div', '', label);
    li.append(el('span', 's', {done: '✓', error: '!', running: '●', wait: '○'}[s.state]), t);
    if (s.text) t.append(el('small', '', s.text));
    return li;
  }));
}

function showReply(text, m = {}, live = true) {
  const n = bubble();
  if (m.kind === 'progress') { const s = el('ul', 'steps'); stepList(s, m.steps || []); n.append(s); return add(n); }
  const body = el('div', 'md' + (m.kind === 'error' ? ' fail' : '')); body.innerHTML = md(m.short_text || text);      // short_text: the files are drawn as cards below
  if (m.activity && m.activity.length) {                    // how the answer was made, closed by default
    const d = el('details', 'how'), l = el('ul', 'doing'); d.append(el('summary', '', 'How I got this'), l);
    activity(l, m.activity.map(a => ({...a, state: 'done'}))); n.append(d);
  }
  n.append(body);
  if (m.attachments && m.attachments.length) {
    const c = el('div', 'cards');
    m.attachments.forEach(a => { const k = el('a', 'card'), t = el('div'); k.href = a.url; k.append(icon('down'), t); t.append(el('b', '', a.title), el('small', '', a.description)); c.append(k); });
    n.append(c);
  }
  const acts = el('div', 'acts');
  (m.actions || []).forEach(a => { const b = el('a', 'btn', a.label); b.href = a.url; b.target = '_blank'; b.rel = 'noopener'; b.prepend(icon('open')); acts.append(b); });
  if (live) (m.suggestions || []).forEach(s => { const b = el('button', 'sug', s.label); b.type = 'button'; b.onclick = () => send(s.message); acts.append(b); });
  if (acts.childNodes.length) n.append(acts);
  return add(n);
}

/* ------------------------------------------------------------------ A reply while it is being written */
// half-written Markdown at the end (an open **, ` or link) would show its symbols for a moment: hold it back
const tidy = t => {
  t = t.replace(/\[[^\]]*$|\[[^\]]*\]\([^)]*$|(?<!\*)\*$/, '');
  if ((t.match(/\*\*/g) || []).length % 2) t = /\*\*\s*$/.test(t) ? t.replace(/\*\*\s*$/, '') : t.trimEnd() + '**';       // close it: bold while it is written
  return (t.match(/`/g) || []).length % 2 ? t.replace(/`(?=[^`]*$)/, '') : t;
};
function activity(list, rows) { list.replaceChildren(...rows.map(a => { const li = el('li', a.state); li.append(el('span', 's', a.state === 'done' ? '✓' : '●'), el('span', '', a.label)); return li; })); }
function liveReply() {
  const n = bubble(), acts = el('ul', 'doing'), body = el('div', 'md typing'), rows = new Map(); let text = '';
  n.append(acts, body); log.setAttribute('aria-busy', 'true'); add(n);
  const follow = f => { const stick = atEnd(); f(); if (stick) log.scrollTop = log.scrollHeight; };
  return {
    write(t) { text += t; follow(() => { body.innerHTML = md(tidy(text)); }); },
    doing(a) { rows.set(a.id, a); text = ''; follow(() => { body.innerHTML = ''; activity(acts, [...rows.values()]); }); },     // text before a lookup was only a lead-in
    end() { n.remove(); log.removeAttribute('aria-busy'); }
  };
}
// replies that don't come from the stream (welcome, upload check): type them out here
const calm = matchMedia('(prefers-reduced-motion: reduce)').matches;
async function typeOut(text, m) {
  const bits = (m.short_text || text).match(/\s*(?:\[[^\]\n]*\]\([^)\s]*\)|\S+)|\s+/g) || [], step = Math.max(2, Math.ceil(bits.length / 90)), l = liveReply();
  for (let i = 0; i < bits.length && !calm; i += step) { l.write(bits.slice(i, i + step).join('')); await new Promise(r => setTimeout(r, 20)); }
  l.end();
}

/* ------------------------------------------------------------------ One message */
function setBusy(v) { busy = v; $('send').disabled = v; }
function talking() { document.body.classList.add('talking'); $('hero').hidden = true; log.hidden = false; }
async function begin(showWelcome) {
  if (sid) return;
  const d = (await (await api('/create_session', {json: {user_id: USER}})).json()).data;
  sid = d.session.id; talking();
  if (showWelcome) await typeOut(d.welcome.text, d.welcome.metadata);
  if (showWelcome) showReply(d.welcome.text, d.welcome.metadata);
}
async function send(text) {
  text = (text || '').trim(); const files = pending;
  if (busy || (!text && !files.length)) return;
  if (!picked) pick();
  setBusy(true); pending = []; tray(); $('q').value = '';
  let wait = null, list = null, live = null; const rows = [];
  try {
    await begin(false);
    if (files.length) {                                     // 1. the files, as multipart
      showUser('📎 ' + files.map(f => f.name).join(', ')); wait = add(el('div', 'ai dots', 'Checking your files…'));
      const fd = new FormData(); files.forEach(f => fd.append('files', f, f.name));
      const d = (await (await api('/upload/' + u + '/' + sid, {method: 'POST', body: fd})).json()).data;
      wait.remove(); for (const r of d.ai_responses) { await typeOut(r.text, r.metadata); showReply(r.text, r.metadata, !text); }
    }
    if (text) {                                             // 2. the message, streamed
      showUser(text); wait = add(el('div', 'ai dots', 'Thinking…'));
      await stream(text, r => {
        const m = r.metadata || {}; wait.remove(); if (live) { live.end(); live = null; }          // the finished reply takes the place of the live one
        if (m.kind === 'step') {                            // all steps of a build share one list
          if (!list) { const n = showReply(r.text, {}); list = el('ul', 'steps'); n.append(list); }
          const at = rows.findIndex(s => s.step === m.step), row = {step: m.step, state: m.state, text: r.text.replace(/^.*?\*\*:\s*/, '')};
          if (m.step !== 'start') { if (at < 0) rows.push(row); else rows[at] = row; }
          const stick = atEnd(); stepList(list, rows); if (stick) log.scrollTop = log.scrollHeight;
        } else showReply(r.text, m);
      }, e => {
        wait.remove(); live = live || liveReply();
        if (e.type === 'activity') live.doing(e); else live.write(e.delta);
      });
    }
  } catch (e) {
    if (wait) wait.remove();
    if (live) live.end();
    if (e.message === 'lost' || e instanceof TypeError) { setBusy(false); if (sid) await open(sid).catch(() => showReply('The connection was lost. Check your network, then open this chat again.', {kind: 'error'})); }
    else showReply(e.message, {kind: 'error'});
  } finally { setBusy(false); count(); chats(); $('q').focus(); }
}

/* ------------------------------------------------------------------ Chats */
const load = async id => (await api('/get_session/' + u + '/' + id)).json();
async function count() { try { if (sid) shown = (await load(sid)).events.length; } catch (e) { /* shown stays */ } }
async function open(id) {
  clearTimeout(poll); const s = await load(id); sid = id; if (!picked) pick(); talking(); log.replaceChildren();
  s.events.forEach((e, i) => { const t = e.content.parts.map(p => p.text).join('\n'); if (e.author === 'user') showUser(t); else showReply(t, e.metadata, i === s.events.length - 1); });
  shown = s.events.length; log.scrollTop = log.scrollHeight; chats();
  const b = s.state.build;                                  // a plan is still being built: show it and look again
  if (b && b.status === 'running') {
    const n = bubble(), l = el('ul', 'steps'); n.append(el('p', '', 'The plan is being built…'), l); stepList(l, b.steps); add(n);
    poll = setTimeout(() => { if (sid === id && !busy) open(id).catch(() => {}); }, 3000);
  }
}
let all = [];
async function chats() {
  try { all = (await (await api('/list_sessions/' + u)).json()).data.sessions.sessions; } catch (e) { $('chats').replaceChildren(el('div', 'none', e.message)); return; }
  draw();
}
function draw() {
  const q = $('search').value.toLowerCase(), list = all.filter(s => (s.title || '').toLowerCase().includes(q) && s.title);
  $('chats').replaceChildren(...(list.length ? list.map(s => {
    const r = el('div', 'chat' + (s.id === sid ? ' on' : '')), b = el('button', '', s.title), d = el('button', 'del'); d.title = 'Delete chat'; d.append(icon('bin'));
    b.onclick = () => { if (!busy) open(s.id).catch(e => showReply(e.message, {kind: 'error'})); };
    d.onclick = async () => { if (!confirm('Delete this chat?')) return; await api('/delete_session/' + u + '/' + s.id, {method: 'DELETE'}); if (s.id === sid) fresh(); chats(); };
    r.append(b, d); return r;
  }) : [el('div', 'none', q ? 'No chats match.' : 'No chats yet.')]));
}
function fresh() { clearTimeout(poll); sid = null; shown = 0; log.replaceChildren(); log.hidden = true; $('hero').hidden = false; document.body.classList.remove('talking'); draw(); $('q').focus(); }

/* ------------------------------------------------------------------ Wiring */
function pick() { picked = true; $('agent').setAttribute('aria-pressed', 'true'); $('agent').querySelector('span').textContent = 'Stock Forecasting Agent'; }
function tray() { $('tray').replaceChildren(...pending.map(f => { const c = el('span', 'chip', f.name), b = el('button'); b.type = 'button'; b.title = 'Remove'; b.append(icon('x')); b.onclick = () => { pending = pending.filter(x => x !== f); tray(); }; c.append(b); return c; })); }
async function choose() { pick(); if (sid || busy) return; setBusy(true); try { await begin(true); } catch (e) { talking(); showReply(e.message, {kind: 'error'}); } finally { setBusy(false); $('q').focus(); } }
$('agent').onclick = $('ours').onclick = choose;
$('new').onclick = () => { if (!busy) fresh(); };
$('composer').onsubmit = e => { e.preventDefault(); send($('q').value); };
$('q').onkeydown = e => { if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); send($('q').value); } };
$('file').onchange = e => { pending.push(...e.target.files); e.target.value = ''; tray(); };
$('search').oninput = draw;
// files may have been added on the upload page: read the chat again when the user comes back to this tab
window.addEventListener('focus', async () => { if (!sid || busy) return; try { const s = await load(sid); if (s.events.length > shown && !busy) open(sid); } catch (e) { /* next time */ } });

const name = USER.split('@')[0].split(/[._-]/).map(w => w.charAt(0).toUpperCase() + w.slice(1)), h = new Date().getHours();
$('hello').textContent = 'Good ' + (h < 12 ? 'morning' : h < 18 ? 'afternoon' : 'evening') + ', ' + name[0] + '!';
$('uname').textContent = name.join(' '); $('uid').textContent = USER; $('av').textContent = name.map(w => w[0]).join('').slice(0, 2);
chats();
