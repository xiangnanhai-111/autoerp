/* 财务闭环：应收结算 / 到岸成本 / 供应商 / 商品资料与批量（登记类，不真实收款打款） */
const fcState = { tab: "recv" };
const fcFmt = (ts) => ts ? new Date(ts * 1000).toLocaleString("zh-CN", { hour12: false }) : "-";
const FC_ST = { OPEN: "待结算", MATCHED: "已核对", DIFF: "结算差异", PARTIAL: "部分回款", RECEIVED: "已回款" };

registerPage("finclose", "财务闭环", "🧮", async () => {
  const ov = await api("/finclose/overview");
  const tabs = [["recv", "💵 应收结算"], ["landed", "🚢 到岸成本"], ["suppliers", "🏭 供应商"], ["products", "🧺 商品资料"]];
  const body = await ({ recv: fcRecv, landed: fcLanded, suppliers: fcSuppliers, products: fcProducts }[fcState.tab] || fcRecv)();
  return `<div class="topbar"><div><h1>财务闭环</h1>
      <div class="sub">应收结算 · 到岸成本 · 供应商表现（登记核对，不真实收款）</div></div>
      <div class="row"><button class="btn ghost" onclick="fc_sync()">⚡ 同步结算与退款</button></div></div>
    <div class="cards">
      <div class="card"><div class="v">¥${ov.receivable_open}</div><div class="t">未回款应收</div></div>
      <div class="card"><div class="v ${ov.diff_n ? "red" : "mint"}">${ov.diff_n}</div><div class="t">结算差异</div></div>
      <div class="card"><div class="v">¥${ov.collected}</div><div class="t">已登记回款</div></div>
      <div class="card"><div class="v">¥${ov.landed_total}</div><div class="t">到岸成本分摊</div></div>
      <div class="card"><div class="v">${ov.suppliers}</div><div class="t">供应商</div></div>
    </div>
    <div class="tabs">${tabs.map(([k, v]) =>
      `<button class="${fcState.tab === k ? "on" : ""}" onclick="fc_tab('${k}')">${v}</button>`).join("")}</div>
    ${body}`;
}, { order: 7, noRefresh: true });

window.fc_tab = (t) => { fcState.tab = t; route(); };
window.fc_sync = async () => {
  const r = await api("/finclose/settlements/sync", { method: "POST", body: {} });
  toast(`同步完成：应收 ${r.receivables} 笔，差异 ${r.diffs} 笔，退款关联 ${r.refund_links} 笔`); route();
};

async function fcRecv() {
  const [d, refunds] = await Promise.all([api("/finclose/receivables"), api("/finclose/refunds")]);
  const rows = d.rows.map(r => `<tr>
    <td>${esc(r.platform_no)}<div class="muted">${esc(r.shop_name || "")}</div></td>
    <td>¥${r.expected}</td><td>${r.settled == null ? "-" : "¥" + r.settled}</td>
    <td class="${r.diff ? "red" : ""}">${r.diff == null ? "-" : "¥" + r.diff}</td>
    <td>¥${r.collected}${r.refund_n ? `<div class="muted">退款 ${r.refund_n} 笔 ¥${r.refund_amt}</div>` : ""}</td>
    <td><span class="badge ${r.status === "DIFF" ? "b-HIGH" : r.status === "RECEIVED" ? "b-DELIVERED" : "b-OPEN"}">${FC_ST[r.status] || r.status}</span></td>
    <td>${r.status === "DIFF" ? `<button class="btn sm" onclick="fc_resolve(${r.id})">接受差异</button>` : ""}
        ${r.status !== "RECEIVED" ? `<button class="btn sm ghost" onclick="fc_collect(${r.id})">登记回款</button>` : ""}</td></tr>`).join("");
  const refundRows = refunds.rows.map(r => `<tr><td>${esc(r.rma_no || "")}</td><td>${esc(r.platform_no || "")}</td>
    <td>¥${r.amount}</td><td>${r.receivable_id ? "应收 #" + r.receivable_id + "（" + (FC_ST[r.recv_status] || r.recv_status || "") + "）" : "未关联应收"}</td>
    <td>${fcFmt(r.created_at)}</td></tr>`).join("");
  return `<div class="panel"><div class="row" style="margin-bottom:12px"><h3 style="margin:0">应收与结算核对</h3>
      <span class="spacer"></span>
      <input id="fc-pno" placeholder="平台单号" style="width:200px">
      <input id="fc-settled" placeholder="平台结算额" type="number" step="0.01" style="width:150px">
      <input id="fc-fee" placeholder="费用" type="number" step="0.01" style="width:110px">
      <button class="btn sm" onclick="fc_register()">登记结算账单</button></div>
    <table><tr><th>订单</th><th>应收</th><th>平台结算</th><th>差异</th><th>已回款</th><th>状态</th><th>操作</th></tr>
    ${rows || '<tr><td colspan="7" class="empty">暂无应收，点右上同步结算</td></tr>'}</table></div>
    <div class="panel"><h3>售后退款关联</h3>
    <table><tr><th>售后单</th><th>原订单</th><th>退款</th><th>关联结算</th><th>时间</th></tr>
    ${refundRows || '<tr><td colspan="5" class="empty">暂无退款关联</td></tr>'}</table></div>`;
}
window.fc_register = async () => {
  const r = await api("/finclose/settlements/register", { method: "POST", body: {
    platform_no: $("#fc-pno").value, settled: Number($("#fc-settled").value),
    fee: Number($("#fc-fee").value || 0) } });
  toast(r.ok ? (r.todo_created ? "结算差异已进财务待办" : "结算已核对") : r.msg, !r.ok || r.todo_created);
  route();
};
window.fc_collect = async (id) => {
  const v = prompt("本次回款金额（登记，不真实收款）："); if (!v) return;
  const r = await api(`/finclose/receivables/${id}/collect`, { method: "POST", body: { amount: Number(v) } });
  toast(r.ok ? "回款已登记" : r.msg, !r.ok); route();
};
window.fc_resolve = async (id) => {
  const r = await api(`/finclose/receivables/${id}/resolve`, { method: "POST", body: { action: "accept" } });
  toast(r.ok ? "差异已接受，待办已关闭" : r.msg, !r.ok); route();
};

