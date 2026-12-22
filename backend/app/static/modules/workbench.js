registerPage("workbench", "业务工作台", "📋", async () => {
  const tab = state.wbTab || "tasks";
  const tabs = [["tasks", "统一待办"], ["documents", "关联单据"], ["matching", "采购匹配"], ["plan", "采购计划"], ["content", "商品资料"]];
  const views = {tasks:wbTasks, documents:wbDocuments, matching:wbMatching, plan:wbPlan, content:wbContent};
  const body = await (views[tab] || wbTasks)();
  return `<div class="topbar"><div><h1>业务工作台</h1><div class="sub">待办分派、单据追踪与采购核对</div></div></div>
    <div class="tabs workspace-tabs">${tabs.map(([k, label]) => `<button class="${tab === k ? "on" : ""}" onclick="wbTab('${k}')">${label}</button>`).join("")}</div>${body}`;
}, {order: 2, noRefresh: true});

window.wbTab = (tab) => { state.wbTab = tab; route(); };
window.wbOpen = (kind, id) => { state.wbDoc = {kind, id}; state.wbTab = "documents"; route(); };
window.wbSearch = () => { state.wbQuery = $("#wb-query").value; state.wbDoc = null; route(); };
window.wbMatch = (id) => { state.wbPo = id; state.wbTab = "matching"; route(); };

async function wbTasks() {
  const d = await api("/workbench/tasks");
  const sourceId = (r) => `${r.source}-${r.id}`;
  return `<div class="panel"><h3>待处理事项 <span class="pill">${d.rows.length} 项</span></h3>
    ${d.rows.length ? `<table><tr><th>事项</th><th>单据</th><th>原因</th><th>负责人 / 备注</th><th>操作</th></tr>
    ${d.rows.map(r => `<tr><td>${esc(r.label)}</td><td>${esc(r.ref)}</td><td>${esc(r.detail || "-")}</td>
      <td><input id="wb-owner-${sourceId(r)}" placeholder="负责人" value="${esc(r.assignee)}" maxlength="80">
      <input id="wb-note-${sourceId(r)}" placeholder="备注" value="${esc(r.note)}" maxlength="1000"></td>
      <td><div class="row"><button onclick="wbSaveTask('${r.source}',${r.id})">保存</button>
      ${r.source === "purchase" ? `<button class="btn mint" onclick="wbReview(${r.id},'approve')">通过</button>
        <button class="btn ghost" onclick="wbReview(${r.id},'reject')">拒绝</button>` : ""}
      <button class="btn ghost" onclick="location.hash='#/${r.route}'">处理</button></div></td></tr>`).join("")}</table>` : '<div class="empty">暂无待处理事项</div>'}</div>`;
}
window.wbReview = async (id, decision) => {
  if (!confirm(decision === "approve" ? `确认下达采购单 PO-${id}？` : `确认拒绝采购单 PO-${id}？`)) return;
  const r = await api(`/workbench/purchase/${id}/review`, {method:"POST", body:{decision, note:$( `#wb-note-purchase-${id}`).value}});
  toast(r.ok ? "审核已记录" : r.msg || "审核失败", !r.ok); if (r.ok) route();
};
window.wbSaveTask = async (source, id) => {
  const key = `${source}-${id}`;
  const r = await api(`/workbench/tasks/${source}/${id}`, {method:"POST", body:{
    assignee: $(`#wb-owner-${key}`).value, note: $(`#wb-note-${key}`).value}});
  if (!r.ok) return toast(r.msg || "保存失败", true);
  toast("待办信息已保存");
};

async function wbDocuments() {
  const query = state.wbQuery || "";
  const d = await api(`/workbench/documents?q=${encodeURIComponent(query)}`);
  let detail = "";
  if (state.wbDoc) {
    const {kind, id} = state.wbDoc;
    const r = await api(`/workbench/documents/${kind}/${id}`);
    if (r.ok) {
      const a = r.record;
      detail = `<div class="panel"><h3>单据详情</h3><div class="row"><span class="pill">${esc(a.status)}</span>
        <span>编号 ${esc(a.platform_no || a.rma_no || (kind === "purchase" ? `PO-${id}` : `批次-${id}`))}</span>
        ${kind === "purchase" ? `<button onclick="wbMatch(${id})">采购匹配</button>` : ""}</div>
        <table><tr><th>SKU</th><th>商品</th><th>数量</th><th>单价</th></tr>${r.items.map(i =>
          `<tr><td>${esc(i.sku)}</td><td>${esc(i.name)}</td><td>${i.qty}</td><td>${esc(i.price ?? i.cost)}</td></tr>`).join("")}</table>
        <h3>关联单据</h3>${r.related.length ? r.related.map(x => x.type === "task" ?
          `<span class="pill">任务 ${x.id} · ${esc(x.platform)} · ${esc(x.status)}</span>` :
          `<button class="btn ghost" onclick="wbOpen('${x.type}',${x.id})">${esc(x.ref)}</button>`).join("") : '<div class="muted">暂无关联单据</div>'}</div>`;
    }
  }
  return `<div class="panel"><div class="row"><input id="wb-query" placeholder="单据编号或批次名称" value="${esc(query)}">
    <button onclick="wbSearch()">查询</button></div><table><tr><th>类型</th><th>编号</th><th>状态</th><th>操作</th></tr>
    ${d.rows.map(r => `<tr><td>${esc(r.label)}</td><td>${esc(r.ref)}</td><td>${esc(r.status)}</td>
      <td><button class="btn ghost" onclick="wbOpen('${r.type}',${r.id})">查看</button></td></tr>`).join("")}</table></div>${detail}`;
}

