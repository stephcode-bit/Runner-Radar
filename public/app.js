/* Runner Radar — client logic */
'use strict';

const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => [...r.querySelectorAll(s)];

const REF_CAS = [
  '0xe9337dde3dd9e97f1f45a56412767ce5098e7777',
  '0x9dbef6496134c151b9f9855cc5a1ee77f0324444',
  '0xc16cdc50b544fcf60a164e65ebe467111e217777',
];

const SIG_INTERVAL = 20;               // seconds between fresh-signal scans

const state = { minScore: 30, sort: 'score', maxAge: '', auto: false, autoTimer: null, demo: false, loading: false };
const sig = { timer: null, tick: SIG_INTERVAL, loading: false, prev: new Set(), first: true };

/* ---------- format helpers ---------- */
const fmtUsd = (n) => {
  n = +n || 0;
  if (n >= 1e9) return '$' + (n / 1e9).toFixed(2) + 'B';
  if (n >= 1e6) return '$' + (n / 1e6).toFixed(2) + 'M';
  if (n >= 1e3) return '$' + (n / 1e3).toFixed(1) + 'K';
  return '$' + n.toFixed(0);
};
const fmtPrice = (n) => {
  n = +n || 0;
  if (n === 0) return '$0';
  if (n >= 1) return '$' + n.toFixed(3);
  if (n >= 0.001) return '$' + n.toFixed(5);
  return '$' + n.toExponential(2);
};
const fmtNum = (n) => (+n || 0).toLocaleString();
const fmtPct = (n) => (n > 0 ? '+' : '') + (+n).toFixed(1) + '%';
const fmtAge = (h) => (h == null ? '—' : h < 1 ? Math.round(h * 60) + 'm' : h < 24 ? h.toFixed(0) + 'h' : (h / 24).toFixed(0) + 'd');
const fmtAgeMin = (m) => (m == null ? '—' : m < 60 ? Math.round(m) + 'm' : m < 1440 ? (m / 60).toFixed(0) + 'h' : (m / 1440).toFixed(0) + 'd');
const shortCA = (a) => (a ? a.slice(0, 6) + '…' + a.slice(-4) : '');
const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));

function toast(msg) {
  const t = $('#toast');
  t.textContent = msg;
  t.hidden = false;
  requestAnimationFrame(() => t.classList.add('show'));
  clearTimeout(t._t);
  t._t = setTimeout(() => { t.classList.remove('show'); setTimeout(() => (t.hidden = true), 260); }, 1600);
}

async function copyText(text) {
  try { await navigator.clipboard.writeText(text); return true; }
  catch {
    const ta = document.createElement('textarea');
    ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = '0';
    document.body.appendChild(ta); ta.select();
    let ok = false; try { ok = document.execCommand('copy'); } catch {}
    document.body.removeChild(ta); return ok;
  }
}

/* generic tap-to-copy wiring for any .ca-row / .sig-ca element */
function wireCopy(row, label = 'Contract copied') {
  const doCopy = async () => {
    const txt = $('.ca-text', row);
    const full = txt.dataset.full;
    const ok = await copyText(full);
    if (ok) {
      row.classList.add('copied');
      const orig = txt.textContent;
      txt.textContent = 'Copied ✓';
      toast(label);
      setTimeout(() => { row.classList.remove('copied'); txt.textContent = orig; }, 1200);
    } else toast('Copy failed');
  };
  row.addEventListener('click', (e) => { e.stopPropagation(); doCopy(); });
  row.addEventListener('keydown', (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); doCopy(); } });
}

function copyIcon() {
  return `<svg viewBox="0 0 24 24"><path d="M16 1H4a2 2 0 00-2 2v14h2V3h12V1zm3 4H8a2 2 0 00-2 2v14a2 2 0 002 2h11a2 2 0 002-2V7a2 2 0 00-2-2zm0 16H8V7h11v14z"/></svg>`;
}

