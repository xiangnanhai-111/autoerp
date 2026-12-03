/* 1688货源 页面：货源绑定(比价) · 采购流转看板(六状态泳道) · 中转仓库存 */

const S1688_ST = {
  PENDING: ["PENDING", "待下单"], ORDERED: ["PLACED", "已下单"], CN_TRANSIT: ["SHIPPED", "国内在途"],
  ARRIVED_TRANSIT: ["ROUTED", "到达中转仓"], QC_DONE: ["AUDITED", "质检通过"], OUTBOUND: ["DELIVERED", "已国际发货"],
  NORMAL: ["DELIVERED", "正常"], PRICE_UP: ["EXCEPTION", "涨价"], OFFSHELF: ["CANCELLED", "已下架"],
  PASSED: ["DELIVERED", "合格"], OPEN: ["OPEN", "未处理"], ACKED: ["ACKED", "已确认"],
  HIGH: ["HIGH", "高"], MED: ["MED", "中"],
};
const s1688Badge = (s) => {
  const [cls, txt] = S1688_ST[s] || [s, s];
  return `<span class="badge b-${cls}">${txt}</span>`;
};
const S1688_LANE_LABEL = {
  PENDING: "① 待下单", ORDERED: "② 已下单", CN_TRANSIT: "③ 国内在途",
  ARRIVED_TRANSIT: "④ 到达中转仓", QC_DONE: "⑤ 质检通过", OUTBOUND: "⑥ 已国际发货",
};

async function s1688Act(path, body) {
  const r = await api(path, { method: "POST", body });
  if (r && r.ok === false) alert(r.msg || "操作失败");
  route();
  return r;
}

