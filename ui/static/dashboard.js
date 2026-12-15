/* SupplyIQ executive dashboard (BI style): filter bar, KPI cards with sparklines and
   period-over-period deltas, a tile grid of charts, a region × month heatmap and a
   sortable product table.

   Data: GET /api/dashboard?run_id=… — row-level facts (region × product × month) plus
   each product's unit rates, so every number is recomputed for the chosen region /
   product and still adds up to the headline totals (the cost engine prices a product
   the same in every region: revenue = planned units × unit price).

   Chart rules kept: one y-axis per chart; categorical colours in a fixed, colour-blind-safe
   order, a region always keeps its colour; risk = status colour + text label; tooltip on
   every chart; a "Table" toggle with the exact numbers on every chart. */
(function () {
  // a plan opened from a chat link carries a signed token (?t=): its calls must send it
  const T = new URLSearchParams(location.search).get('t'), TOKEN = T ? '&t=' + encodeURIComponent(T) : '';
  const SER = ['#257de0', '#f47230', '#00b894', '#f2a600', '#ee7fac', '#008a17'];
  const C = {grid: '#eef0f3', axis: '#6b7280', text: '#374151', muted: '#9ca3af', base: '#9ca3af',
             good: '#0aac23', warning: '#fbb315', critical: '#dc3c3d', other: '#aab4c3'};
  const SEQ = ['#f3f8fe', '#cce3fd', '#b6d5f8', '#9dc8f7', '#84b9f3', '#519ced', '#257de0', '#1b64be', '#0f4a96'];
  const REGION_ORDER = ['North America', 'Europe', 'APAC', 'Greater China', 'LATAM', 'MEA'];
  const regionColor = r => { const i = REGION_ORDER.indexOf(r); return i >= 0 ? SER[i] : C.other; };
  const charts = {};
  let D = null, loadedFor = null, F = {region: '', sku: ''}, sortKey = 'revenue', sortDir = -1;

  /* ---------- formatting ---------- */
  const el = id => document.getElementById(id);
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
  const n0 = v => (v == null || isNaN(v) ? '–' : Math.round(v).toLocaleString('en-US'));
  const usd = v => (v == null ? '–' : '$' + Math.round(v).toLocaleString('en-US'));
  const usdK = v => { const a = Math.abs(v || 0); return (v < 0 ? '−' : '') + (a >= 1e6 ? '$' + (a / 1e6).toFixed(2) + 'M' : a >= 1e3 ? '$' + (a / 1e3).toFixed(a >= 1e5 ? 0 : 1) + 'K' : '$' + Math.round(a)); };
  const unK = v => { const a = Math.abs(v || 0); return a >= 1e6 ? (v / 1e6).toFixed(2) + 'M' : a >= 1e4 ? (v / 1e3).toFixed(1) + 'K' : n0(v); };
  const pct = (v, d = 1) => (v == null || !isFinite(v) ? '–' : (v * 100).toFixed(d) + '%');
  const MON = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  const mlabel = ym => { const [y, m] = String(ym).split('-'); return MON[+m - 1] + ' ' + String(y).slice(2); };
  const mlong = ym => { const [y, m] = String(ym).split('-'); return MON[+m - 1] + ' ' + y; };
  const minus12 = ym => { const [y, m] = String(ym).split('-'); return (+y - 1) + '-' + m; };

  /* ---------- chart plumbing ---------- */
  const TIP = {backgroundColor: '#0f172a', padding: 10, cornerRadius: 8, titleFont: {weight: '600', size: 12}, bodyFont: {size: 12}, boxPadding: 4, usePointStyle: true};
  const tip = callbacks => Object.assign({}, TIP, {callbacks});
  function base(extra) {
    return Object.assign({
      responsive: true, maintainAspectRatio: false, animation: {duration: 450},
      interaction: {mode: 'index', intersect: false},
      plugins: {legend: {display: false}, tooltip: TIP},
      scales: {
        x: {grid: {display: false}, ticks: {color: C.axis, font: {size: 11}}, border: {color: C.grid}},
        y: {grid: {color: C.grid}, ticks: {color: C.axis, font: {size: 11}}, border: {display: false}},
      },
    }, extra || {});
  }
  const legendTop = {display: true, position: 'top', align: 'end', labels: {color: C.text, usePointStyle: true, pointStyle: 'rectRounded', boxWidth: 10, boxHeight: 10, padding: 14, font: {size: 11.5}}};
  const hbarScales = (xcb, xtitle) => ({
    x: {beginAtZero: true, grid: {color: C.grid}, border: {display: false}, ticks: {color: C.axis, font: {size: 11}, callback: xcb}, title: xtitle ? {display: true, text: xtitle, color: C.axis, font: {size: 11}} : undefined},
    y: {grid: {display: false}, border: {color: C.grid}, ticks: {color: C.text, font: {size: 11}}}});
  function draw(id, cfg) { if (charts[id]) charts[id].destroy(); const c = el(id); if (c) charts[id] = new Chart(c, cfg); }
  function table(id, head, rows) {
    el(id).innerHTML = '<table class="sum dtable2"><tr>' + head.map((h, i) => '<th' + (i ? ' class="v"' : '') + '>' + esc(h) + '</th>').join('')
      + '</tr>' + rows.map(r => '<tr>' + r.map((c, i) => '<td' + (i ? ' class="v"' : '') + '>' + esc(c) + '</td>').join('') + '</tr>').join('') + '</table>';
  }
  function spark(canvas, values, color) {
    return new Chart(canvas, {type: 'line', data: {labels: values.map((_, i) => i), datasets: [{data: values, borderColor: color, borderWidth: 2,
      pointRadius: 0, tension: .35, fill: true, backgroundColor: color + '1f'}]},
      options: {responsive: true, maintainAspectRatio: false, animation: false, events: [],
        plugins: {legend: {display: false}, tooltip: {enabled: false}}, scales: {x: {display: false}, y: {display: false}}}});
  }

  /* ---------- aggregation for the current filter ---------- */
  function aggregate() {
    const P = D.products, idx = Object.fromEntries(D.facts.cols.map((c, i) => [c, i]));
    const rows = D.facts.rows.filter(r => (!F.region || r[idx.region] === F.region) && (!F.sku || r[idx.sku] === F.sku));
    const A = {months: new Set(), plan: {}, base: {}, dem: {}, sup: {}, rev: {}, net: {}, act: {}, actRev: {},
               region: {}, sku: {}, heat: {}, heatBase: {}, actReg: {}, tf10: {}, tf50: {}, tf90: {}, units: 0, revenue: 0, net_margin: 0, demand: 0, supply: 0, baseline: 0};
    const add = (o, k, v) => { o[k] = (o[k] || 0) + v; };
    for (const r of rows) {
      const reg = r[idx.region], sku = r[idx.sku], m = r[idx.month], fc = r[idx.fc], act = r[idx.actual];
      const p = P[sku] || {price: 0, cogs: 0, freight: 0};
      if (fc != null) {
        const rev = fc * p.price, net = fc * (p.price - p.cogs - p.freight);
        const dem = r[idx.demand] ?? fc, sup = r[idx.supply] ?? dem, bs = r[idx.base] ?? fc;
        A.months.add(m); add(A.plan, m, fc); add(A.base, m, bs); add(A.dem, m, dem); add(A.sup, m, sup);
        add(A.rev, m, rev); add(A.net, m, net);
        if (idx.tf50 != null && r[idx.tf50] != null) { add(A.tf10, m, r[idx.tf10]); add(A.tf50, m, r[idx.tf50]); add(A.tf90, m, r[idx.tf90]); }
        A.units += fc; A.revenue += rev; A.net_margin += net; A.demand += dem; A.supply += sup; A.baseline += bs;
        const R = A.region[reg] = A.region[reg] || {units: 0, revenue: 0}; R.units += fc; R.revenue += rev;
        const S = A.sku[sku] = A.sku[sku] || {units: 0, revenue: 0, net: 0, demand: 0, supply: 0}; S.units += fc; S.revenue += rev; S.net += net; S.demand += dem; S.supply += sup;
        const H = A.heat[reg] = A.heat[reg] || {}; add(H, m, fc);
        const HB = A.heatBase[reg] = A.heatBase[reg] || {}; add(HB, m, bs);
      } else if (act != null) { add(A.act, m, act); add(A.actRev, m, act * p.price); const AR = A.actReg[reg] = A.actReg[reg] || {}; add(AR, m, act); }
    }
    A.months = [...A.months].sort();
    A.ly = A.months.reduce((a, m) => a + (A.act[minus12(m)] || 0), 0);           // same months last year (actuals)
    A.lyRev = A.months.reduce((a, m) => a + (A.actRev[minus12(m)] || 0), 0);     // ... at this plan's prices
    return A;
  }

  /* ---------- KPI cards ---------- */
  function kpiCard(o) {
    const delta = o.delta == null ? '' : '<span class="kdelta ' + (o.delta >= 0 ? 'pos' : 'neg') + '">' + (o.delta >= 0 ? '▲ ' : '▼ ') + Math.abs(o.delta * 100).toFixed(1) + '%</span>';
    return '<div class="bikpi' + (o.alert ? ' alert' : '') + '"><div class="khead"><small>' + esc(o.label) + '</small>' + (o.badge || '') + '</div>'
      + '<b>' + o.value + '</b><div class="kfoot">' + delta + '<span>' + esc(o.sub) + '</span></div>'
      + (o.spark ? '<div class="kspark"><canvas id="sp_' + o.id + '"></canvas></div>' : '<div class="kspark"></div>') + '</div>';
  }
  function renderKpis(A) {
    const risky = Object.keys(A.sku).filter(k => (D.products[k] || {}).risk === 'High');
    const fill = A.demand ? A.supply / A.demand : 1, short = Math.max(0, A.demand - A.supply);
    const adj = A.baseline ? A.units / A.baseline - 1 : 0, net = A.revenue ? A.net_margin / A.revenue : 0;
    const months = A.months, cards = [
      {id: 'dem', label: 'Consensus demand', value: unK(A.units) + '<em> units</em>', delta: A.ly ? A.units / A.ly - 1 : null, sub: 'vs same months last year',
       spark: months.map(m => A.plan[m]), color: SER[0]},
      {id: 'rev', label: 'Revenue', value: usdK(A.revenue), delta: A.lyRev ? A.revenue / A.lyRev - 1 : null, sub: 'vs same months last year',
       spark: months.map(m => A.rev[m]), color: SER[0]},
      {id: 'net', label: 'Net margin', value: pct(net), sub: usdK(A.net_margin) + ' after drug cost & freight',
       spark: months.map(m => A.rev[m] ? A.net[m] / A.rev[m] : 0), color: SER[2]},
      {id: 'fill', label: 'Demand covered', value: pct(fill), sub: short ? n0(short) + ' units short' : 'no shortfall', alert: fill < 0.97,
       badge: '<span class="kstat ' + (fill >= 0.99 ? 'good' : fill >= 0.97 ? 'warn' : 'crit') + '">' + (fill >= 0.99 ? '● On track' : fill >= 0.97 ? '● Watch' : '▲ Action') + '</span>',
       spark: months.map(m => A.dem[m] ? A.sup[m] / A.dem[m] : 1), color: SER[0]},
      {id: 'adj', label: 'Planner adjustment', value: (adj >= 0 ? '+' : '') + pct(adj), sub: 'consensus vs statistical forecast',
       spark: months.map(m => A.base[m] ? A.plan[m] / A.base[m] - 1 : 0), color: SER[1]},
      {id: 'risk', label: 'High-risk products', value: String(risky.length), alert: risky.length > 0,
       badge: '<span class="kstat ' + (risky.length ? 'crit' : 'good') + '">' + (risky.length ? '▲ Act now' : '✓ Clear') + '</span>',
       sub: risky.length ? risky.map(k => D.products[k].product).slice(0, 2).join(', ') + (risky.length > 2 ? ' +' + (risky.length - 2) : '') : 'none in this view'},
    ];
    Object.keys(charts).filter(k => k.startsWith('sp_')).forEach(k => { charts[k].destroy(); delete charts[k]; });
    el('dkpis').innerHTML = cards.map(kpiCard).join('');
    cards.filter(c => c.spark).forEach(c => { charts['sp_' + c.id] = spark(el('sp_' + c.id), c.spark, c.color); });
  }

  /* ---------- charts ---------- */
  function renderCharts(A) {
    const months = A.months;
    // 1. demand trend: last 24 months of actuals, then plan + statistical forecast
    const hist = Object.keys(A.act).sort().slice(-24);
    const labels = hist.concat(months), last = hist[hist.length - 1];
    const grad = el('ch_trend').getContext('2d').createLinearGradient(0, 0, 0, 280);
    grad.addColorStop(0, 'rgba(37,125,224,.18)'); grad.addColorStop(1, 'rgba(37,125,224,0)');
    draw('ch_trend', {type: 'line', data: {labels: labels.map(mlabel), datasets: [
      {label: 'Actual usage', data: labels.map(m => A.act[m] ?? null), borderColor: SER[0], backgroundColor: grad, fill: true, borderWidth: 2, pointRadius: 0, pointHoverRadius: 5, tension: .3},
      {label: 'Consensus plan', data: labels.map(m => A.plan[m] ?? (m === last ? A.act[m] : null)), borderColor: SER[1], backgroundColor: SER[1], borderWidth: 2.5, pointRadius: 0, pointHoverRadius: 5, tension: .3},
      {label: 'Statistical forecast', data: labels.map(m => A.base[m] ?? (m === last ? A.act[m] : null)), borderColor: C.base, backgroundColor: C.base, borderWidth: 1.5, borderDash: [5, 4], pointRadius: 0, pointHoverRadius: 4, tension: .3},
    ]}, options: base({plugins: {legend: legendTop, tooltip: tip({label: c => c.parsed.y == null ? null : ' ' + c.dataset.label + ': ' + n0(c.parsed.y)})},
      scales: {x: {grid: {display: false}, ticks: {color: C.axis, maxTicksLimit: 10, font: {size: 11}}, border: {color: C.grid}},
               y: {grid: {color: C.grid}, border: {display: false}, ticks: {color: C.axis, font: {size: 11}, callback: v => unK(v)}}}})});
    table('t_trend', ['Month', 'Actual', 'Plan', 'Statistical'], labels.map(m => [mlong(m), A.act[m] != null ? n0(A.act[m]) : '', A.plan[m] != null ? n0(A.plan[m]) : '', A.base[m] != null ? n0(A.base[m]) : '']));

    // 2. revenue mix: by region, or by product when one region is selected
    let mix;
    if (!F.region && Object.keys(A.region).length > 1) {
      el('mixtitle').textContent = 'Revenue mix by region';
      mix = Object.entries(A.region).sort((a, b) => b[1].revenue - a[1].revenue).map(([k, v]) => ({label: k, value: v.revenue, color: regionColor(k)}));
    } else {
      el('mixtitle').textContent = 'Revenue mix by product';
      const s = Object.entries(A.sku).sort((a, b) => b[1].revenue - a[1].revenue);
      mix = s.slice(0, 5).map(([k, v], i) => ({label: D.products[k].product, value: v.revenue, color: SER[i]}));
      if (s.length > 5) mix.push({label: 'Other (' + (s.length - 5) + ')', value: s.slice(5).reduce((a, x) => a + x[1].revenue, 0), color: C.other});
    }
    const mt = mix.reduce((a, x) => a + x.value, 0) || 1;
    el('mixsub').textContent = 'Planned units × selling price, plan months' + (F.region ? ' · ' + F.region : '');
    el('mixtotal').textContent = usdK(A.revenue);
    el('mixlegend').innerHTML = mix.map((x, i) => '<li data-i="' + i + '"><i style="background:' + x.color + '"></i><span>' + esc(x.label) + '</span><b>' + usdK(x.value) + '</b><em>' + pct(x.value / mt) + '</em></li>').join('');
    draw('ch_mix', {type: 'doughnut', data: {labels: mix.map(x => x.label), datasets: [{data: mix.map(x => x.value), backgroundColor: mix.map(x => x.color), borderColor: '#fff', borderWidth: 2, hoverOffset: 6}]},
      options: {responsive: true, maintainAspectRatio: false, cutout: '68%', layout: {padding: 6}, animation: {duration: 450},
        plugins: {legend: {display: false}, tooltip: tip({label: c => ' ' + c.label + ': ' + usdK(c.raw) + ' (' + pct(c.raw / mt) + ')'})}}});
    table('t_mix', ['', 'Revenue', 'Share'], mix.map(x => [x.label, usd(x.value), pct(x.value / mt)]));

    // 3. demand vs supply per plan month
    draw('ch_dvs', {type: 'bar', data: {labels: months.map(mlabel), datasets: [
      {label: 'Demand', data: months.map(m => A.dem[m]), backgroundColor: SER[0], borderRadius: 4, maxBarThickness: 28, categoryPercentage: .7, barPercentage: .9},
      {label: 'Planned supply', data: months.map(m => A.sup[m]), backgroundColor: SER[1], borderRadius: 4, maxBarThickness: 28, categoryPercentage: .7, barPercentage: .9},
    ]}, options: base({plugins: {legend: legendTop, tooltip: tip({label: c => ' ' + c.dataset.label + ': ' + n0(c.parsed.y),
        footer: it => { const m = months[it[0].dataIndex], g = A.dem[m] - A.sup[m]; return g > 0.5 ? 'Short by ' + n0(g) + ' units (' + pct(A.sup[m] / A.dem[m]) + ' covered)' : 'Fully covered'; }})},
      scales: {x: {grid: {display: false}, ticks: {color: C.axis, font: {size: 11}}, border: {color: C.grid}}, y: {beginAtZero: true, grid: {color: C.grid}, border: {display: false}, ticks: {color: C.axis, font: {size: 11}, callback: v => unK(v)}}}})});
    table('t_dvs', ['Month', 'Demand', 'Planned supply', 'Short', 'Covered'], months.map(m => [mlong(m), n0(A.dem[m]), n0(A.sup[m]), n0(Math.max(0, A.dem[m] - A.sup[m])), pct(A.sup[m] / A.dem[m])]));

    // 4. net margin by product
    const mg = Object.entries(A.sku).map(([k, v]) => ({product: D.products[k].product, net: v.net, revenue: v.revenue})).sort((a, b) => b.net - a.net);
    draw('ch_margin', {type: 'bar', data: {labels: mg.map(x => x.product), datasets: [
      {label: 'Net margin', data: mg.map(x => x.net), backgroundColor: SER[0], borderRadius: 4, maxBarThickness: 16}]},
      options: base({indexAxis: 'y', interaction: {mode: 'nearest', axis: 'y', intersect: false},
        plugins: {legend: {display: false}, tooltip: tip({label: c => { const x = mg[c.dataIndex]; return [' Net margin ' + usdK(x.net) + ' (' + pct(x.revenue ? x.net / x.revenue : 0) + ')', ' Revenue ' + usdK(x.revenue)]; }})},
        scales: hbarScales(v => usdK(v))})});
    table('t_margin', ['Product', 'Net margin', 'Margin %', 'Revenue'], mg.map(x => [x.product, usd(x.net), pct(x.revenue ? x.net / x.revenue : 0), usd(x.revenue)]));

    // 5. heatmap: region × plan month
    const regs = Object.keys(A.heat).sort((a, b) => A.region[b].units - A.region[a].units);
    const vals = regs.flatMap(r => months.map(m => A.heat[r][m] || 0)), hmax = Math.max(1, ...vals);
    const chg = (a, b) => (b ? a / b - 1 : null);
    const sgn = v => (v == null ? '–' : (v >= 0 ? '+' : '−') + Math.abs(v * 100).toFixed(1) + '%');
    const dcls = v => (v == null ? '' : v >= 0 ? ' pos' : ' neg');
    const ly = r => months.reduce((a, m) => a + ((A.actReg[r] || {})[minus12(m)] || 0), 0);
    const cell = (r, m) => {
      const v = A.heat[r][m] || 0, b = (A.heatBase[r] || {})[m] || 0, l = (A.actReg[r] || {})[minus12(m)];
      const i = Math.min(SEQ.length - 1, Math.floor(v / hmax * (SEQ.length - 1) + 0.0001));
      const peak = months.every(x => (A.heat[r][x] || 0) <= v);
      const tipTxt = r + ' · ' + mlong(m) + '\nPlanned (team forecast): ' + n0(v) + ' units\nStatistical forecast: ' + n0(b) + ' (' + sgn(chg(v, b)) + ')'
        + (l ? '\nSame month last year: ' + n0(l) + ' used (' + sgn(chg(v, l)) + ')' : '') + '\nShare of the month: ' + pct(v / (A.plan[m] || 1));
      return '<td class="hc' + (peak ? ' peak' : '') + '" style="background:' + SEQ[i] + ';color:' + (i >= 5 ? '#fff' : '#1f2937') + '" title="' + esc(tipTxt) + '">' + n0(v) + '</td>';
    };
    const regLy = Object.fromEntries(regs.map(r => [r, ly(r)]));
    const regBase = Object.fromEntries(regs.map(r => [r, months.reduce((a, m) => a + ((A.heatBase[r] || {})[m] || 0), 0)]));
    el('t_heat').innerHTML = '<table class="heat"><tr><th>Region</th>' + months.map(m => '<th class="v">' + mlabel(m) + '</th>').join('')
        + '<th class="v tot">Total</th><th class="v tot">Share</th><th class="v tot" title="Team forecast vs the statistical forecast">vs statistical</th><th class="v tot" title="Planned units vs units used in the same months last year">vs last year</th></tr>'
      + regs.map(r => { const dS = chg(A.region[r].units, regBase[r]), dL = chg(A.region[r].units, regLy[r]);
        return '<tr><td class="rl"><i style="background:' + regionColor(r) + '"></i>' + esc(r) + '</td>' + months.map(m => cell(r, m)).join('')
        + '<td class="v tot">' + n0(A.region[r].units) + '</td><td class="v tot">' + pct(A.region[r].units / (A.units || 1)) + '</td>'
        + '<td class="v tot dlt' + dcls(dS) + '">' + sgn(dS) + '</td><td class="v tot dlt' + dcls(dL) + '">' + sgn(dL) + '</td></tr>'; }).join('')
      + '<tr class="totrow"><td>Total</td>' + months.map(m => '<td class="v">' + n0(A.plan[m]) + '</td>').join('') + '<td class="v tot">' + n0(A.units) + '</td><td class="v tot">100%</td>'
      + '<td class="v tot dlt' + dcls(chg(A.units, A.baseline)) + '">' + sgn(chg(A.units, A.baseline)) + '</td><td class="v tot dlt' + dcls(chg(A.units, A.ly)) + '">' + sgn(chg(A.units, A.ly)) + '</td></tr></table>'
      + '<div class="heatscale"><span>less</span>' + SEQ.map(c => '<i style="background:' + c + '"></i>').join('') + '<span>more</span></div>';

    // 6. stock cover & risk (product level)
    const LV = {High: C.critical, Medium: C.warning, Low: C.good};
    const cv = Object.keys(A.sku).map(k => ({...D.products[k]})).filter(x => x.risk).sort((a, b) => (a.cover ?? 99) - (b.cover ?? 99));
    draw('ch_cover', {type: 'bar', data: {labels: cv.map(x => x.product + ' · ' + x.risk), datasets: [
      {label: 'Months of cover', data: cv.map(x => x.cover ?? 0), backgroundColor: cv.map(x => LV[x.risk] || C.axis), borderRadius: 4, maxBarThickness: 16}]},
      options: base({indexAxis: 'y', interaction: {mode: 'nearest', axis: 'y', intersect: false},
        plugins: {legend: {display: false}, tooltip: tip({label: c => { const x = cv[c.dataIndex]; return [' ' + x.risk + ' risk · ' + (x.cover ?? '–') + ' months of cover'].concat(x.issues && x.issues !== 'None' ? [' ' + x.issues] : []); }})},
        scales: hbarScales(undefined, 'months of stock cover (lowest month)')})});
    table('t_cover', ['Product', 'Risk', 'Months of cover', 'Issue'], cv.map(x => [x.product, x.risk, x.cover ?? '–', x.issues || '—']));

    // 7. forecast value added by region (the selected region highlighted)
    const acc = D.accuracy || [];
    draw('ch_fva', {type: 'bar', data: {labels: acc.map(a => a.region), datasets: [
      {label: 'Forecast value added', data: acc.map(a => +(a.fva * 100).toFixed(2)), borderRadius: 4, maxBarThickness: 18,
       backgroundColor: acc.map(a => { const c = a.fva >= 0 ? SER[0] : '#ec4647'; return !F.region || F.region === a.region ? c : c + '40'; })}]},
      options: base({indexAxis: 'y', interaction: {mode: 'nearest', axis: 'y', intersect: false},
        plugins: {legend: {display: false}, tooltip: tip({label: c => ' ' + (c.parsed.x >= 0 ? 'Added ' : 'Lost ') + Math.abs(c.parsed.x).toFixed(2) + ' pts of accuracy'})},
        scales: {x: {grid: {color: c => (c.tick.value === 0 ? '#6b7280' : C.grid)}, border: {display: false}, ticks: {color: C.axis, font: {size: 11}, callback: v => (v > 0 ? '+' : '') + v + ' pts'}},
                 y: {grid: {display: false}, border: {color: C.grid}, ticks: {color: C.text, font: {size: 11}}}}})});
    table('t_fva', ['Region', 'Accuracy change', 'Verdict'], acc.map(a => [a.region, (a.fva >= 0 ? '+' : '') + (a.fva * 100).toFixed(2) + ' pts', a.fva >= 0 ? 'Added value' : 'Lost accuracy']));

    renderInsights(A);
    renderPerf(A);
  }

  /* ---------- one-line takeaways per tile, computed from the numbers in view ---------- */
  function insight(anchorId, html) {
    const tile = el(anchorId) && el(anchorId).closest('.tile'); if (!tile) return;
    let p = tile.querySelector('.insight');
    if (!p) { p = document.createElement('p'); p.className = 'insight'; tile.querySelector('.thd').after(p); }
    p.innerHTML = '<svg><use href="#i-spark"/></svg><span>' + html + '</span>';
  }
  function renderInsights(A) {
    const months = A.months, b = x => '<b>' + x + '</b>';
    const peakM = months.reduce((a, m) => (A.plan[m] > (A.plan[a] || -1) ? m : a), months[0]);
    const lowM = months.reduce((a, m) => (A.plan[m] < (A.plan[a] ?? Infinity) ? m : a), months[0]);
    const yoy = A.ly ? A.units / A.ly - 1 : null, adj = A.baseline ? A.units / A.baseline - 1 : 0;
    insight('ch_trend', 'Plan peaks in ' + b(mlong(peakM)) + ' at ' + b(n0(A.plan[peakM]) + ' units') + ' and is lowest in ' + mlong(lowM) + ' (' + n0(A.plan[lowM]) + '). '
      + (yoy != null ? 'The 6 plan months are ' + b((yoy >= 0 ? '+' : '−') + Math.abs(yoy * 100).toFixed(1) + '%') + ' vs the same months last year; ' : '')
      + 'the regions planned ' + b((adj >= 0 ? '+' : '−') + Math.abs(adj * 100).toFixed(1) + '%') + ' ' + (adj >= 0 ? 'above' : 'below') + ' the statistical forecast.');

    const regs = Object.entries(A.region).sort((x, y) => y[1].revenue - x[1].revenue);
    if (!F.region && regs.length > 1) {
      const top2 = (regs[0][1].revenue + regs[1][1].revenue) / (A.revenue || 1);
      const perUnit = regs.map(([k, v]) => [k, v.units ? v.revenue / v.units : 0]).sort((x, y) => y[1] - x[1]);
      insight('ch_mix', b(regs[0][0]) + ' brings ' + b(pct(regs[0][1].revenue / (A.revenue || 1))) + ' of revenue; the top two regions bring ' + pct(top2) + '. '
        + 'Highest value per unit: ' + b(perUnit[0][0]) + ' ($' + perUnit[0][1].toFixed(2) + ' per unit, a richer product mix).');
    } else {
      const sk = Object.entries(A.sku).sort((x, y) => y[1].revenue - x[1].revenue);
      if (sk.length) insight('ch_mix', b(D.products[sk[0][0]].product) + ' brings ' + b(pct(sk[0][1].revenue / (A.revenue || 1))) + ' of revenue' + (F.region ? ' in ' + esc(F.region) : '') + '.');
    }

    const gaps = months.map(m => [m, A.dem[m] - A.sup[m]]).filter(x => x[1] > 0.5).sort((x, y) => y[1] - x[1]);
    insight('ch_dvs', gaps.length
      ? 'Supply covers ' + b(pct(A.supply / (A.demand || 1))) + ' of demand. ' + b(gaps.length + ' of ' + months.length) + ' months fall short; the biggest gap is ' + b(mlong(gaps[0][0])) + ' (' + b(n0(gaps[0][1]) + ' units') + ', ' + pct(A.sup[gaps[0][0]] / A.dem[gaps[0][0]]) + ' covered).'
      : 'Planned supply covers demand in ' + b('every month') + '.');

    const mg = Object.entries(A.sku).map(([k, v]) => [D.products[k].product, v.net, v.revenue ? v.net / v.revenue : 0]).sort((x, y) => y[1] - x[1]);
    if (mg.length) {
      const lowPct = [...mg].sort((x, y) => x[2] - y[2])[0];
      insight('ch_margin', b(mg[0][0]) + ' earns ' + b(pct(mg[0][1] / (A.net_margin || 1))) + ' of all net margin (' + usdK(mg[0][1]) + '). '
        + 'Thinnest margin: ' + b(lowPct[0]) + ' at ' + b(pct(lowPct[2])) + ' of its price.');
    }

    const hr = Object.keys(A.heat);
    if (hr.length) {
      const g = hr.map(r => { const l = months.reduce((a, m) => a + ((A.actReg[r] || {})[minus12(m)] || 0), 0); return [r, l ? A.region[r].units / l - 1 : null]; }).filter(x => x[1] != null).sort((x, y) => y[1] - x[1]);
      const big = hr.sort((x, y) => A.region[y].units - A.region[x].units)[0];
      insight('t_heat', 'Busiest month: ' + b(mlong(peakM)) + ' (' + n0(A.plan[peakM]) + ' units). ' + b(big) + ' plans the most (' + pct(A.region[big].units / (A.units || 1)) + ' of units). '
        + (g.length > 1 ? 'Fastest growth vs last year: ' + b(g[0][0] + ' ' + (g[0][1] >= 0 ? '+' : '−') + Math.abs(g[0][1] * 100).toFixed(1) + '%') + '; slowest: ' + g[g.length - 1][0] + ' ' + (g[g.length - 1][1] >= 0 ? '+' : '−') + Math.abs(g[g.length - 1][1] * 100).toFixed(1) + '%.' : ''));
    }

    const risky = Object.keys(A.sku).map(k => D.products[k]).filter(x => x.risk === 'High').sort((x, y) => (x.cover ?? 99) - (y.cover ?? 99));
    insight('ch_cover', risky.length
      ? b(risky.length + ' high-risk product' + (risky.length > 1 ? 's' : '')) + ': ' + risky.map(x => b(x.product) + ' (' + (String(x.issues || '').split(';')[0] || x.risk) + ')').join('; ') + '.'
      : 'No product is high risk in this view.');

    const acc = (D.accuracy || []).slice().sort((x, y) => y.fva - x.fva), helped = acc.filter(a => a.fva > 0);
    if (acc.length) insight('ch_fva', (helped.length ? b(helped.map(a => a.region).join(', ')) + ' improved accuracy with their changes' : b('No region') + ' improved accuracy with its changes')
      + '; ' + b(acc[acc.length - 1].region) + "'s changes cost the most (" + (acc[acc.length - 1].fva * 100).toFixed(1) + ' pts). Challenge those overrides in the next S&amp;OP meeting.');
  }

  /* ---------- sortable product table ---------- */
  function renderPerf(A) {
    const rows = Object.entries(A.sku).map(([k, v]) => {
      const p = D.products[k] || {};
      return {sku: k, product: p.product, units: v.units, revenue: v.revenue, net: v.net, pct: v.revenue ? v.net / v.revenue : 0,
              fill: v.demand ? v.supply / v.demand : 1, cover: p.cover, risk: p.risk || '–'};
    });
    const rank = {High: 0, Medium: 1, Low: 2};
    rows.sort((a, b) => {
      const x = sortKey === 'risk' ? rank[a.risk] ?? 3 : a[sortKey], y = sortKey === 'risk' ? rank[b.risk] ?? 3 : b[sortKey];
      return (typeof x === 'string' ? x.localeCompare(y) : (x ?? -1) - (y ?? -1)) * sortDir;
    });
    const maxPct = Math.max(0.01, ...rows.map(r => r.pct));
    const cols = [['product', 'Product', 0], ['units', 'Planned units', 1], ['revenue', 'Revenue', 1], ['net', 'Net margin', 1], ['pct', 'Margin %', 1], ['fill', 'Demand covered', 1], ['cover', 'Min cover (mo)', 1], ['risk', 'Risk', 0]];
    const tot = rows.reduce((a, r) => ({units: a.units + r.units, revenue: a.revenue + r.revenue, net: a.net + r.net}), {units: 0, revenue: 0, net: 0});
    el('t_perf').innerHTML = '<table class="perf"><thead><tr>' + cols.map(([k, t, num]) => '<th data-k="' + k + '" class="' + (num ? 'v ' : '') + (sortKey === k ? 'sorted' : '') + '">' + t
        + (sortKey === k ? (sortDir < 0 ? ' ↓' : ' ↑') : '') + '</th>').join('') + '</tr></thead><tbody>'
      + rows.map(r => '<tr><td><b>' + esc(r.product) + '</b><small>' + esc(r.sku) + '</small></td><td class="v">' + n0(r.units) + '</td><td class="v">' + usd(r.revenue) + '</td><td class="v">' + usd(r.net)
        + '</td><td class="v"><span class="dbar"><i style="width:' + (r.pct / maxPct * 100).toFixed(1) + '%"></i></span>' + pct(r.pct) + '</td><td class="v' + (r.fill < 0.98 ? ' warnc' : '') + '">' + pct(r.fill)
        + '</td><td class="v">' + (r.cover ?? '–') + '</td><td><span class="badge ' + esc(r.risk) + '">' + (r.risk === 'High' ? '▲ ' : r.risk === 'Medium' ? '● ' : '✓ ') + esc(r.risk) + '</span></td></tr>').join('')
      + '</tbody><tfoot><tr><td>Total</td><td class="v">' + n0(tot.units) + '</td><td class="v">' + usd(tot.revenue) + '</td><td class="v">' + usd(tot.net) + '</td><td class="v">' + pct(tot.revenue ? tot.net / tot.revenue : 0)
      + '</td><td class="v">' + pct(A.demand ? A.supply / A.demand : 1) + '</td><td></td><td></td></tr></tfoot></table>';
  }

  /* ---------- page ---------- */
  function fillFilters() {
    const ord = r => { const i = REGION_ORDER.indexOf(r); return i < 0 ? 99 : i; };
    const regs = [...new Set(D.facts.rows.map(r => r[0]))].sort((a, b) => ord(a) - ord(b) || a.localeCompare(b));
    const skus = Object.entries(D.products).sort((a, b) => String(a[1].product).localeCompare(b[1].product));
    el('fRegion').innerHTML = '<option value="">All regions</option>' + regs.map(r => '<option>' + esc(r) + '</option>').join('');
    el('fProduct').innerHTML = '<option value="">All products</option>' + skus.map(([k, p]) => '<option value="' + esc(k) + '">' + esc(p.product) + '</option>').join('');
    el('fRegion').value = F.region; el('fProduct').value = F.sku;
    el('bifilters').hidden = false;
  }
  function render() {
    const A = aggregate();
    el('fReset').hidden = !F.region && !F.sku;
    el('dashmeta').innerHTML = (D.cycle ? '<b>' + mlong(D.cycle) + ' cycle</b> · ' : '') + (A.months.length ? mlong(A.months[0]) + ' – ' + mlong(A.months[A.months.length - 1]) + ' · ' : '')
      + esc(F.region || D.regions + ' regions') + ' · ' + esc(F.sku ? D.products[F.sku].product : D.skus + ' products') + ' · <span class="runid">run ' + esc(D.run_id) + '</span>';
    renderKpis(A); renderCharts(A); renderExtras();
  }

  /* ---------- per-unit views (moved here from the Plan summary): unit economics, usage volatility,
     supply sources. They follow the product filter; per-unit figures are the same in every region. ---------- */
  function renderExtras() {
    const usd2 = v => '$' + Number(v || 0).toFixed(2);
    const pick = list => (list || []).filter(r => !F.sku || String(r.sku) === F.sku);
    // unit economics: 100% stacked bars of price = margin + drug cost + freight
    const econ = pick(D.drug_costs).filter(c => c.price > 0).map(c => ({...c, margin: Math.max(0, c.price - c.landed)}))
      .sort((a, b) => (b.margin / b.price) - (a.margin / a.price));
    el('tile_econ').hidden = !econ.length;
    if (econ.length) {
      el('econwrap').style.height = (econ.length * 30 + 60) + 'px';
      draw('ch_econ', {type: 'bar', data: {labels: econ.map(c => c.product), datasets: [
        ['Net margin', 'margin', SER[0]], ['Drug cost', 'drug_cost', SER[1]], ['Freight', 'freight', SER[2]]].map(([label, k, color]) => ({
          label, data: econ.map(c => c[k] / c.price * 100), raw: econ.map(c => c[k]), backgroundColor: color,
          borderColor: '#fff', borderWidth: {right: 2}, borderSkipped: false, barThickness: 16}))},
        options: base({indexAxis: 'y', plugins: {legend: legendTop, tooltip: tip({
            title: it => it[0].label + ' · price ' + usd2(econ[it[0].dataIndex].price),
            label: it => ' ' + it.dataset.label + ': ' + usd2(it.dataset.raw[it.dataIndex]) + ' (' + it.raw.toFixed(1) + '%)'})},
          scales: {x: {stacked: true, max: 100, grid: {color: C.grid}, border: {display: false}, ticks: {color: C.axis, font: {size: 11}, callback: v => v + '%'}},
                   y: {stacked: true, grid: {display: false}, border: {color: C.grid}, ticks: {color: C.text, font: {size: 11}}}}})});
      table('t_econ', ['Product', 'Price', 'Drug cost', 'Freight', 'Landed', 'Margin'], econ.map(c => [c.product, usd2(c.price), usd2(c.drug_cost),
        usd2(c.freight) + (c.freight_min !== c.freight_max ? ' (' + usd2(c.freight_min) + '–' + usd2(c.freight_max) + ')' : ''), usd2(c.landed), pct(c.margin / c.price)]));
    }
    // usage volatility: floating bar from the lowest to the highest month, against the average (0%)
    const us = pick(D.usage).filter(u => u.avg > 0).map(u => ({...u, lo: (u.min / u.avg - 1) * 100, hi: (u.max / u.avg - 1) * 100}))
      .sort((a, b) => (b.hi - b.lo) - (a.hi - a.lo));
    el('tile_usage').hidden = !us.length;
    if (us.length) {
      const yrs = D.history_months ? Math.round(D.history_months / 12) + '-year' : 'historic';
      el('usagesub').textContent = 'Lowest and highest month against the ' + yrs + ' average (0%) · all regions · most volatile first';
      el('usagewrap').style.height = (us.length * 28 + 60) + 'px';
      draw('ch_usage', {type: 'bar', data: {labels: us.map(u => u.product), datasets: [
        {label: 'Range: lowest → highest month', data: us.map(u => [u.lo, u.hi]), backgroundColor: '#84b9f3', hoverBackgroundColor: '#1b64be', borderRadius: 4, borderSkipped: false, barThickness: 12}]},
        options: base({indexAxis: 'y', plugins: {legend: {display: false}, tooltip: tip({
            label: it => { const u = us[it.dataIndex]; return [' Lowest month: ' + n0(u.min) + ' (' + u.lo.toFixed(0) + '%)', ' Average: ' + n0(u.avg), ' Highest month: ' + n0(u.max) + ' (+' + u.hi.toFixed(0) + '%)']; }})},
          scales: {x: {grid: {color: c => c.tick.value === 0 ? C.axis : C.grid, lineWidth: c => c.tick.value === 0 ? 2 : 1}, border: {display: false}, ticks: {color: C.axis, font: {size: 11}, callback: v => (v > 0 ? '+' : '') + v + '%'}},
                   y: {grid: {display: false}, border: {color: C.grid}, ticks: {color: C.text, font: {size: 11}}}}})});
      table('t_usage', ['Product', 'Min / month', 'Avg / month', 'Max / month'], us.map(u => [u.product, n0(u.min), n0(u.avg), n0(u.max)]));
    }
    // supply sources
    const src = D.sources || [];
    el('tile_src').hidden = !src.length;
    el('srctitle').textContent = 'Supply sources · ' + (D.lanes || src.length) + ' lanes';
    el('t_src').innerHTML = src.map(x => '<span class="chip">' + esc(x) + '</span>').join('');
    renderFreight(); renderTimesfm(); renderPolicy();
  }

  /* ---------- freight mode comparison: land (road / rail), sea, air per lane; follows both filters ---------- */
  function renderFreight() {
    const all = (D.freight_modes && D.freight_modes.lanes) || [];
    el('tile_freight').hidden = !all.length; if (!all.length) return;
    const L = all.filter(x => (!F.region || x.region === F.region) && (!F.sku || x.sku === F.sku))
      .sort((a, b) => (!!b.late_even_fastest - !!a.late_even_fastest) || ((b.suggested !== b.current) - (a.suggested !== a.current))
        || (!!b.need_by - !!a.need_by) || a.product.localeCompare(b.product) || a.region.localeCompare(b.region));
    const mon = ym => { if (!ym) return ''; const [y, m] = ym.split('-'); return ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'][+m - 1] + ' ' + y; };
    const cell = (x, m) => {
      const v = x.modes[m];
      if (!v) return '<td class="fm na" title="Not possible on this lane">—</td>';
      const tags = (x.cheapest === m ? '<em class="ftag cheap">Cheapest</em>' : '') + (x.fastest === m ? '<em class="ftag fast">Fastest</em>' : '');
      const fit = v.in_time === true ? '<small class="ok">arrives in time (' + v.arrival_days + ' d)</small>'
        : v.in_time === false ? '<small class="late">too late (' + v.arrival_days + ' d incl. lead time)</small>' : '';
      return '<td class="fm' + (x.suggested === m ? ' sug' : '') + '"><b>$' + v.cost.toFixed(2) + '</b><span class="u"> / unit</span><small>' + v.days + ' days'
        + (m === 'Land' ? ' · ' + v.kind.toLowerCase() : '') + (v.current ? ' · today' : '') + '</small>' + fit + tags + '</td>';
    };
    el('t_freight').innerHTML = !L.length ? '<div class="muted">No supply lanes for this filter.</div>'
      : '<table class="perf ftable"><thead><tr><th>Product</th><th>Region</th><th>Lane</th><th>Land</th><th>Sea</th><th>Air</th><th>Needed by</th><th>Suggested</th><th class="v">Extra freight (plan)</th></tr></thead><tbody>'
      + L.map(x => '<tr><td><b>' + esc(x.product) + '</b></td><td>' + esc(x.region) + '</td><td>' + esc(x.lane) + '<small>' + n0(x.km) + ' km · ' + n0(x.units) + ' units planned</small></td>'
        + cell(x, 'Land') + cell(x, 'Sea') + cell(x, 'Air')
        + '<td>' + (x.need_by ? '<b>' + mon(x.need_by) + '</b><small>' + x.days_until_need + ' days left</small>' : '<span class="muted">no breach</span>') + '</td>'
        + '<td><b>' + esc(x.suggested) + '</b>' + (x.late_even_fastest ? '<small class="late">' + esc(x.reason) + '</small>'
          : x.suggested !== x.current ? '<small class="chg">' + esc(x.reason) + '</small>' : '<small>keep the current mode</small>') + '</td>'
        + '<td class="v">' + (x.change_cost ? '+' + usd(x.change_cost) : '–') + '</td></tr>').join('') + '</tbody></table>';
    // one-line read-out
    const n = L.length, cnt = k => L.filter(x => x.cheapest === k).length, fast = k => L.filter(x => x.fastest === k).length;
    const days = m => { const v = L.map(x => x.modes[m]).filter(Boolean).map(v => v.days); return v.length ? Math.round(v.reduce((a, b) => a + b, 0) / v.length) : null; };
    const late = L.filter(x => x.late_even_fastest);
    const chg = L.filter(x => x.suggested !== x.current), extra = chg.reduce((a, x) => a + x.change_cost, 0);
    if (n) insight('t_freight', '<b>Sea</b> is cheapest on ' + cnt('Sea') + ' of ' + n + ' lanes' + (cnt('Land') ? ', <b>land</b> on ' + cnt('Land') : '')
      + '; <b>air</b> is fastest on ' + fast('Air') + (days('Air') != null && days('Sea') != null ? ' (about ' + days('Air') + ' days vs ' + days('Sea') + ' by sea)' : '') + '. '
      + (chg.length ? '<b>' + chg.length + ' lane' + (chg.length > 1 ? 's' : '') + '</b> should change mode to arrive before stock runs short (' + [...new Set(chg.map(x => x.product))].map(esc).join(', ')
        + '), adding <b>' + usd(extra) + '</b> of freight over the plan.' : 'Every lane can keep its current mode: it arrives in time.')
      + (late.length ? ' <b>' + late.length + ' lane' + (late.length > 1 ? 's are' : ' is') + ' late even by air</b>: expedite with the plant or move stock.' : ''));
    el('fmnote').textContent = D.freight_modes.note || '';
  }

  /* ---------- TimesFM: actuals + plan + the P10-P90 range, and the backtest error per region ---------- */
  function renderTimesfm() {
    const T = D.timesfm || {}, A = aggregate(), months = A.months.filter(m => A.tf50[m] != null);
    el('tile_tf').hidden = el('tile_wape').hidden = !T.series || !months.length;
    if (!T.series || !months.length) return;
    const hist = Object.keys(A.act).sort().slice(-18), labels = hist.concat(A.months), last = hist[hist.length - 1];
    const v = (o, m) => o[m] ?? (m === last ? A.act[m] : null);
    draw('ch_tf', {type: 'line', data: {labels: labels.map(mlabel), datasets: [
      {label: 'TimesFM P90', data: labels.map(m => v(A.tf90, m)), borderColor: 'transparent', backgroundColor: 'rgba(37,125,224,.16)', fill: '+1', pointRadius: 0, tension: .3},
      {label: 'TimesFM P10', data: labels.map(m => v(A.tf10, m)), borderColor: 'transparent', backgroundColor: 'transparent', fill: false, pointRadius: 0, tension: .3},
      {label: 'Actual usage', data: labels.map(m => A.act[m] ?? null), borderColor: SER[0], backgroundColor: SER[0], borderWidth: 2, pointRadius: 0, pointHoverRadius: 5, tension: .3},
      {label: 'TimesFM median (P50)', data: labels.map(m => v(A.tf50, m)), borderColor: C.axis, backgroundColor: C.axis, borderWidth: 1.5, borderDash: [5, 4], pointRadius: 0, pointHoverRadius: 4, tension: .3},
      {label: 'Consensus plan', data: labels.map(m => A.plan[m] ?? (m === last ? A.act[m] : null)), borderColor: SER[1], backgroundColor: SER[1], borderWidth: 2.5, pointRadius: 0, pointHoverRadius: 5, tension: .3},
    ]}, options: base({plugins: {legend: Object.assign({}, legendTop, {labels: Object.assign({}, legendTop.labels, {filter: i => !/P10|P90/.test(i.text)})}),
        tooltip: tip({label: c => c.parsed.y == null ? null : ' ' + c.dataset.label + ': ' + n0(c.parsed.y)})},
      scales: {x: {grid: {display: false}, ticks: {color: C.axis, maxTicksLimit: 10, font: {size: 11}}, border: {color: C.grid}},
               y: {grid: {color: C.grid}, border: {display: false}, ticks: {color: C.axis, font: {size: 11}, callback: v => unK(v)}}}})});
    table('t_tf', ['Month', 'P10', 'P50', 'P90', 'Consensus plan'], months.map(m => [mlong(m), n0(A.tf10[m]), n0(A.tf50[m]), n0(A.tf90[m]), n0(A.plan[m])]));
    const out = months.filter(m => A.plan[m] > A.tf90[m] || A.plan[m] < A.tf10[m]);
    const tot = k => months.reduce((a, m) => a + (k[m] || 0), 0), gap = tot(A.tf50) ? tot(A.plan) / tot(A.tf50) - 1 : 0;
    el('tfsub').innerHTML = 'Units per month · <b>actual</b> = units used · <b>plan</b> = consensus · dashed = TimesFM median · shaded = likely range (P10–P90) · ' + esc(T.model || 'TimesFM') + ' · ' + T.series + ' series';
    insight('ch_tf', 'The consensus plan is <b>' + (gap >= 0 ? '+' : '') + pct(gap) + '</b> against the TimesFM median over the plan months. '
      + (out.length ? '<b>' + out.length + ' month' + (out.length > 1 ? 's</b> fall' : '</b> falls') + ' outside the likely range (' + out.map(mlabel).join(', ') + '): check the assumption behind them.'
                    : 'Every plan month sits inside the likely range.'));
    // backtest: median WAPE per region (follows the product filter)
    const bt = (T.backtest || []).filter(b => b.wape != null && (!F.sku || b.sku === F.sku) && (!F.region || b.region === F.region));
    const byReg = {}; bt.forEach(b => (byReg[b.region] = byReg[b.region] || []).push(b.wape));
    const med = a => { const s = [...a].sort((x, y) => x - y), h = s.length >> 1; return s.length % 2 ? s[h] : (s[h - 1] + s[h]) / 2; };
    const regs = Object.entries(byReg).map(([r, a]) => [r, med(a), a.length]).sort((a, b) => a[1] - b[1]);
    el('wapewrap').style.height = Math.max(200, regs.length * 30 + 50) + 'px';
    draw('ch_wape', {type: 'bar', data: {labels: regs.map(r => r[0]), datasets: [{label: 'Median WAPE', data: regs.map(r => r[1] * 100),
        backgroundColor: regs.map(r => r[1] <= .1 ? C.good : r[1] <= .2 ? C.warning : C.critical), borderRadius: 4, barThickness: 14}]},
      options: base({indexAxis: 'y', plugins: {legend: {display: false}, tooltip: tip({label: it => ' Median error: ' + it.raw.toFixed(1) + '% · ' + regs[it.dataIndex][2] + ' product(s)'})},
        scales: hbarScales(v => v + '%')})});
    table('t_wape', ['Region', 'Median WAPE', 'Products'], regs.map(r => [r[0], pct(r[1]), r[2]]));
    if (T.median_wape != null) insight('ch_wape', 'Overall median error <b>' + pct(T.median_wape) + '</b>' + (regs.length ? '; best ' + esc(regs[0][0]) + ' (' + pct(regs[0][1]) + '), weakest ' + esc(regs[regs.length - 1][0]) + ' (' + pct(regs[regs.length - 1][1]) + ')' : '') + '. Green ≤ 10%, amber ≤ 20%.');
  }

  /* ---------- reorder plan (engine/policy.py), next plan month, per product ---------- */
  function renderPolicy() {
    const P = (D.policy && D.policy.rows) || [], st = (D.policy && D.policy.settings) || {};
    el('tile_pol').hidden = !P.length; if (!P.length) return;
    const R = P.filter(r => !F.sku || r.SKU === F.sku).sort((a, b) => (b.Order_Now - a.Order_Now) || String(a.Stockout_Date_P90).localeCompare(String(b.Stockout_Date_P90)));
    el('polsub').innerHTML = 'Next plan month · <b>' + pct(st.service_level || .95, 0) + ' service level</b>, review every ' + n0(st.review_days || 30) + ' days · safety stock = z × σ × √lead time, σ from the forecast range · reorder point = demand over the lead time + safety stock · follows the product filter';
    el('t_pol').innerHTML = '<table class="perf"><thead><tr><th>Product</th><th class="v">On hand</th><th class="v">Lead time</th><th class="v">Next month P10 – P50 – P90</th><th class="v">Safety stock</th><th class="v">Reorder point</th><th class="v">Order up to</th><th>Decision</th><th>Stock-out (P90)</th></tr></thead><tbody>'
      + R.map(r => '<tr><td><b>' + esc(r.Product) + '</b><small>' + esc(r.SKU) + ' · ' + esc(r.Range_Source) + '</small></td><td class="v">' + n0(r.On_Hand_Units) + '</td><td class="v">' + n0(r.Lead_Time_Days) + ' d</td>'
        + '<td class="v">' + n0(r.Next_Month_P10) + ' – <b>' + n0(r.Next_Month_P50) + '</b> – ' + n0(r.Next_Month_P90) + '</td>'
        + '<td class="v">' + n0(r.Safety_Stock_Calc) + '<small>master ' + n0(r.Safety_Stock_Master) + '</small></td><td class="v">' + n0(r.Reorder_Point) + '</td><td class="v">' + n0(r.Order_Up_To) + '</td>'
        + '<td>' + (r.Order_Now ? '<span class="pill crit">Order ' + n0(r.Order_Qty) + ' now</span>' : '<span class="pill good">No order</span>') + '</td>'
        + '<td>' + esc(r.Stockout_Date_P90 || '–') + '</td></tr>').join('') + '</tbody></table>';
    const now = R.filter(r => r.Order_Now);
    insight('t_pol', now.length ? '<b>' + now.length + ' of ' + R.length + '</b> product' + (R.length > 1 ? 's' : '') + ' are at or below their reorder point: order <b>' + n0(now.reduce((a, r) => a + r.Order_Qty, 0)) + ' units</b> in total. Soonest stock-out at the high end of demand: <b>'
      + esc(now[0].Product) + '</b> on ' + esc(now[0].Stockout_Date_P90) + '.' : 'Every product is above its reorder point: no order needed this month.');
  }

  /* ---------- what-if: POST /api/whatif, debounced; baseline vs scenario + changed products ---------- */
  const WI = {demand: ['wi_demand', 'wo_demand', v => v + '%'], sl: ['wi_sl', 'wo_sl', v => v + '%'], rev: ['wi_rev', 'wo_rev', v => v + ' days'], lead: ['wi_lead', 'wo_lead', v => (v >= 0 ? '+' : '') + v + ' days']};
  let wiTimer = null, wiSeq = 0;
  function wiDefaults() {
    const st = (D && D.policy && D.policy.settings) || {};
    el('wi_demand').value = 100; el('wi_sl').value = Math.round((st.service_level || .95) * 1000) / 10; el('wi_rev').value = st.review_days || 30; el('wi_lead').value = 0;
    Object.values(WI).forEach(([i, o, f]) => { el(o).textContent = f(+el(i).value); });
  }
  function wiQueue() { Object.values(WI).forEach(([i, o, f]) => { el(o).textContent = f(+el(i).value); }); clearTimeout(wiTimer); wiTimer = setTimeout(wiRun, 350); }
  async function wiRun() {
    if (!D) return;
    const seq = ++wiSeq, out = el('wiout');
    out.classList.add('busy');
    try {
      const r = await fetch('api/whatif?run_id=' + encodeURIComponent(D.run_id) + TOKEN, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({run_id: D.run_id,
        demand_scale: +el('wi_demand').value / 100, service_level: +el('wi_sl').value / 100, review_days: +el('wi_rev').value, lead_time_delta_days: +el('wi_lead').value})});
      const w = await r.json(); if (seq !== wiSeq) return;
      if (!r.ok || w.error) { out.innerHTML = '<div class="muted">' + esc(w.error || w.detail || 'What-if failed.') + '</div>'; return; }
      const K = [['Units', 'units', n0], ['Revenue', 'revenue', usdK], ['Net margin', 'net_margin', usdK], ['Landed cost', 'landed_cost', usdK],
                 ['High-risk products', 'high_risk', n0], ['Products to order now', 'order_now', n0], ['Units to order', 'order_qty', n0], ['Safety stock', 'safety_stock', n0]];
      const d = (k, f) => { const x = w.delta[k]; return !Math.round(x) ? '<em class="wd">no change</em>' : '<em class="wd ' + (x > 0 ? 'up' : 'dn') + '">' + (x > 0 ? '+' : '−') + f(Math.abs(x)) + '</em>'; };
      out.innerHTML = '<div class="wikpis">' + K.map(([l, k, f]) => '<div><small>' + l + '</small><b>' + f(w.scenario[k]) + '</b>' + d(k, f) + '<span>plan ' + f(w.baseline[k]) + '</span></div>').join('') + '</div>'
        + (w.changed.length ? '<table class="perf wichg"><thead><tr><th>Product</th><th>What changes</th><th>Risk</th><th>Decision</th></tr></thead><tbody>'
          + w.changed.map(c => '<tr><td><b>' + esc(c.product) + '</b><small>' + esc(c.sku) + '</small></td><td>' + c.changes.map(esc).join(' · ') + '</td><td>' + esc(c.risk || '–') + '</td><td>'
            + (c.order_now ? 'order ' + n0(c.order_qty) : 'no order') + '</td></tr>').join('') + '</tbody></table>'
          : '<p class="muted">' + (Object.values(w.delta).every(x => !Math.round(x)) ? 'These are the plan\'s own settings: the numbers match the stored plan.' : 'No product changes its decision.') + '</p>')
        + '<p class="fmnote">Computed in ' + w.seconds + ' s · nothing saved</p>';
    } catch (e) { if (seq === wiSeq) out.innerHTML = '<div class="muted">What-if failed.</div>'; console.error(e); }
    finally { if (seq === wiSeq) out.classList.remove('busy'); }
  }
  Object.values(WI).forEach(([i]) => el(i).addEventListener('input', wiQueue));
  el('wireset').addEventListener('click', () => { wiDefaults(); wiRun(); });

  async function load(runId) {
    if (typeof Chart === 'undefined') { el('dashstate').textContent = 'Charts could not load (no internet access to the chart library).'; return; }
    const key = runId || 'latest';
    if (loadedFor === key) return;
    el('dashstate').textContent = 'Loading…'; el('dashstate').hidden = false; el('dashbody').hidden = true;
    try {
      const r = await fetch('api/dashboard?run_id=' + encodeURIComponent(runId || '') + TOKEN);
      const d = await r.json();
      if (!r.ok || d.error) { el('dashstate').textContent = d.error === 'No plan yet.' ? 'No plan yet. Run a consolidation (or try the demo data) on the Plan page.' : (d.error || 'Could not load the dashboard.'); return; }
      if (!d.facts || !d.facts.rows.length) { el('dashstate').textContent = 'This run has no row-level data to chart. Run the analysis again on the Plan page.'; return; }
      Chart.defaults.font.family = getComputedStyle(document.body).fontFamily;
      D = d; F = {region: '', sku: ''};
      el('dashstate').hidden = true; el('dashbody').hidden = false;
      fillFilters(); render(); wiDefaults(); wiRun(); loadedFor = key;
    } catch (e) { el('dashstate').textContent = 'Could not load the dashboard.'; console.error(e); }
  }

  el('fRegion').addEventListener('change', e => { F.region = e.target.value; render(); });
  el('fProduct').addEventListener('change', e => { F.sku = e.target.value; render(); });
  el('fReset').addEventListener('click', () => { F = {region: '', sku: ''}; el('fRegion').value = ''; el('fProduct').value = ''; render(); });
  el('dashprint').addEventListener('click', () => window.print());
  document.addEventListener('click', e => {
    const th = e.target.closest('#t_perf th[data-k]');
    if (th && D) { const k = th.dataset.k; sortDir = sortKey === k ? -sortDir : (k === 'product' || k === 'risk' || k === 'cover' ? 1 : -1); sortKey = k; renderPerf(aggregate()); return; }
    const b = e.target.closest('.tile .dtoggle'); if (!b) return;
    const on = b.closest('.tile').classList.toggle('showtable'); b.textContent = on ? 'Chart' : 'Table';
  });
  document.addEventListener('mouseover', e => {           // legend row -> highlight its slice
    const li = e.target.closest('#mixlegend li'); const c = charts.ch_mix; if (!li || !c) return;
    const a = [{datasetIndex: 0, index: +li.dataset.i}]; c.setActiveElements(a); c.tooltip.setActiveElements(a, {x: 0, y: 0}); c.update();
  });
  window.SupplyDashboard = {load, reset: () => { loadedFor = null; }};
})();
