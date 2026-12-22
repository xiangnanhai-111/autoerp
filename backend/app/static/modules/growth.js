/* 商品多语言版本 + 店铺运营分析（第四阶段剩余；翻译草稿需人工校对，mock 店铺为演示数据） */
const grState = { pid: null, days: 30, gran: "day" };
const GR_PLATFORMS = [["ozon", "Ozon"], ["amazon", "Amazon"], ["tiktok", "TikTok Shop"], ["shopee", "Shopee"]];
const grScore = (s) => `<b style="color:${s >= 80 ? "#027A63" : s >= 50 ? "#92580A" : "#C81E2B"}">${s}%</b>`;

registerPage("growth", "商品多语言", "🌐", async () => {
  const d = await api("/growth/catalog");
  const rows = d.rows.map(p => `<tr>
    <td>${esc(p.sku)}<div class="muted">${esc(p.name)}</div></td>
    ${GR_PLATFORMS.map(([k]) => {
      const m = p.matrix[k];
      return `<td>${grScore(m.score)}<div class="muted">${m.version ? `v${m.version} ${m.status === "READY" ? "已就绪" : "草稿"}` : "无版本"}${m.version && m.missing.length ? " · 缺" + m.missing.join("/") : ""}</div></td>`;
    }).join("")}
    <td>${grScore(p.avg_score)}</td>
    <td><button class="btn sm" onclick="gr_open(${p.id})">版本管理</button></td></tr>`).join("");
  let detail = "";
  if (grState.pid) detail = await grDetail(grState.pid, d);
  return `<div class="topbar"><div><h1>商品多语言</h1>
      <div class="sub">Ozon 俄语 · Amazon 英语 · TikTok/Shopee 按站点 · ${d.llm_ready ? "AI 翻译草稿需校对" : "未接翻译通道，草稿标待翻译"}</div></div>
      <div class="row"><button class="btn" onclick="gr_batch_gen()">批量生成草稿</button></div></div>
    <div class="panel"><table><tr><th>商品</th>${GR_PLATFORMS.map(([, v]) => `<th>${v}</th>`).join("")}<th>平均</th><th>操作</th></tr>
    ${rows || '<tr><td colspan="7" class="empty">暂无商品</td></tr>'}</table></div>
    ${detail}`;
}, { order: 25, noRefresh: true });

window.gr_open = (pid) => { grState.pid = pid; route(); };
window.gr_batch_gen = async () => {
  const d = await api("/growth/catalog");
  const ids = d.rows.map(p => p.id);
  if (!ids.length) return toast("暂无商品", true);
  const r = await api("/growth/catalog/batch_generate", { method: "POST", body: {
    product_ids: ids, skip_existing: true,
    targets: GR_PLATFORMS.map(([platform]) => ({
      platform, locale: { ozon: "ru", amazon: "en", tiktok: "en", shopee: "en" }[platform] })) } });
  toast(r.ok ? `已生成 ${r.created.length} 个草稿版本，待翻译/补全` : r.msg, !r.ok);
  route();
};

