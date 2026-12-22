/* 跃航 ERP 前端工作台：零依赖 SPA（hash 路由 + fetch + SVG 图表），页面 5 秒自动刷新 */
const $ = (s) => document.querySelector(s);
let timer = null;

async function api(path, opts = {}) {
  const r = await fetch("/api" + path, {
    headers: { "Content-Type": "application/json" },
    ...opts, body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  if (r.status === 401) { showLogin(); throw new Error("未登录"); }
  return r.json();
}

function showLogin() { $("#login").style.display = "flex"; $("#app").style.display = "none"; }
async function doLogin() {
  const r = await fetch("/api/login", { method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ username: $("#lg-user").value, password: $("#lg-pass").value }) });
  const d = await r.json().catch(() => ({}));
  if (r.ok && d.must_change) { await forceChangePassword($("#lg-user").value); return; }
  if (r.ok) { $("#login").style.display = "none"; $("#app").style.display = "flex"; await loadModules(); route(); }
  else $("#login-err").textContent = d.msg || "用户名或密码错误";
}

/* 首次登录（或管理员重置后）强制修改初始密码，改完自动进入系统 */
async function forceChangePassword(username) {
  const old = $("#lg-pass").value;
  let pw = prompt(`账号 ${username} 使用的是初始密码，出于安全必须先设置新密码（至少 6 位）：`);
  while (pw !== null) {
    const r = await fetch("/api/rbac/change_password", { method: "POST",
      headers: { "Content-Type": "application/json" }, body: JSON.stringify({ old, new: pw }) });
    const d = await r.json().catch(() => ({}));
    if (r.ok) { $("#login").style.display = "none"; $("#app").style.display = "flex"; await loadModules(); route(); return; }
    pw = prompt(`修改失败：${d.msg || "未知错误"}，请重新输入新密码：`);
  }
  $("#login-err").textContent = "必须修改初始密码后才能使用系统";
}

const ST = { NEW: "新单", AUDITED: "已审单", ROUTING: "分仓中", ROUTED: "已分仓", PACKING: "出库中",
  SHIPPED: "已发货", DELIVERED: "已签收",
  EXCEPTION: "异常", CANCELLED: "已取消", SUGGESTED: "待确认", PLACED: "已下单", RECEIVED: "已入库",
  MATCHED: "已匹配", DIFF: "差异", OPEN: "未处理", ACKED: "已确认", PENDING: "待处理", APPLIED: "已应用",
  HIGH: "高", MED: "中" };
const badge = (s) => `<span class="badge b-${s}">${ST[s] || s}</span>`;
const esc = (t) => String(t ?? "").replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

function svgLine(data, w = 560, h = 120) {
  const max = Math.max(...data, 1), step = w / (data.length - 1 || 1);
  const pts = data.map((v, i) => `${(i * step).toFixed(1)},${(h - 14 - (v / max) * (h - 28)).toFixed(1)}`).join(" ");
  return `<svg viewBox="0 0 ${w} ${h}" style="width:100%">
    <polyline points="${pts}" fill="none" stroke="#027A63" stroke-width="2.5"/>
    <polyline points="0,${h - 14} ${w},${h - 14}" stroke="#E1E9F8" stroke-width="1"/>
    <text x="2" y="12" font-size="16" fill="#44546E">峰值 ${max} 单/分钟</text></svg>`;
}

