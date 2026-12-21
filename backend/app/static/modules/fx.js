/* 跨境金融 页面：汇率管理(SVG曲线) · 市场费用 · 运费模板 · 利润试算器(瀑布) · 备货计划 */

const FX_ST = {
  SUGGESTED: ["PENDING", "待确认"], CONFIRMED: ["SHIPPED", "备货中(在途)"],
  RECEIVED: ["DELIVERED", "已入海外仓"], CANCELLED: ["CANCELLED", "已取消"],
};
const fxBadge = (s) => {
  const [cls, txt] = FX_ST[s] || [s, s];
  return `<span class="badge b-${cls}">${txt}</span>`;
};
const FX_COLORS = { commission: "#C81E2B", payment: "#92580A", fulfill: "#8E4EC6",
  freight: "#0B5FA5", buffer: "#44546E", cost: "#C46A4A", net: "#027A63" };

const fxN = (v, d = 2) => Number(v ?? 0).toFixed(d);
const fxVal = (id) => (document.querySelector(id) ? document.querySelector(id).value : "");

async function fxAct(path, body) {
  const r = await api(path, { method: "POST", body });
  if (r && r.ok === false) alert(r.msg || "操作失败");
  else route();
  return r;
}

/* 汇率曲线：min/max 归一化（汇率波幅小，svgLine 的 0 基线不适用） */
function fxCurve(points, w = 560, h = 150) {
  if (!points || points.length < 2) return '<div class="muted" style="padding:14px">行情不足，等待汇率 JOB 累积数据…</div>';
  const vals = points.map(p => p.rate);
  const max = Math.max(...vals), min = Math.min(...vals), span = (max - min) || max * 0.001 || 1;
  const step = w / (points.length - 1);
  const y = (v) => (h - 22 - ((v - min) / span) * (h - 44)).toFixed(1);
  const pts = points.map((p, i) => `${(i * step).toFixed(1)},${y(p.rate)}`).join(" ");
  const last = points[points.length - 1];
  return `<svg viewBox="0 0 ${w} ${h}" style="width:100%">
    <polyline points="0,${y(max)} ${w},${y(max)}" stroke="#E1E9F8" stroke-width="1" stroke-dasharray="4 4"/>
    <polyline points="0,${y(min)} ${w},${y(min)}" stroke="#E1E9F8" stroke-width="1" stroke-dasharray="4 4"/>
    <polyline points="${pts}" fill="none" stroke="#027A63" stroke-width="2.5"/>
    <circle cx="${w}" cy="${y(last.rate)}" r="3.5" fill="#0B5FA5"/>
    <text x="2" y="12" font-size="16" fill="#44546E">高 ${max}</text>
    <text x="2" y="${h - 6}" font-size="16" fill="#44546E">低 ${min}</text>
    <text x="${w - 4}" y="12" font-size="15" text-anchor="end" fill="#0B5FA5">最新 ${last.rate}（${esc(last.time)}）</text>
  </svg>`;
}