/* ---------------- tab1：货源绑定 + 比价 ---------------- */
async function s1688LinkTab() {
  const [d, cp, al] = await Promise.all([
    api("/s1688/links"), api("/s1688/compare"), api("/s1688/alerts")]);

  const links = `<div class="panel">
    <div class="row"><h3>货源绑定（本地 SKU ↔ 1688 offerId）</h3>
      <span class="pill">择优规则：主推优先 → 比价得分 = 单价×(1+起订量×0.2%)</span>
      <span class="spacer"></span>
      <button class="btn sm ghost" onclick="s1688_search()">🔍 1688 搜货源</button>
      <button class="btn sm mint" onclick="s1688_bind()">＋ 绑定货源</button></div>
    <table><tr><th>本地 SKU</th><th>1688 货源</th><th>供应商</th><th>成本价</th><th>起订量</th>
      <th>比价得分</th><th>毛利参考</th><th>货源状态</th><th>操作</th></tr>
    ${d.rows.map(l => `<tr>
      <td><b>${esc(l.sku)}</b><div class="muted">${esc(l.pname)}</div></td>
      <td><a href="${esc(l.url)}" target="_blank" class="muted">#${esc(l.offer_id)}</a>
        ${l.is_primary ? '<span class="pill">主推</span>' : ""}</td>
      <td>${esc(l.supplier)}</td>
      <td>¥${l.cost}${l.last_price && l.last_price !== l.cost ? `<div class="muted" style="color:#E5484D">现报 ¥${l.last_price}</div>` : ""}</td>
      <td>${l.moq}</td><td class="muted">${l.score}</td>
      <td style="color:${l.margin_pct < 15 ? "#E5484D" : "#02997A"}">${l.margin_pct}%</td>
      <td>${s1688Badge(l.status)}${l.checked ? `<div class="muted">${l.checked} 巡检</div>` : ""}</td>
      <td>${l.enabled ? `${l.is_primary ? "" : `<button class="btn sm ghost" onclick="s1688_primary(${l.id})">设主推</button>`}
           <button class="btn sm ghost" onclick="s1688_refresh(${l.id})">刷新报价</button>
           <button class="btn sm red" onclick="s1688_unbind(${l.id})">解绑</button>` : '<span class="muted">已解绑</span>'}</td>
    </tr>`).join("")}</table>
    ${d.unbound.length ? `<div class="muted" style="padding:10px">⚠ 未绑定货源的 SKU（有 dropship 订单时会告警）：
      ${d.unbound.map(u => esc(u.sku)).join(" / ")}</div>` : ""}</div>`;

  const multi = cp.rows.filter(g => g.n > 1);
  const compare = `<div class="panel"><h3>多货源比价（同 SKU 择优：价格 × 起订量权衡）</h3>
    ${multi.length ? multi.map(g => `<div style="margin-bottom:10px">
      <b>${esc(g.sku)}</b> <span class="muted">${esc(g.pname)} · ${g.n} 个货源</span>
      <table><tr><th>排名</th><th>货源</th><th>供应商</th><th>单价</th><th>起订量</th><th>得分</th><th>结论</th></tr>
      ${g.sources.map(s => `<tr>
        <td>#${s.rank}</td><td class="muted">#${esc(s.offer_id)}${s.is_primary ? ' <span class="pill">主推</span>' : ""}</td>
        <td>${esc(s.supplier)}</td><td>¥${s.cost}</td><td>${s.moq}</td><td>${s.score}</td>
        <td>${s.chosen ? '<span class="badge b-DELIVERED">✓ 当前择优</span>' : '<span class="muted">备选</span>'}</td>
      </tr>`).join("")}</table></div>`).join("")
      : '<div class="muted" style="padding:14px">暂无多货源 SKU：给同一 SKU 绑定第二个货源后自动比价。</div>'}</div>`;

  const alerts = `<div class="panel"><h3>断货 / 涨价预警（供应商下架、涨价检测任务每 2 分钟巡检）</h3>
    <table><tr><th>时间</th><th>级别</th><th>内容</th><th>状态</th></tr>
    ${al.rows.map(a => `<tr><td class="muted">${a.time}</td><td>${s1688Badge(a.level)}</td>
      <td>${esc(a.title)}<div class="muted">${esc(a.detail)}</div></td><td>${s1688Badge(a.status)}</td>
    </tr>`).join("")}</table>
    ${al.rows.length ? "" : '<div class="muted" style="padding:14px">暂无预警，货源供给平稳 ✓</div>'}</div>`;

  return links + compare + alerts;
}

/* ---------------- tab2：采购流转看板（六状态泳道） ---------------- */
function s1688Card(f) {
  return `<div style="background:#fff;border:1px solid #E1E9F8;border-radius:8px;padding:8px;margin-bottom:8px">
    <div class="row" style="gap:6px"><b style="font-size:12px">${esc(f.sku)}</b>
      <span class="muted" style="font-size:11px">×${f.qty}</span><span class="spacer"></span>
      <span class="muted" style="font-size:11px">¥${f.amount}</span></div>
    <div class="muted" style="font-size:11px">${esc(f.platform_no || "-")}</div>
    ${f.ali_order_id ? `<div class="muted" style="font-size:11px">1688: ${esc(f.ali_order_id)}</div>` : ""}
    ${f.cn_tracking_no ? `<div class="muted" style="font-size:11px">快递: ${esc(f.cn_tracking_no)}</div>` : ""}
    ${f.exception ? `<div style="font-size:11px;color:#E5484D">⚠ ${esc(f.exception)}</div>` : ""}
    <div class="row" style="margin-top:6px;gap:4px">
      ${f.status !== "OUTBOUND" ? `<button class="btn sm mint" onclick="s1688_adv(${f.id})">推进 →</button>` : ""}
      <button class="btn sm ghost" onclick="s1688_detail(${f.id})">明细</button>
      ${f.status === "PENDING" ? `<button class="btn sm ghost" onclick="s1688_po(${f.id})">文字单</button>` : ""}
      <button class="btn sm ghost" onclick="s1688_exc(${f.id})">异常</button></div>
  </div>`;
}

