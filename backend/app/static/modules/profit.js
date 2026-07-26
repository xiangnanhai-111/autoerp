/* 利润真相引擎页面：总览(病毒时刻) / SKU 下钻 / 反推定价 / 数据导入 */
registerPage("profit", "利润真相", "💰", async () => {
  const tab = state.profit_tab || "overview";
  const tabs = [["overview", "🔍 利润真相"], ["sku", "📈 SKU 下钻"],
                ["reverse", "🎯 反推定价"], ["import", "📥 数据导入"]];
  const head = `<div class="topbar"><div><h1>利润真相引擎</h1>
      <div class="sub">8 项成本归集到单 SKU/单订单 · 每个数字都能点开看构成 · 可脱离订单流独立使用</div></div></div>
    <div class="tabs">${tabs.map(([k, v]) =>
      `<button class="${tab === k ? "on" : ""}" onclick="profit_setTab('${k}')">${v}</button>`).join("")}</div>`;
  const body = await ({ overview: profit_overview, sku: profit_sku,
                        reverse: profit_reverse, import: profit_import }[tab] || profit_overview)();
  return head + body;
}, { order: 6, noRefresh: true });

window.profit_setTab = (t) => { state.profit_tab = t; route(); };
const pMoney = (v) => `<b style="color:${v < 0 ? "#E5484D" : "#02C39A"}">¥${(+v).toFixed(2)}</b>`;

/* ---------------- 1. 总览 ---------------- */
async function profit_overview() {
  const days = state.profit_days || 30;
  const d = await api(`/profit/overview?days=${days}`);
  const hero = d.hero ? `<div class="panel" style="border-left:4px solid #E5484D">
      <h3 style="color:#E5484D">🚨 ${esc(d.hero.headline)}</h3>
      <p class="muted">${d.hero.units} 件 · 每件 -¥${d.hero.unit_loss.toFixed(2)} ·
        <a href="javascript:void(0)" onclick="profit_openSku('${esc(d.hero.sku)}')">点开看这笔亏损是怎么算出来的 →</a></p></div>`
    : `<div class="panel"><h3>✅ 近 ${days} 天没有整体亏损的 SKU</h3></div>`;
  const warn = d.warnings.length
    ? `<div class="panel" style="border-left:4px solid #B77800"><b>数据完整度提醒</b>
       <div class="muted">${d.warnings.map(esc).join("<br>")}</div></div>` : "";
  const bd = d.cost_breakdown;
  const cards = `<div class="cards">
    <div class="card"><div class="v">¥${d.total.revenue.toFixed(0)}</div><div class="t">回款（近${days}天 · ${d.total.orders} 行 ${d.total.units} 件）</div></div>
    <div class="card"><div class="v" style="color:${d.total.profit < 0 ? "#E5484D" : "#02C39A"}">¥${d.total.profit.toFixed(0)}</div><div class="t">真实净利 · 利润率 ${d.total.margin_pct}%</div></div>
    ${Object.entries(bd).map(([k, v]) => `<div class="card"><div class="v">¥${(+v).toFixed(0)}</div>
      <div class="t">${esc(d.cost_labels[k] || k)}</div></div>`).join("")}</div>`;
  const rows = d.skus.map((s) => `<tr style="cursor:pointer" onclick="profit_openSku('${esc(s.sku)}')">
      <td><code>${esc(s.sku)}</code></td><td>${esc(s.name)}</td><td>${s.units}</td>
      <td>¥${s.revenue.toFixed(2)}</td><td>${pMoney(s.profit)}</td><td>${pMoney(s.unit_profit)}</td>
      <td>${s.profit < 0 ? '<span class="badge b-HIGH">在亏钱</span>' : '<span class="badge b-MATCHED">盈利</span>'}</td></tr>`).join("");
  return `${hero}${warn}${cards}
    <div class="panel"><h3>SKU 利润排行（最亏的排最前 · 点击行下钻）
      <span style="float:right">${[7, 30, 90].map((n) =>
        `<button class="btn ${n === days ? "mint" : ""}" onclick="profit_days(${n})">${n}天</button>`).join(" ")}</span></h3>
    <table><tr><th>SKU</th><th>名称</th><th>销量</th><th>回款</th><th>净利</th><th>单件利润</th><th>结论</th></tr>
    ${rows || '<tr><td colspan="7" class="muted">暂无数据：先到「数据导入」上传账单+采购单+运费单</td></tr>'}</table></div>`;
}

