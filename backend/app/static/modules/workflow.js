/* 待办审批 + 采购链路：统一待办 / 多级审批 / 采购计划 / 收货 / 三单匹配 / 应付 / 单据追踪 */
const wfState = { tab: "todos", scope: "all", tracePo: null };
const wfFmt = (ts) => ts ? new Date(ts * 1000).toLocaleString("zh-CN", { hour12: false }) : "-";
const wfBadge = (s, map) => `<span class="badge ${map[s]?.[0] || "b-CANCELLED"}">${map[s]?.[1] || s}</span>`;
const WF_TODO_ST = { OPEN: ["b-OPEN", "待处理"], DONE: ["b-DELIVERED", "已完成"] };
const WF_AP_ST = { PENDING: ["b-PENDING", "审批中"], APPROVED: ["b-DELIVERED", "已通过"], REJECTED: ["b-HIGH", "已驳回"] };

registerPage("workflow", "待办审批", "✅", async () => {
  const ov = await api("/workflow/overview");
  const tabs = [["todos", "📋 统一待办"], ["approvals", "🖊️ 审批"], ["chain", "🧾 采购链路"], ["payables", "💸 应付"]];
  const body = await ({ todos: wfTodos, approvals: wfApprovals, chain: wfChain, payables: wfPayables }[wfState.tab] || wfTodos)();
  return `<div class="topbar"><div><h1>待办审批</h1>
      <div class="sub">待办分派 · 多级审批 · 单据追踪 · 三单匹配</div></div>
      <div class="row"><button class="btn ghost" onclick="wf_sync()">⚡ 同步存量异常</button></div></div>
    <div class="cards">
      <div class="card"><div class="v">${ov.open}</div><div class="t">待处理待办</div></div>
      <div class="card"><div class="v">${ov.mine}</div><div class="t">我的待办</div></div>
      <div class="card"><div class="v ${ov.overdue ? "red" : "mint"}">${ov.overdue}</div><div class="t">已超时</div></div>
      <div class="card"><div class="v">${ov.approvals}</div><div class="t">审批中</div></div>
      <div class="card"><div class="v ${ov.match_exceptions ? "red" : "mint"}">${ov.match_exceptions}</div><div class="t">匹配异常</div></div>
      <div class="card"><div class="v">¥${ov.payables_open}</div><div class="t">未付应付</div></div>
    </div>
    <div class="tabs">${tabs.map(([k, v]) =>
      `<button class="${wfState.tab === k ? "on" : ""}" onclick="wf_tab('${k}')">${v}</button>`).join("")}</div>
    ${body}`;
}, { order: 4, noRefresh: true });

window.wf_tab = (t) => { wfState.tab = t; route(); };
window.wf_sync = async () => { const r = await api("/workflow/sync", { method: "POST", body: {} }); toast(`同步完成：新增 ${r.created} 条，超时提醒 ${r.reminded} 条`); route(); };

async function wfTodos() {
  const d = await api(`/workflow/todos?scope=${wfState.scope}`);
  const rows = d.rows.map(t => `<tr>
    <td>${esc(t.title)}${t.overdue ? ' <span class="badge b-HIGH">已超时</span>' : ""}<div class="muted">${esc(t.detail || "")}</div></td>
    <td>${esc(t.assignee || t.role || "未分派")}</td><td>${wfFmt(t.due_at)}</td>
    <td>${wfBadge(t.status, WF_TODO_ST)}</td>
    <td><button class="btn sm" onclick="wf_done(${t.id})">完成</button>
        <button class="btn sm ghost" onclick="wf_assign(${t.id})">转派</button>
        <button class="btn sm ghost" onclick="wf_history(${t.id})">历史</button></td></tr>`).join("");
  return `<div class="panel"><div class="row" style="margin-bottom:12px">
      <button class="btn sm ${wfState.scope === "all" ? "" : "ghost"}" onclick="wf_scope('all')">全部</button>
      <button class="btn sm ${wfState.scope === "mine" ? "" : "ghost"}" onclick="wf_scope('mine')">我的</button>
      <span class="spacer"></span>
      <input id="wf-new-title" placeholder="新待办标题" style="width:240px">
      <input id="wf-new-assignee" placeholder="负责人" style="width:130px">
      <button class="btn sm" onclick="wf_create()">＋ 新建待办</button>
      <button class="btn sm ghost" onclick="wf_delegate()">设置代理</button></div>
    <table><tr><th>待办</th><th>负责人</th><th>截止</th><th>状态</th><th>操作</th></tr>
    ${rows || '<tr><td colspan="5" class="empty">暂无待办</td></tr>'}</table>
    <div id="wf-history"></div></div>`;
}
window.wf_scope = (s) => { wfState.scope = s; route(); };
window.wf_create = async () => {
  const r = await api("/workflow/todos", { method: "POST", body: { title: $("#wf-new-title").value, assignee: $("#wf-new-assignee").value } });
  toast(r.ok ? "待办已创建" : r.msg, !r.ok); route();
};
window.wf_done = async (id) => { const r = await api(`/workflow/todos/${id}/done`, { method: "POST", body: {} }); toast(r.ok ? "已完成" : r.msg, !r.ok); route(); };
window.wf_assign = async (id) => {
  const who = prompt("转派给（用户名，留空取消）："); if (!who) return;
  await api(`/workflow/todos/${id}/assign`, { method: "POST", body: { assignee: who } }); toast("已转派"); route();
};
window.wf_history = async (id) => {
  const d = await api(`/workflow/todos/${id}/history`);
  $("#wf-history").innerHTML = `<h3>处理历史</h3>` + d.rows.map(h =>
    `<div class="row"><span>${wfFmt(h.ts)}</span><b>${esc(h.actor)}</b><span>${esc(h.action)}</span><span class="muted">${esc(h.note || "")}</span></div>`).join("");
};
window.wf_delegate = async () => {
  const who = prompt("代理人用户名（代理期间可处理你的待办）："); if (!who) return;
  const days = prompt("代理天数：", "7") || "7";
  await api("/workflow/delegates", { method: "POST", body: { delegate: who, days: Number(days) } });
  toast("代理已设置");
};