/* ---------------- Tab 1：汇率管理 ---------------- */
async function fxTabRates() {
  const pair = state.fx_pair || "USD/CNY";
  const [rt, his, ofx, sm] = await Promise.all([
    api("/fx/rates"), api(`/fx/rates/history?pair=${encodeURIComponent(pair)}&n=80`),
    api("/fx/orders"), api("/fx/rates/summary")]);

  const cards = `<div class="cards">${rt.rows.map(r => `
    <div class="card"><div class="v">${r.rate}</div>
      <div class="t">${esc(r.pair)} · ${esc(r.source)}
        <span style="color:${r.change_pct >= 0 ? "#027A63" : "#C81E2B"}">${r.change_pct >= 0 ? "▲" : "▼"}${Math.abs(r.change_pct)}%</span>
        <div class="muted">${esc(r.time)} <button class="btn sm ghost" onclick="fx_setRate('${esc(r.pair)}',${r.rate})">改</button></div>
      </div></div>`).join("")}</div>`;

  const curve = `<div class="panel">
    <div class="row"><h3>汇率历史曲线</h3>
      ${rt.rows.map(r => `<button class="btn sm ${r.pair === pair ? "" : "ghost"}" onclick="fx_pair('${esc(r.pair)}')">${esc(r.pair)}</button>`).join(" ")}
      <span class="spacer"></span>
      <span class="pill">来源：内置基准 + JOB 模拟波动 · 真实源(央行/欧央行/OXR)接口已预留 TODO</span></div>
    ${fxCurve(his.rows)}
    <div class="muted" style="margin-top:6px">最近 ${his.rows.length} 笔行情 · 手动修正会作为一笔新行情入库，曲线保留完整历史</div>
  </div>`;

  const summary = `<div class="panel">
    <div class="row"><h3>波动摘要 / 汇率预警</h3><span class="spacer"></span>
      <button class="btn sm ghost" onclick="fx_importRates()">批量导入行情</button></div>
    <table><tr><th>货币对</th><th>7日均</th><th>30日均</th><th>30日区间</th><th>波动率</th><th>预警区间</th><th>操作</th></tr>
    ${sm.rows.map(s => `<tr><td><b>${esc(s.pair)}</b></td>
      <td>${s.avg7 ?? "-"}</td><td>${s.avg30}</td>
      <td class="muted">${s.lo30} ~ ${s.hi30}</td>
      <td><span class="pill" style="${s.vol_pct > 1 ? "color:#C81E2B" : ""}">${s.vol_pct}%</span></td>
      <td>${s.alert ? `[${s.alert.low}, ${s.alert.high}] 破位写哨兵告警` : '<span class="muted">未设置</span>'}</td>
      <td><button class="btn sm ghost" onclick="fx_rateAlert('${esc(s.pair)}',${s.alert ? s.alert.low : ""},${s.alert ? s.alert.high : ""})">${s.alert ? "改预警" : "设预警"}</button>
        ${s.alert ? `<button class="btn sm red" onclick="fx_rateAlertDel('${esc(s.pair)}')">删</button>` : ""}</td></tr>`).join("")}</table>
    <div class="muted" style="margin-top:6px">波动率 = 30 天行情标准差 ÷ 均值；跌破下限提示锁汇/调价，突破上限提示集中结汇。</div></div>`;

  const orders = `<div class="panel">
    <div class="row"><h3>跨境订单 CNY 折算</h3>
      <span class="pill">累计 ${ofx.total.n} 单 · 折算 GMV ¥${ofx.total.gmv} · 利润 ¥${ofx.total.profit}</span>
      <span class="spacer"></span>
      <button class="btn sm mint" onclick="fx_runOrders()">立即折算</button></div>
    <div class="summary" style="margin-bottom:10px">📌 ${esc(ofx.note)}</div>
    <div class="row" style="margin-bottom:8px">${ofx.shops.map(s =>
      `<span class="pill">${esc(s.name)}（${esc(s.code)}）结算币种 <b>${esc(s.currency)}</b></span>`).join("")}
      ${ofx.shops.length ? "" : '<span class="muted">暂无跨境店铺：在 shops.config_json 配置 "currency":"USD" 即纳入折算</span>'}</div>
    <table><tr><th>订单</th><th>店铺</th><th>币种</th><th>订单时点汇率</th><th>折算GMV(CNY)</th><th>折算费用(CNY)</th><th>利润(CNY口径)</th><th>折算时间</th></tr>
    ${ofx.rows.map(o => `<tr><td class="muted">${esc(o.platform_no)}</td><td>${esc(o.shop_name)}</td>
      <td>${esc(o.currency)}</td><td>${o.rate}</td><td>¥${fxN(o.amount_cny)}</td><td class="muted">¥${fxN(o.fee_cny)}</td>
      <td style="color:${o.profit_cny < 0 ? "#C81E2B" : "#027A63"}"><b>¥${fxN(o.profit_cny)}</b></td>
      <td class="muted">${esc(o.created)}</td></tr>`).join("")}</table>
    ${ofx.rows.length ? "" : '<div class="muted" style="padding:14px">暂无折算记录：等待跨境店铺订单完成财务核算后，JOB 每 30 秒自动折算。</div>'}</div>`;

  return cards + curve + summary + orders;
}

/* ---------------- Tab 2：市场费用 ---------------- */
async function fxTabFees() {
  const d = await api("/fx/fees");
  const rows = d.rows.map(f => `<tr>
    <td><span class="pill">${esc(f.platform)}</span><div><b>${esc(f.market)}</b></div></td>
    <td><input id="fx-fee-name-${f.id}" value="${esc(f.name)}" style="width:120px"></td>
    <td><input id="fx-fee-cur-${f.id}" value="${esc(f.currency)}" style="width:52px"></td>
    <td><input id="fx-fee-comm-${f.id}" type="number" step="0.1" value="${f.commission_pct}" style="width:70px"> %</td>
    <td><input id="fx-fee-pay-${f.id}" type="number" step="0.1" value="${f.payment_pct}" style="width:70px"> %</td>
    <td><input id="fx-fee-fix-${f.id}" type="number" step="0.01" value="${f.fulfill_fixed}" style="width:76px"> /单</td>
    <td><input id="fx-fee-kg-${f.id}" type="number" step="0.01" value="${f.fulfill_per_kg}" style="width:70px"> /kg</td>
    <td class="muted">${esc(f.note || "")}<div>${esc(f.updated)}</div></td>
    <td><button class="btn sm mint" onclick="fx_saveFee(${f.id})">保存</button>
        <button class="btn sm red" onclick="fx_delFee(${f.id},'${esc(f.market)}')">删</button></td></tr>`).join("");

  return `<div class="panel">
    <div class="row"><h3>平台 × 市场站点 费用配置</h3>
      <span class="pill">预置为行业参考值，客户可改 · 履约费(FBO/FBA)按站点当地货币计</span></div>
    <table><tr><th>平台 / 站点</th><th>名称</th><th>币种</th><th>佣金</th><th>支付处理费</th><th>履约费固定</th><th>履约费每kg</th><th>备注 / 更新</th><th>操作</th></tr>
    ${rows}</table></div>
    <div class="panel"><h3>＋ 新增市场站点</h3>
    <div class="row" style="flex-wrap:wrap;gap:8px">
      <input id="fx-nf-platform" placeholder="平台 如 ozon" style="width:110px">
      <input id="fx-nf-market" placeholder="站点编码 如 ozon-kz" style="width:130px">
      <input id="fx-nf-name" placeholder="名称" style="width:140px">
      <input id="fx-nf-cur" placeholder="币种 USD/EUR/RUB" style="width:120px">
      <input id="fx-nf-comm" type="number" step="0.1" placeholder="佣金%" style="width:80px">
      <input id="fx-nf-pay" type="number" step="0.1" placeholder="支付%" style="width:80px">
      <input id="fx-nf-fix" type="number" step="0.01" placeholder="履约固定" style="width:90px">
      <input id="fx-nf-kg" type="number" step="0.01" placeholder="履约/kg" style="width:80px">
      <button class="btn mint" onclick="fx_newFee()">新增</button></div>
    <div class="muted" style="margin-top:6px">佣金/支付费按外币回款额的百分比计；履约费 = 固定/单 + 每kg×计费重，试算时按当日汇率折 CNY。</div></div>`;
}