/* ---------------- 页面 ---------------- */
const pages = {
  async dash() {
    const d = await api("/dashboard");
    const s = d.stats;
    return `<div class="topbar"><div><h1>经营总览</h1><div class="sub">经营指标与待处理事项</div></div>
      <div class="row"><span class="muted">自动化引擎</span>
      <button class="btn ${d.paused ? "mint" : "ghost"}" onclick="ctl('${d.paused ? "resume" : "pause"}')">${d.paused ? "▶ 恢复自动化" : "⏸ 暂停自动化"}</button></div></div>
      <div class="cards">
        <div class="card clickable" onclick="location.hash='#/orders'"><div class="v">${s.n}</div><div class="t">累计订单</div></div>
        <div class="card"><div class="v">¥${Number(s.gmv).toFixed(0)}</div><div class="t">GMV</div></div>
        <div class="card clickable" onclick="location.hash='#/finance'"><div class="v ${d.profit < 0 ? "red" : "mint"}">¥${d.profit}</div><div class="t">已核算利润</div></div>
        <div class="card clickable" onclick="location.hash='#/orders'"><div class="v ${s.ex > 0 ? "red" : "mint"}">${s.ex || 0}</div><div class="t">例外单待处理</div></div>
        <div class="card clickable" onclick="location.hash='#/ai'"><div class="v ${d.alerts_open ? "red" : "mint"}">${d.alerts_open}</div><div class="t">未处理告警</div></div>
      </div>
      <div class="grid2">
        <div class="panel"><h3>近 30 分钟下单曲线</h3>${svgLine(d.series)}<div class="muted">订单自动化率 ${d.auto_rate}% · 已发货 ${s.shipped || 0} · 已签收 ${s.delivered || 0}</div></div>
        <div class="panel"><h3>系统动态</h3><div class="feed">${d.events.map(e =>
          `<div class="it"><span class="kind ${e.kind}"></span><span class="tm">${e.time}</span><span>${esc(e.message)}</span></div>`).join("")}</div></div>
      </div>`;
  },

  async orders() {
    const tab = state.tab || "", page = state.page || 1;
    const d = await api(`/orders?status=${tab}&page=${page}`);
    const tabs = [["", "全部"], ["EXCEPTION", "⚠ 例外池"], ["NEW", "新单"], ["SHIPPED", "已发货"], ["DELIVERED", "已签收"], ["CANCELLED", "已取消"]];
    return `<div class="topbar"><div><h1>订单履约</h1><div class="sub">抓单 → 审单 → 分仓 → 发货 → 跟踪 全自动，异常单进入例外池</div></div></div>
      <div class="tabs">${tabs.map(([k, v]) => `<button class="${tab === k ? "on" : ""}" onclick="setTab('${k}')">${v}</button>`).join("")}</div>
      <div class="panel"><table><tr><th>平台单号</th><th>店铺</th><th>买家/地区</th><th>商品</th><th>金额</th><th>状态</th><th>仓库/运单</th><th>时间</th><th>操作</th></tr>
      ${d.rows.map(o => `<tr>
        <td>${esc(o.platform_no)}</td><td>${esc(o.shop_name)}</td>
        <td>${esc(o.buyer)}<div class="muted">${esc(o.region)}</div></td>
        <td>${o.items.map(i => `<div class="muted">${esc(i.sku)} ×${i.qty}</div>`).join("")}</td>
        <td>¥${o.amount}</td>
        <td>${badge(o.status)}${o.exception_reason ? `<div class="muted" style="color:#C81E2B">${esc(o.exception_reason)}</div>` : ""}</td>
        <td>${esc(o.wh_name || "-")}<div class="muted">${esc(o.waybill || "")}</div></td>
        <td class="muted">${o.created}</td>
        <td>${o.status === "EXCEPTION" ? `<button class="btn sm mint" onclick="resolve(${o.id},'approve')">放行</button>
             <button class="btn sm red" onclick="resolve(${o.id},'cancel')">关闭</button>` : ""}</td></tr>`).join("")}
      </table>
      <div class="pager"><span class="muted">共 ${d.total} 条</span>
        <button class="btn ghost sm" ${page <= 1 ? "disabled" : ""} onclick="setPage(${page - 1})">上一页</button>
        <span>${page}</span>
        <button class="btn ghost sm" ${page * d.size >= d.total ? "disabled" : ""} onclick="setPage(${page + 1})">下一页</button></div></div>`;
  },

  async inventory() {
    const d = await api("/inventory"), lg = await api("/inventory/logs");
    return `<div class="topbar"><div><h1>库存中心 · 一盘货</h1><div class="sub">中央库存池实时同步全渠道 · 低于安全库存自动触发采购</div></div></div>
      <div class="panel"><table><tr><th>SKU</th><th>商品</th><th>成本/售价</th><th>在库</th><th>锁定</th><th>可售</th><th>安全库存</th><th>分仓明细</th><th>操作</th></tr>
      ${d.rows.map(p => `<tr><td>${esc(p.sku)}</td><td>${esc(p.name)}</td><td class="muted">¥${p.cost} / ¥${p.price}</td>
        <td>${p.qty}</td><td class="muted">${p.locked}</td>
        <td><b style="color:${p.available < p.safety_stock ? "#C81E2B" : "#027A63"}">${p.available}</b></td>
        <td class="muted">${p.safety_stock}</td>
        <td>${p.by_wh.map(w => `<span class="pill">${w.code}: ${w.qty}${w.locked ? ` (锁${w.locked})` : ""}</span>`).join("")}</td>
        <td><button class="btn sm ghost" onclick="adjInv(${p.id})">调整</button></td></tr>`).join("")}</table></div>
      <div class="panel"><h3>库存流水（最近 50 条）</h3><table><tr><th>时间</th><th>SKU</th><th>仓库</th><th>变动</th><th>类型</th><th>关联</th></tr>
      ${lg.rows.map(l => `<tr><td class="muted">${l.time}</td><td>${esc(l.sku)}</td><td>${esc(l.wh)}</td>
        <td style="color:${l.delta < 0 ? "#C81E2B" : "#027A63"}">${l.delta > 0 ? "+" : ""}${l.delta}</td>
        <td class="muted">${{ LOCK: "锁定", UNLOCK: "解锁", OUT: "出库", IN: "入库", ADJ: "调整" }[l.type] || l.type}</td><td class="muted">${esc(l.ref)}</td></tr>`).join("")}</table></div>`;
  },

  async purchases() {
    const d = await api("/purchases");
    return `<div class="topbar"><div><h1>采购管理</h1><div class="sub">销速驱动自动补货 · 阈值内自动下单，超阈值待人工确认</div></div></div>
      <div class="panel"><table><tr><th>单号</th><th>供应商</th><th>SKU 明细</th><th>金额</th><th>状态</th><th>创建/预计到货</th><th>操作</th></tr>
      ${d.rows.map(p => `<tr><td>PO-${p.id} ${p.auto ? '<span class="pill">自动</span>' : ""}</td><td>${esc(p.supplier)}</td>
        <td>${p.items.map(i => `<div class="muted">${esc(i.sku)} ×${i.qty}</div>`).join("")}</td>
        <td>¥${p.total_cost}</td><td>${badge(p.status)}</td>
        <td class="muted">${p.created}<br>${p.expected || "-"}</td>
        <td>${p.status === "SUGGESTED" ? `<button class="btn sm mint" onclick="placePo(${p.id})">确认下单</button>` : ""}</td></tr>`).join("")}
      </table>${d.rows.length ? "" : '<div class="muted" style="padding:20px">暂无采购单：库存充足时系统不会下采购单，等销量消耗后会自动触发。</div>'}</div>`;
  },

  async finance() {
    const d = await api("/finance");
    const t = d.summary.total, m = d.summary.matched, df = d.summary.diff;
    const rate = m + df.n ? ((m / (m + df.n)) * 100).toFixed(1) : "100.0";
    return `<div class="topbar"><div><h1>财务对账 · 业财一体</h1><div class="sub">账单自动拉取 → 逐笔勾对 → 差异归类 → 订单级利润</div></div></div>
      <div class="cards">
        <div class="card"><div class="v">¥${Number(t.gmv).toFixed(0)}</div><div class="t">已核算 GMV（${t.n} 单）</div></div>
        <div class="card"><div class="v ${t.profit < 0 ? "red" : "mint"}">¥${Number(t.profit).toFixed(0)}</div><div class="t">净利润</div></div>
        <div class="card"><div class="v">¥${Number(t.fee).toFixed(0)}</div><div class="t">平台费用（佣金+广告+杂费）</div></div>
        <div class="card"><div class="v mint">${rate}%</div><div class="t">自动勾对匹配率</div></div>
        <div class="card"><div class="v ${df.n ? "red" : "mint"}">${df.n} 笔 / ¥${df.amount}</div><div class="t">差异待处理</div></div>
      </div>
      <div class="grid2">
      <div class="panel"><h3>店铺利润排行</h3><table><tr><th>店铺</th><th>订单</th><th>GMV</th><th>利润</th></tr>
        ${d.summary.by_shop.map(s => `<tr><td>${esc(s.shop)}</td><td>${s.n}</td><td>¥${s.gmv}</td>
        <td style="color:${s.profit < 0 ? "#C81E2B" : "#027A63"}">¥${s.profit}</td></tr>`).join("")}</table></div>
      <div class="panel"><h3>差异单（平台扣费与预期不符）</h3><table><tr><th>订单</th><th>预期净额</th><th>实际</th><th>差异</th><th>归类</th></tr>
        ${d.diffs.map(r => `<tr><td class="muted">${esc(r.platform_no)}</td><td>¥${r.expected}</td><td>¥${r.actual}</td>
        <td style="color:#C81E2B">${r.diff}</td><td>${esc(r.category || "")}</td></tr>`).join("")}</table>
        ${d.diffs.length ? "" : '<div class="muted" style="padding:14px">暂无差异，全部自动匹配 ✓</div>'}</div>
      </div>
      <div class="panel"><h3>平台结算账单</h3><table><tr><th>时间</th><th>店铺</th><th>回款</th><th>佣金</th><th>广告费</th><th>其他费用</th></tr>
      ${d.bills.map(b => `<tr><td class="muted">${b.created}</td><td>${esc(b.shop)}</td><td>¥${b.income}</td>
        <td class="muted">¥${b.commission}</td><td class="muted">¥${b.ad_fee}</td><td class="muted">¥${b.other_fee}</td></tr>`).join("")}</table></div>`;
  },

  async ai() {
    const [al, fc, pr, sm] = await Promise.all([api("/ai/alerts"), api("/ai/forecast"), api("/ai/pricing"), api("/ai/summary")]);
    return `<div class="topbar"><div><h1>AI 决策</h1><div class="sub">预测补货 · 动态定价 · 经营哨兵（阈值内自动执行，超阈值转人工）</div></div></div>
      <div class="summary">🤖 ${esc(sm.text)}</div>
      <div class="grid2">
      <div class="panel"><h3>🛰 经营哨兵告警</h3><table><tr><th>时间</th><th>级别</th><th>内容</th><th>状态</th><th></th></tr>
        ${al.rows.map(a => `<tr><td class="muted">${a.time}</td><td>${badge(a.level)}</td>
        <td>${esc(a.title)}<div class="muted">${esc(a.detail)}</div></td><td>${badge(a.status)}</td>
        <td>${a.status === "OPEN" ? `<button class="btn sm ghost" onclick="ackAlert(${a.id})">确认</button>` : ""}</td></tr>`).join("")}</table>
        ${al.rows.length ? "" : '<div class="muted" style="padding:14px">暂无告警，运行平稳 ✓</div>'}</div>
      <div class="panel"><h3>💡 改价建议（竞品比价 + 保底毛利约束）</h3><table><tr><th>SKU</th><th>现价</th><th>竞品价</th><th>建议价</th><th>状态</th><th></th></tr>
        ${pr.rows.map(p => `<tr><td>${esc(p.sku)}</td><td>¥${p.current_price}</td><td class="muted">¥${p.competitor}</td>
        <td style="color:#027A63"><b>¥${p.suggested}</b></td><td>${badge(p.status)}</td>
        <td>${p.status === "PENDING" ? `<button class="btn sm mint" onclick="applyPrice(${p.id})">应用</button>` : ""}</td></tr>`).join("")}</table>
        ${pr.rows.length ? "" : '<div class="muted" style="padding:14px">暂无建议：竞品价未明显低于现价。</div>'}</div>
      </div>
      <div class="panel"><h3>📈 销量预测与补货建议（统计模型，可切换 LLM）</h3>
      <table><tr><th>SKU</th><th>商品</th><th>可售</th><th>在途</th><th>销速/分</th><th>趋势</th><th>未来1小时需求</th><th>建议补货</th></tr>
      ${fc.rows.map(f => `<tr><td>${esc(f.sku)}</td><td>${esc(f.name)}</td><td>${f.available}</td><td class="muted">${f.inbound}</td>
        <td>${f.velocity_per_min}</td><td style="color:${f.trend_pct >= 0 ? "#027A63" : "#C81E2B"}">${f.trend_pct >= 0 ? "↑" : "↓"}${Math.abs(f.trend_pct)}%</td>
        <td>${f.demand_next_hour}</td><td>${f.suggest_replenish > 0 ? `<b style="color:#92580A">${f.suggest_replenish}</b>` : '<span class="muted">无需</span>'}</td></tr>`).join("")}</table></div>`;
  },

  async settings() {
    const d = await api("/settings");
    return `<div class="topbar"><div><h1>设置</h1><div class="sub">店铺接入 · 自动化规则（运营可自助修改，立即生效）</div></div></div>
      <div class="panel"><h3>店铺 / 渠道接入</h3><table><tr><th>店铺</th><th>平台</th><th>适配器</th><th>状态</th><th>操作</th></tr>
      ${d.shops.map(s => `<tr><td>${esc(s.name)}（${esc(s.code)}）</td><td>${esc(s.platform)}</td>
        <td class="muted">${esc(s.adapter)}${s.adapter === "mock" ? "（模拟）" : ""}</td>
        <td>${s.enabled ? '<span class="badge b-DELIVERED">已启用</span>' : '<span class="badge b-CANCELLED">已停用</span>'}</td>
        <td><button class="btn sm ghost" onclick="toggleShop(${s.id})">${s.enabled ? "停用" : "启用"}</button></td></tr>`).join("")}</table>
      <p class="muted" style="margin-top:8px">接真实平台：在 backend/app/adapters/ 实现对应适配器（已含淘宝骨架），填入密钥后把店铺 adapter 字段切换即可。</p></div>
      <div class="panel"><h3>自动化规则</h3>
      ${d.rules.map(r => `<div style="margin-bottom:14px">
        <div class="row"><b>${esc(r.name)}</b><span class="pill">${r.rtype}</span><span class="spacer"></span>
        <button class="btn sm" onclick="saveRule(${r.id})">保存</button></div>
        <textarea id="rule-${r.id}">${esc(r.params_json)}</textarea></div>`).join("")}</div>`;
  },
};

/* ---------------- 动作 ---------------- */
const state = {};
window.setTab = (t) => { state.tab = t; state.page = 1; route(); };
window.setPage = (p) => { state.page = p; route(); };
window.resolve = async (id, action) => { await api(`/orders/${id}/resolve`, { method: "POST", body: { action } }); route(); };
window.placePo = async (id) => { await api(`/purchases/${id}/place`, { method: "POST" }); route(); };
window.ackAlert = async (id) => { await api(`/ai/alerts/${id}/ack`, { method: "POST" }); route(); };
window.applyPrice = async (id) => { await api(`/ai/pricing/${id}/apply`, { method: "POST" }); route(); };
window.toggleShop = async (id) => { await api(`/shops/${id}/toggle`, { method: "POST" }); route(); };
window.ctl = async (a) => { await api(`/control/${a}`, { method: "POST" }); route(); };
window.saveRule = async (id) => {
  const r = await api(`/rules/${id}`, { method: "POST", body: { params_json: $(`#rule-${id}`).value } });
  alert(r.ok ? "已保存，立即生效" : "保存失败：" + (r.msg || ""));
};
window.adjInv = async (pid) => {
  const wh = prompt("仓库 ID（1=上海中心仓，2=广州分仓）", "1");
  const delta = prompt("调整数量（正数入库，负数扣减）", "50");
  if (wh && delta) { await api("/inventory/adjust", { method: "POST", body: { product_id: pid, warehouse_id: +wh, delta: +delta } }); route(); }
};

/* ---------------- 导航注册（核心 + 插件模块） ---------------- */
const NAV = [
  { key: "dash", label: "总览", icon: "📊", order: 1 },
  { key: "orders", label: "订单履约", icon: "🧾", order: 2 },
  { key: "inventory", label: "库存中心", icon: "📦", order: 3 },
  { key: "purchases", label: "采购管理", icon: "🛒", order: 4 },
  { key: "finance", label: "财务对账", icon: "💰", order: 5 },
  { key: "ai", label: "AI 决策", icon: "🤖", order: 6 },
  { key: "settings", label: "设置", icon: "⚙️", order: 90 },
];
const NO_REFRESH = new Set(["settings"]); // 编辑类页面不自动刷新

const NAV_GROUPS = [
  ["工作台", ["dash", "workbench", "ai", "bigscreen"]],
  ["商品与铺货", ["products", "s1688", "listing_publish", "promo"]],
  ["订单与履约", ["orders", "wms", "logistics", "aftersale"]],
  ["库存与采购", ["inventory", "purchases"]],
  ["经营与财务", ["finance", "profit", "fx", "reports", "crm"]],
  ["系统管理", ["channels", "notify", "ferry", "ingest", "rbac", "settings", "ops"]],
];
const openNavGroups = new Set(["工作台"]);
let lastNavPage = "";
window.toggleNavGroup = (group) => {
  if (openNavGroups.has(group)) openNavGroups.delete(group);
  else openNavGroups.add(group);
  renderNav();
};

function renderNav() {
  const raw = (location.hash.replace("#/", "") || "dash").split("?")[0];
  const p = raw === "aiagent" ? "ai" : raw;
  const query = ($("#nav-search")?.value || "").trim().toLowerCase();
  const known = new Set(NAV_GROUPS.flatMap(([, keys]) => keys));
  const groups = NAV_GROUPS.concat([["其他模块", NAV.filter(n => !known.has(n.key) && n.key !== "aiagent").map(n => n.key)]]);
  if (p !== lastNavPage) {
    const group = groups.find(([, keys]) => keys.includes(p));
    if (group) {
      openNavGroups.clear();
      openNavGroups.add(group[0]);
    }
    lastNavPage = p;
  }
  $("#nav").innerHTML = groups.map(([group, keys]) => {
    const items = keys.map(key => NAV.find(n => n.key === key)).filter(Boolean)
      .filter(n => !query || `${group} ${n.label} ${n.key}`.toLowerCase().includes(query));
    if (!items.length) return "";
    const open = !!query || openNavGroups.has(group);
    return `<section class="nav-group"><button type="button" class="nav-group-toggle" aria-expanded="${open}" data-group="${group}">${group}<span>${open ? "−" : "+"}</span></button>
      <div class="nav-group-items" ${open ? "" : "hidden"}>${items.map(n =>
        `<a href="#/${n.key}" data-p="${n.key}" class="${n.key === p ? "active" : ""}" ${n.key === p ? 'aria-current="page"' : ""}>${esc(n.key === "ai" ? "智能运营" : n.label)}</a>`).join("")}</div></section>`;
  }).join("") || '<div class="nav-empty">没有匹配的模块</div>';
  $("#nav").querySelectorAll("[data-group]").forEach(button => {
    button.onclick = () => toggleNavGroup(button.dataset.group);
  });
}

/* 插件模块调用：registerPage('wms','仓储WMS','🏭',renderFn,{order:10,noRefresh:true}) */
window.registerPage = (key, label, icon, fn, opts = {}) => {
  pages[key] = fn;
  if (!NAV.find(n => n.key === key)) NAV.push({ key, label, icon, order: opts.order ?? 50 });
  if (opts.noRefresh) NO_REFRESH.add(key);
  renderNav();
};

async function loadModules() {
  try {
    const d = await api("/modules");
    for (const m of d.rows || []) {
      if (!m.js) continue;
      await new Promise((res) => {
        const s = document.createElement("script");
        s.src = `/static/modules/${m.key}.js`;
        s.onload = res; s.onerror = res;
        document.body.appendChild(s);
      });
    }
  } catch (e) { /* 模块加载失败不阻塞核心 */ }
}

/* 统一轻提示：同一文案短时间内只显示一次，不刷屏 */
let toastTimer = null, lastToast = "";
window.toast = (msg, isErr) => {
  if (msg === lastToast) return;
  lastToast = msg;
  let el = document.querySelector(".toast");
  if (!el) { el = document.createElement("div"); document.body.appendChild(el); }
  el.className = "toast show" + (isErr ? " err-toast" : "");
  el.textContent = msg;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.classList.remove("show"); lastToast = ""; }, 3200);
};