/* ============================ FRESH SIGNALS ============================ */
function signalCardHTML(m, isNew) {
  const cls = m.match >= 80 ? 'hi' : m.match >= 65 ? 'mid' : 'lo';
  const mr = cls === 'lo' ? 'var(--amber)' : 'var(--sig)';
  const flags = (m.flags || []).slice(0, 2).map((f) => {
    const danger = /honeypot|high tax/.test(f);
    return `<span class="flag ${danger ? 'danger' : ''}">${esc(f)}</span>`;
  }).join('');
  const newTag = isNew ? `<span class="new-tag">NEW</span>` : '';

  return `<article class="signal-card ${isNew ? 'is-new arrive' : ''}" data-ca="${esc(m.address)}">
    <div class="sig-top">
      <div class="match-ring ${cls}" style="--pct:${m.match};--mr:${mr}">
        <span class="mv">${Math.round(m.match)}</span>
        <span class="ml">MATCH</span>
      </div>
      <div class="sig-id">
        <div class="sig-sym">$${esc(m.symbol)}</div>
        <div class="sig-badges">
          <span class="age-badge">◷ ${fmtAgeMin(m.age_minutes)}</span>
          ${newTag}
        </div>
      </div>
    </div>
    <div class="sig-metrics">
      <div class="m"><span class="mk">Liq</span><span class="mv">${fmtUsd(m.tvl)}</span></div>
      <div class="m"><span class="mk">Mcap</span><span class="mv">${fmtUsd(m.market_cap)}</span></div>
      <div class="m"><span class="mk">Holders</span><span class="mv">${fmtNum(m.holders)}</span></div>
    </div>
    ${flags ? `<div class="sig-flags">${flags}</div>` : ''}
    <div class="sig-ca" role="button" tabindex="0" title="Tap to copy contract">
      <span class="ca-text" data-full="${esc(m.address)}">${esc(shortCA(m.address))}</span>
      <span class="ca-copy" aria-label="Copy address">${copyIcon()}</span>
    </div>
    <div class="sig-actions">
      <button class="sig-scan" data-scan="${esc(m.address)}">Scan ▸</button>
      <a class="sig-ext" href="https://ave.ai/token/${esc(m.address)}-bsc" target="_blank" rel="noopener" title="Open on AVE.ai" onclick="event.stopPropagation()">◈</a>
    </div>
  </article>`;
}

function renderSignals(data) {
  const track = $('#signalsTrack');
  const matches = data.matches || [];
  if (!matches.length) {
    track.innerHTML = `<div class="signals-empty">No fresh look-alikes above the match threshold right now — the scanner keeps watching.</div>`;
    sig.prev = new Set(); sig.first = false;
    return;
  }
  const now = Date.now() / 1000;
  const html = matches.map((m) => {
    const fresh = !sig.first && !sig.prev.has(m.address);      // newly arrived this poll
    const justborn = m.is_new || (m.age_minutes != null && m.age_minutes < 1.6);
    return signalCardHTML(m, fresh || justborn);
  }).join('');
  track.innerHTML = html;
  $$('.sig-ca', track).forEach((r) => wireCopy(r, 'Fresh contract copied'));
  $$('.sig-scan', track).forEach((b) => b.addEventListener('click', (e) => { e.stopPropagation(); openDetail(b.dataset.scan); }));
  $$('.signal-card', track).forEach((c) => c.addEventListener('click', (e) => {
    if (e.target.closest('.sig-ca') || e.target.closest('a') || e.target.closest('.sig-scan')) return;
    openDetail(c.dataset.ca);
  }));
  sig.prev = new Set(matches.map((m) => m.address));
  sig.first = false;
}

function signalsSkeletons(n = 4) {
  $('#signalsTrack').innerHTML = Array.from({ length: n }, () => '<div class="sig-skel"></div>').join('');
}

async function loadSignals(manual = false) {
  if (sig.loading) return;
  sig.loading = true;
  $('#scanPill').classList.remove('idle');
  if (!$('#signalsTrack').children.length || $('.sig-skel')) signalsSkeletons();
  try {
    const res = await fetch('/api/similar?min_match=55&max_age_hours=6&limit=24');
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const data = await res.json();
    renderSignals(data);
  } catch (err) {
    $('#signalsTrack').innerHTML = `<div class="signals-empty">Scanner offline — ${esc(err.message)}.</div>`;
  } finally {
    sig.loading = false;
    sig.tick = SIG_INTERVAL;
    setTimeout(() => $('#scanPill').classList.add('idle'), 500);
    if (manual) toast('Rescanned fresh signals');
  }
}

function startSignalLoop() {
  clearInterval(sig.timer);
  sig.tick = SIG_INTERVAL;
  sig.timer = setInterval(() => {
    sig.tick -= 1;
    $('#nextScan').textContent = 'next in ' + Math.max(0, sig.tick) + 's';
    if (sig.tick <= 0) loadSignals();
  }, 1000);
}

