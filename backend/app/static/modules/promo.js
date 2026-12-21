/* 促销引擎 页面：活动列表+新建/编辑、优惠券、效果分析、大促日历 */

const PROMO_ST = {
  PENDING: ["未开始", "b-SUGGESTED"], ACTIVE: ["进行中", "b-DELIVERED"],
  ENDED: ["已结束", "b-CANCELLED"], DISABLED: ["停用", "b-EXCEPTION"],
  UNUSED: ["未使用", "b-NEW"], USED: ["已使用", "b-MATCHED"], EXPIRED: ["已作废", "b-CANCELLED"],
};
const promo_badge = (s) => {
  const [label, cls] = PROMO_ST[s] || [s, "b-PENDING"];
  return `<span class="badge ${cls}">${label}</span>`;
};
const PROMO_TYPES = [
  ["FULL_REDUCE", "满减"], ["FULL_GIFT", "满赠"],
  ["NTH_DISCOUNT", "第N件N折"], ["DIRECT_CUT", "单品直降"],
];
const promo_typeLabel = (k) => (PROMO_TYPES.find(([a]) => a === k) || [k, k])[1];

const promo_cache = { camps: [], shops: [], skus: [], editId: 0 };

/* 活动参数摘要（人话描述规则） */
function promo_ruleText(c) {
  const p = c.params || {};
  if (c.ptype === "FULL_REDUCE") return `满 ¥${p.threshold} 减 ¥${p.off}`;
  if (c.ptype === "FULL_GIFT") return `满 ¥${p.threshold} 赠 ${esc(p.gift_sku)} ×${p.gift_qty}`;
  if (c.ptype === "NTH_DISCOUNT") return `第 ${p.nth} 件 ${p.pct} 折`;
  if (c.ptype === "DIRECT_CUT") return `单品直降 ¥${p.cut}`;
  return "-";
}