/* ---------------- Tab 3：运费模板 ---------------- */
async function fxTabFreight() {
  const d = await api("/fx/freight");
  const qres = state.fx_quote;
  const rows = d.rows.map(t => `<tr>
    <td><b>${esc(t.name)}</b>${t.enabled ? "" : ' <span class="badge b-CANCELLED">停用</span>'}
      <div class="muted">创建 ${esc(t.created)}</div></td>
    <td><input id="fx-ft-fg-${t.id}" type="number" value="${t.first_weight_g}" style="width:70px"> g</td>
    <td>¥<input id="fx-ft-fp-${t.id}" type="number" step="0.1" value="${t.first_price}" style="width:66px"></td>
    <td><input id="fx-ft-cg-${t.id}" type="number" value="${t.cont_unit_g}" style="width:64px"> g</td>
    <td>¥<input id="fx-ft-cp-${t.id}" type="number" step="0.1" value="${t.cont_price}" style="width:66px"></td>
    <td><input id="fx-ft-vr-${t.id}" type="number" value="${t.vol_ratio}" style="width:70px"></td>
    <td><input id="fx-ft-lt-${t.id}" type="number" value="${t.leadtime_days}" style="width:52px"> 天</td>
    <td><input id="fx-ft-mk-${t.id}" value="${esc(t.markets)}" style="width:190px"></td>
    <td><button class="btn sm mint" onclick="fx_saveTpl(${t.id})">保存</button>
        <button class="btn sm ghost" onclick="fx_toggleTpl(${t.id},${t.enabled ? 0 : 1})">${t.enabled ? "停用" : "启用"}</button>
        <button class="btn sm red" onclick="fx_delTpl(${t.id},'${esc(t.name)}')">删</button></td></tr>`).join("");

  return `<div class="panel">
    <div class="row"><h3>头程 / 国际专线运费模板</h3>
      <span class="pill">计费重 = max(实重, 长×宽×高×1000÷抛比) · 首重不足按首重收，续重向上取整</span></div>
    <table><tr><th>专线名称</th><th>首重</th><th>首重价</th><th>续重单位</th><th>续重价</th><th>抛比</th><th>时效</th><th>可达市场(逗号分隔)</th><th>操作</th></tr>
    ${rows}</table></div>
    <div class="grid2">
    <div class="panel"><h3>＋ 新增专线</h3>
      <div class="row" style="flex-wrap:wrap;gap:8px">
        <input id="fx-nt-name" placeholder="专线名称" style="width:150px">
        <input id="fx-nt-fg" type="number" placeholder="首重g" style="width:76px">
        <input id="fx-nt-fp" type="number" step="0.1" placeholder="首重价¥" style="width:80px">
        <input id="fx-nt-cg" type="number" placeholder="续重单位g" style="width:88px">
        <input id="fx-nt-cp" type="number" step="0.1" placeholder="续重价¥" style="width:80px">
        <input id="fx-nt-vr" type="number" placeholder="抛比 8000" style="width:84px">
        <input id="fx-nt-lt" type="number" placeholder="时效天" style="width:70px">
        <input id="fx-nt-mk" placeholder="可达市场 amazon-us,tt-us" style="width:200px">
        <button class="btn mint" onclick="fx_newTpl()">新增</button></div></div>
    <div class="panel"><h3>🧮 单票试算（抛比取大验证）</h3>
      <div class="row" style="flex-wrap:wrap;gap:8px">
        <select id="fx-q-tpl">${d.rows.filter(t => t.enabled).map(t => `<option value="${t.id}">${esc(t.name)}</option>`).join("")}</select>
        <input id="fx-q-w" type="number" placeholder="实重 g" style="width:90px" value="${state.fx_qw || 500}">
        <input id="fx-q-l" type="number" placeholder="长cm" style="width:70px">
        <input id="fx-q-wd" type="number" placeholder="宽cm" style="width:70px">
        <input id="fx-q-h" type="number" placeholder="高cm" style="width:70px">
        <button class="btn mint" onclick="fx_quote()">试算</button></div>
      ${qres ? `<div class="summary" style="margin-top:10px">「${esc(qres.template)}」运费 <b>¥${fxN(qres.fee)}</b> ·
        计费重 ${qres.chargeable_g}g（体积重 ${qres.vol_weight_g}g，按<b>${esc(qres.used)}</b>计）· 时效约 ${qres.leadtime_days} 天</div>` : ""}
    </div></div>`;
}