async function wfApprovals() {
  const d = await api("/workflow/approvals");
  const rows = d.rows.map(a => `<tr><td>${esc(a.title)}</td><td>¥${a.amount}</td>
    <td>${a.steps.map((s, i) => `${i + 1}.${s.label}${a.status === "PENDING" && a.current_step === i + 1 ? "（当前）" : ""}`).join(" → ")}</td>
    <td>${wfBadge(a.status, WF_AP_ST)}</td>
    <td>${a.status === "PENDING" ? `<button class="btn sm" onclick="wf_decide(${a.id},'approve')">通过</button>
      <button class="btn sm ghost" onclick="wf_decide(${a.id},'reject')">驳回</button>` : ""}</td></tr>
    ${a.history.length ? `<tr><td colspan="5" class="muted">${a.history.map(h => `${wfFmt(h.ts)} ${esc(h.actor)} 第${h.step}步 ${h.action === "approve" ? "通过" : "驳回"} ${esc(h.note || "")}`).join("；")}</td></tr>` : ""}`).join("");
  return `<div class="panel"><table><tr><th>审批单</th><th>金额</th><th>流程</th><th>状态</th><th>操作</th></tr>
    ${rows || '<tr><td colspan="5" class="empty">暂无审批</td></tr>'}</table></div>`;
}
window.wf_decide = async (id, action) => {
  const r = await api(`/workflow/approvals/${id}/decide`, { method: "POST", body: { action } });
  toast(r.ok ? "已处理" : r.msg, !r.ok); route();
};