/* ---------------- Tab 1：活动管理 ---------------- */
async function promo_rCamps() {
  const stFilter = state.promoCampSt || "";
  const [d, g] = await Promise.all([
    api(`/promo/campaigns${stFilter ? `?status=${stFilter}` : ""}`), api("/promo/gifts")]);
  promo_cache.camps = d.rows; promo_cache.shops = d.shops; promo_cache.skus = d.skus;
  promo_cache.editId = 0;
  setTimeout(() => { try { promo_typeChanged(); } catch (e) { /* 表单未挂载 */ } }, 0);
  const shopOpts = `<option value="">全店通用</option>` +
    d.shops.map(s => `<option value="${s.id}">${esc(s.name)}</option>`).join("");
  const skuOpts = `<option value="">（选择 SKU）</option>` +
    d.skus.map(p => `<option value="${esc(p.sku)}">${esc(p.sku)} ${esc(p.name)}（¥${p.price}）</option>`).join("");

  return `
  <div class="grid2">
    <div class="panel"><h3>活动列表（${d.rows.length}）
      <button class="btn sm ghost" style="float:right" onclick="promo_scanNow()">⟳ 立即扫描命中</button></h3>
      <div class="row" style="margin-bottom:8px">${[["", "全部"], ["ACTIVE", "进行中"], ["PENDING", "未开始"],
        ["ENDED", "已结束"], ["DISABLED", "停用"]].map(([k, v]) =>
        `<button class="btn sm ${stFilter === k ? "mint" : "ghost"}" onclick="promo_campSt('${k}')">${v}</button>`).join("")}</div>
      <table><tr><th>活动</th><th>类型/规则</th><th>范围</th><th>时间</th><th>状态</th><th>命中/优惠</th><th>操作</th></tr>
      ${d.rows.map(c => `<tr>
        <td><b>${esc(c.name)}</b></td>
        <td><span class="pill">${esc(c.ptype_label)}</span><div class="muted">${promo_ruleText(c)}</div></td>
        <td class="muted">${esc(c.shop_name)}<div>${esc(c.sku_label)}</div></td>
        <td class="muted">${esc(c.period)}</td>
        <td>${promo_badge(c.status)}</td>
        <td>${c.hits} 单<div class="muted">优惠 ¥${c.discount}${c.gift_n ? ` · 赠 ${c.gift_n} 件` : ""}</div></td>
        <td><button class="btn sm ghost" onclick="promo_editCamp(${c.id})">编辑</button>
            <button class="btn sm ${c.enabled ? "red" : "mint"}" onclick="promo_toggleCamp(${c.id})">${c.enabled ? "停用" : "启用"}</button>
            ${c.hits ? "" : `<button class="btn sm ghost" onclick="promo_delCamp(${c.id})">删除</button>`}</td>
      </tr>`).join("")}</table>
      ${d.rows.length ? "" : '<div class="muted" style="padding:16px">暂无活动，请在右侧新建。</div>'}
    </div>

    <div class="panel"><h3 id="promo-form-title">新建活动</h3>
      <div style="display:grid;gap:8px">
        <input id="promo-c-name" placeholder="活动名称（如：全店满199减30）">
        <div class="row">
          <select id="promo-c-type" onchange="promo_typeChanged()">
            ${PROMO_TYPES.map(([k, v]) => `<option value="${k}">${v}</option>`).join("")}
          </select>
          <select id="promo-c-shop">${shopOpts}</select>
        </div>
        <div class="row">
          <span class="muted">开始</span><input id="promo-c-start" type="datetime-local">
          <span class="muted">结束</span><input id="promo-c-end" type="datetime-local">
        </div>
        <div class="row" id="promo-f-sku"><span class="muted">适用SKU</span>
          <select id="promo-c-sku" style="flex:1">${skuOpts}</select></div>
        <div class="row" id="promo-f-full"><span class="muted">满</span>
          <input id="promo-c-threshold" type="number" placeholder="199" style="width:90px">
          <span class="muted" id="promo-f-off-l">减</span>
          <input id="promo-c-off" type="number" placeholder="30" style="width:90px"><span class="muted">元</span></div>
        <div class="row" id="promo-f-gift"><span class="muted">赠品</span>
          <select id="promo-c-gsku" style="flex:1">${skuOpts}</select>
          <span class="muted">×</span><input id="promo-c-gqty" type="number" value="1" style="width:60px"></div>
        <div class="row" id="promo-f-nth"><span class="muted">第</span>
          <input id="promo-c-nth" type="number" placeholder="2" style="width:70px"><span class="muted">件</span>
          <input id="promo-c-pct" type="number" step="0.1" placeholder="5" style="width:70px"><span class="muted">折</span></div>
        <div class="row" id="promo-f-cut"><span class="muted">直降</span>
          <input id="promo-c-cut" type="number" placeholder="20" style="width:90px"><span class="muted">元</span></div>
        <div class="row">
          <button class="btn mint" onclick="promo_saveCamp()" id="promo-save-btn">创建活动</button>
          <button class="btn ghost" onclick="promo_resetForm()">重置</button>
        </div>
        <div class="muted" id="promo-form-msg"></div>
      </div>

      <h3 style="margin-top:16px">活动试算器（验证订单会命中哪些活动）</h3>
      <div style="display:grid;gap:8px">
        <div class="row">
          <span class="muted">金额¥</span><input id="promo-s-amt" type="number" placeholder="留空按明细算" style="width:110px">
          <select id="promo-s-shop"><option value="">不限店铺</option>${shopOpts.replace('<option value="">全店通用</option>', "")}</select>
        </div>
        <div class="row">
          <select id="promo-s-sku" style="flex:1">${skuOpts}</select>
          <span class="muted">×</span><input id="promo-s-qty" type="number" value="1" style="width:60px">
          <button class="btn sm" onclick="promo_simulate()">试算</button>
        </div>
        <div id="promo-sim-out" class="muted"></div>
      </div>
    </div>
  </div>

  <div class="panel"><h3>满赠自动执行记录（定时扫描 AUDITED 订单，命中即登记赠品明细）
      ${g.rows.some(r => !r.stock_deducted)
        ? '<button class="btn sm ghost" style="float:right" onclick="promo_deductAll()">📦 批量出库全部待扣减</button>' : ""}</h3>
    <table><tr><th>时间</th><th>订单</th><th>活动</th><th>赠品</th><th>数量</th><th>成本</th><th>库存扣减</th></tr>
    ${g.rows.map(r => `<tr>
      <td class="muted">${r.time}</td><td class="muted">${esc(r.platform_no || ("#" + r.order_id))}</td>
      <td>${esc(r.camp_name || "-")}</td>
      <td>${esc(r.gift_sku)} <span class="muted">${esc(r.gift_name || "")}</span></td>
      <td>×${r.gift_qty}</td><td>¥${r.cost}</td>
      <td>${r.stock_deducted ? '<span class="badge b-MATCHED">已出库</span>'
          : `<button class="btn sm ghost" onclick="promo_deductGift(${r.id})">出库扣减</button>`}</td>
    </tr>`).join("")}</table>
    ${g.rows.length ? "" : '<div class="muted" style="padding:16px">暂无满赠记录：订单命中"满X元赠SKU"活动后自动出现在这里。</div>'}
  </div>`;
}