/* ---------------- Tab 4：利润试算器 ---------------- */
function fxWaterfall(r, compact = false) {
  const bar = (label, amount, color, bold) => {
    const pct = Math.max(Math.min(amount / r.revenue_cny * 100, 100), 0);
    return `<div class="row" style="gap:8px;margin-bottom:${compact ? 3 : 5}px">
      <span class="muted" style="width:${compact ? 138 : 190}px;font-size:15px">${label}</span>
      <div style="flex:1;background:#EDF1FB;border-radius:5px;height:${compact ? 12 : 16}px;overflow:hidden">
        <div style="width:${pct.toFixed(1)}%;height:100%;background:${color}"></div></div>
      <span style="width:86px;text-align:right;font-size:15px;${bold ? "font-weight:700" : ""};color:${bold ? (amount < 0 ? "#C81E2B" : "#027A63") : "#0B5FA5"}">¥${fxN(amount)}</span></div>`;
  };
  let html = bar(`回款 ${r.price_foreign} ${r.currency} × ${r.rate}`, r.revenue_cny, "#0B5FA5", false);
  for (const s of r.steps) html += bar("− " + esc(s.label), s.amount, FX_COLORS[s.key] || "#44546E", false);
  html += bar("= 净利润 (CNY)", r.net_cny, FX_COLORS.net, true);
  html += `<div class="row" style="margin-top:6px">
    <span class="pill">利润率 <b style="color:${r.net_cny < 0 ? "#C81E2B" : "#027A63"}">${r.margin_pct}%</b></span>
    <span class="pill">头程 ${esc(r.template)} · 计费重 ${r.chargeable_g}g</span>
    ${r.vol_weight_g > 0 ? `<span class="pill">体积重 ${r.vol_weight_g}g${r.vol_weight_g >= r.chargeable_g ? " · 抛货!" : ""}</span>` : ""}
    <span class="pill">时效 ${r.leadtime_days} 天</span></div>`;
  return html;
}