async function s1688BoardTab(s) {
  const [b, sm] = await Promise.all([api("/s1688/board"), api("/s1688/summary")]);
  const lanes = b.lanes.map(l => `
    <div style="flex:1;min-width:150px;background:#F4F7FD;border-radius:10px;padding:8px">
      <div class="row" style="margin-bottom:8px"><b style="font-size:12px">${S1688_LANE_LABEL[l.status]}</b>
        <span class="spacer"></span><span class="pill">${l.count}</span></div>
      ${l.rows.map(s1688Card).join("") ||
        '<div class="muted" style="font-size:11px;padding:6px">空</div>'}
    </div>`).join("");
  return `<div class="panel">
    <div class="row"><h3>采购流转看板</h3>
      <span class="pill">销售订单(AUDITED·dropship) → 1688 采购 → 中转仓 → 国际发货</span>
      <span class="pill">阈值 ¥${s.config.auto_order_limit} 内自动下单</span>
      <span class="spacer"></span>
      <button class="btn sm ghost" onclick="s1688_cfg(${s.config.auto_order_limit},${s.config.price_up_warn_pct})">阈值配置</button>
      <button class="btn sm mint" onclick="s1688_scan()">立即扫单</button></div>
    <div class="row" style="align-items:flex-start;gap:8px;overflow-x:auto">${lanes}</div>
    <div class="muted" style="margin-top:8px">手动「推进 →」为自动化兜底：状态机只允许按
      待下单→已下单→国内在途→到达中转仓→质检通过→已国际发货 顺序单步推进，非法跳转会被拒绝。
      质检通过后系统自动标记国际发货。</div></div>
    <div class="grid2">
      <div class="panel"><h3>近 12 小时 1688 下单曲线</h3>${svgLine(sm.series)}
        <div class="row" style="margin-top:6px">
          <span class="pill">累计采购 ${sm.total.n} 单 / ¥${sm.total.amount}</span>
          <span class="pill">已国际发货 ${sm.outbound.n} 单</span>
          ${sm.manual_pending.n ? `<span class="pill" style="color:#B77800">待人工下单 ${sm.manual_pending.n} 单 / ¥${sm.manual_pending.amount}</span>` : '<span class="pill">无人工积压 ✓</span>'}</div></div>
      <div class="panel"><h3>供应商采购汇总</h3>
        <table><tr><th>供应商</th><th>单数</th><th>件数</th><th>金额</th></tr>
        ${sm.by_supplier.map(r => `<tr><td>${esc(r.supplier)}</td><td>${r.n}</td>
          <td class="muted">${r.pieces}</td><td><b>¥${r.amount}</b></td></tr>`).join("")}</table>
        ${sm.by_supplier.length ? "" : '<div class="muted" style="padding:14px">暂无采购记录。</div>'}</div>
    </div>`;
}