async function fcLanded() {
  const [pos, batches] = await Promise.all([api("/finclose/landed/pos"), api("/finclose/landed")]);
  const rows = batches.rows.map(b => `<tr><td>${esc(b.batch_no)}</td><td>PO-${b.po_id}</td>
    <td>运费 ¥${b.freight} · 关税 ¥${b.duty} · 其他 ¥${b.other}</td><td>¥${b.total}</td>
    <td>${b.items.map(i => `${esc(i.sku)} ¥${i.allocated}（+¥${i.unit_extra}/件）`).join("，")}</td>
    <td>${fcFmt(b.created_at)}</td></tr>`).join("");
  return `<div class="panel"><h3>到岸成本分摊</h3>
    <div class="row" style="flex-wrap:wrap;gap:10px">
      <select id="fc-po">${pos.rows.map(p => `<option value="${p.id}">PO-${p.id} ${esc(p.supplier)} ¥${p.total_cost}</option>`).join("")}</select>
      <input id="fc-batch" placeholder="批次号（留空自动）" style="width:190px">
      <input id="fc-freight" placeholder="运费" type="number" step="0.01" style="width:120px">
      <input id="fc-duty" placeholder="关税" type="number" step="0.01" style="width:120px">
      <input id="fc-other" placeholder="其他" type="number" step="0.01" style="width:120px">
      <select id="fc-method"><option value="value">按采购金额</option><option value="qty">按数量</option><option value="weight">按重量</option></select>
      <button class="btn sm" onclick="fc_landed()">分摊并重算利润</button></div>
    <table style="margin-top:14px"><tr><th>批次</th><th>采购单</th><th>构成</th><th>合计</th><th>分摊到 SKU</th><th>时间</th></tr>
    ${rows || '<tr><td colspan="6" class="empty">暂无分摊记录</td></tr>'}</table></div>`;
}
window.fc_landed = async () => {
  const r = await api("/finclose/landed", { method: "POST", body: {
    po_id: Number($("#fc-po").value), batch_no: $("#fc-batch").value,
    freight: Number($("#fc-freight").value || 0), duty: Number($("#fc-duty").value || 0),
    other: Number($("#fc-other").value || 0), method: $("#fc-method").value } });
  toast(r.ok ? `已分摊 ¥${r.total}，利润已重算` : r.msg, !r.ok); route();
};