async function fxTabCalc() {
  const [st, ft, hist] = await Promise.all([api("/fx/stats"), api("/fx/freight"), api("/fx/calc/history")]);
  const f = state.fx_form || {};
  const res = state.fx_result, cmp = state.fx_compare;
  const mkOpt = st.markets_list.map(m =>
    `<option value="${esc(m.market)}" ${f.market === m.market ? "selected" : ""}>${esc(m.name)}（${esc(m.currency)}）</option>`).join("");

  const form = `<div class="panel"><h3>🎯 跨境利润试算器（1688 成本 → 海外净利 CNY）</h3>
    <div class="row" style="flex-wrap:wrap;gap:8px">
      <select id="fx-c-sku" onchange="fx_fillSku(this.value)"><option value="">从现有 SKU 载入…</option>
        ${st.products.map(p => `<option value="${p.cost}|${Math.round(p.weight * 1000)}">${esc(p.sku)} ${esc(p.name)}</option>`).join("")}</select>
      <span class="muted">1688成本¥</span><input id="fx-c-cost" type="number" step="0.01" style="width:86px" value="${f.cost_cny ?? 18}">
      <span class="muted">重量g</span><input id="fx-c-w" type="number" style="width:80px" value="${f.weight_g ?? 500}">
      <span class="muted">尺寸cm</span>
      <input id="fx-c-l" type="number" style="width:58px" placeholder="长" value="${f.l ?? 20}">
      <input id="fx-c-wd" type="number" style="width:58px" placeholder="宽" value="${f.w ?? 15}">
      <input id="fx-c-h" type="number" style="width:58px" placeholder="高" value="${f.h ?? 10}">
      <span class="muted">目标市场</span><select id="fx-c-market">${mkOpt}</select>
      <span class="muted">预期售价(外币)</span><input id="fx-c-price" type="number" step="0.01" style="width:90px" value="${f.price_foreign ?? 19.99}">
      <span class="muted">汇损%</span><input id="fx-c-buf" type="number" step="0.1" style="width:64px" value="${f.buffer_pct ?? st.config.buffer_pct}">
      <span class="muted">头程</span><select id="fx-c-tpl"><option value="">自动匹配专线</option>
        ${ft.rows.filter(t => t.enabled).map(t => `<option value="${t.id}" ${f.template_id == t.id ? "selected" : ""}>${esc(t.name)}</option>`).join("")}</select>
    </div>
    <div class="row" style="margin-top:10px">
      <button class="btn mint" onclick="fx_calc()">💱 试算利润瀑布</button>
      <button class="btn" onclick="fx_compareRun()">⚖ 多平台并排对比</button>
      <button class="btn ghost" onclick="fx_targetPrice()">🎯 目标利润率反推定价</button>
      <span class="muted">对比站点：</span>
      ${st.markets_list.map((m, i) => `<label style="font-size:15px"><input type="checkbox" class="fx-cmp-mk" value="${esc(m.market)}"
        ${(f.cmp_markets ? f.cmp_markets.includes(m.market) : i < 3) ? "checked" : ""}> ${esc(m.market)}</label>`).join(" ")}
      ${res || cmp ? `<span class="spacer"></span><button class="btn ghost" onclick="fx_saveCalc()">💾 保存为选品记录</button>` : ""}
    </div></div>`;

  let out = "";
  const tp = state.fx_target;
  if (tp) out += `<div class="summary">🎯 目标利润率 ${tp.target_margin_pct}% → 「${esc(tp.template)}」建议定价
    <b>${tp.price_foreign} ${esc(tp.currency)}</b>（汇率 ${tp.rate} · 回款 ¥${fxN(tp.revenue_cny)} ·
    净利 ¥${fxN(tp.net_cny)} · 实际利润率 ${tp.achieved_margin_pct}%，已向上取整到分保证达标）</div>`;
  if (res) out += `<div class="panel"><h3>利润瀑布 · ${esc(res.market_name)}</h3>${fxWaterfall(res)}</div>`;
  if (cmp) out += `<div class="panel">
    <div class="row"><h3>多平台对比（同一商品）</h3>
      <span class="pill">最优：<b style="color:#027A63">${esc(cmp.best_market)}</b></span></div>
    <div class="cards">${cmp.results.map(r => `
      <div class="card" style="min-width:300px;flex:1;text-align:left">
        <div class="row"><b>${esc(r.market_name)}</b><span class="pill">${esc(r.platform)}</span>
          ${r.market === cmp.best_market ? '<span class="badge b-DELIVERED">最优</span>' : ""}</div>
        <div style="margin-top:8px">${fxWaterfall(r, true)}</div></div>`).join("")}</div>
    ${cmp.errors && cmp.errors.length ? `<div class="muted">跳过：${cmp.errors.map(esc).join("；")}</div>` : ""}</div>`;

  const histRows = hist.rows.map(h => {
    const r = h.result.results ? h.result.results.find(v => v.market === h.result.best_market) : h.result;
    return `<tr><td><b>${esc(h.title)}</b><div class="muted">${esc(h.created)}</div></td>
      <td>${esc(h.market || (h.result.best_market ? "对比·最优 " + h.result.best_market : ""))}</td>
      <td class="muted">成本¥${h.input.cost_cny ?? "-"} / ${h.input.weight_g ?? "-"}g / 售价 ${h.input.price_foreign ?? "-"}</td>
      <td style="color:${(r && r.net_cny < 0) ? "#C81E2B" : "#027A63"}"><b>¥${r ? fxN(r.net_cny) : "-"}</b> (${r ? r.margin_pct : "-"}%)</td>
      <td><button class="btn sm ghost" onclick="fx_loadCalc(${h.id})">载入</button>
          <button class="btn sm red" onclick="fx_delCalc(${h.id})">删</button></td></tr>`;
  }).join("");

  return form + out + `<div class="panel"><h3>📋 选品记录（已保存试算）</h3>
    <table><tr><th>标题 / 时间</th><th>市场</th><th>输入</th><th>净利 / 利润率</th><th>操作</th></tr>${histRows}</table>
    ${hist.rows.length ? "" : '<div class="muted" style="padding:14px">暂无记录：试算后点「保存为选品记录」沉淀选品决策。</div>'}</div>`;
}