async function wbMatching() {
  const docs = await api("/workbench/documents?q=PO-");
  const id = state.wbPo || "";
  const selector = `<div class="panel"><div class="row"><select id="wb-po"><option value="">选择采购单</option>
    ${docs.rows.filter(r => r.type === "purchase").map(r => `<option value="${r.id}" ${String(id) === String(r.id) ? "selected" : ""}>${esc(r.ref)} · ${esc(r.status)}</option>`).join("")}</select>
    <button onclick="wbMatch(Number($('#wb-po').value))">查看匹配</button></div></div>`;
  if (!id) return selector;
  const r = await api(`/workbench/matching/${id}`);
  if (!r.ok) return selector + `<div class="empty">${esc(r.msg)}</div>`;
  const status = {MATCHED:"已匹配", DIFFERENCE:"存在差异", PENDING:"待匹配"}[r.status];
  return selector + `<div class="panel"><h3>PO-${id} <span class="pill">${status}</span></h3>
    <div class="muted">收货/账单与「待办审批」共用同一单据链：收货真入库，账单自动三单匹配。</div>
    <table><tr><th>SKU</th><th>采购数量</th><th>单价</th><th>收货数量</th><th>开票数量</th><th>核对</th></tr>
    ${r.items.map(i => `<tr><td>${esc(i.sku)}</td><td>${i.qty}</td><td>${i.cost}</td><td>${i.received}</td>
      <td>${i.invoiced}</td><td>${i.difference ? "差异" : "正常"}</td></tr>`).join("")}</table>
    <div class="muted">收货凭据 ${r.receipts.map(x => esc(x.reference)).join("、") || "无"} · 账单 ${r.invoices.map(x => esc(x.reference)).join("、") || "无"}</div></div>
    <div class="panel"><h3>登记匹配资料</h3><div class="row"><select id="wb-kind" onchange="wbKindChanged()"><option value="receipts">收货凭据</option><option value="invoices">供应商账单</option></select>
    <input id="wb-ref" placeholder="单据编号"></div><table><tr><th>SKU</th><th>本次数量</th><th class="wb-price">账单单价</th></tr>
    ${r.items.map(i => `<tr><td>${esc(i.sku)}</td><td><input type="number" min="0" step="1" id="wb-qty-${i.item_id}" value="0"></td>
      <td class="wb-price" hidden><input type="number" min="0" step="0.01" id="wb-price-${i.item_id}" value="${i.cost}"></td></tr>`).join("")}</table>
    <button onclick="wbRecord(${id},[${r.items.map(i => i.item_id).join(",")}])">保存登记</button> <button class="btn ghost" onclick="location.hash='#/workflow'">去待办审批看单据链</button></div>`;
}
window.wbKindChanged = () => document.querySelectorAll(".wb-price").forEach(el => { el.hidden = $("#wb-kind").value !== "invoices"; });
window.wbRecord = async (id, items) => {
  const kind = $("#wb-kind").value;
  const lines = items.map(item_id => ({item_id, qty:Number($(`#wb-qty-${item_id}`).value),
    unit_price:$(`#wb-price-${item_id}`).value})).filter(x => x.qty !== 0);
  const r = await api(`/workbench/matching/${id}/${kind}`, {method:"POST", body:{reference:$("#wb-ref").value, lines}});
  if (!r.ok) return toast(r.msg || "登记失败", true);
  toast("登记成功"); route();
};