/* ---------------- tab3：中转仓库存 ---------------- */
async function s1688WhTab() {
  const [d, qc] = await Promise.all([
    api("/s1688/transit"), api("/s1688/flows?status=ARRIVED_TRANSIT")]);
  const qcPanel = `<div class="panel">
    <div class="row"><h3>待质检流转单（到货已入待检区）</h3>
      <span class="pill">质检放行 → 合格区 → 系统自动标记国际发货</span></div>
    <table><tr><th>流转单</th><th>销售单</th><th>SKU</th><th>数量</th><th>国内快递</th><th>到货时间</th><th>操作</th></tr>
    ${qc.rows.map(f => `<tr>
      <td><b>#${f.id}</b></td><td class="muted">${esc(f.platform_no || "-")}</td>
      <td>${esc(f.sku)}</td><td>×${f.qty}</td>
      <td class="muted">${esc(f.cn_tracking_no || "-")}</td><td class="muted">${f.created}</td>
      <td><button class="btn sm mint" onclick="s1688_adv(${f.id})">质检放行</button>
        <button class="btn sm red" onclick="s1688_exc(${f.id})">质检异常</button></td>
    </tr>`).join("")}</table>
    ${qc.rows.length ? "" : '<div class="muted" style="padding:14px">暂无待质检单：1688 采购签收后会出现在这里。</div>'}</div>`;
  const stock = `<div class="panel">
    <div class="row"><h3>中转仓库存（国内集货仓，QC 分区）</h3>
      <span class="pill">到货入「待质检」→ 质检通过转「合格区」→ 国际发货扣减 · 流水守恒</span></div>
    <table><tr><th>SKU / 商品</th><th>待质检</th><th>合格区</th><th>合计</th><th>更新时间</th></tr>
    ${d.rows.map(r => `<tr>
      <td>${esc(r.sku)}<div class="muted">${esc(r.pname)}</div></td>
      <td>${r.pending ? `<b style="color:#B77800">${r.pending}</b>` : '<span class="muted">0</span>'}</td>
      <td>${r.passed ? `<b style="color:#02997A">${r.passed}</b>` : '<span class="muted">0</span>'}</td>
      <td><b>${r.total}</b></td><td class="muted">${r.updated}</td>
    </tr>`).join("")}</table>
    ${d.rows.length ? "" : '<div class="muted" style="padding:16px">中转仓暂无库存：1688 采购到货后自动入库。</div>'}</div>`;
  const logs = `<div class="panel"><h3>中转仓流水（最近 40 条）</h3>
    <table><tr><th>时间</th><th>SKU</th><th>分区</th><th>变动</th><th>关联</th></tr>
    ${d.logs.map(l => `<tr><td class="muted">${l.time}</td><td>${esc(l.sku)}</td>
      <td>${s1688Badge(l.qc_status)}</td>
      <td style="color:${l.delta < 0 ? "#E5484D" : "#02997A"}">${l.delta > 0 ? "+" : ""}${l.delta}</td>
      <td class="muted">${esc(l.ref)}</td></tr>`).join("")}</table></div>`;
  return qcPanel + stock + logs;
}

/* ---------------- tab4：1688 开放平台接入 ---------------- */
async function s1688ApiTab() {
  const c = await api("/s1688/credentials");
  const cred = c.credentials || {};
  const row = (k, hint) => `<tr><th>${k}</th>
    <td>${esc(cred[k] || "未配置")}${hint ? ` <span class="muted">${hint}</span>` : ""}</td></tr>`;
  return `<div class="panel">
    <div class="row"><h3>1688 开放平台接入</h3>
      <span class="pill">${c.mock ? "mock 模式（未接入真实 API）" : "✅ 真实 API 已启用"}</span>
      <span class="spacer"></span>
      <button class="btn sm ghost" onclick="s1688_setCred()">配置应用凭证</button>
      <button class="btn sm ghost" onclick="s1688_oauth()">① 生成授权链接</button>
      <button class="btn sm mint" onclick="s1688_token()">② 用 code 换令牌</button>
      <button class="btn sm red" onclick="s1688_clearCred()">清空</button></div>
    <table>
      ${row("app_key", "自研应用 appKey")}
      ${row("app_secret", "仅脱敏显示")}
      ${row("access_token", c.token_ready ? "已授权" : "尚未授权买家账号")}
      ${row("redirect_uri", "须与开放平台登记一致")}
    </table>
    <div class="muted" style="margin-top:8px">
      接入步骤：① 到 open.1688.com 建「自研应用」拿 appKey/appSecret 并填入 →
      ② 生成授权链接，浏览器登录 1688 同意授权，回调地址会带 code →
      ③ 粘贴 code 换令牌。access_token 约 10 小时过期，系统自动用 refresh_token 续期并加密回写。<br>
      密钥走 vault 加密存储，本页只显示脱敏值，任何接口都不回显明文。
    </div>
    <div class="panel" style="margin-top:8px"><b>采购支付说明</b>
      <div class="muted" style="white-space:pre-wrap;margin-top:6px">${esc(c.pay_note || "")}</div></div>
  </div>`;
}