window.promo_typeChanged = () => {
  const t = $("#promo-c-type").value;
  const show = (id, on) => { const el = $(id); if (el) el.style.display = on ? "flex" : "none"; };
  show("#promo-f-full", t === "FULL_REDUCE" || t === "FULL_GIFT");
  const offL = $("#promo-f-off-l"), off = $("#promo-c-off");
  if (offL && off) { const isGift = t === "FULL_GIFT"; offL.style.display = off.style.display = isGift ? "none" : ""; }
  show("#promo-f-gift", t === "FULL_GIFT");
  show("#promo-f-nth", t === "NTH_DISCOUNT");
  show("#promo-f-cut", t === "DIRECT_CUT");
  show("#promo-f-sku", true);
};

window.promo_resetForm = () => {
  promo_cache.editId = 0;
  $("#promo-form-title").textContent = "新建活动";
  $("#promo-save-btn").textContent = "创建活动";
  ["name", "start", "end", "threshold", "off", "gqty", "nth", "pct", "cut"].forEach(k => {
    const el = $(`#promo-c-${k}`); if (el) el.value = k === "gqty" ? "1" : "";
  });
  $("#promo-c-type").value = "FULL_REDUCE"; $("#promo-c-shop").value = "";
  $("#promo-c-sku").value = ""; $("#promo-c-gsku").value = "";
  $("#promo-form-msg").textContent = "";
  promo_typeChanged();
};

window.promo_editCamp = (id) => {
  const c = promo_cache.camps.find(r => r.id === id);
  if (!c) return;
  promo_cache.editId = id;
  $("#promo-form-title").textContent = `编辑活动 #${id}`;
  $("#promo-save-btn").textContent = "保存修改";
  $("#promo-c-name").value = c.name;
  $("#promo-c-type").value = c.ptype;
  $("#promo-c-shop").value = c.shop_id || "";
  $("#promo-c-sku").value = c.sku || "";
  $("#promo-c-start").value = c.start_input;
  $("#promo-c-end").value = c.end_input;
  const p = c.params || {};
  $("#promo-c-threshold").value = p.threshold ?? "";
  $("#promo-c-off").value = p.off ?? "";
  $("#promo-c-gsku").value = p.gift_sku || "";
  $("#promo-c-gqty").value = p.gift_qty ?? 1;
  $("#promo-c-nth").value = p.nth ?? "";
  $("#promo-c-pct").value = p.pct ?? "";
  $("#promo-c-cut").value = p.cut ?? "";
  promo_typeChanged();
  $("#promo-form-msg").textContent = "正在编辑该活动，修改后点击保存。";
};

window.promo_saveCamp = async () => {
  const body = {
    name: $("#promo-c-name").value, ptype: $("#promo-c-type").value,
    shop_id: $("#promo-c-shop").value || null, sku: $("#promo-c-sku").value || null,
    start: $("#promo-c-start").value, end: $("#promo-c-end").value,
    threshold: $("#promo-c-threshold").value, off: $("#promo-c-off").value,
    gift_sku: $("#promo-c-gsku").value, gift_qty: $("#promo-c-gqty").value,
    nth: $("#promo-c-nth").value, pct: $("#promo-c-pct").value, cut: $("#promo-c-cut").value,
  };
  const url = promo_cache.editId ? `/promo/campaigns/${promo_cache.editId}` : "/promo/campaigns";
  const r = await api(url, { method: "POST", body });
  if (r.ok) { promo_cache.editId = 0; route(); }
  else $("#promo-form-msg").innerHTML = `<span style="color:#C81E2B">✗ ${esc(r.msg)}</span>`;
};