async function grDetail(pid, meta) {
  const d = await api(`/growth/catalog/${pid}`);
  const locales = Object.entries(d.locales);
  const versionRows = d.versions.slice(0, 20).map(v => `<tr>
    <td>${esc(v.platform)} / ${esc(d.locales[v.locale] || v.locale)} v${v.version}
      <div class="muted">${v.status === "READY" ? "已就绪" : "草稿"} · 来源 ${esc(v.source || "manual")}</div></td>
    <td>${esc(v.title)}<div class="muted">${esc((v.bullets || []).join("；"))}</div></td>
    <td>${grScore(v.score)}<div class="muted">${v.missing.length ? "缺" + v.missing.join("/") : "完整"}</div></td>
    <td><button class="btn sm ghost" onclick="gr_copy(${pid},${v.id})">复制到其他平台</button></td></tr>`).join("");
  return `<div class="panel"><h3>${esc(d.product.sku)} ${esc(d.product.name)} · 版本</h3>
    <div class="row" style="flex-wrap:wrap;gap:10px;margin-bottom:12px">
      <select id="gr-platform">${GR_PLATFORMS.concat([["generic", "通用"]]).map(([k, v]) => `<option value="${k}">${v}</option>`).join("")}</select>
      <select id="gr-locale">${locales.map(([k, v]) => `<option value="${k}">${v}</option>`).join("")}</select>
      <input id="gr-title" placeholder="标题" style="width:340px">
      <input id="gr-category" placeholder="平台类目 ID" style="width:160px">
      <select id="gr-status"><option value="DRAFT">草稿</option><option value="READY">已就绪</option></select>
    </div>
    <div class="row" style="flex-wrap:wrap;gap:10px;margin-bottom:12px">
      <textarea id="gr-desc" placeholder="描述" rows="2" style="width:420px"></textarea>
      <textarea id="gr-bullets" placeholder="卖点（每行一条）" rows="2" style="width:300px"></textarea>
      <textarea id="gr-images" placeholder="素材图 URL（每行一张）" rows="2" style="width:300px"></textarea>
    </div>
    <div class="row" style="gap:10px;margin-bottom:14px">
      <button class="btn" onclick="gr_save(${pid})">保存新版本</button>
      <button class="btn ghost" onclick="gr_translate(${pid})">生成翻译草稿</button>
      <button class="btn ghost" onclick="gr_preview(${pid})">铺货选用预览</button>
      <span id="gr-preview" class="muted"></span>
    </div>
    <table><tr><th>平台/语言</th><th>标题与卖点</th><th>完整度</th><th>操作</th></tr>
    ${versionRows || '<tr><td colspan="4" class="empty">暂无版本，先保存或生成草稿</td></tr>'}</table></div>`;
}
window.gr_save = async (pid) => {
  const r = await api(`/growth/catalog/${pid}/versions`, { method: "POST", body: {
    platform: $("#gr-platform").value, locale: $("#gr-locale").value,
    title: $("#gr-title").value, category_id: $("#gr-category").value,
    status: $("#gr-status").value, description: $("#gr-desc").value,
    bullets: $("#gr-bullets").value, images: $("#gr-images").value } });
  toast(r.ok ? `已保存 v${r.version}，完整度 ${r.row.score}%` : r.msg, !r.ok);
  if (r.ok) route();
};
window.gr_translate = async (pid) => {
  const r = await api(`/growth/catalog/${pid}/translate`, { method: "POST", body: {
    platform: $("#gr-platform").value, locale: $("#gr-locale").value } });
  toast(r.ok ? r.note : r.msg, !r.ok);
  if (r.ok) route();
};
window.gr_copy = async (pid, fromId) => {
  const r = await api(`/growth/catalog/${pid}/copy`, { method: "POST", body: {
    from_id: fromId,
    targets: GR_PLATFORMS.map(([platform]) => ({
      platform, locale: { ozon: "ru", amazon: "en", tiktok: "en", shopee: "en" }[platform] })) } });
  toast(r.ok ? `已复制 ${r.created.length} 个草稿版本` : r.msg, !r.ok);
  if (r.ok) route();
};
window.gr_preview = async (pid) => {
  const r = await api(`/growth/catalog/${pid}/publish_preview`, { method: "POST", body: {} });
  $("#gr-preview").textContent = r.rows.map(x => x.ok
    ? `${x.platform}: ${x.locale} v${x.version} ${x.score}%「${x.title}」`
    : `${x.platform}: ${x.msg}`).join(" ｜ ");
};