async function wfChain() {
  const [plans, pos] = await Promise.all([api("/workflow/plans"), api("/workflow/pos")]);
  const planRows = plans.rows.map(p => `<tr><td>计划 #${p.id}</td><td>¥${p.total_cost}</td>
    <td>${p.items.map(i => `${esc(i.sku)} ×${i.qty}（30天销 ${i.sold30}）`).join("，")}</td>
    <td>${p.status === "DRAFT" ? `<button class="btn sm" onclick="wf_planConfirm(${p.id})">确认生成采购单</button>`
      : `已生成 PO-${p.po_id}`}</td></tr>`).join("");
  const poRows = pos.rows.map(po => `<tr><td>PO-${po.id}</td><td>${esc(po.supplier)}</td><td>¥${po.total_cost}</td>
    <td>${badge(po.status)}</td>
    <td>${po.items.map(i => `${esc(i.sku)} 收 ${i.received}/${i.qty}`).join("，")}</td>
    <td><button class="btn sm ghost" onclick="wf_trace(${po.id})">追踪</button>
      ${["PLACED", "PARTIAL"].includes(po.status) ? `<button class="btn sm" onclick="wf_receive(${po.id})">收货登记</button>` : ""}
      <button class="btn sm ghost" onclick="wf_bill(${po.id})">登记账单匹配</button></td></tr>`).join("");
  return `<div class="panel"><div class="row" style="margin-bottom:12px"><h3 style="margin:0">采购计划</h3>
      <span class="spacer"></span><button class="btn sm" onclick="wf_planSuggest()">＋ 按近30天销量试算</button></div>
    <table><tr><th>计划</th><th>金额</th><th>明细</th><th>操作</th></tr>
    ${planRows || '<tr><td colspan="4" class="empty">暂无计划</td></tr>'}</table></div>
    <div class="panel"><h3>采购单</h3>
    <table><tr><th>单号</th><th>供应商</th><th>金额</th><th>状态</th><th>收货进度</th><th>操作</th></tr>
    ${poRows || '<tr><td colspan="6" class="empty">暂无采购单</td></tr>'}</table>
    <div id="wf-trace"></div></div>`;
}
window.wf_planSuggest = async () => { const r = await api("/workflow/plans/suggest", { method: "POST", body: {} }); toast(r.id ? `计划 #${r.id} 已生成` : (r.msg || "无需采购")); route(); };
window.wf_planConfirm = async (id) => { const r = await api(`/workflow/plans/${id}/confirm`, { method: "POST", body: {} }); toast(r.ok ? `已生成 PO-${r.po_id} 并进入审批` : r.msg, !r.ok); route(); };
window.wf_receive = async (poId) => {
  const d = await api("/workflow/pos"); const po = d.rows.find(p => p.id === poId);
  const items = [];
  for (const i of po.items) {
    const left = i.qty - i.received; if (left <= 0) continue;
    const v = prompt(`${i.sku} ${i.name} 本次收货数量（还差 ${left}）：`, String(left));
    if (v && Number(v) > 0) items.push({ product_id: i.product_id, qty: Number(v) });
  }
  if (!items.length) return;
  const r = await api(`/workflow/pos/${poId}/receive`, { method: "POST", body: { items } });
  toast(r.ok ? "收货已登记入库" : r.msg, !r.ok); route();
};
window.wf_bill = async (poId) => {
  const d = await api("/workflow/pos"); const po = d.rows.find(p => p.id === poId);
  const items = [];
  for (const i of po.items) {
    const qty = prompt(`${i.sku} 账单数量（已收 ${i.received}）：`, String(i.received || i.qty));
    if (!qty || Number(qty) <= 0) continue;
    const price = prompt(`${i.sku} 账单单价（采购价 ¥${i.cost}）：`, String(i.cost));
    items.push({ product_id: i.product_id, qty: Number(qty), price: Number(price) });
  }
  if (!items.length) return;
  const r = await api(`/workflow/pos/${poId}/supplier_bill`, { method: "POST", body: { items } });
  toast(r.match?.status === "OK" ? "三单匹配通过，已生成应付" : "匹配异常，已进财务待办", r.match?.status !== "OK"); route();
};
window.wf_trace = async (poId) => {
  const d = await api(`/workflow/trace/po/${poId}`);
  const step = (t, body) => `<div class="row" style="align-items:flex-start"><b style="min-width:90px">${t}</b><span>${body || '<span class="muted">暂无</span>'}</span></div>`;
  $("#wf-trace").innerHTML = `<h3>单据追踪 PO-${poId}</h3>
    ${step("采购计划", d.plan ? `#${d.plan.id} ¥${d.plan.total_cost}` : "")}
    ${step("采购单", `${esc(d.po.supplier)} ¥${d.po.total_cost} ${badge(d.po.status)}`)}
    ${step("审批", d.approvals.map(a => `${wfBadge(a.status, WF_AP_ST)} ${a.history.map(h => `${esc(h.actor)} ${h.action === "approve" ? "通过" : "驳回"}`).join("，")}`).join("；"))}
    ${step("收货", d.receipts.map(r => `RC-${r.id} ${r.items.map(i => `${esc(i.sku)}×${i.qty}`).join("，")}`).join("；"))}
    ${step("供应商账单", d.bills.map(b => `#${b.id} ¥${b.total} ${esc(b.status)}`).join("；"))}
    ${step("三单匹配", d.matches.map(m => `${esc(m.status)}${m.diffs.length ? "：" + m.diffs.map(x => esc(x.detail)).join("；") : ""}`).join("；"))}
    ${step("应付", d.payables.map(p => `#${p.id} ¥${p.amount} ${esc(p.status)}`).join("；"))}`;
};

async function wfPayables() {
  const d = await api("/workflow/payables");
  const rows = d.rows.map(p => `<tr><td>#${p.id}</td><td>PO-${p.po_id}</td><td>${esc(p.supplier || "")}</td>
    <td>¥${p.amount}</td><td>${wfFmt(p.due_at)}</td><td>${p.status === "OPEN" ? "未付" : "已付"}</td>
    <td>${p.status === "OPEN" ? `<button class="btn sm" onclick="wf_pay(${p.id})">登记付款</button>` : wfFmt(p.paid_at)}</td></tr>`).join("");
  return `<div class="panel"><h3>应付账款</h3>
    <table><tr><th>编号</th><th>采购单</th><th>供应商</th><th>金额</th><th>到期</th><th>状态</th><th>操作</th></tr>
    ${rows || '<tr><td colspan="7" class="empty">暂无应付，匹配通过后自动生成</td></tr>'}</table></div>`;
}
window.wf_pay = async (id) => { await api(`/workflow/payables/${id}/pay`, { method: "POST", body: {} }); toast("付款已登记"); route(); };