window.promo_toggleCamp = async (id) => { await api(`/promo/campaigns/${id}/toggle`, { method: "POST" }); route(); };
window.promo_delCamp = async (id) => {
  if (!confirm("确认删除该活动？仅无命中数据的活动可删除。")) return;
  const r = await api(`/promo/campaigns/${id}/del`, { method: "POST" });
  if (!r.ok) alert(r.msg); route();
};
window.promo_scanNow = async () => {
  const r = await api("/promo/scan", { method: "POST" });
  alert(`扫描完成：新命中 ${r.hits} 笔，登记赠品 ${r.gifts} 笔`); route();
};
window.promo_deductGift = async (id) => {
  const r = await api(`/promo/gifts/${id}/deduct`, { method: "POST" });
  if (!r.ok) alert(r.msg); route();
};
window.promo_deductAll = async () => {
  const r = await api("/promo/gifts/deduct_all", { method: "POST" });
  alert(`批量出库完成：成功 ${r.done} 笔，失败 ${r.failed} 笔` +
    (r.fails && r.fails.length ? "\n" + r.fails.map(f => `GIFT-${f.id} ${f.gift_sku}: ${f.msg}`).join("\n") : ""));
  route();
};
window.promo_campSt = (s) => { state.promoCampSt = s; route(); };
window.promo_simulate = async () => {
  const sku = $("#promo-s-sku").value, qty = +($("#promo-s-qty").value || 1);
  const body = { amount: $("#promo-s-amt").value || 0, shop_id: $("#promo-s-shop").value || null,
    items: sku ? [{ sku, qty }] : [] };
  const r = await api("/promo/simulate", { method: "POST", body });
  const out = $("#promo-sim-out");
  if (!r.ok) { out.innerHTML = `<span style="color:#C81E2B">✗ ${esc(r.msg)}</span>`; return; }
  if (!r.matched.length) { out.innerHTML = `订单 ¥${r.amount}：<b>未命中任何进行中的活动</b>`; return; }
  out.innerHTML = `订单 ¥${r.amount} 命中 ${r.matched.length} 个活动，合计优惠 <b style="color:#027A63">¥${r.total_discount}</b>，
    到手 ¥${r.final_amount}<br>` + r.matched.map(m =>
      `· ${esc(m.name)}（${esc(m.ptype_label)}）${m.discount ? `优惠 ¥${m.discount}` : ""}${m.gift ? ` 赠 ${esc(m.gift.sku)} ×${m.gift.qty}` : ""}`).join("<br>");
};