async function wbPlan() {
  const lead = state.wbLead || 7, cover = state.wbCover || 14;
  const d = await api(`/workbench/plan?lead_days=${lead}&cover_days=${cover}`);
  if (!d.ok) return `<div class="empty">${esc(d.msg)}</div>`;
  return `<div class="panel"><div class="row"><label>采购交期 <input id="wb-lead" type="number" min="1" max="365" value="${lead}"> 天</label>
    <label>覆盖天数 <input id="wb-cover" type="number" min="1" max="365" value="${cover}"> 天</label>
    <button onclick="wbPlanRefresh()">计算计划</button></div>
    <p class="muted">依据近 30 天销量、安全库存、可用库存及已生成采购单计算建议量。</p>
    <div class="row"><label>供应商 <select id="wb-supplier">${d.suppliers.map(s => `<option value="${s.id}">${esc(s.name)}</option>`).join("")}</select></label></div>
    <table><tr><th>SKU</th><th>日均销量</th><th>可用</th><th>在途及待确认</th><th>建议采购</th><th>操作</th></tr>
    ${d.rows.map(r => `<tr><td>${esc(r.sku)}</td><td>${r.daily_sales}</td><td>${r.available}</td><td>${r.inbound}</td><td>${r.suggested}</td>
      <td><button onclick="wbDraft(${r.id})">生成待确认单</button></td></tr>`).join("")}</table></div>`;
}
window.wbPlanRefresh = () => {
  state.wbLead = Number($("#wb-lead").value); state.wbCover = Number($("#wb-cover").value); route();
};
window.wbDraft = async (product_id) => {
  if (!confirm("按当前计划生成待确认采购单？")) return;
  const r = await api("/workbench/plan/draft", {method:"POST", body:{product_id,
    supplier_id:Number($("#wb-supplier").value), lead_days:state.wbLead || 7, cover_days:state.wbCover || 14}});
  toast(r.ok ? `已生成 PO-${r.po_id}` : r.msg || "生成失败", !r.ok); if (r.ok) route();
};

async function wbContent() {
  const d = await api(`/workbench/content?q=${encodeURIComponent(state.wbProductQuery || "")}`);
  const selected = state.wbProduct ? await api(`/workbench/content/${state.wbProduct}`) : null;
  return `<div class="panel"><div class="row"><input id="wb-product-query" placeholder="SKU 或商品名称" value="${esc(state.wbProductQuery || "")}">
    <button onclick="wbContentSearch()">搜索</button><select id="wb-product-select" onchange="wbContentSelect(this.value)"><option value="">选择商品</option>
    ${d.rows.map(p => `<option value="${p.id}" ${p.id === state.wbProduct ? "selected" : ""}>${esc(p.sku)} · ${esc(p.name)}</option>`).join("")}</select></div></div>
    ${selected?.ok ? `<div class="panel"><h3>${esc(selected.product.sku)} · 资料版本</h3>
      <div class="row"><input id="wb-locale" placeholder="语言，如 en-US" value="en-US"><select id="wb-platform"><option value="general">通用</option><option value="amazon">Amazon</option><option value="ozon">Ozon</option><option value="tiktok">TikTok Shop</option><option value="shopee">Shopee</option></select></div>
      <input id="wb-title" placeholder="商品标题" value="${esc(selected.product.name)}"><textarea id="wb-description" placeholder="商品描述"></textarea>
      <button onclick="wbContentSave(${state.wbProduct})">保存新版本</button>
      <table><tr><th>语言</th><th>平台</th><th>版本</th><th>标题</th><th>操作</th></tr>
      ${selected.rows.map(r => `<tr><td>${esc(r.locale)}</td><td>${esc(r.platform)}</td><td>${r.version}</td><td>${esc(r.title)}</td>
        <td><button class="btn ghost" onclick="wbContentCopy(${r.id})">载入编辑</button></td></tr>`).join("")}</table>
      <script type="application/json" id="wb-content-data">${JSON.stringify(selected.rows).replace(/</g, "\\u003c")}</script></div>` : ""}`;
}
window.wbContentSearch = () => { state.wbProductQuery = $("#wb-product-query").value; state.wbProduct = null; route(); };
window.wbContentSelect = (id) => { state.wbProduct = Number(id); route(); };
window.wbContentCopy = (id) => {
  const r = JSON.parse($("#wb-content-data").textContent).find(x => x.id === id);
  $("#wb-locale").value = r.locale; $("#wb-platform").value = r.platform;
  $("#wb-title").value = r.title; $("#wb-description").value = r.description;
};
window.wbContentSave = async (id) => {
  const r = await api(`/workbench/content/${id}`, {method:"POST", body:{locale:$("#wb-locale").value,
    platform:$("#wb-platform").value, title:$("#wb-title").value, description:$("#wb-description").value}});
  toast(r.ok ? `已保存 v${r.version}` : r.msg || "保存失败", !r.ok); if (r.ok) route();
};