/* ============================ RUNNER BOARD ============================ */
function momentumChart(pc) {
  const cols = [['5m', pc.m5], ['1h', pc.h1], ['4h', pc.h4], ['24h', pc.h24]];
  const max = Math.max(10, ...cols.map(([, v]) => Math.abs(+v || 0)));
  return `<div class="momentum">${cols.map(([lbl, v]) => {
    v = +v || 0;
    const h = Math.min(100, (Math.abs(v) / max) * 100);
    return `<div class="mo-col"><div class="mo-bar-wrap"><span class="mo-bar ${v >= 0 ? 'up' : 'down'}" style="height:${h}%"></span></div><span class="mo-lbl">${lbl}</span></div>`;
  }).join('')}</div>`;
}

function cardHTML(r) {
  const pc = r.price_changes || {};
  const buyPct = Math.round((r.buy_ratio ?? 0.5) * 100);
  const logo = r.logo
    ? `<img class="token-logo" src="${esc(r.logo)}" alt="" onerror="this.replaceWith(Object.assign(document.createElement('div'),{className:'token-logo',textContent:'${esc((r.symbol || '?')[0])}'}))">`
    : `<div class="token-logo">${esc((r.symbol || '?')[0])}</div>`;
  const flags = (r.flags || []).map((f) => `<span class="flag ${/honeypot|high risk/.test(f) ? 'danger' : ''}">${esc(f)}</span>`).join('');
  const tierLabel = { hot: 'Hot runner', heating: 'Heating up', watch: 'Watch', cold: 'Cold' }[r.tier] || r.tier;

  return `<article class="card tier-${r.tier}" data-ca="${esc(r.address)}">
    <div class="card-head">
      ${logo}
      <div class="token-id">
        <div class="token-sym">$${esc(r.symbol)} <span class="tier-tag">${tierLabel}</span></div>
        <div class="token-name">${esc(r.name)}</div>
      </div>
      <div class="score-ring" style="--pct:${r.score}"><span class="score-val">${Math.round(r.score)}</span></div>
    </div>
    <div class="price-row">
      <span class="price">${fmtPrice(r.price_usd)}</span>
      <span class="chg ${(+pc.h1 >= 0) ? 'up' : 'down'}">1h ${fmtPct(pc.h1)}</span>
      <span class="chg ${(+pc.h24 >= 0) ? 'up' : 'down'}">24h ${fmtPct(pc.h24)}</span>
    </div>
    ${momentumChart(pc)}
    <div class="stats">
      <div class="stat"><span class="stat-k">Vol 1h</span><span class="stat-v">${fmtUsd(r.volume_1h)}</span></div>
      <div class="stat"><span class="stat-k">Liquidity</span><span class="stat-v">${fmtUsd(r.tvl)}</span></div>
      <div class="stat"><span class="stat-k">Mkt cap</span><span class="stat-v">${fmtUsd(r.market_cap)}</span></div>
      <div class="stat"><span class="stat-k">Age</span><span class="stat-v">${fmtAge(r.age_hours)}</span></div>
    </div>
    <div class="pressure">
      <div class="pressure-bar" title="Buy vs sell (1h)"><span class="pressure-buy" style="width:${buyPct}%"></span></div>
      <div class="pressure-legend"><span>Buys ${buyPct}%</span><span>Sells ${100 - buyPct}%</span></div>
    </div>
    ${flags ? `<div class="flags">${flags}</div>` : ''}
    <div class="ca-row" role="button" tabindex="0" title="Tap to copy contract">
      <span class="ca-text" data-full="${esc(r.address)}">${esc(shortCA(r.address))}</span>
      <span class="ca-copy" aria-label="Copy address">${copyIcon()}</span>
      <span class="ca-links">
        <a class="ca-link" href="https://bscscan.com/token/${esc(r.address)}" target="_blank" rel="noopener" title="BscScan" onclick="event.stopPropagation()">⇱</a>
        <a class="ca-link" href="https://ave.ai/token/${esc(r.address)}-bsc" target="_blank" rel="noopener" title="AVE.ai" onclick="event.stopPropagation()">◈</a>
      </span>
    </div>
  </article>`;
}

function render(data) {
  const grid = $('#grid');
  const empty = $('#emptyState');
  const runners = data.runners || [];
  $('#roScanned').textContent = data.scanned ?? '—';

  const meta = $('#metaRow');
  meta.hidden = false;
  $('#metaCount').innerHTML = `<b>${data.count}</b> runners`;
  $('#metaScanned').innerHTML = `scanned <b>${data.scanned}</b>`;
  $('#metaUpdated').innerHTML = `${new Date((data.generated_at || Date.now() / 1000) * 1000).toLocaleTimeString()}`;

  if (!runners.length) {
    grid.innerHTML = '';
    empty.hidden = false;
    empty.innerHTML = `<h3>No runners match</h3><p>Lower the minimum score or widen the age filter.</p>`;
    return;
  }
  empty.hidden = true;
  grid.innerHTML = runners.map(cardHTML).join('');
  wireCards(grid);
}