async function fcSuppliers() {
  const d = await api("/finclose/suppliers");
  const pct = (v) => v == null ? "-" : v + "%";
  const rows = d.rows.map(s => `<tr><td><b>${esc(s.name)}</b>
      <div class="muted">${esc(s.contact || "")} ${esc(s.note || "")}</div>
      ${s.quotes.length ? `<div class="muted">报价：${s.quotes.map(q => `${esc(q.sku)} ¥${q.price}（MOQ ${q.moq}，${q.lead_days}天）`).join("，")}</div>` : ""}</td>
    <td>${s.lead_days} 天</td><td>${s.moq}</td>
    <td>${s.perf.po_n} 单 · ¥${s.perf.amount}</td>
    <td>${pct(s.perf.ontime_pct)}</td><td>${s.perf.avg_lead_days == null ? "-" : s.perf.avg_lead_days + " 天"}</td>
    <td>${pct(s.perf.price_diff_pct)}</td><td>${pct(s.perf.match_exception_pct)}</td>
    <td><button class="btn sm ghost" onclick="fc_profile(${s.id},${s.lead_days},${s.moq})">档案</button>
        <button class="btn sm ghost" onclick="fc_quote(${s.id})">加报价</button></td></tr>`).join("");
  return `<div class="panel"><div class="row" style="margin-bottom:12px"><h3 style="margin:0">供应商与交付表现</h3>
      <span class="spacer"></span><input id="fc-sup-name" placeholder="新供应商名称" style="width:200px">
      <button class="btn sm" onclick="fc_supplier()">＋ 新增供应商</button></div>
    <table><tr><th>供应商</th><th>交期</th><th>MOQ</th><th>采购</th><th>准时率</th><th>平均交期</th><th>价差率</th><th>匹配异常率</th><th>操作</th></tr>
    ${rows || '<tr><td colspan="9" class="empty">暂无供应商</td></tr>'}</table></div>`;
}
window.fc_supplier = async () => {
  const r = await api("/finclose/suppliers", { method: "POST", body: { name: $("#fc-sup-name").value } });
  toast(r.ok ? "供应商已新增" : r.msg, !r.ok); route();
};
window.fc_profile = async (id, lead, moq) => {
  const l = prompt("交期（天）：", lead); if (!l) return;
  const m = prompt("最小起订量 MOQ：", moq); if (!m) return;
  const contact = prompt("联系人（可留空）：", "") || "";
  await api(`/finclose/suppliers/${id}/profile`, { method: "POST",
    body: { lead_days: Number(l), moq: Number(m), contact } });
  toast("档案已保存，采购计划试算会用新交期/MOQ"); route();
};
window.fc_quote = async (id) => {
  const sku = prompt("商品 SKU："); if (!sku) return;
  const price = prompt("报价（元）："); if (!price) return;
  const moq = prompt("最小起订量：", "1") || "1";
  const lead = prompt("交期（天）：", "7") || "7";
  const r = await api(`/finclose/suppliers/${id}/quotes`, { method: "POST",
    body: { sku, price: Number(price), moq: Number(moq), lead_days: Number(lead) } });
  toast(r.ok ? "报价已保存" : r.msg, !r.ok); route();
};

async function fcProducts() {
  const [d, tasks] = await Promise.all([api("/finclose/products/completeness"), api("/finclose/batch_tasks")]);
  const rows = d.rows.map(p => `<tr><td><input type="checkbox" class="fc-pick" value="${p.id}"></td>
    <td>${esc(p.sku)}</td><td>${esc(p.name || "")}</td><td>${esc(p.category || "-")}</td>
    <td>¥${p.cost} / ¥${p.price}</td>
    <td><b class="${p.score < 70 ? "red" : "mint"}">${p.score}%</b>${p.missing.length ? `<div class="muted">缺 ${p.missing.join("、")}</div>` : ""}</td></tr>`).join("");
  const taskRows = tasks.rows.map(t => `<tr><td>${esc(t.title)}</td><td>${t.done}/${t.total}</td>
    <td>${t.status === "DONE" ? "已完成" : "进行中"}</td><td>${fcFmt(t.finished_at || t.created_at)}</td></tr>`).join("");
  return `<div class="panel"><div class="row" style="margin-bottom:12px;flex-wrap:wrap;gap:10px">
      <h3 style="margin:0">商品资料完整度（平均 ${d.avg_score}%）</h3><span class="spacer"></span>
      <input id="fc-cat" placeholder="批量类目" style="width:140px">
      <input id="fc-safety" placeholder="安全库存" type="number" style="width:130px">
      <input id="fc-pricepct" placeholder="售价调整 %" type="number" step="0.1" style="width:140px">
      <button class="btn sm" onclick="fc_batch()">批量维护所选</button></div>
    <table><tr><th></th><th>SKU</th><th>名称</th><th>类目</th><th>成本 / 售价</th><th>完整度</th></tr>
    ${rows || '<tr><td colspan="6" class="empty">暂无商品</td></tr>'}</table></div>
    <div class="panel"><h3>批量任务记录</h3>
    <table><tr><th>任务</th><th>进度</th><th>状态</th><th>时间</th></tr>
    ${taskRows || '<tr><td colspan="4" class="empty">暂无批量任务</td></tr>'}</table></div>`;
}
window.fc_batch = async () => {
  const ids = [...document.querySelectorAll(".fc-pick:checked")].map(el => Number(el.value));
  if (!ids.length) return toast("先勾选商品", true);
  const r = await api("/finclose/products/batch", { method: "POST", body: { ids,
    category: $("#fc-cat").value, safety_stock: $("#fc-safety").value,
    price_pct: $("#fc-pricepct").value } });
  toast(r.ok ? `批量维护完成 ${r.done}/${r.total}` : r.msg, !r.ok); route();
};