/* ---------------- Tab 2：优惠券 ---------------- */
async function promo_rCoupons() {
  const [d, lst] = await Promise.all([
    api("/promo/coupons"),
    api(`/promo/coupons/list?code=${encodeURIComponent(state.promoCode || "")}`),
  ]);
  const shopOpts = d.shops.map(s => `<option value="${s.id}">${esc(s.name)}</option>`).join("");
  return `
  <div class="grid2">
    <div class="panel"><h3>券模板</h3>
      <table><tr><th>名称</th><th>类型</th><th>门槛/面额</th><th>有效期</th><th>发放/已领/已用</th><th>操作</th></tr>
      ${d.tpls.map(t => `<tr>
        <td><b>${esc(t.name)}</b>${t.expired ? ' <span class="badge b-CANCELLED">已过期</span>' : ""}</td>
        <td><span class="pill">${esc(t.ctype_label)}</span></td>
        <td class="muted">${t.threshold ? `满¥${t.threshold}` : "无门槛"} / ${esc(t.value_label)}</td>
        <td class="muted">${esc(t.period)}</td>
        <td>${t.total} / ${t.issued} / <b style="color:#027A63">${t.used}</b>
            <div class="muted">剩余可发 ${t.remain}</div></td>
        <td><button class="btn sm mint" ${t.remain ? "" : "disabled"} onclick="promo_issue(${t.id})">发券</button>
            <button class="btn sm ghost" ${t.issued ? "" : "disabled"} onclick="promo_exportCodes(${t.id})">导出</button></td>
      </tr>`).join("")}</table>

      <h3 style="margin-top:16px">新建券模板</h3>
      <div style="display:grid;gap:8px">
        <div class="row">
          <input id="promo-t-name" placeholder="券名称" style="flex:1">
          <select id="promo-t-type"><option value="CASH">满减券</option><option value="DISCOUNT">折扣券</option></select>
        </div>
        <div class="row">
          <span class="muted">门槛¥</span><input id="promo-t-th" type="number" placeholder="100" style="width:80px">
          <span class="muted">面额¥/折扣数</span><input id="promo-t-val" type="number" step="0.1" placeholder="10 或 8.8" style="width:100px">
          <span class="muted">发放量</span><input id="promo-t-total" type="number" placeholder="500" style="width:80px">
        </div>
        <div class="row">
          <span class="muted">有效期</span><input id="promo-t-from" type="datetime-local">
          <span class="muted">至</span><input id="promo-t-to" type="datetime-local">
          <button class="btn mint sm" onclick="promo_createTpl()">创建</button>
        </div>
        <div class="muted" id="promo-tpl-msg"></div>
      </div>
    </div>

    <div>
      <div class="panel"><h3>券码核销</h3>
        <div style="display:grid;gap:8px">
          <div class="row"><input id="promo-r-code" placeholder="券码（如 PM01XXXXXXXX）" style="flex:1"></div>
          <div class="row">
            <span class="muted">订单金额¥</span><input id="promo-r-amt" type="number" placeholder="150" style="width:100px">
            <span class="muted">核销店铺</span><select id="promo-r-shop">${shopOpts}</select>
            <button class="btn mint sm" onclick="promo_redeem()">核销</button>
          </div>
          <div id="promo-redeem-msg" class="muted"></div>
        </div>
      </div>
      <div class="panel"><h3>券成本分摊（按核销店铺）</h3>
        <table><tr><th>店铺</th><th>核销张数</th><th>分摊成本</th></tr>
        ${d.cost_by_shop.map(r => `<tr><td>${esc(r.shop)}</td><td>${r.n}</td>
          <td style="color:#92580A">¥${r.cost}</td></tr>`).join("")}</table>
        ${d.cost_by_shop.length ? "" : '<div class="muted" style="padding:12px">暂无核销记录。</div>'}
      </div>
    </div>
  </div>

  <div class="panel"><h3>券码明细（最近 40 张）
    <input id="promo-q-code" placeholder="按券码搜索" value="${esc(state.promoCode || "")}"
      onchange="promo_searchCode()" style="float:right;width:180px"></h3>
    <table><tr><th>券码</th><th>模板</th><th>状态</th><th>发放时间</th><th>核销时间</th><th>核销金额/成本</th></tr>
    ${lst.rows.map(c => `<tr>
      <td><code>${esc(c.code)}</code></td><td class="muted">${esc(c.tpl_name)}</td>
      <td>${promo_badge(c.status)}</td>
      <td class="muted">${c.issued_time}</td><td class="muted">${c.used_time || "-"}</td>
      <td class="muted">${c.status === "USED" ? `¥${c.order_amount} / 成本 ¥${c.cost}` : "-"}</td>
    </tr>`).join("")}</table>
    ${lst.rows.length ? "" : '<div class="muted" style="padding:16px">暂无券码，先在左侧模板点"发券"。</div>'}
  </div>`;
}