function skeletons(n = 6) { $('#grid').innerHTML = Array.from({ length: n }, () => '<div class="skeleton"></div>').join(''); $('#emptyState').hidden = true; }

function wireCards(root) {
  $$('.ca-row', root).forEach((row) => wireCopy(row));
  $$('.card', root).forEach((card) => card.addEventListener('click', (e) => {
    if (e.target.closest('.ca-row') || e.target.closest('a')) return;
    openDetail(card.dataset.ca);
  }));
}

async function loadRunners() {
  if (state.loading) return;
  state.loading = true;
  const btn = $('#refreshBtn');
  btn.classList.add('spinning');
  if (!$('#grid').children.length || $('.skeleton')) skeletons();

  const p = new URLSearchParams({ chain: 'bsc', min_score: state.minScore, sort: state.sort, limit: 60 });
  if (state.maxAge) p.set('max_age_hours', state.maxAge);

  try {
    const res = await fetch('/api/runners?' + p.toString());
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const data = await res.json();
    state.demo = data.demo;
    setLive(data.demo);
    render(data);
  } catch (err) {
    $('#grid').innerHTML = '';
    $('#emptyState').hidden = false;
    $('#emptyState').innerHTML = `<h3>Couldn’t reach the radar</h3><p>${esc(err.message)}. Check the AVE_API_KEY on the server and try again.</p>`;
    setLive(null, true);
  } finally {
    state.loading = false;
    btn.classList.remove('spinning');
  }
}

/* ---------- detail sheet ---------- */
async function openDetail(ca) {
  const sheet = $('#sheet');
  const card = $('#sheetCard');
  sheet.hidden = false;
  document.body.style.overflow = 'hidden';
  card.innerHTML = `<button class="sheet-close" data-close>×</button><div class="empty"><h3>Scanning…</h3><p>${esc(shortCA(ca))}</p></div>`;
  try {
    const res = await fetch('/api/token/' + encodeURIComponent(ca) + '?chain=bsc');
    if (!res.ok) throw new Error('HTTP ' + res.status);
    const t = await res.json();
    card.innerHTML = detailHTML(t);
    $$('.ca-row', card).forEach((r) => wireCopy(r));
  } catch (err) {
    card.innerHTML = `<button class="sheet-close" data-close>×</button><div class="empty"><h3>Lookup failed</h3><p>${esc(err.message)}</p></div>`;
  }
}

function riskItem(k, v, cls = '') { return `<div class="risk-item"><div class="risk-k">${esc(k)}</div><div class="risk-v ${cls}">${v}</div></div>`; }

function detailHTML(t) {
  const risk = t.risk || {};
  const pc = t.price_changes || {};
  const yn = (b, goodWhenTrue = true) => (b == null ? ['—', ''] : b ? ['Yes', goodWhenTrue ? 'ok' : 'bad'] : ['No', goodWhenTrue ? 'bad' : 'ok']);
  const [renounced, renCls] = yn(risk.owner_renounced, true);
  const [honey, honeyCls] = risk.is_honeypot == null ? ['Unknown', 'warn'] : yn(risk.is_honeypot, false);
  const lp = risk.lp_lock_percent;
  const lpCls = lp >= 90 ? 'ok' : lp >= 50 ? 'warn' : 'bad';
  const c = t.components || {};

  return `<button class="sheet-close" data-close>×</button>
    <div class="card-head" style="margin-right:36px">
      <div class="token-logo">${esc((t.symbol || '?')[0])}</div>
      <div class="token-id">
        <div class="token-sym">$${esc(t.symbol)} <span class="tier-tag">${esc(t.tier)}</span></div>
        <div class="token-name">${esc(t.name)}</div>
      </div>
      <div class="score-ring tier-${t.tier}" style="--pct:${t.score};--ring:var(--mint)"><span class="score-val">${Math.round(t.score)}</span></div>
    </div>
    <div class="price-row" style="margin-top:16px">
      <span class="price">${fmtPrice(t.price_usd)}</span>
      <span class="chg ${(+pc.h1 >= 0) ? 'up' : 'down'}">1h ${fmtPct(pc.h1)}</span>
      <span class="chg ${(+pc.h24 >= 0) ? 'up' : 'down'}">24h ${fmtPct(pc.h24)}</span>
    </div>
    ${momentumChart(pc)}
    <div class="stats" style="margin-top:14px">
      <div class="stat"><span class="stat-k">Score parts</span><span class="stat-v" style="font-size:11px">M ${c.momentum} · V ${c.volume} · B ${c.buy_pressure} · F ${c.freshness} · L ${c.liquidity}</span></div>
    </div>
    <div class="risk-grid">
      ${riskItem('Honeypot', honey, honeyCls)}
      ${riskItem('Owner renounced', renounced, renCls)}
      ${riskItem('LP locked', lp != null ? lp + '%' : '—', lpCls)}
      ${riskItem('Buy / Sell tax', (risk.buy_tax ?? 0) + '% / ' + (risk.sell_tax ?? 0) + '%', ((risk.buy_tax || 0) + (risk.sell_tax || 0)) > 10 ? 'bad' : 'ok')}
      ${riskItem('Holders', (risk.holders ?? t.holders ?? 0).toLocaleString(), '')}
      ${riskItem('Creator holds', (risk.creator_percent ?? 0) + '%', (risk.creator_percent || 0) > 5 ? 'warn' : 'ok')}
    </div>
    <div class="ca-row" role="button" tabindex="0" title="Tap to copy contract" style="margin-top:16px">
      <span class="ca-text" data-full="${esc(t.address)}">${esc(t.address)}</span>
      <span class="ca-copy" aria-label="Copy address">${copyIcon()}</span>
    </div>
    <div style="display:flex;gap:10px;margin-top:12px">
      <a class="btn-ghost" style="flex:1;justify-content:center" href="https://bscscan.com/token/${esc(t.address)}" target="_blank" rel="noopener">BscScan</a>
      <a class="btn-ghost" style="flex:1;justify-content:center" href="https://ave.ai/token/${esc(t.address)}-bsc" target="_blank" rel="noopener">Trade on AVE</a>
    </div>`;
}