/* ---------------- 页面注册 ---------------- */
registerPage("s1688", "1688货源", "🧧", async () => {
  const tab = state.tab || "bind";
  const s = await api("/s1688/stats");
  const cards = `<div class="cards">
    <div class="card"><div class="v">${s.links}</div><div class="t">在绑货源（覆盖 ${s.covered}/${s.total_products} SKU）</div></div>
    <div class="card"><div class="v ${s.by_state.PENDING ? "" : "mint"}">${s.by_state.PENDING}</div><div class="t">待下单（已下单 ${s.by_state.ORDERED} · 在途 ${s.by_state.CN_TRANSIT}）</div></div>
    <div class="card"><div class="v">${s.wh_pending + s.wh_passed}</div><div class="t">中转仓库存（待检 ${s.wh_pending} / 合格 ${s.wh_passed}）</div></div>
    <div class="card"><div class="v ${s.alerts_open ? "red" : "mint"}">${s.alerts_open}</div><div class="t">断货/涨价预警（dropship 店铺 ${s.dropship_shops} 家${s.mock ? " · mock" : ""}）</div></div>
  </div>`;
  const tabs = [["bind", "🔗 货源绑定/比价"], ["board", "🚚 采购流转看板"],
                ["wh", "🏬 中转仓库存"], ["api", "🔑 1688接入"]];
  let body;
  if (tab === "board") body = await s1688BoardTab(s);
  else if (tab === "wh") body = await s1688WhTab();
  else if (tab === "api") body = await s1688ApiTab();
  else body = await s1688LinkTab();
  return `<div class="topbar"><div><h1>1688货源 · 无货源链路</h1>
      <div class="sub">货源绑定/比价 → 自动代采下单 → 国内段跟踪 → 中转仓质检 → 国际发货标记</div></div></div>
    ${cards}
    <div class="tabs">${tabs.map(([k, v]) => `<button class="${tab === k || (!state.tab && k === "bind") ? "on" : ""}" onclick="s1688_tab('${k}')">${v}</button>`).join("")}</div>
    ${body}`;
}, { order: 22 });

/* ---------------- 动作 ---------------- */
window.s1688_tab = (t) => { state.tab = t; route(); };