window.promo_searchCode = () => { state.promoCode = $("#promo-q-code").value.trim(); route(); };
window.promo_exportCodes = (tid) => { window.open(`/api/promo/coupons/export?tpl_id=${tid}`, "_blank"); };
window.promo_issue = async (tid) => {
  const n = prompt("本次发券数量（超过剩余量会自动截断）", "20");
  if (!n) return;
  const r = await api(`/promo/coupons/tpl/${tid}/issue`, { method: "POST", body: { count: +n } });
  alert(r.ok ? `${r.msg}\n示例券码：${(r.codes || []).slice(0, 3).join(" , ")}` : "发券失败：" + r.msg);
  route();
};
window.promo_createTpl = async () => {
  const r = await api("/promo/coupons/tpl", { method: "POST", body: {
    name: $("#promo-t-name").value, ctype: $("#promo-t-type").value,
    threshold: $("#promo-t-th").value, value: $("#promo-t-val").value,
    total: $("#promo-t-total").value, valid_from: $("#promo-t-from").value, valid_to: $("#promo-t-to").value,
  }});
  if (r.ok) route();
  else $("#promo-tpl-msg").innerHTML = `<span style="color:#C81E2B">✗ ${esc(r.msg)}</span>`;
};
window.promo_redeem = async () => {
  const r = await api("/promo/coupons/redeem", { method: "POST", body: {
    code: $("#promo-r-code").value, order_amount: $("#promo-r-amt").value || 0,
    shop_id: $("#promo-r-shop").value,
  }});
  $("#promo-redeem-msg").innerHTML = r.ok
    ? `<span style="color:#027A63">✓ ${esc(r.msg)}</span>`
    : `<span style="color:#C81E2B">✗ ${esc(r.msg)}</span>`;
  if (r.ok) setTimeout(route, 1200);
};

/* ---------------- Tab 3：效果分析 ---------------- */
async function promo_rEffect() {
  const d = await api("/promo/effect");
  const maxGmv = Math.max(...d.rows.map(r => r.gmv), 1);
  const drill = state.promoEffId
    ? await api(`/promo/hits?campaign_id=${state.promoEffId}&page=${state.promoHitsPage || 1}`)
    : null;
  const drillName = state.promoEffId
    ? esc((d.rows.find(r => r.id === state.promoEffId) || {}).name || `#${state.promoEffId}`) : "";
  const hp = state.promoHitsPage || 1;
  return `
  <div class="grid2">
    <div class="panel"><h3>近 14 天每日命中订单数</h3>${svgLine(d.daily.hits)}
      <div class="muted">区间：${esc(d.daily.labels[0])} ~ ${esc(d.daily.labels[d.daily.labels.length - 1])}
        · 累计优惠 ¥${d.daily.discount.reduce((a, b) => a + b, 0).toFixed(2)}</div></div>
    <div class="panel"><h3>促销带动效果 · 按店铺</h3>
      <table><tr><th>店铺</th><th>命中订单</th><th>带动GMV</th><th>活动优惠</th><th>券成本分摊</th></tr>
      ${d.by_shop.map(s => `<tr><td>${esc(s.shop)}</td><td>${s.hits}</td><td>¥${s.gmv}</td>
        <td style="color:#92580A">¥${s.discount}</td><td style="color:#92580A">¥${s.coupon_cost}</td></tr>`).join("")}</table>
      ${d.by_shop.length ? "" : '<div class="muted" style="padding:12px">暂无命中数据。</div>'}</div>
  </div>

  <div class="panel"><h3>活动效果总览 · 命中 ${d.total.hits} 单 / 带动 GMV ¥${d.total.gmv} / 投入成本 ¥${d.total.cost}</h3>
    <table><tr><th>活动</th><th>类型</th><th>状态</th><th>命中订单</th><th>带动GMV</th>
      <th>优惠总额</th><th>赠品成本</th><th>ROI（GMV/成本）</th><th></th></tr>
    ${d.rows.map(r => `<tr>
      <td><b>${esc(r.name)}</b><div class="muted">${esc(r.period)}</div></td>
      <td><span class="pill">${esc(r.ptype_label)}</span></td>
      <td>${promo_badge(r.status)}</td>
      <td>${r.hits}</td>
      <td>¥${r.gmv}
        <div style="height:5px;border-radius:3px;background:#EDF2FB;margin-top:4px">
          <div style="height:5px;border-radius:3px;background:#027A63;width:${Math.round(r.gmv / maxGmv * 100)}%"></div>
        </div></td>
      <td style="color:#92580A">¥${r.discount}</td>
      <td style="color:#92580A">¥${r.gift_cost}${r.gift_n ? `<div class="muted">${r.gift_n} 件</div>` : ""}</td>
      <td>${r.roi === null ? '<span class="muted">无成本投入</span>'
          : `<b style="color:${r.roi >= 5 ? "#027A63" : "#C81E2B"}">${r.roi}</b>`}</td>
      <td>${r.hits ? `<button class="btn sm ghost" onclick="promo_showHits(${r.id})">明细</button>` : ""}</td>
    </tr>`).join("")}</table>
    <p class="muted" style="margin-top:8px">ROI = 带动GMV ÷（优惠总额 + 赠品成本），≥5 视为健康（绿色）。命中数据由定时扫描持续累积。</p>
  </div>

  ${drill ? `<div class="panel"><h3>命中明细 · ${drillName}
      <button class="btn sm ghost" style="float:right" onclick="promo_showHits(0)">收起</button></h3>
    <table><tr><th>时间</th><th>订单</th><th>店铺</th><th>订单状态</th><th>订单金额</th><th>优惠金额</th></tr>
    ${drill.rows.map(h => `<tr>
      <td class="muted">${h.time}</td><td>${esc(h.platform_no || ("#" + h.order_id))}</td>
      <td class="muted">${esc(h.shop_name || "-")}</td><td>${badge(h.order_status)}</td>
      <td>¥${h.order_amount}</td><td style="color:#92580A">¥${h.discount_amount}</td>
    </tr>`).join("")}</table>
    <div class="pager"><span class="muted">共 ${drill.total} 条</span>
      <button class="btn ghost sm" ${hp <= 1 ? "disabled" : ""} onclick="promo_hitsPage(${hp - 1})">上一页</button>
      <span>${hp}</span>
      <button class="btn ghost sm" ${hp * drill.size >= drill.total ? "disabled" : ""} onclick="promo_hitsPage(${hp + 1})">下一页</button></div>
  </div>` : ""}`;
}