/* ---------------- Tab 5：备货计划 ---------------- */
async function fxTabPlans() {
  const [st, pl, ov, ft] = await Promise.all([
    api("/fx/stats"), api("/fx/plans"), api("/fx/overseas"), api("/fx/freight")]);

  const board = `<div class="cards">
    <div class="card"><div class="v">${st.plans_suggested}</div><div class="t">待确认计划</div></div>
    <div class="card"><div class="v mint">${st.plans_confirmed}</div><div class="t">备货中（在途）</div></div>
    <div class="card"><div class="v">${st.overseas_units}</div><div class="t">海外仓现货（件）</div></div>
    <div class="card"><div class="v">${st.config.cover_days} 天</div><div class="t">默认备货覆盖</div></div></div>`;

  const gen = `<div class="panel"><h3>⚡ 生成备货建议</h3>
    <div class="row" style="flex-wrap:wrap;gap:8px">
      <select id="fx-p-market">${st.markets_list.map(m => `<option value="${esc(m.market)}">${esc(m.name)}</option>`).join("")}</select>
      <span class="muted">覆盖天数</span><input id="fx-p-cover" type="number" style="width:70px" value="${st.config.cover_days}">
      <span class="muted">头程</span><select id="fx-p-tpl"><option value="">自动匹配</option>
        ${ft.rows.filter(t => t.enabled).map(t => `<option value="${t.id}">${esc(t.name)}</option>`).join("")}</select>
      <button class="btn mint" onclick="fx_genPlan()">生成建议</button>
      <span class="pill">建议量 = ⌈近30天日均销速 × 覆盖天数⌉ − 海外仓现货 − 在途</span></div></div>`;

  const plans = `<div class="panel"><h3>备货计划看板</h3>
    <table><tr><th>计划号</th><th>市场</th><th>SKU数</th><th>总件数</th><th>装箱总重</th><th>预估头程</th><th>专线/时效</th><th>状态</th><th>创建</th><th>操作</th></tr>
    ${pl.rows.map(p => `<tr>
      <td><b>${esc(p.code)}</b></td><td>${esc(p.market)}</td><td>${p.n_sku}</td><td>${p.total_qty}</td>
      <td class="muted">${(p.total_weight_g / 1000).toFixed(1)} kg</td><td>¥${fxN(p.freight_est)}</td>
      <td class="muted">${esc(p.tpl_name || "-")} / ${p.leadtime_days ?? "-"}天</td>
      <td>${fxBadge(p.status)}</td><td class="muted">${esc(p.created)}</td>
      <td><button class="btn sm ghost" onclick="fx_plan(${p.id})">明细</button>
        ${p.status === "SUGGESTED" ? `<button class="btn sm mint" onclick="fx_confirmPlan(${p.id})">确认备货</button>
          <button class="btn sm red" onclick="fx_cancelPlan(${p.id})">取消</button>` : ""}
        ${p.status === "CONFIRMED" ? `<button class="btn sm" onclick="fx_receivePlan(${p.id})">海外仓收货</button>` : ""}</td>
    </tr>`).join("")}</table>
    ${pl.rows.length ? "" : '<div class="muted" style="padding:14px">暂无计划：点上方「生成建议」按销速自动测算备货缺口。</div>'}</div>`;

  let detail = "";
  if (state.fx_plan) {
    try {
      const d = await api(`/fx/plans/${state.fx_plan}`);
      detail = `<div class="panel"><div class="row"><h3>计划 ${esc(d.plan.code)} 明细 · ${esc(d.plan.market)}</h3>
        <span class="pill">${esc(d.plan.tpl_name || "")} · 覆盖 ${d.plan.cover_days} 天</span>
        <span class="spacer"></span>
        <button class="btn sm ghost" onclick="fx_manifest(${d.plan.id})">装箱交接单</button>
        <button class="btn sm ghost" onclick="fx_plan(0)">收起</button></div>
        <table><tr><th>SKU</th><th>商品</th><th>建议数量</th><th>装箱重量</th><th>预估头程</th></tr>
        ${d.items.map(i => `<tr><td>${esc(i.sku)}</td><td>${esc(i.pname)}</td><td><b>${i.qty}</b></td>
          <td class="muted">${(i.weight_g / 1000).toFixed(1)} kg</td><td>¥${fxN(i.freight_est)}</td></tr>`).join("")}</table></div>`;
    } catch (e) { state.fx_plan = 0; }
  }

  const mkFilter = state.fx_ov_market || "";
  const ovRows = mkFilter ? ov.rows.filter(v => v.market === mkFilter) : ov.rows;
  const ovMarkets = [...new Set(ov.rows.map(v => v.market))];
  const stock = `<div class="panel">
    <div class="row"><h3>海外仓现货（手工维护）</h3>
      <button class="btn sm ${mkFilter ? "ghost" : ""}" onclick="fx_ovMarket('')">全部</button>
      ${ovMarkets.map(m => `<button class="btn sm ${mkFilter === m ? "" : "ghost"}" onclick="fx_ovMarket('${esc(m)}')">${esc(m)}</button>`).join(" ")}
      <span class="pill">${mkFilter || "全市场"} 合计 ${ovRows.reduce((s, v) => s + v.qty, 0)} 件 / ${ovRows.length} SKU</span>
      <span class="spacer"></span>
      <button class="btn sm ghost" onclick="fx_setStock()">＋ 维护库存</button></div>
    <table><tr><th>市场</th><th>SKU</th><th>商品</th><th>现货数量</th><th>更新</th><th>操作</th></tr>
    ${ovRows.map(v => `<tr><td>${esc(v.market)}</td><td>${esc(v.sku)}</td><td class="muted">${esc(v.pname)}</td>
      <td><b>${v.qty}</b></td><td class="muted">${esc(v.updated)}</td>
      <td><button class="btn sm ghost" onclick="fx_setStock('${esc(v.market)}','${esc(v.sku)}',${v.qty})">改</button></td></tr>`).join("")}</table>
    ${ovRows.length ? "" : '<div class="muted" style="padding:14px">暂无记录：备货计划确认收货后自动回补，也可手工录入盘点结果。</div>'}</div>`;

  return board + gen + plans + detail + stock;
}

