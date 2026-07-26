/* 售后中心：工单列表/详情操作 + 质检入库 + 次品账 + 统计看板 */
(() => {
  const AS = { view: "tickets", st: "", page: 1, sel: null, kw: "" };
  const TL = { REFUND_ONLY: "仅退款", RETURN_REFUND: "退货退款", EXCHANGE: "换货", RESEND: "补发" };
  const SL = {
    PENDING: ["待审核", "PENDING"], APPROVED: ["已同意·待寄回", "AUDITED"],
    RECEIVED: ["已收货·待质检", "ROUTED"], INSPECTED: ["质检完成", "SHIPPED"],
    REFUNDED: ["已退款", "DELIVERED"], RESENT: ["已换发", "MATCHED"],
    REJECTED: ["已拒绝", "EXCEPTION"], CLOSED: ["已关闭", "CANCELLED"],
    CREATED: ["待出库", "SUGGESTED"], SHIPPED: ["已发货", "SHIPPED"],
    IN_STOCK: ["在次品仓", "PENDING"], SCRAPPED: ["已报废", "CANCELLED"], REPAIRED: ["翻新回补", "DELIVERED"],
    IN_TRANSIT: ["退货在途", "ROUTED"], ARRIVED: ["已到仓", "DELIVERED"],
  };
  const CARRIERS = ["顺丰", "中通", "圆通", "韵达"];
  const asb = (s) => { const [l, c] = SL[s] || [s, "NEW"]; return `<span class="badge b-${c}">${l}</span>`; };
  const money = (v) => "¥" + Number(v || 0).toFixed(2);
  const waited = (t) => {  // 待审核工单显示等待时长，超 30 分钟标红提示 SLA
    if (t.status !== "PENDING" || !t.created_at) return "";
    const min = Math.max(0, Math.round((Date.now() / 1000 - t.created_at) / 60));
    const txt = min >= 60 ? `${Math.floor(min / 60)} 小时 ${min % 60} 分` : `${min} 分钟`;
    return `<div class="muted" style="${min >= 30 ? "color:#E5484D" : ""}">已等待 ${txt}</div>`;
  };

  /* ---------------- 工单视图 ---------------- */

  function cardsHtml(c) {
    return `<div class="cards">
      <div class="card"><div class="v ${c.pending ? "red" : "mint"}">${c.pending}</div><div class="t">待审核工单</div></div>
      <div class="card"><div class="v">${c.processing}</div><div class="t">处理中（寄回/质检/待退款）</div></div>
      <div class="card"><div class="v">${c.today_new}</div><div class="t">今日新增 · 自动 ${c.auto_n} 单</div></div>
      <div class="card"><div class="v">${money(c.refund_total)}</div><div class="t">退款总额 · 今日 ${money(c.refund_today)}</div></div>
      <div class="card"><div class="v ${c.rate > 5 ? "red" : "mint"}">${c.rate}%</div><div class="t">售后率（${c.total}/${c.delivered} 签收单）</div></div>
      <div class="card"><div class="v">${c.avg_hours}h</div><div class="t">平均处理时长</div></div>
    </div>`;
  }

  function viewTabs() {
    const vs = [["tickets", "🧾 工单"], ["qc", "🔍 质检 / 次品"], ["stats", "📊 统计"]];
    return `<div class="tabs">${vs.map(([k, v]) =>
      `<button class="${AS.view === k ? "on" : ""}" onclick="aftersale_view('${k}')">${v}</button>`).join("")}</div>`;
  }

  function actionBtns(t, remaining) {
    const b = [];
    if (t.status === "PENDING") {
      b.push(`<button class="btn sm mint" onclick="aftersale_audit(${t.id},'approve')">一键同意</button>`);
      b.push(`<button class="btn sm red" onclick="aftersale_audit(${t.id},'reject')">拒绝</button>`);
    }
    if (t.status === "APPROVED" && (t.atype === "RETURN_REFUND" || t.atype === "EXCHANGE"))
      b.push(`<button class="btn sm" onclick="aftersale_receive(${t.id})">收货登记</button>`);
    if ((t.status === "APPROVED" && t.atype === "REFUND_ONLY") ||
        (t.status === "INSPECTED" && t.atype === "RETURN_REFUND") ||
        (t.status === "REFUNDED" && remaining > 0))
      b.push(`<input id="as-ref-${t.id}" type="number" step="0.01" value="${remaining}"
        style="width:110px" title="退款金额（可部分退款）">
        <select id="as-refm-${t.id}" title="退款方式">
          ${["原路退回", "平台余额", "银行卡转账"].map(mth => `<option>${mth}</option>`).join("")}
        </select>
        <button class="btn sm mint" onclick="aftersale_refund(${t.id})">退款登记</button>`);
    if (["REFUNDED", "RESENT", "INSPECTED"].includes(t.status))
      b.push(`<button class="btn sm ghost" onclick="aftersale_close(${t.id})">关闭工单</button>`);
    return b.join(" ");
  }

  function inspectForm(tid, items) {
    return `<table><tr><th>SKU</th><th>商品</th><th>退回数量</th><th>良品(回补库存)</th><th>次品(入次品账)</th></tr>
      ${items.map(i => `<tr><td>${esc(i.sku)}</td><td>${esc(i.name)}</td><td>${i.qty}</td>
        <td><input type="number" min="0" max="${i.qty}" value="${i.qty}" style="width:80px"
             data-asg="${tid}" data-pid="${i.product_id}"></td>
        <td><input type="number" min="0" max="${i.qty}" value="0" style="width:80px"
             data-asbad="${tid}" data-pid="${i.product_id}"></td></tr>`).join("")}</table>
      <div class="row" style="margin-top:8px">
        <input id="as-insp-note-${tid}" placeholder="质检备注（可选）" style="flex:1">
        <button class="btn mint sm" onclick="aftersale_inspect(${tid})">提交质检结果</button>
      </div>`;
  }

  async function detailHtml(id) {
    const d = await api(`/aftersale/ticket/${id}`);
    if (!d.ok) return `<div class="panel"><div class="muted">工单不存在</div></div>`;
    const t = d.ticket, o = d.order || {};
    return `<div class="panel">
      <div class="row"><h3>${esc(t.rma_no)} · ${TL[t.atype] || t.atype} ${asb(t.status)}
        ${t.auto ? '<span class="pill">平台推送</span>' : '<span class="pill">手工创建</span>'}</h3>
        <span class="spacer"></span>${actionBtns(t, d.remaining)}
        <button class="btn sm ghost" onclick="aftersale_open(${t.id})">收起</button></div>
      <div class="grid2">
        <div>
          <table>
            <tr><th>关联订单</th><td>${esc(o.platform_no || "-")} · ${esc(o.buyer || "")}（${esc(o.region || "")}）</td></tr>
            <tr><th>收货地址</th><td class="muted">${esc(o.address || "-")}</td></tr>
            <tr><th>签收时间</th><td class="muted">${o.delivered || "-"} · ${esc(o.wh_name || "默认仓")}</td></tr>
            <tr><th>售后理由</th><td>${esc(t.reason)}${t.reject_reason ? ` · <span style="color:#E5484D">拒绝：${esc(t.reject_reason)}</span>` : ""}</td></tr>
            <tr><th>工单金额</th><td><b>${money(t.amount)}</b> · 已退 ${money(t.refund_amount)} · 剩余可退 ${money(d.remaining)}</td></tr>
          </table>
          <h3 style="margin-top:10px">退货明细</h3>
          <table><tr><th>SKU</th><th>商品</th><th>数量</th><th>单价</th></tr>
          ${d.items.map(i => `<tr><td>${esc(i.sku)}</td><td>${esc(i.name)}</td><td>${i.qty}</td><td>${money(i.price)}</td></tr>`).join("")}</table>
          ${t.status === "RECEIVED" ? `<h3 style="margin-top:10px">退货质检</h3>${inspectForm(t.id, d.items)}` : ""}
          ${d.inspections.length ? `<h3 style="margin-top:10px">质检记录</h3>
            <table><tr><th>时间</th><th>SKU</th><th>良品</th><th>次品</th><th>备注</th></tr>
            ${d.inspections.map(i => `<tr><td class="muted">${i.time}</td><td>${esc(i.sku)}</td>
              <td style="color:#02997A">+${i.qty_good}</td><td style="color:#E5484D">${i.qty_bad}</td>
              <td class="muted">${esc(i.note || "")}</td></tr>`).join("")}</table>` : ""}
          ${d.refunds.length ? `<h3 style="margin-top:10px">退款记录</h3>
            <table><tr><th>时间</th><th>金额</th><th>方式</th><th>备注</th></tr>
            ${d.refunds.map(r => `<tr><td class="muted">${r.time}</td><td><b>${money(r.amount)}</b></td>
              <td class="muted">${esc(r.method)}</td><td class="muted">${esc(r.note || "")}</td></tr>`).join("")}</table>` : ""}
          ${d.resends.length ? `<h3 style="margin-top:10px">换发/补发单</h3>
            <table><tr><th>时间</th><th>运单</th><th>明细</th><th>状态</th></tr>
            ${d.resends.map(r => `<tr><td class="muted">${r.time}</td><td>${esc(r.waybill)}</td>
              <td>${r.items.map(i => `<span class="pill">${esc(i.sku)} ×${i.qty}</span>`).join("")}
                ${r.note ? `<div class="muted" style="color:#B77800">${esc(r.note)}</div>` : ""}</td>
              <td>${asb(r.status)}</td></tr>`).join("")}</table>` : ""}
          ${d.returns.length ? `<h3 style="margin-top:10px">退货物流</h3>
            <table><tr><th>寄出时间</th><th>快递</th><th>运单</th><th>状态</th><th>到仓时间</th></tr>
            ${d.returns.map(r => `<tr><td class="muted">${r.time}</td><td>${esc(r.carrier)}</td>
              <td>${esc(r.waybill)}</td><td>${asb(r.status)}</td>
              <td class="muted">${r.arrived || "-"}</td></tr>`).join("")}</table>` : ""}
          ${t.status === "APPROVED" && (t.atype === "RETURN_REFUND" || t.atype === "EXCHANGE")
            && !d.returns.some(r => r.status === "IN_TRANSIT") ? `
            <h3 style="margin-top:10px">买家寄回登记（送达质检仓后自动收货）</h3>
            <div class="row">
              <select id="as-carrier-${t.id}">${CARRIERS.map(c => `<option>${c}</option>`).join("")}</select>
              <input id="as-wb-${t.id}" placeholder="退货运单号" style="flex:1">
              <button class="btn sm" onclick="aftersale_returnWaybill(${t.id})">登记运单</button>
            </div>` : ""}
        </div>
        <div><h3>操作记录</h3><div class="feed">
          ${d.ops.map(op => `<div class="it"><span class="kind aftersale"></span>
            <span class="tm">${op.time}</span>
            <span><b>${esc(op.action)}</b> · ${esc(op.operator)}${op.note ? `<div class="muted">${esc(op.note)}</div>` : ""}</span></div>`).join("")}
        </div>
        <h3 style="margin-top:12px">协商留言</h3>
        <div class="feed">
          ${d.messages.map(msg => `<div class="it"><span class="kind aftersale"></span>
            <span class="tm">${msg.time}</span>
            <span><b>${esc(msg.sender)}</b><div class="muted">${esc(msg.content)}</div></span></div>`).join("")}
          ${d.messages.length ? "" : '<div class="muted" style="padding:6px">暂无留言</div>'}
        </div>
        <div class="row" style="margin-top:8px">
          <input id="as-msg-${t.id}" placeholder="回复买家 / 内部备注" style="flex:1">
          <button class="btn sm" onclick="aftersale_sendMsg(${t.id})">发送</button>
        </div></div>
      </div></div>`;
  }

  async function viewTickets() {
    const [d, st, cand, feed] = await Promise.all([
      api(`/aftersale/list?status=${AS.st}&page=${AS.page}&kw=${encodeURIComponent(AS.kw)}&atype=${AS.tp || ""}`),
      api("/aftersale/stats"),
      api("/aftersale/orders"),
      api("/aftersale/ops"),
    ]);
    const tabs = [["", "全部"], ["PENDING", "待审核"], ["APPROVED", "待寄回"], ["RECEIVED", "待质检"],
      ["INSPECTED", "质检完成"], ["REFUNDED", "已退款"], ["RESENT", "已换发"],
      ["REJECTED", "已拒绝"], ["CLOSED", "已关闭"]];
    const cnt = (k) => (k ? d.counts[k] || 0 : d.counts._all || 0);
    const detail = AS.sel ? await detailHtml(AS.sel) : "";
    return `${cardsHtml(st.cards)}
      <div class="panel"><h3>发起售后（读取已签收订单）</h3>
        <div class="row">
          <select id="as-ord" style="max-width:320px">${cand.rows.map(o =>
            `<option value="${o.id}">${esc(o.platform_no)} · ${esc(o.buyer)} · ${money(o.amount)}</option>`).join("")}</select>
          <select id="as-type">${Object.entries(TL).map(([k, v]) => `<option value="${k}">${v}</option>`).join("")}</select>
          <select id="as-reason">${["质量问题", "不想要", "尺寸不合", "破损", "其他"].map(r => `<option>${r}</option>`).join("")}</select>
          <input id="as-amt" type="number" step="0.01" placeholder="售后金额（默认整单）" style="width:170px">
          <button class="btn mint" onclick="aftersale_createTicket()" ${cand.rows.length ? "" : "disabled"}>创建工单</button>
        </div>
        ${cand.rows.length ? "" : '<div class="muted" style="margin-top:6px">暂无可发起售后的已签收订单，等订单签收后再来。</div>'}
        <div class="muted" style="margin-top:6px">规则：金额 &lt; ¥50 的仅退款将被系统自动同意并秒退；换货/补发同意后自动创建换发出库单并扣减库存。</div>
      </div>
      ${detail}
      <div class="tabs">${tabs.map(([k, v]) =>
        `<button class="${AS.st === k ? "on" : ""}" onclick="aftersale_tab('${k}')">${v}（${cnt(k)}）</button>`).join("")}</div>
      <div class="panel">
        <div class="row" style="margin-bottom:8px">
          <input id="as-kw" placeholder="搜索 RMA / 平台单号 / 买家 / 理由" value="${esc(AS.kw)}"
            style="max-width:280px" onkeydown="if(event.key==='Enter')aftersale_search()">
          <select onchange="aftersale_type(this.value)">
            <option value="">全部类型</option>
            ${Object.entries(TL).map(([k, v]) =>
              `<option value="${k}" ${AS.tp === k ? "selected" : ""}>${v}</option>`).join("")}
          </select>
          <button class="btn ghost sm" onclick="aftersale_search()">搜索</button>
          ${AS.kw ? `<button class="btn ghost sm" onclick="aftersale_clearSearch()">清除</button>` : ""}
          <span class="spacer"></span>
          ${AS.st === "PENDING" && d.rows.length ? `
            <button class="btn mint sm" onclick="aftersale_batchAudit('approve')">批量同意所选</button>
            <button class="btn red sm" onclick="aftersale_batchAudit('reject')">批量拒绝所选</button>` : ""}
        </div>
        <table>
        <tr>${AS.st === "PENDING" ? "<th></th>" : ""}<th>RMA 单号</th><th>类型</th><th>关联订单 / 店铺</th><th>商品</th><th>理由</th><th>金额/已退</th><th>状态</th><th>创建</th><th>操作</th></tr>
        ${d.rows.map(t => `<tr style="cursor:pointer" onclick="aftersale_open(${t.id})">
          ${AS.st === "PENDING" ? `<td onclick="event.stopPropagation()">
            <input type="checkbox" data-asck="${t.id}"></td>` : ""}
          <td><b>${esc(t.rma_no)}</b>${t.auto ? ' <span class="pill">自动</span>' : ""}</td>
          <td>${TL[t.atype] || esc(t.atype)}</td>
          <td>${esc(t.platform_no || "-")}<div class="muted">${esc(t.shop_name || "")} · ${esc(t.buyer || "")}</div></td>
          <td>${t.items.map(i => `<div class="muted">${esc(i.sku)} ×${i.qty}</div>`).join("")}</td>
          <td class="muted">${esc(t.reason)}</td>
          <td>${money(t.amount)}${t.refund_amount ? `<div class="muted">已退 ${money(t.refund_amount)}</div>` : ""}</td>
          <td>${asb(t.status)}${waited(t)}</td>
          <td class="muted">${t.created}</td>
          <td>${t.status === "PENDING"
            ? `<button class="btn sm mint" onclick="event.stopPropagation();aftersale_audit(${t.id},'approve')">同意</button>
               <button class="btn sm red" onclick="event.stopPropagation();aftersale_audit(${t.id},'reject')">拒绝</button>`
            : `<button class="btn sm ghost" onclick="event.stopPropagation();aftersale_open(${t.id})">详情</button>`}</td></tr>`).join("")}
        </table>
        ${d.rows.length ? "" : '<div class="muted" style="padding:20px">该状态下暂无工单。</div>'}
        <div class="pager"><span class="muted">共 ${d.total} 条</span>
          <button class="btn ghost sm" ${AS.page <= 1 ? "disabled" : ""} onclick="aftersale_page(${AS.page - 1})">上一页</button>
          <span>${AS.page}</span>
          <button class="btn ghost sm" ${AS.page * d.size >= d.total ? "disabled" : ""} onclick="aftersale_page(${AS.page + 1})">下一页</button>
        </div></div>
      <div class="panel"><h3>售后最新动态（操作审计）</h3><div class="feed">
        ${feed.rows.slice(0, 12).map(op => `<div class="it"><span class="kind aftersale"></span>
          <span class="tm">${op.time}</span>
          <span><b>${esc(op.rma_no)}</b> ${esc(op.action)} · ${esc(op.operator)}
          ${op.note ? `<span class="muted">${esc(op.note)}</span>` : ""}</span></div>`).join("")}
      </div></div>`;
  }

  /* ---------------- 质检 / 次品视图 ---------------- */

  async function viewQC() {
    const [d, df, rs] = await Promise.all([
      api("/aftersale/list?status=RECEIVED&page=1"),
      api("/aftersale/defects"),
      api("/aftersale/resends"),
    ]);
    const s = df.summary;
    return `<div class="cards">
        <div class="card"><div class="v ${d.total ? "red" : "mint"}">${d.total}</div><div class="t">待质检工单</div></div>
        <div class="card"><div class="v">${s.in_stock}</div><div class="t">次品仓在账（件）</div></div>
        <div class="card"><div class="v">${s.repaired}</div><div class="t">翻新回补（件）</div></div>
        <div class="card"><div class="v">${s.scrapped}</div><div class="t">已报废（件）</div></div>
      </div>
      ${d.rows.map(t => `<div class="panel">
        <div class="row"><h3>${esc(t.rma_no)} · ${TL[t.atype] || t.atype} ${asb(t.status)}</h3>
          <span class="muted">订单 ${esc(t.platform_no || "-")} · ${esc(t.buyer || "")} · 收货 ${t.updated}</span></div>
        ${inspectForm(t.id, t.items)}
      </div>`).join("")}
      ${d.rows.length ? "" : '<div class="panel"><div class="muted" style="padding:16px">当前没有待质检的退货。收货登记后的工单会出现在这里。</div></div>'}
      <div class="panel"><h3>次品账（质检判次品不回补库存，单独记账）</h3>
        <table><tr><th>时间</th><th>RMA</th><th>SKU / 商品</th><th>数量</th><th>仓库</th><th>状态</th><th>备注</th><th>处理</th></tr>
        ${df.rows.map(r => `<tr><td class="muted">${r.time}</td><td>${esc(r.rma_no || "-")}</td>
          <td>${esc(r.sku)}<div class="muted">${esc(r.name)}</div></td><td>${r.qty}</td>
          <td class="muted">${esc(r.wh_name || "-")}</td><td>${asb(r.status)}</td>
          <td class="muted">${esc(r.note || "")}</td>
          <td>${r.status === "IN_STOCK"
            ? `<button class="btn sm mint" onclick="aftersale_defect(${r.id},'repair')">翻新回补</button>
               <button class="btn sm red" onclick="aftersale_defect(${r.id},'scrap')">报废</button>` : ""}</td></tr>`).join("")}
        </table>
        ${df.rows.length ? "" : '<div class="muted" style="padding:16px">次品账为空。</div>'}</div>
      <div class="panel"><h3>换发 / 补发出库单（同意时已扣库存，30 秒后自动交接快递）</h3>
        <table><tr><th>时间</th><th>RMA</th><th>类型</th><th>买家</th><th>明细</th><th>运单</th><th>状态</th></tr>
        ${rs.rows.map(r => `<tr><td class="muted">${r.time}</td><td>${esc(r.rma_no)}</td>
          <td class="muted">${esc(r.type_label)}</td><td class="muted">${esc(r.buyer || "")}</td>
          <td>${r.items.map(i => `<span class="pill">${esc(i.sku)} ×${i.qty}</span>`).join("")}
            ${r.note ? `<div class="muted" style="color:#B77800">${esc(r.note)}</div>` : ""}</td>
          <td>${esc(r.waybill)}</td><td>${asb(r.status)}</td></tr>`).join("")}</table>
        ${rs.rows.length ? "" : '<div class="muted" style="padding:16px">暂无换发/补发记录。</div>'}</div>`;
  }

  /* ---------------- 统计视图 ---------------- */

  function barRows(rows, keyF, nF, unit = " 单") {
    const max = Math.max(...rows.map(nF), 1);
    return rows.map(r => `<div class="row" style="margin:6px 0">
      <span style="width:110px">${esc(keyF(r))}</span>
      <div style="flex:1;background:#EDF1FB;border-radius:6px;height:14px;overflow:hidden">
        <div style="width:${(nF(r) / max * 100).toFixed(1)}%;height:100%;background:#02C39A"></div></div>
      <span class="muted" style="width:80px;text-align:right">${nF(r)}${unit}</span></div>`).join("");
  }

  async function viewStats() {
    const [st, rf, cfg, sm] = await Promise.all([
      api("/aftersale/stats"), api("/aftersale/refunds"),
      api("/aftersale/config"), api("/aftersale/summary"),
    ]);
    const c = st.cards;
    return `<div class="summary">🤖 ${esc(sm.text)}</div>
      ${cardsHtml(c)}
      <div class="grid2">
        <div class="panel"><h3>近 7 天售后工单趋势（${st.trend_labels[0]} ~ ${st.trend_labels[6]}）</h3>
          ${svgLine(st.trend)}</div>
        <div class="panel"><h3>售后理由分布</h3>
          ${st.reasons.length ? barRows(st.reasons, r => r.reason, r => r.n) : '<div class="muted">暂无数据</div>'}
          <h3 style="margin-top:12px">类型分布</h3>
          ${st.types.length ? barRows(st.types, r => r.label, r => r.n) : '<div class="muted">暂无数据</div>'}</div>
      </div>
      <div class="grid2">
        <div class="panel"><h3>按店铺售后率排行</h3>
          <table><tr><th>店铺</th><th>签收单</th><th>售后单</th><th>售后率</th></tr>
          ${st.by_shop.map(r => `<tr><td>${esc(r.shop)}</td><td>${r.delivered}</td><td>${r.tickets}</td>
            <td style="color:${r.rate > 5 ? "#E5484D" : "#02997A"}"><b>${r.rate}%</b></td></tr>`).join("")}</table>
          ${st.by_shop.length ? "" : '<div class="muted" style="padding:14px">暂无数据</div>'}</div>
        <div class="panel"><h3>按 SKU 售后率排行（退货件数/签收件数）</h3>
          <table><tr><th>SKU</th><th>商品</th><th>签收件</th><th>售后件</th><th>售后率</th></tr>
          ${st.by_sku.map(r => `<tr><td>${esc(r.sku)}</td><td class="muted">${esc(r.name)}</td>
            <td>${r.sold}</td><td>${r.ret}</td>
            <td style="color:${r.rate > 8 ? "#E5484D" : "#02997A"}"><b>${r.rate}%</b></td></tr>`).join("")}</table>
          ${st.by_sku.length ? "" : '<div class="muted" style="padding:14px">暂无数据</div>'}
          <h3 style="margin-top:12px">高风险买家（≥2 单售后，建议关注）</h3>
          <table><tr><th>买家</th><th>售后单数</th><th>累计退款</th></tr>
          ${sm.risk_buyers.map(r => `<tr><td>${esc(r.buyer)}</td><td>${r.n}</td>
            <td style="color:#E5484D">${money(r.refunded)}</td></tr>`).join("")}</table>
          ${sm.risk_buyers.length ? "" : '<div class="muted" style="padding:10px">暂无高频售后买家 ✓</div>'}</div>
      </div>
      <div class="grid2">
        <div class="panel"><h3>退款流水（共 ${rf.summary.n} 笔 · ${money(rf.summary.total)}）</h3>
          <h3 style="margin-top:4px;font-size:12px;color:#9AA6C0">近 7 天退款金额</h3>
          ${barRows(rf.by_day.filter(d2 => d2.amount > 0).length ? rf.by_day : [],
                    r => r.day, r => r.amount, " 元")}
          <table><tr><th>时间</th><th>RMA</th><th>店铺 / 买家</th><th>类型</th><th>金额</th><th>备注</th></tr>
          ${rf.rows.slice(0, 20).map(r => `<tr><td class="muted">${r.time}</td><td>${esc(r.rma_no)}</td>
            <td class="muted">${esc(r.shop_name || "-")} · ${esc(r.buyer || "")}</td>
            <td class="muted">${esc(r.type_label)}</td><td><b>${money(r.amount)}</b></td>
            <td class="muted">${esc(r.note || "")}</td></tr>`).join("")}</table>
          ${rf.rows.length ? "" : '<div class="muted" style="padding:14px">暂无退款记录</div>'}</div>
        <div class="panel"><h3>自动化参数（保存后立即生效）</h3>
          <div class="row" style="margin:8px 0"><span style="width:200px">小额秒退阈值（元，仅退款）</span>
            <input id="as-cfg-limit" type="number" step="1" value="${cfg.auto_refund_limit}" style="width:120px"></div>
          <div class="row" style="margin:8px 0"><span style="width:200px">模拟平台推送概率（0~0.5）</span>
            <input id="as-cfg-prob" type="number" step="0.01" value="${cfg.auto_gen_prob}" style="width:120px"></div>
          <div class="row" style="margin:8px 0"><span style="width:200px">审核 SLA 超时告警（分钟）</span>
            <input id="as-cfg-sla" type="number" step="1" value="${cfg.sla_minutes}" style="width:120px"></div>
          <button class="btn mint sm" onclick="aftersale_saveCfg()">保存参数</button>
          <div class="muted" style="margin-top:10px">秒退规则：金额低于阈值的「仅退款」工单由系统自动同意并全额退款；
          推送概率控制定时任务从已签收订单模拟产生售后申请的比例（默认 3%）；
          待审核超过 SLA 时限的工单会推送到「AI 决策 · 告警中心」。</div>
          <h3 style="margin-top:14px">数据导出</h3>
          <div class="row" style="margin-top:8px">
            <a class="btn ghost sm" href="/api/aftersale/export/tickets.csv" download>⬇ 工单明细 CSV</a>
            <a class="btn ghost sm" href="/api/aftersale/export/refunds.csv" download>⬇ 退款流水 CSV</a>
          </div></div>
      </div>`;
  }

  /* ---------------- 注册与动作 ---------------- */

  registerPage("aftersale", "售后中心", "🔄", async () => {
    let body;
    if (AS.view === "qc") body = await viewQC();
    else if (AS.view === "stats") body = await viewStats();
    else body = await viewTickets();
    return `<div class="topbar"><div><h1>售后中心</h1>
        <div class="sub">RMA 工单 · 小额秒退 · 退货质检入库 · 换货补发 · 售后率看板</div></div>
      <div class="row"><button class="btn ghost sm" onclick="aftersale_refresh()">↻ 刷新</button></div></div>
      ${viewTabs()}${body}`;
  }, { order: 11, noRefresh: true });

  window.aftersale_view = (v) => { AS.view = v; AS.sel = null; route(); };
  window.aftersale_tab = (s) => { AS.st = s; AS.page = 1; AS.sel = null; route(); };
  window.aftersale_page = (p) => { AS.page = Math.max(1, p); route(); };
  window.aftersale_open = (id) => { AS.sel = AS.sel === id ? null : id; route(); };
  window.aftersale_refresh = () => route();

  window.aftersale_search = () => {
    const el = document.querySelector("#as-kw");
    AS.kw = el ? el.value.trim() : "";
    AS.page = 1; AS.sel = null;
    route();
  };
  window.aftersale_clearSearch = () => { AS.kw = ""; AS.page = 1; route(); };
  window.aftersale_type = (tp) => { AS.tp = tp; AS.page = 1; AS.sel = null; route(); };

  window.aftersale_batchAudit = async (action) => {
    const ids = [...document.querySelectorAll("input[data-asck]:checked")]
      .map((el) => +el.dataset.asck);
    if (!ids.length) { alert("请先勾选要处理的工单"); return; }
    let note = "";
    if (action === "reject") {
      note = prompt(`确认批量拒绝 ${ids.length} 笔工单？请输入拒绝原因`, "不符合售后政策");
      if (note === null) return;
    }
    const r = await api("/aftersale/batch_audit", { method: "POST", body: { ids, action, note } });
    if (!r.ok) { alert(r.msg || "批量操作失败"); return; }
    if (r.skipped.length) alert(`已处理 ${r.done.length} 笔，跳过 ${r.skipped.length} 笔（状态已变更）`);
    route();
  };

  window.aftersale_createTicket = async () => {
    const oid = +document.querySelector("#as-ord").value;
    const atype = document.querySelector("#as-type").value;
    const reason = document.querySelector("#as-reason").value;
    const amtRaw = document.querySelector("#as-amt").value;
    const body = { order_id: oid, atype, reason };
    if (amtRaw) body.amount = +amtRaw;
    const r = await api("/aftersale/create", { method: "POST", body });
    if (!r.ok) { alert(r.msg || "创建失败"); return; }
    AS.sel = r.id; AS.st = ""; AS.page = 1;
    route();
  };

  window.aftersale_audit = async (id, action) => {
    let note = "";
    if (action === "reject") {
      note = prompt("拒绝原因", "不符合售后政策");
      if (note === null) return;
    }
    const r = await api(`/aftersale/${id}/audit`, { method: "POST", body: { action, note } });
    if (!r.ok) alert(r.msg || "操作失败");
    route();
  };

  window.aftersale_receive = async (id) => {
    const r = await api(`/aftersale/${id}/receive`, { method: "POST", body: {} });
    if (!r.ok) alert(r.msg || "操作失败"); else AS.sel = id;
    route();
  };

  window.aftersale_returnWaybill = async (id) => {
    const wb = document.querySelector(`#as-wb-${id}`);
    const ca = document.querySelector(`#as-carrier-${id}`);
    const r = await api(`/aftersale/${id}/return_waybill`, {
      method: "POST", body: { waybill: wb ? wb.value : "", carrier: ca ? ca.value : "" },
    });
    if (!r.ok) { alert(r.msg || "登记失败"); return; }
    AS.sel = id;
    route();
  };

  window.aftersale_sendMsg = async (id) => {
    const el = document.querySelector(`#as-msg-${id}`);
    if (!el || !el.value.trim()) return;
    const r = await api(`/aftersale/${id}/message`, { method: "POST", body: { content: el.value } });
    if (!r.ok) { alert(r.msg || "发送失败"); return; }
    AS.sel = id;
    route();
  };

  window.aftersale_inspect = async (id) => {
    const results = [];
    document.querySelectorAll(`input[data-asg='${id}']`).forEach((g) => {
      const pid = g.dataset.pid;
      const bad = document.querySelector(`input[data-asbad='${id}'][data-pid='${pid}']`);
      results.push({ product_id: +pid, good: +g.value || 0, bad: bad ? (+bad.value || 0) : 0 });
    });
    const noteEl = document.querySelector(`#as-insp-note-${id}`);
    const r = await api(`/aftersale/${id}/inspect`, {
      method: "POST", body: { results, note: noteEl ? noteEl.value : "" },
    });
    if (!r.ok) { alert(r.msg || "质检提交失败"); return; }
    AS.sel = id;
    route();
  };

  window.aftersale_refund = async (id) => {
    const el = document.querySelector(`#as-ref-${id}`);
    const mel = document.querySelector(`#as-refm-${id}`);
    const amount = el ? +el.value : 0;
    const method = mel ? mel.value : "原路退回";
    const r = await api(`/aftersale/${id}/refund`, { method: "POST", body: { amount, method } });
    if (!r.ok) { alert(r.msg || "退款失败"); return; }
    AS.sel = id;
    route();
  };

  window.aftersale_close = async (id) => {
    const r = await api(`/aftersale/${id}/close`, { method: "POST", body: {} });
    if (!r.ok) alert(r.msg || "关闭失败");
    route();
  };

  window.aftersale_defect = async (id, action) => {
    const r = await api(`/aftersale/defects/${id}/handle`, { method: "POST", body: { action } });
    if (!r.ok) alert(r.msg || "处理失败");
    route();
  };

  window.aftersale_saveCfg = async () => {
    const r = await api("/aftersale/config", {
      method: "POST",
      body: {
        auto_refund_limit: +document.querySelector("#as-cfg-limit").value,
        auto_gen_prob: +document.querySelector("#as-cfg-prob").value,
        sla_minutes: +document.querySelector("#as-cfg-sla").value,
      },
    });
    alert(r.ok ? "已保存，立即生效" : (r.msg || "保存失败"));
    route();
  };
})();