window.promo_showHits = (id) => { state.promoEffId = id || 0; state.promoHitsPage = 1; route(); };
window.promo_hitsPage = (p) => { state.promoHitsPage = Math.max(1, p); route(); };

/* ---------------- Tab 4：大促日历 ---------------- */
async function promo_rCalendar() {
  const [d, up] = await Promise.all([api("/promo/calendar"), api("/promo/calendar/upcoming?days=90")]);
  const t = d.today;
  const upHtml = up.rows.length
    ? up.rows.map(e => `<div class="it"><span class="kind promo"></span>
        <span class="tm">${e.days_to === 0 ? "进行中" : `${e.days_to} 天后`}</span>
        <span><b>${esc(e.name)}</b>（${esc(e.date_start)}~${esc(e.date_end)}）系数 ×${e.factor}
        <span class="pill">${esc(e.phase)}</span></span></div>`).join("")
    : '<div class="muted" style="padding:12px">未来 90 天内暂无大促节点。</div>';
  return `
  <div class="grid2">
    <div class="panel"><h3>营销日历（每年循环生效）</h3>
      <table><tr><th>节点</th><th>档期(MM-DD)</th><th>大促系数</th><th>来源</th><th></th></tr>
      ${d.rows.map(e => `<tr>
        <td><b>${esc(e.name)}</b>${e.note ? `<div class="muted">${esc(e.note)}</div>` : ""}</td>
        <td class="muted">${esc(e.date_start)} ~ ${esc(e.date_end)}</td>
        <td><b style="color:${e.factor >= 2.5 ? "#C81E2B" : e.factor >= 1.8 ? "#92580A" : "#027A63"}">×${e.factor}</b></td>
        <td>${e.preset ? '<span class="pill">预置</span>' : '<span class="pill">自定义</span>'}</td>
        <td>${e.preset ? "" : `<button class="btn sm red" onclick="promo_delCal(${e.id})">删除</button>`}</td>
      </tr>`).join("")}</table>
    </div>
    <div>
      <div class="panel"><h3>今日系数（供 AI 补货调用）</h3>
        <div class="cards" style="grid-template-columns:1fr 1fr">
          <div class="card"><div class="v ${t.factor > 1 ? "red" : "mint"}">×${t.factor}</div><div class="t">${t.date} 大促系数</div></div>
          <div class="card"><div class="v">${esc(t.phase)}</div><div class="t">${t.event ? esc(t.event) : "无临近大促"}</div></div>
        </div>
        <p class="muted">接口：<code>GET /api/promo/calendar/factor?date=YYYY-MM-DD</code>，
        大促中返回节点系数、开档前 7 天返回预热系数（1+(f-1)×0.5），平时 1.0。AI 补货可将需求预测乘以该系数提前备货。</p>
      </div>
      <div class="panel"><h3>未来 90 天大促预告（备货提前量参考）</h3>
        <div class="feed">${upHtml}</div></div>
      <div class="panel"><h3>新增自定义节点</h3>
        <div style="display:grid;gap:8px">
          <input id="promo-e-name" placeholder="事件名称（如：品牌周年庆）">
          <div class="row">
            <span class="muted">开始</span><input id="promo-e-start" placeholder="MM-DD" style="width:80px">
            <span class="muted">结束</span><input id="promo-e-end" placeholder="MM-DD" style="width:80px">
            <span class="muted">系数</span><input id="promo-e-factor" type="number" step="0.1" value="1.5" style="width:70px">
            <button class="btn mint sm" onclick="promo_addCal()">添加</button>
          </div>
          <div class="muted" id="promo-cal-msg"></div>
        </div>
      </div>
    </div>
  </div>`;
}