/* ---------------- 路由 ---------------- */
let currentPage = "";
let routeVersion = 0;
async function route() {
  const version = ++routeVersion;
  clearTimeout(timer);
  const p = (location.hash.replace("#/", "") || "dash").split("?")[0];
  renderNav();
  const fn = pages[p] || pages.dash;
  if (p !== currentPage) $("#main").innerHTML = '<div class="loading">加载中…</div>';
  try {
    let html = await fn();
    if (version !== routeVersion) return;
    if (p === "ai" || p === "aiagent") {
      const tabs = [["ai", "经营分析"], ["aiagent", "自动化任务"]];
      html = `<div class="topbar"><div><h1>智能运营</h1><div class="sub">经营分析、补货建议与自动化任务</div></div></div>
        <div class="tabs workspace-tabs">${tabs.map(([key, label]) =>
          `<button class="${p === key ? "on" : ""}" onclick="location.hash='#/${key}'">${label}</button>`).join("")}</div>
        <div class="workspace-view">${html}</div>`;
    }
    if ((location.hash.replace("#/", "") || "dash").split("?")[0] === p) {
      $("#main").innerHTML = html;
      currentPage = p;
    }
  } catch (e) {
    if (version !== routeVersion) return;
    if (e.message !== "未登录") {
      if (p !== currentPage) $("#main").innerHTML = '<div class="empty">页面加载失败，请稍后重试</div>';
      toast("加载失败，请检查网络后重试", true);
    }
  }
  clearTimeout(timer);
  if (!NO_REFRESH.has(p)) timer = setTimeout(route, 5000);
}
window.addEventListener("hashchange", () => { state.tab = ""; state.page = 1; route(); });

(async () => {
  const r = await fetch("/api/dashboard");
  if (r.status === 401) showLogin();
  else { $("#app").style.display = "flex"; await loadModules(); route(); }
})();