window.profit_days = (n) => { state.profit_days = n; route(); };
window.profit_openSku = (sku) => { state.profit_sku = sku; state.profit_tab = "sku"; route(); };

/* ---------------- 2. SKU 下钻 ---------------- */
async function profit_sku() {
  const sku = state.profit_sku;
  if (!sku) return '<div class="panel"><p class="muted">从「利润真相」页点击一个 SKU 进入下钻。</p></div>';
  const days = state.profit_days || 30;
  const d = await api(`/profit/sku/${encodeURIComponent(sku)}?days=${days}`);
  const compRows = Object.entries(d.composition).sort((a, b) => b[1] - a[1]).map(([k, v]) =>
    `<tr><td>${esc(d.cost_labels[k] || k)}</td><td style="text-align:right">${k === "revenue" ? "+" : "−"} ¥${(+v).toFixed(2)}</td></tr>`).join("");
  const profitLine = svgLine(d.trend.map((t) => Math.max(t.profit, 0)));
  const bills = d.bills.map((b) => `<tr style="cursor:pointer" onclick="profit_explain(${b.id})">
      <td>${esc(b.settled_day)}</td><td><code>${esc(b.platform_no)}</code></td><td>${b.qty}</td>
      <td>¥${b.revenue.toFixed(2)}</td><td>${pMoney(b.profit)}</td><td>${pMoney(b.unit_profit)}</td></tr>`).join("");
  return `<div class="panel"><h3>📦 ${esc(sku)} · 近 ${days} 天成本构成</h3>
      <div class="grid2"><div><table><tr><th>项目</th><th style="text-align:right">金额</th></tr>${compRows}</table></div>
      <div><div class="muted">利润日趋势</div>${profitLine}</div></div></div>
    <div class="panel"><h3>账单行明细（点击行看「这笔钱怎么算出来的」）</h3>
      <table><tr><th>结算日</th><th>单号</th><th>件数</th><th>回款</th><th>净利</th><th>单件</th></tr>${bills}</table></div>
    <div id="profit-explain"></div>`;
}

window.profit_explain = async (id) => {
  const d = await api(`/profit/explain/${id}`);
  const rows = d.items.map((i) => `<tr><td>${esc(i.label)}</td>
      <td style="text-align:right">${i.cost_type === "revenue" ? "+" : "−"} ¥${i.amount_cny.toFixed(2)}</td>
      <td class="muted">${esc(i.basis)}</td></tr>`).join("");
  document.querySelector("#profit-explain").innerHTML = `<div class="panel" style="border-left:4px solid #4C6FFF">
    <h3>🧾 ${esc(d.bill.platform_no)} · ${esc(d.bill.sku)} × ${d.bill.qty} → 净利 ${pMoney(d.profit)}（单件 ${pMoney(d.unit_profit)}）</h3>
    <table><tr><th>项目</th><th style="text-align:right">金额</th><th>计算依据</th></tr>${rows}</table></div>`;
};

/* ---------------- 3. 反推定价 ---------------- */
async function profit_reverse() {
  return `<div class="panel"><h3>🎯 目标利润率 → 三平台定价</h3>
    <p class="muted">用真实归集成本（采购+头程+退货拨备）反推：要赚到目标利润率，各平台该定多少钱。</p>
    <div class="row" style="gap:10px">
      <input id="pr-sku" placeholder="SKU，如 SKU-B301" style="width:200px">
      <input id="pr-margin" type="number" value="15" style="width:90px"> % 目标利润率
      <button class="btn mint" onclick="profit_doReverse()">反推定价</button></div>
    <div id="pr-result" style="margin-top:12px"></div></div>`;
}

window.profit_doReverse = async () => {
  const box = document.querySelector("#pr-result");
  const d = await api("/profit/reverse", { method: "POST", body: {
    sku: document.querySelector("#pr-sku").value.trim(),
    target_margin_pct: +document.querySelector("#pr-margin").value } });
  if (!d.ok) { box.innerHTML = `<span style="color:#E5484D">${esc(d.msg)}</span>`; return; }
  box.innerHTML = `<p>单件真实成本 <b>¥${d.unit_cost}</b>
    <span class="muted">（${esc(d.cost_basis.purchase)}；${esc(d.cost_basis.freight)}${d.cost_basis.return_loss ? "；" + esc(d.cost_basis.return_loss) : ""}）</span></p>
    <div class="cards">${d.markets.map((m) => m.ok ? `<div class="card">
      <div class="v">${m.price_foreign} ${esc(m.currency)}</div>
      <div class="t">${esc(m.name)} · ≈¥${m.price_cny}<br>${esc(m.basis)}</div></div>`
      : `<div class="card"><div class="v">—</div><div class="t">${esc(m.name)}：${esc(m.msg)}</div></div>`).join("")}</div>`;
};