window.promo_addCal = async () => {
  const r = await api("/promo/calendar", { method: "POST", body: {
    name: $("#promo-e-name").value, date_start: $("#promo-e-start").value,
    date_end: $("#promo-e-end").value, factor: $("#promo-e-factor").value,
  }});
  if (r.ok) route();
  else $("#promo-cal-msg").innerHTML = `<span style="color:#C81E2B">✗ ${esc(r.msg)}</span>`;
};
window.promo_delCal = async (id) => {
  const r = await api(`/promo/calendar/${id}/del`, { method: "POST" });
  if (!r.ok) alert(r.msg); route();
};

/* ---------------- 页面注册 ---------------- */
window.promo_setTab = (t) => { state.promoTab = t; route(); };

registerPage("promo", "促销引擎", "🎁", async () => {
  const tab = state.promoTab || "camps";
  const ov = await api("/promo/overview");
  const tabs = [["camps", "🎯 活动管理"], ["coupons", "🎟 优惠券"], ["effect", "📈 效果分析"], ["calendar", "📅 大促日历"]];
  let body = "";
  if (tab === "camps") body = await promo_rCamps();
  else if (tab === "coupons") body = await promo_rCoupons();
  else if (tab === "effect") body = await promo_rEffect();
  else body = await promo_rCalendar();
  return `<div class="topbar"><div><h1>促销引擎</h1>
      <div class="sub">满减/满赠/N件N折/直降 · 满赠自动执行 · 券管理核销 · 大促日历驱动 AI 补货</div></div>
      <div class="row"><span class="pill">今日大促系数 ×${ov.factor.factor}${ov.factor.event ? ` · ${esc(ov.factor.event)}` : ""}</span></div></div>
    <div class="cards">
      <div class="card"><div class="v mint">${ov.active}</div><div class="t">进行中活动</div></div>
      <div class="card"><div class="v">${ov.today_hits}</div><div class="t">今日命中订单</div></div>
      <div class="card"><div class="v" style="color:#92580A">¥${ov.total_discount}</div><div class="t">累计优惠（活动+券）</div></div>
      <div class="card"><div class="v" style="color:#92580A">¥${ov.gift_cost}</div><div class="t">赠品成本</div></div>
    </div>
    <div class="tabs">${tabs.map(([k, v]) =>
      `<button class="${tab === k ? "on" : ""}" onclick="promo_setTab('${k}')">${v}</button>`).join("")}</div>
    ${body}`;
}, { order: 13, noRefresh: true });