function closeSheet() { $('#sheet').hidden = true; document.body.style.overflow = ''; }

/* ---------- live status + clock ---------- */
function setLive(demo, error = false) {
  const el = $('#liveDot');
  const txt = $('#liveText');
  el.className = 'live';
  if (error) { el.classList.add('off'); txt.textContent = 'offline'; return; }
  if (demo) { el.classList.add('demo'); txt.textContent = 'demo'; }
  else { el.classList.add('on'); txt.textContent = 'live'; }
}
function tickClock() { $('#roClock').textContent = new Date().toLocaleTimeString([], { hour12: false }); }

/* ---------- events ---------- */
function bind() {
  $('#minScore').addEventListener('input', (e) => { state.minScore = +e.target.value; $('#minScoreVal').textContent = state.minScore; });
  $('#minScore').addEventListener('change', loadRunners);
  $('#sortBy').addEventListener('change', (e) => { state.sort = e.target.value; loadRunners(); });
  $('#ageChips').addEventListener('click', (e) => {
    const b = e.target.closest('.chip'); if (!b) return;
    $$('#ageChips .chip').forEach((c) => c.classList.remove('active'));
    b.classList.add('active'); state.maxAge = b.dataset.age; loadRunners();
  });
  $('#refreshBtn').addEventListener('click', loadRunners);
  $('#autoRefresh').addEventListener('change', (e) => {
    state.auto = e.target.checked;
    clearInterval(state.autoTimer);
    if (state.auto) { state.autoTimer = setInterval(loadRunners, 30000); toast('Board auto-refresh on (30s)'); }
  });

  $('#signalsRefresh').addEventListener('click', () => { loadSignals(true); startSignalLoop(); });

  const runLookup = () => {
    const v = $('#lookupInput').value.trim();
    if (!v) return;
    if (!/^0x[a-fA-F0-9]{40}$/.test(v)) { toast('Enter a valid 0x… address'); return; }
    openDetail(v);
  };
  $('#lookupBtn').addEventListener('click', runLookup);
  $('#lookupInput').addEventListener('keydown', (e) => { if (e.key === 'Enter') runLookup(); });

  const chips = $('#refChips');
  REF_CAS.forEach((ca) => {
    const c = document.createElement('button');
    c.className = 'ref-chip'; c.textContent = shortCA(ca); c.title = 'Scan ' + ca;
    c.addEventListener('click', () => openDetail(ca));
    chips.appendChild(c);
  });

  $('#sheet').addEventListener('click', (e) => { if (e.target.closest('[data-close]') || e.target.classList.contains('sheet-backdrop')) closeSheet(); });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeSheet(); });
}

/* ---------- init ---------- */
bind();
tickClock();
setInterval(tickClock, 1000);
loadRunners();
loadSignals();
startSignalLoop();

if ('serviceWorker' in navigator) {
  window.addEventListener('load', () => navigator.serviceWorker.register('/sw.js').catch(() => {}));
}