/* ---------------- 页面注册 ---------------- */
registerPage("fx", "跨境金融", "💱", async () => {
  const tab = state.fx_tab || "rates";
  const tabs = [["rates", "💱 汇率管理"], ["fees", "🏪 市场费用"], ["freight", "🚚 运费模板"],
    ["calc", "🎯 利润试算器"], ["plans", "📦 备货计划"]];
  const body = await ({ rates: fxTabRates, fees: fxTabFees, freight: fxTabFreight,
    calc: fxTabCalc, plans: fxTabPlans }[tab] || fxTabRates)();
  return `<div class="topbar"><div><h1>跨境金融引擎</h1>
      <div class="sub">多币种汇率 · 平台费用 · 头程计费 · 利润试算 · FBO/FBA 备货 —— 1688 成本到海外净利一条线</div></div></div>
    <div class="tabs">${tabs.map(([k, v]) => `<button class="${tab === k ? "on" : ""}" onclick="fx_tab('${k}')">${v}</button>`).join("")}</div>
    ${body}`;
}, { order: 24, noRefresh: true });

/* ---------------- 动作 ---------------- */
window.fx_tab = (t) => { state.fx_tab = t; route(); };
window.fx_pair = (p) => { state.fx_pair = p; route(); };
window.fx_plan = (id) => { state.fx_plan = id; route(); };
window.fx_ovMarket = (m) => { state.fx_ov_market = m; route(); };

window.fx_setRate = async (pair, cur) => {
  const v = prompt(`手动修正 ${pair} 汇率（当前 ${cur}）`, cur);
  if (v) await fxAct("/fx/rates/set", { pair, rate: +v });
};
window.fx_runOrders = async () => {
  const r = await api("/fx/orders/run", { method: "POST" });
  alert(`本次折算 ${r.converted} 单（幂等：已折算订单不会重复处理）`);
  route();
};

window.fx_saveFee = (id) => fxAct(`/fx/fees/${id}`, {
  name: fxVal(`#fx-fee-name-${id}`), currency: fxVal(`#fx-fee-cur-${id}`),
  commission_pct: +fxVal(`#fx-fee-comm-${id}`), payment_pct: +fxVal(`#fx-fee-pay-${id}`),
  fulfill_fixed: +fxVal(`#fx-fee-fix-${id}`), fulfill_per_kg: +fxVal(`#fx-fee-kg-${id}`) });
window.fx_delFee = (id, mk) => { if (confirm(`删除市场 ${mk} 的费用配置？`)) fxAct(`/fx/fees/${id}/delete`); };
window.fx_newFee = () => fxAct("/fx/fees", {
  platform: fxVal("#fx-nf-platform"), market: fxVal("#fx-nf-market"), name: fxVal("#fx-nf-name"),
  currency: fxVal("#fx-nf-cur") || "USD", commission_pct: +fxVal("#fx-nf-comm") || 0,
  payment_pct: +fxVal("#fx-nf-pay") || 0, fulfill_fixed: +fxVal("#fx-nf-fix") || 0,
  fulfill_per_kg: +fxVal("#fx-nf-kg") || 0 });

window.fx_saveTpl = (id) => fxAct(`/fx/freight/${id}`, {
  first_weight_g: +fxVal(`#fx-ft-fg-${id}`), first_price: +fxVal(`#fx-ft-fp-${id}`),
  cont_unit_g: +fxVal(`#fx-ft-cg-${id}`), cont_price: +fxVal(`#fx-ft-cp-${id}`),
  vol_ratio: +fxVal(`#fx-ft-vr-${id}`), leadtime_days: +fxVal(`#fx-ft-lt-${id}`),
  markets: fxVal(`#fx-ft-mk-${id}`) });
window.fx_toggleTpl = (id, en) => fxAct(`/fx/freight/${id}`, { enabled: !!en });
window.fx_delTpl = (id, name) => { if (confirm(`删除专线「${name}」？`)) fxAct(`/fx/freight/${id}/delete`); };
window.fx_newTpl = () => fxAct("/fx/freight", {
  name: fxVal("#fx-nt-name"), first_weight_g: +fxVal("#fx-nt-fg"), first_price: +fxVal("#fx-nt-fp"),
  cont_unit_g: +fxVal("#fx-nt-cg") || 100, cont_price: +fxVal("#fx-nt-cp"),
  vol_ratio: +fxVal("#fx-nt-vr") || 8000, leadtime_days: +fxVal("#fx-nt-lt") || 15,
  markets: fxVal("#fx-nt-mk") });
window.fx_quote = async () => {
  state.fx_qw = fxVal("#fx-q-w");
  const r = await api("/fx/freight/quote", { method: "POST", body: {
    template_id: +fxVal("#fx-q-tpl"), weight_g: +fxVal("#fx-q-w"),
    l: fxVal("#fx-q-l"), w: fxVal("#fx-q-wd"), h: fxVal("#fx-q-h") } });
  if (r.ok === false) return alert(r.msg);
  state.fx_quote = r;
  route();
};