/* ---------------- 店铺运营分析 ---------------- */
registerPage("shopops", "店铺运营", "🏪", async () => {
  const d = await api(`/growth/shops?days=${grState.days}&granularity=${grState.gran}`);
  const totalGmv = d.rows.reduce((a, r) => a + r.gmv, 0);
  const totalOrders = d.rows.reduce((a, r) => a + r.orders, 0);
  const totalProfit = d.rows.reduce((a, r) => a + r.profit, 0);
  const trend = {};
  d.rows.forEach(r => r.series.forEach(s => {
    trend[s.bucket] = trend[s.bucket] || { orders: 0, gmv: 0 };
    trend[s.bucket].orders += s.orders; trend[s.bucket].gmv += s.gmv;
  }));
  const trendRows = Object.keys(trend).sort().slice(-14).map(k =>
    `<tr><td>${k}</td><td>${trend[k].orders}</td><td>¥${trend[k].gmv.toFixed(0)}</td></tr>`).join("");
  const shopRows = d.rows.map(r => `<tr>
    <td>${esc(r.name)}<div class="muted">${esc(r.platform)}${r.mock ? " · 演示数据" : ""}</div></td>
    <td>¥${r.gmv}</td><td>${r.orders}</td><td>¥${r.aov}</td>
    <td class="${r.refund_rate > 15 ? "red" : ""}">${r.refund_rate}%</td>
    <td class="${r.profit < 0 ? "red" : "mint"}">¥${r.profit}<div class="muted">${r.margin}%</div></td>
    <td>${r.delivered_rate}%<div class="muted">异常 ${r.exception_rate}%</div></td>
    <td>${r.top_products.map(t => `<div class="muted">${esc(t.sku)} ¥${t.amount}</div>`).join("") || "-"}</td></tr>`).join("");
  const anomalyRows = d.anomalies.map(a =>
    `<tr><td>${esc(a.name)}</td><td><span class="badge b-HIGH">${esc(a.label)}</span></td><td>${esc(a.detail)}</td></tr>`).join("");
  return `<div class="topbar"><div><h1>店铺运营</h1>
      <div class="sub">近 ${d.days} 天 · 无流量数据，转化率不可得，以签收率代替</div></div>
      <div class="row">
        ${[7, 30, 90].map(n => `<button class="btn sm ${grState.days === n ? "" : "ghost"}" onclick="gr_days(${n})">${n}天</button>`).join("")}
        ${[["day", "日"], ["week", "周"], ["month", "月"]].map(([k, v]) =>
          `<button class="btn sm ${grState.gran === k ? "" : "ghost"}" onclick="gr_gran('${k}')">${v}</button>`).join("")}
        <button class="btn" onclick="gr_scan()">异常进待办</button>
      </div></div>
    <div class="cards">
      <div class="card"><div class="v">¥${totalGmv.toFixed(0)}</div><div class="t">销售额</div></div>
      <div class="card"><div class="v">${totalOrders}</div><div class="t">订单量</div></div>
      <div class="card"><div class="v">¥${totalOrders ? (totalGmv / totalOrders).toFixed(0) : 0}</div><div class="t">客单价</div></div>
      <div class="card"><div class="v ${totalProfit < 0 ? "red" : "mint"}">¥${totalProfit.toFixed(0)}</div><div class="t">利润</div></div>
      <div class="card"><div class="v ${d.anomalies.length ? "red" : "mint"}">${d.anomalies.length}</div><div class="t">异常店铺</div></div>
    </div>
    <div class="panel"><h3>店铺汇总</h3>
      <table><tr><th>店铺</th><th>销售额</th><th>订单</th><th>客单价</th><th>退款率</th><th>利润/率</th><th>签收率</th><th>TOP 商品</th></tr>
      ${shopRows || '<tr><td colspan="8" class="empty">暂无店铺</td></tr>'}</table></div>
    <div class="grid2">
      <div class="panel"><h3>趋势（${{ day: "日", week: "周", month: "月" }[d.granularity]}）</h3>
        <table><tr><th>周期</th><th>订单</th><th>销售额</th></tr>
        ${trendRows || '<tr><td colspan="3" class="empty">暂无订单</td></tr>'}</table></div>
      <div class="panel"><h3>TOP 商品</h3>
        <table><tr><th>SKU</th><th>销量</th><th>销售额</th></tr>
        ${d.top_products.map(t => `<tr><td>${esc(t.sku)}<div class="muted">${esc(t.name)}</div></td><td>${t.qty}</td><td>¥${t.amount}</td></tr>`).join("") || '<tr><td colspan="3" class="empty">暂无</td></tr>'}</table></div>
    </div>
    <div class="panel"><h3>异常店铺</h3>
      <table><tr><th>店铺</th><th>类型</th><th>说明</th></tr>
      ${anomalyRows || '<tr><td colspan="3" class="empty">暂无异常</td></tr>'}</table></div>`;
}, { order: 26, noRefresh: true });

window.gr_days = (n) => { grState.days = n; route(); };
window.gr_gran = (g) => { grState.gran = g; route(); };
window.gr_scan = async () => {
  const r = await api("/growth/shops/scan_alerts", { method: "POST", body: { days: grState.days } });
  toast(r.ok ? `扫描完成：异常 ${r.anomalies.length} 个，新建待办 ${r.todos_created} 个` : r.msg, !r.ok);
  route();
};