/* ---------------- 4. 数据导入 ---------------- */
const PROFIT_KINDS = [["bills", "结算账单", "platform_no,sku,qty,gross + currency/commission/fee/settled_day"],
  ["purchases", "1688 采购单", "sku,qty,unit_cost + bought_day/note"],
  ["freight", "头程运费单", "batch_no,sku,qty,batch_fee + weight_g/l/w/h（抛比自动分摊）"],
  ["ad", "广告费", "day,amount_cny + shop"],
  ["returns", "退货记录", "sku,refund + platform_no/qty/currency/return_freight/damage_loss/day"],
  ["storage", "仓储费", "day_from,day_to,amount_cny + shop"]];

async function profit_import() {
  return `<div class="panel"><h3>📥 数据导入（一次录入终身复用 · 导入即自动重算）</h3>
    <p class="muted">独立模式最少只需三样：结算账单 + 采购单 + 头程运费单。有 ERP 订单流时可一键同步。</p>
    <div class="row" style="gap:10px;flex-wrap:wrap">
      <select id="pi-kind">${PROFIT_KINDS.map(([k, v]) => `<option value="${k}">${v}</option>`).join("")}</select>
      <input type="file" id="pi-file" accept=".csv,.txt" onchange="profit_readFile(this)">
      <button class="btn mint" onclick="profit_doImport()">导入</button>
      <button class="btn" onclick="profit_dlTemplate()">下载模板</button>
      <button class="btn" onclick="profit_syncErp()">从 ERP 订单同步</button>
      <button class="btn" onclick="profit_rebuild()">全量重算</button></div>
    <div class="muted" style="margin:6px 0">${PROFIT_KINDS.map(([k, v, c]) => `<b>${v}</b>：${esc(c)}`).join("<br>")}</div>
    <textarea id="pi-text" style="width:100%;min-height:130px;font-family:monospace;font-size:12px"
      placeholder="platform_no,sku,qty,gross,currency,commission,fee,settled_day&#10;OZ-1001,SKU-B301,2,1100,RUB,137.5,16.5,2026-07-20"></textarea>
    <div id="pi-result" style="margin-top:10px"></div></div>`;
}

window.profit_readFile = (input) => {
  const f = input.files[0];
  if (!f) return;
  const r = new FileReader();
  r.onload = () => { document.querySelector("#pi-text").value = r.result; };
  r.readAsText(f, "utf-8");
};
window.profit_dlTemplate = () => {
  window.open(`/api/profit/template/${document.querySelector("#pi-kind").value}.csv`, "_blank");
};
window.profit_doImport = async () => {
  const box = document.querySelector("#pi-result");
  const d = await api(`/profit/import/${document.querySelector("#pi-kind").value}`, {
    method: "POST", body: { csv: document.querySelector("#pi-text").value } });
  if (!d.ok) { box.innerHTML = `<span style="color:#E5484D">${esc(d.msg)}</span>`; return; }
  box.innerHTML = `<p><b>${d.ok_n}/${d.total}</b> 行入库，已重算 ${d.rebuilt} 张账单行。</p>` +
    (d.results.some((r) => !r.ok) ? `<table><tr><th>行</th><th>结果</th></tr>${d.results.filter((r) => !r.ok)
      .map((r) => `<tr><td>${r.line}</td><td style="color:#E5484D">${esc(r.msg)}</td></tr>`).join("")}</table>` : "");
};
window.profit_syncErp = async () => {
  const d = await api("/profit/sync_erp", { method: "POST", body: {} });
  document.querySelector("#pi-result").innerHTML = `同步 ${d.synced} 行，重算 ${d.rebuilt} 行。`;
};
window.profit_rebuild = async () => {
  const d = await api("/profit/rebuild", { method: "POST", body: {} });
  document.querySelector("#pi-result").innerHTML = `已重算 ${d.rebuilt} 张账单行。`;
};