function fxReadCalcForm() {
  state.fx_form = {
    cost_cny: fxVal("#fx-c-cost"), weight_g: fxVal("#fx-c-w"),
    l: fxVal("#fx-c-l"), w: fxVal("#fx-c-wd"), h: fxVal("#fx-c-h"),
    market: fxVal("#fx-c-market"), price_foreign: fxVal("#fx-c-price"),
    buffer_pct: fxVal("#fx-c-buf"), template_id: fxVal("#fx-c-tpl"),
    cmp_markets: Array.from(document.querySelectorAll(".fx-cmp-mk:checked")).map(c => c.value),
  };
  return state.fx_form;
}
window.fx_calc = async () => {
  const f = fxReadCalcForm();
  const r = await api("/fx/calc", { method: "POST", body: f });
  if (r.ok === false) return alert(r.msg);
  state.fx_result = r.result; state.fx_compare = null; state.fx_target = null;
  route();
};
window.fx_fillSku = (v) => {
  if (!v) return;
  const [cost, weight] = v.split("|");
  document.querySelector("#fx-c-cost").value = cost;
  document.querySelector("#fx-c-w").value = weight;
};
window.fx_targetPrice = async () => {
  const f = fxReadCalcForm();
  const margin = prompt("目标利润率 %（按当前 成本/重量/市场/头程 反推最低售价）", "15");
  if (margin === null) return;
  const r = await api("/fx/calc/target_price", { method: "POST",
    body: { ...f, target_margin_pct: +margin } });
  if (r.ok === false) return alert(r.msg);
  state.fx_target = r; state.fx_result = r.result; state.fx_compare = null;
  state.fx_form = { ...f, price_foreign: r.price_foreign };
  route();
};
window.fx_importRates = async () => {
  const raw = prompt('粘贴行情 JSON 数组，如 [{"pair":"USD/CNY","rate":7.01,"ts":1780000000}]（ts 可省略）');
  if (!raw) return;
  let rows;
  try { rows = JSON.parse(raw); } catch (e) { return alert("JSON 解析失败"); }
  const r = await api("/fx/rates/import", { method: "POST", body: { rows } });
  if (r.ok === false) return alert(r.msg);
  alert(`导入 ${r.imported} 条，跳过 ${r.skipped} 条`);
  route();
};
window.fx_rateAlert = async (pair, low, high) => {
  const lo = prompt(`${pair} 预警下限（跌破写哨兵告警）`, low || "");
  if (lo === null) return;
  const hi = prompt(`${pair} 预警上限（突破写哨兵告警）`, high || "");
  if (hi === null) return;
  await fxAct("/fx/rates/alert", { pair, low: +lo, high: +hi });
};
window.fx_rateAlertDel = (pair) => fxAct("/fx/rates/alert", { pair, low: "", high: "" });
window.fx_manifest = async (id) => {
  const r = await api(`/fx/plans/${id}/manifest_text`);
  if (r.ok === false) return alert(r.msg);
  alert(r.text);
};
window.fx_compareRun = async () => {
  const f = fxReadCalcForm();
  const r = await api("/fx/calc/compare", { method: "POST", body: { ...f, markets: f.cmp_markets } });
  if (r.ok === false) return alert(r.msg);
  state.fx_compare = r; state.fx_result = null; state.fx_target = null;
  route();
};
window.fx_saveCalc = async () => {
  const title = prompt("选品记录标题", "候选品试算 " + new Date().toLocaleDateString());
  if (!title) return;
  const result = state.fx_compare || state.fx_result;
  await fxAct("/fx/calc/save", { title, market: state.fx_result ? state.fx_result.market : "",
    input: state.fx_form || {}, result });
};
window.fx_loadCalc = async (id) => {
  const d = await api("/fx/calc/history");
  const h = d.rows.find(r => r.id === id);
  if (!h) return;
  state.fx_form = h.input;
  if (h.result.results) { state.fx_compare = h.result; state.fx_result = null; }
  else { state.fx_result = h.result; state.fx_compare = null; }
  route();
};
window.fx_delCalc = (id) => fxAct(`/fx/calc/history/${id}/delete`);

window.fx_genPlan = async () => {
  const r = await api("/fx/plans/generate", { method: "POST", body: {
    market: fxVal("#fx-p-market"), cover_days: +fxVal("#fx-p-cover") || undefined,
    template_id: +fxVal("#fx-p-tpl") || undefined } });
  if (r.ok === false) return alert(r.msg);
  if (!r.created) alert(r.msg || "无备货缺口");
  else state.fx_plan = r.id;
  route();
};
window.fx_confirmPlan = (id) => fxAct(`/fx/plans/${id}/confirm`);
window.fx_receivePlan = (id) => { if (confirm("确认海外仓已收货？明细将回补现货库存")) fxAct(`/fx/plans/${id}/receive`); };
window.fx_cancelPlan = (id) => { if (confirm("取消该备货计划？")) fxAct(`/fx/plans/${id}/cancel`); };
window.fx_setStock = async (market, sku, qty) => {
  market = market || prompt("市场站点编码（如 amazon-us / ozon-ru）", "amazon-us");
  if (!market) return;
  sku = sku || prompt("SKU", "SKU-T001");
  if (!sku) return;
  const v = prompt(`「${market} / ${sku}」现货数量（覆盖式）`, qty ?? 0);
  if (v !== null) await fxAct("/fx/overseas/set", { market, sku, qty: +v });
};