window.s1688_bind = async () => {
  const sku = prompt("本地 SKU", "SKU-T001");
  if (!sku) return;
  const offer = prompt("1688 offerId（可先「搜货源」拿到）", "");
  if (!offer) return;
  const cost = prompt("成本价（留空自动取 1688 报价）", "");
  if (cost === null) return;
  const moq = prompt("起订量（留空自动取 1688 起订量）", "");
  if (moq === null) return;
  await s1688Act("/s1688/links/bind", {
    sku: sku.trim(), offer_id: offer.trim(),
    ...(cost.trim() ? { cost: +cost } : {}), ...(moq.trim() ? { moq: +moq } : {}),
  });
};
window.s1688_unbind = async (id) => {
  if (!confirm("解绑该货源？该 SKU 的自动采购将改用其余货源。")) return;
  await s1688Act(`/s1688/links/${id}/unbind`);
};
window.s1688_primary = (id) => s1688Act(`/s1688/links/${id}/primary`);
window.s1688_search = async () => {
  const kw = prompt("1688 关键词搜货源（mock 模式返回模拟货源）", "蓝牙耳机");
  if (!kw) return;
  const r = await api(`/s1688/search?keyword=${encodeURIComponent(kw)}`);
  if (!r.ok) return alert(r.msg || "搜索失败");
  alert(`${r.mock ? "【mock】" : ""}TOP${r.rows.length} 货源：\n` + r.rows.map(o =>
    `#${o.offerId} ¥${o.price} 起订${o.moq} 销${o.saleCount}\n  ${o.subject}（${o.supplier}）`).join("\n"));
};
window.s1688_scan = async () => {
  const r = await api("/s1688/flows/scan", { method: "POST" });
  alert(r.created ? `生成 ${r.created} 张流转单，自动下单 ${r.auto_ordered} 张`
    : "暂无待转采购的 dropship 已审单（AUDITED）订单。");
  route();
};
window.s1688_adv = async (id) => {
  const r = await s1688Act(`/s1688/flows/${id}/advance`);
  if (r && r.ok) alert(`已推进到 ${r.status}`);
};
window.s1688_exc = async (id) => {
  const reason = prompt("异常原因（供应商缺货 / 质检不合格 / 物流丢件…）", "供应商缺货");
  if (reason === null) return;
  await s1688Act(`/s1688/flows/${id}/exception`, { reason });
};
window.s1688_refresh = async (id) => {
  const r = await api(`/s1688/links/${id}/refresh`, { method: "POST" });
  if (r.ok) alert(`已刷新：状态 ${r.status}，1688 现报 ¥${r.last_price}（${r.checked}）`);
  else alert(r.msg || "刷新失败");
  route();
};
window.s1688_detail = async (id) => {
  const r = await api(`/s1688/flows/${id}`);
  if (!r.ok) return alert(r.msg || "查询失败");
  const f = r.flow;
  alert(`流转#${f.id} · ${f.sku} ×${f.qty} · ¥${f.amount}\n销售单 ${f.platform_no || "-"} · 供应商 ${f.supplier}\n` +
    `1688单号 ${f.ali_order_id || "-"} · 快递 ${f.cn_tracking_no || "-"}\n` +
    (f.exception ? `⚠ 异常：${f.exception}\n` : "") + "―".repeat(16) + "\n" +
    r.timeline.map(t => `${t.done ? "●" : "○"} ${t.label}${t.time ? "  " + t.time : ""}`).join("\n"));
};
window.s1688_po = async (id) => {
  const r = await api(`/s1688/flows/${id}/po_text`);
  if (r.ok) alert(r.text);
};
window.s1688_cfg = async (curLimit, curPct) => {
  const v = prompt("自动下单金额阈值（元，超出转人工确认）", String(curLimit));
  if (v === null) return;
  const p = prompt("涨价预警百分比（1~100）", String(curPct));
  if (p === null) return;
  await s1688Act("/s1688/config", { auto_order_limit: +v, price_up_warn_pct: +p });
};

/* ---------------- 1688 接入动作 ---------------- */
window.s1688_setCred = async () => {
  const k = prompt("appKey（open.1688.com 自研应用）");
  if (!k || !k.trim()) return;
  const s = prompt("appSecret");
  if (!s || !s.trim()) return;
  const redirect = prompt("回调地址 redirect_uri（须与开放平台登记完全一致）",
    "https://your-domain.com/oauth/1688");
  await s1688Act("/s1688/credentials", {
    app_key: k.trim(), app_secret: s.trim(), redirect_uri: (redirect || "").trim(),
  });
};
window.s1688_oauth = async () => {
  const r = await api("/s1688/credentials/oauth_url");
  if (!r.ok) return alert(r.msg || "生成失败");
  prompt("复制该链接到浏览器打开并登录 1688 授权；回调地址会带上 code 参数：", r.url);
};
window.s1688_token = async () => {
  const code = prompt("粘贴回调地址里的 code");
  if (!code || !code.trim()) return;
  const r = await api("/s1688/credentials/token",
    { method: "POST", body: { code: code.trim() } });
  if (!r.ok) return alert(r.msg || "换取令牌失败");
  alert("授权成功，已切换到真实 1688 API（access_token 过期会自动续期）");
  route();
};
window.s1688_clearCred = async () => {
  if (!confirm("清空 1688 凭证？清空后回到 mock 模式，采购/铺货都用模拟数据。")) return;
  await s1688Act("/s1688/credentials", { clear: true });
};
