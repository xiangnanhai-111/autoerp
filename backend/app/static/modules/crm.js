/* 会员 CRM 页面：客户列表 / RFM 分层看板 / 复购分析 / 黑名单（联动核心审单规则） */

const CRM_SEG_COLORS = {
  "重要价值": "#02C39A", "重要保持": "#1E2761", "重要发展": "#4C6FFF", "重要挽留": "#B77800",
  "一般价值": "#5AB0FF", "一般保持": "#8A94B8", "一般发展": "#9AA6C0", "流失风险": "#E5484D",
};
const CRM_SEGS = Object.keys(CRM_SEG_COLORS);
const crmJs = (s) => esc(s).replace(/'/g, "\\'");  // onclick 单引号参数安全转义

function crmSegPill(seg) {
  if (!seg) return '<span class="muted">-</span>';
  const c = CRM_SEG_COLORS[seg] || "#8A94B8";
  return `<span class="pill" style="color:#fff;background:${c};border-color:${c}">${esc(seg)}</span>`;
}

function crmRfmBadge(c) {
  if (c.r_score == null) return '<span class="muted">未打分</span>';
  const one = (k, v) => `<span class="pill" title="${k} 得分">${k}${v}</span>`;
  return one("R", c.r_score) + one("F", c.f_score) + one("M", c.m_score);
}

function crmTagPills(c, removable) {
  const tags = c.tags || [];
  if (!tags.length) return '<span class="muted">-</span>';
  return tags.map(t => {
    const auto = t.source === "auto";
    const del = removable && !auto
      ? ` <a href="javascript:void(0)" style="color:#E5484D" onclick="crm_delTag(${c.id},'${crmJs(t.tag)}')">×</a>` : "";
    return `<span class="pill" style="${auto ? "background:#EDF1FB" : "background:#FFF6E5"}"
      title="${auto ? "自动标签（同步任务维护）" : "手工标签"}">${auto ? "⚙" : "✎"} ${esc(t.tag)}${del}</span>`;
  }).join(" ");
}

/* ---------------- 客户列表 ---------------- */
async function crmRenderList() {
  const pg = state.crm_page || 1;
  const qs = `search=${encodeURIComponent(state.crm_q || "")}&segment=${encodeURIComponent(state.crm_seg || "")}` +
             `&tag=${encodeURIComponent(state.crm_tag || "")}&sort=${state.crm_sort || "last"}&page=${pg}`;
  const [d, ts] = await Promise.all([api(`/crm/customers?${qs}`), api("/crm/tags/stats")]);
  const sorts = [["last", "最近购买"], ["total", "累计消费"], ["count", "订单数"], ["avg", "客单价"], ["rfm", "RFM总分"], ["first", "首单最早"]];
  const segOpts = ['<option value="">全部分层</option>']
    .concat(CRM_SEGS.map(s => `<option value="${s}" ${state.crm_seg === s ? "selected" : ""}>${s}</option>`)).join("");
  const tagOpts = ['<option value="">全部标签</option>']
    .concat(ts.rows.map(t => `<option value="${esc(t.tag)}" ${state.crm_tag === t.tag ? "selected" : ""}>${esc(t.tag)}（${t.n}）</option>`)).join("");
  return `<div class="panel">
    <div class="row" style="gap:8px;flex-wrap:wrap">
      <input id="crm-q" placeholder="搜索买家名…" value="${esc(state.crm_q || "")}"
        style="padding:7px 10px;border:1px solid #E1E9F8;border-radius:8px"
        onkeydown="if(event.key==='Enter')crm_doSearch()">
      <button class="btn sm" onclick="crm_doSearch()">搜索</button>
      <select onchange="crm_setSeg(this.value)" style="padding:7px;border:1px solid #E1E9F8;border-radius:8px">${segOpts}</select>
      <select onchange="crm_setTag(this.value)" style="padding:7px;border:1px solid #E1E9F8;border-radius:8px">${tagOpts}</select>
      <select onchange="crm_setSort(this.value)" style="padding:7px;border:1px solid #E1E9F8;border-radius:8px">
        ${sorts.map(([k, v]) => `<option value="${k}" ${(state.crm_sort || "last") === k ? "selected" : ""}>按${v}</option>`).join("")}
      </select>
      <span class="spacer"></span>
      <button class="btn ghost sm" onclick="crm_export()">导出 CSV</button>
    </div>
    <table><tr><th>买家</th><th>首单 / 末单</th><th>订单数</th><th>累计消费</th><th>客单价</th>
      <th>常购类目</th><th>地区 / 主渠道</th><th>RFM</th><th>分层</th><th>标签</th><th>操作</th></tr>
    ${d.rows.map(c => `<tr>
      <td><b>${esc(c.buyer)}</b>${c.in_blacklist ? ' <span class="badge b-EXCEPTION">黑名单</span>' : ""}</td>
      <td class="muted">${c.first_str}<br>${c.last_str}</td>
      <td>${c.order_count}</td>
      <td><b>¥${Number(c.total_amount).toFixed(2)}</b><div class="muted">${esc(c.level || "")}</div></td>
      <td class="muted">¥${Number(c.avg_amount).toFixed(2)}</td>
      <td>${esc(c.top_category || "-")}</td>
      <td class="muted">${esc(c.main_region || "-")}<br>${esc(c.main_shop || "-")}</td>
      <td>${crmRfmBadge(c)}</td>
      <td>${crmSegPill(c.segment)}</td>
      <td>${crmTagPills(c, false)}</td>
      <td><button class="btn sm ghost" onclick="crm_open(${c.id})">详情</button>
        ${c.in_blacklist
          ? `<button class="btn sm" onclick="crm_unblack('${crmJs(c.buyer)}')">移出黑名单</button>`
          : `<button class="btn sm red" onclick="crm_black('${crmJs(c.buyer)}')">拉黑</button>`}</td>
    </tr>`).join("")}</table>
    ${d.rows.length ? "" : '<div class="muted" style="padding:20px">暂无客户档案：等待订单产生后由定时任务自动建档，或点右上角「立即同步」。</div>'}
    <div class="pager"><span class="muted">共 ${d.total} 位客户</span>
      <button class="btn ghost sm" ${pg <= 1 ? "disabled" : ""} onclick="crm_setPage(${pg - 1})">上一页</button>
      <span>${pg}</span>
      <button class="btn ghost sm" ${pg * d.size >= d.total ? "disabled" : ""} onclick="crm_setPage(${pg + 1})">下一页</button></div>
  </div>
  ${await crmRenderAudiences()}`;
}

/* ---------------- 客群圈选（保存条件组合 → 实时人数 → 导出名单） ---------------- */
async function crmRenderAudiences() {
  const d = await api("/crm/audiences");
  const segOpts = ['<option value="">分层不限</option>']
    .concat(CRM_SEGS.map(s => `<option value="${s}">${s}</option>`)).join("");
  const tagOpts = ['<option value="">标签不限</option>']
    .concat(["大额买家", "复购客", "高退货率"].map(t => `<option value="${t}">${t}</option>`)).join("");
  const inp = 'style="padding:6px 8px;border:1px solid #E1E9F8;border-radius:8px;width:110px"';
  return `<div class="panel">
    <h3>📣 客群圈选</h3>
    <div class="muted" style="margin-bottom:8px">组合条件圈出目标客群，保存后实时统计人数，可导出名单用于短信/私域触达。</div>
    <div class="row" style="gap:6px;flex-wrap:wrap">
      <input id="crm-aud-name" placeholder="客群名称" ${inp}>
      <select id="crm-aud-seg" style="padding:6px;border:1px solid #E1E9F8;border-radius:8px">${segOpts}</select>
      <select id="crm-aud-tag" style="padding:6px;border:1px solid #E1E9F8;border-radius:8px">${tagOpts}</select>
      <input id="crm-aud-min-total" type="number" placeholder="累计消费≥" ${inp}>
      <input id="crm-aud-min-orders" type="number" placeholder="订单数≥" ${inp}>
      <input id="crm-aud-dormant" type="number" placeholder="沉睡天数>" ${inp}>
      <button class="btn sm ghost" onclick="crm_audPreview()">试算人数</button>
      <button class="btn sm mint" onclick="crm_audSave()">保存客群</button>
      <span id="crm-aud-preview" class="muted"></span>
    </div>
    <table style="margin-top:10px"><tr><th>客群</th><th>圈选条件</th><th>实时人数</th><th>创建时间</th><th>操作</th></tr>
    ${d.rows.map(a => `<tr>
      <td><b>${esc(a.name)}</b></td>
      <td class="muted">${esc(a.summary)}</td>
      <td><b>${a.count}</b> 人</td>
      <td class="muted">${a.created}</td>
      <td><button class="btn sm ghost" onclick="location.href='/api/crm/audiences/${a.id}/export'">导出名单</button>
        <button class="btn sm red" onclick="crm_audDel(${a.id})">删除</button></td>
    </tr>`).join("")}</table>
    ${d.rows.length ? "" : '<div class="muted" style="padding:12px">还没有保存的客群，试试圈选「重要价值 + 累计消费≥500」。</div>'}
  </div>`;
}

/* ---------------- 客户详情 ---------------- */
async function crmRenderDetail(cid) {
  let d;
  try { d = await api(`/crm/customers/${cid}`); } catch (e) { state.crm_detail = null; return ""; }
  const c = d.customer;
  const stTxt = { NEW: "新单", AUDITED: "已审单", ROUTED: "已分仓", SHIPPED: "已发货", DELIVERED: "已签收", EXCEPTION: "异常", CANCELLED: "已取消" };
  return `<div class="panel">
    <div class="row" style="gap:10px;flex-wrap:wrap">
      <button class="btn ghost sm" onclick="crm_back()">← 返回列表</button>
      <h3 style="margin:0">👤 ${esc(c.buyer)}</h3>
      ${crmSegPill(c.segment)} ${crmRfmBadge(c)}
      ${c.in_blacklist ? '<span class="badge b-EXCEPTION">黑名单中</span>' : ""}
      <span class="spacer"></span>
      ${c.in_blacklist
        ? `<button class="btn sm" onclick="crm_unblack('${crmJs(c.buyer)}')">移出黑名单</button>`
        : `<button class="btn sm red" onclick="crm_black('${crmJs(c.buyer)}')">加入黑名单</button>`}
    </div>
    <div class="cards" style="margin-top:12px">
      <div class="card"><div class="v">${c.order_count}</div><div class="t">累计订单</div></div>
      <div class="card"><div class="v">¥${Number(c.total_amount).toFixed(2)}</div><div class="t">累计消费</div></div>
      <div class="card"><div class="v">¥${Number(c.avg_amount).toFixed(2)}</div><div class="t">客单价</div></div>
      <div class="card"><div class="v">${c.days_since ?? "-"}</div><div class="t">距上次购买（天）</div></div>
      <div class="card"><div class="v">¥${Number(c.clv || 0).toFixed(0)}</div><div class="t">预估 3 年价值（CLV）</div></div>
      <div class="card"><div class="v" style="font-size:18px">${esc(c.level || "-")}</div><div class="t">会员等级（按累计消费）</div></div>
      <div class="card"><div class="v" style="font-size:18px">${c.first_str}</div><div class="t">首单日期</div></div>
    </div>
    <div class="grid2" style="margin-top:12px">
      <div>
        <h3>客户画像</h3>
        <table>
          <tr><th>常购类目</th><td>${esc(c.top_category || "-")}</td></tr>
          <tr><th>主要地区</th><td>${esc(c.main_region || "-")}</td></tr>
          <tr><th>主要渠道</th><td>${esc(c.main_shop || "-")}</td></tr>
          <tr><th>RFM 得分</th><td>R=${c.r_score ?? "-"} · F=${c.f_score ?? "-"} · M=${c.m_score ?? "-"}（各 1-5 分）</td></tr>
          <tr><th>标签</th><td>${crmTagPills(c, true)}<br>
            <span class="row" style="margin-top:6px;gap:6px">
            <input id="crm-tag-in" placeholder="新手工标签…" style="padding:5px 8px;border:1px solid #E1E9F8;border-radius:8px;width:130px"
              onkeydown="if(event.key==='Enter')crm_addTag(${c.id})">
            <button class="btn sm mint" onclick="crm_addTag(${c.id})">添加</button></span>
            <span class="muted">⚙ 自动标签由同步任务维护，✎ 手工标签可删除</span></td></tr>
        </table>
        <h3 style="margin-top:14px">品类分布</h3>
        <table><tr><th>类目</th><th>消费金额</th></tr>
          ${d.cat_dist.map(r => `<tr><td>${esc(r.cat)}</td><td>¥${r.amt}</td></tr>`).join("") ||
            '<tr><td colspan="2" class="muted">暂无</td></tr>'}</table>
        <h3 style="margin-top:14px">渠道分布</h3>
        <table><tr><th>店铺</th><th>订单</th><th>金额</th></tr>
          ${d.shop_dist.map(r => `<tr><td>${esc(r.shop)}</td><td>${r.n}</td><td>¥${r.amt}</td></tr>`).join("") ||
            '<tr><td colspan="3" class="muted">暂无</td></tr>'}</table>
      </div>
      <div>
        <h3>消费时间线（最近 ${d.orders.length} 单）</h3>
        <div class="feed">${d.orders.map(o => `<div class="it">
          <span class="tm">${o.created}</span>
          <span><b>¥${o.amount}</b> · ${esc(o.shop || "-")} · ${badge(o.status)}
            <span class="muted">${esc(o.platform_no)}</span>
            ${(o.items || []).map(i => `<span class="pill">${esc(i.sku)} ×${i.qty}</span>`).join(" ")}
            ${o.exception_reason ? `<div class="muted" style="color:#E5484D">${esc(o.exception_reason)}</div>` : ""}
          </span></div>`).join("") || '<div class="muted" style="padding:12px">暂无订单</div>'}</div>
        <h3 style="margin-top:14px">跟进备注</h3>
        <div class="row" style="gap:6px;margin-bottom:8px">
          <input id="crm-note-in" placeholder="记录一条跟进备注（回访/投诉/意向…）"
            style="flex:1;padding:6px 9px;border:1px solid #E1E9F8;border-radius:8px"
            onkeydown="if(event.key==='Enter')crm_addNote(${c.id})">
          <button class="btn sm mint" onclick="crm_addNote(${c.id})">添加</button>
        </div>
        <div class="feed">${(d.notes || []).map(n => `<div class="it">
          <span class="tm">${n.created}</span>
          <span>${esc(n.note)} <span class="muted">· ${esc(n.operator)}</span>
            <a href="javascript:void(0)" style="color:#E5484D" onclick="crm_delNote(${c.id},${n.id})">删除</a>
          </span></div>`).join("") || '<div class="muted" style="padding:8px">暂无备注</div>'}</div>
      </div>
    </div>
  </div>`;
}

/* ---------------- RFM 分层看板 ---------------- */
async function crmRenderRfm() {
  const d = await api("/crm/segments");
  return `<div class="panel" style="padding-bottom:6px">
      <h3>RFM 分层模型说明</h3>
      <div class="muted">R=最近购买距今 · F=购买频次 · M=累计金额，各按全量客户分位数打 1-5 分（得分≥3 记为“高”），
      三维高低组合映射 8 类标准分层。共 ${d.total_n} 位客户 · 会员 GMV ¥${Number(d.total_gmv).toFixed(0)}。点击卡片可跳转对应客户列表。</div>
    </div>
    <div class="cards" style="grid-template-columns:repeat(4,1fr)">
      ${d.rows.map(s => `<div class="card" style="cursor:pointer;border-top:3px solid ${CRM_SEG_COLORS[s.name]}"
          onclick="crm_gotoSeg('${s.name}')">
        <div class="row"><b>${s.name}</b><span class="spacer"></span><span class="pill">${s.rule}</span></div>
        <div class="v" style="margin-top:6px">${s.n}<span style="font-size:13px;color:#9AA6C0"> 人 · ${s.n_pct}%</span></div>
        <div class="t">GMV ¥${Number(s.gmv).toFixed(0)}（占比 ${s.gmv_pct}%）</div>
        <div style="height:6px;background:#EDF1FB;border-radius:3px;margin:6px 0">
          <div style="height:6px;width:${Math.min(100, s.gmv_pct)}%;background:${CRM_SEG_COLORS[s.name]};border-radius:3px"></div></div>
        <div class="muted" style="font-size:12px">${s.desc}</div>
        <div class="muted" style="font-size:12px;margin-top:4px">💡 ${s.advice}</div>
        ${s.top.length ? `<div style="margin-top:6px">${s.top.map(t =>
          `<span class="pill" title="累计消费 ¥${t.total_amount}">${esc(t.buyer)}</span>`).join(" ")}</div>` : ""}
      </div>`).join("")}
    </div>
    ${await crmRenderSnapshots()}
    ${await crmRenderRegions()}`;
}

/* 地区客群分析：主要地区维度的规模与质量对比 */
async function crmRenderRegions() {
  const d = await api("/crm/regions");
  return `<div class="panel"><h3>🗺 地区客群分析（按客户主要地区）</h3>
    <table><tr><th>地区</th><th>客户数</th><th>GMV</th><th>GMV 占比</th><th>平均客单价</th><th>复购率</th><th>重要价值占比</th></tr>
    ${d.rows.map(r => `<tr>
      <td><b>${esc(r.region)}</b></td>
      <td>${r.customers}</td>
      <td>¥${Number(r.gmv).toFixed(0)}</td>
      <td style="width:22%"><div class="row" style="gap:6px"><span>${r.gmv_pct}%</span>
        <div style="flex:1;height:8px;background:#EDF1FB;border-radius:4px">
          <div style="height:8px;width:${Math.min(100, r.gmv_pct)}%;background:#02C39A;border-radius:4px"></div></div></div></td>
      <td class="muted">¥${Number(r.avg_ticket).toFixed(2)}</td>
      <td>${r.repurchase_rate}%</td>
      <td>${r.vip_pct}%</td></tr>`).join("")}</table>
    ${d.rows.length ? "" : '<div class="muted" style="padding:14px">暂无数据</div>'}
  </div>`;
}

/* 分层迁移趋势：每日快照（定时任务落盘），观察各层人数变化 */
async function crmRenderSnapshots() {
  const d = await api("/crm/snapshots?days=14");
  const watch = ["重要价值", "重要保持", "流失风险"];
  const rows = d.series.filter(s => watch.includes(s.segment));
  return `<div class="panel"><h3>分层迁移趋势（近 14 天每日快照）</h3>
    <div class="grid2" style="grid-template-columns:repeat(3,1fr)">
      ${rows.map(s => `<div>
        <div class="row"><b style="color:${CRM_SEG_COLORS[s.segment]}">${s.segment}</b>
          <span class="spacer"></span><span class="pill">当前 ${s.latest} 人</span></div>
        ${svgLine(s.counts, 300, 90)}
      </div>`).join("")}
    </div>
    <div class="muted" style="font-size:12px">${d.dates[0]} ~ ${d.dates[d.dates.length - 1]} ·
      快照由「CRM客户建档」定时任务每日落盘，同日多次同步取最新值</div></div>`;
}

/* ---------------- 复购分析 ---------------- */
async function crmRenderRepurchase(trend) {
  const d = await api("/crm/repurchase");
  const maxB = Math.max(...d.buckets.map(b => b.n), 1);
  return `<div class="cards">
      <div class="card"><div class="v mint">${d.rate}%</div><div class="t">整体复购率（≥2 单客户占比）</div></div>
      <div class="card"><div class="v">${d.repeat_n} / ${d.total_n}</div><div class="t">复购客户 / 总客户</div></div>
      <div class="card"><div class="v">${d.avg_interval_str}</div><div class="t">首购 → 复购平均间隔</div></div>
    </div>
    <div class="grid2">
      <div class="panel"><h3>分渠道复购对比</h3>
        <table><tr><th>渠道店铺</th><th>购买客户</th><th>复购客户</th><th>复购率</th><th></th></tr>
        ${d.by_shop.map(s => `<tr><td>${esc(s.shop)}</td><td>${s.buyers}</td><td>${s.repeat_n}</td>
          <td><b>${s.rate}%</b></td>
          <td style="width:30%"><div style="height:8px;background:#EDF1FB;border-radius:4px">
            <div style="height:8px;width:${Math.min(100, s.rate)}%;background:#02C39A;border-radius:4px"></div></div></td>
        </tr>`).join("") || '<tr><td colspan="5" class="muted">暂无数据</td></tr>'}</table></div>
      <div class="panel"><h3>首购 → 复购间隔分布</h3>
        <table><tr><th>间隔</th><th>客户数</th><th></th></tr>
        ${d.buckets.map(b => `<tr><td>${b.label}</td><td>${b.n}</td>
          <td style="width:40%"><div style="height:8px;background:#EDF1FB;border-radius:4px">
            <div style="height:8px;width:${(b.n / maxB * 100).toFixed(0)}%;background:#1E2761;border-radius:4px"></div></div></td>
        </tr>`).join("")}</table></div>
    </div>
    <div class="grid2">
      <div class="panel"><h3>分层复购率</h3>
        <table><tr><th>分层</th><th>客户</th><th>复购客户</th><th>复购率</th></tr>
        ${d.by_segment.map(s => `<tr><td>${crmSegPill(s.segment)}</td><td>${s.total}</td>
          <td>${s.repeat_n}</td><td><b>${s.rate}%</b></td></tr>`).join("") ||
          '<tr><td colspan="4" class="muted">暂无数据</td></tr>'}</table></div>
      <div class="panel"><h3>近 14 天新增客户（按首单日期）</h3>
        ${svgLine(trend.counts)}
        <div class="muted" style="font-size:12px">${trend.days[0]} ~ ${trend.days[trend.days.length - 1]}</div></div>
    </div>
    ${await crmRenderPredict()}
    ${await crmRenderCrossChannel()}
    ${await crmRenderDormant()}`;
}

/* 回购到期预测：按个人平均购买间隔外推，逾期未回购的高价值客户优先跟进 */
async function crmRenderPredict() {
  const d = await api("/crm/repurchase_predict");
  const k = d.counts;
  return `<div class="panel">
    <div class="row"><h3 style="margin:0">⏰ 回购到期预测</h3><span class="spacer"></span>
      <span class="pill" style="background:#FDECEC;color:#E5484D">逾期 ${k.OVERDUE}</span>
      <span class="pill" style="background:#FFF6E5;color:#B77800">窗口期 ${k.DUE}</span>
      <span class="pill" style="background:#E0F7F1;color:#02997A">未到期 ${k.OK}</span></div>
    <div class="muted" style="margin:6px 0">按客户个人平均购买间隔外推下次回购时间（偏离 ±20% 为窗口期）；逾期客户是最该马上触达的名单。</div>
    <table><tr><th>买家</th><th>状态</th><th>平均间隔</th><th>预计回购</th><th>逾期</th><th>历史订单</th><th>累计消费</th><th>分层</th><th></th></tr>
    ${d.rows.map(r => `<tr>
      <td><b>${esc(r.buyer)}</b></td>
      <td>${r.status === "OVERDUE" ? '<span class="badge b-EXCEPTION">已逾期</span>' : '<span class="badge b-ROUTED">窗口期</span>'}</td>
      <td class="muted">${r.interval_days} 天</td>
      <td class="muted">${r.expected_str}</td>
      <td style="color:${r.overdue_days > 0 ? "#E5484D" : "#02997A"}">${r.overdue_days > 0 ? "+" + r.overdue_days + " 天" : "未到"}</td>
      <td>${r.order_count}</td>
      <td>¥${Number(r.total_amount).toFixed(2)}</td>
      <td>${crmSegPill(r.segment)}</td>
      <td><button class="btn sm ghost" onclick="crm_open(${r.id})">详情</button></td></tr>`).join("")}</table>
    ${d.rows.length ? "" : '<div class="muted" style="padding:14px">暂无到期/逾期的复购客户 ✓</div>'}
  </div>`;
}

/* 跨渠道购买分析 */
async function crmRenderCrossChannel() {
  const d = await api("/crm/cross_channel");
  const maxD = Math.max(...d.dist.map(r => r.n), 1);
  return `<div class="grid2">
    <div class="panel"><h3>跨渠道购买分布</h3>
      <div class="muted" style="margin-bottom:6px">在 ≥2 个渠道购买过的客户 <b>${d.multi_n}</b> 位，占比 <b>${d.multi_pct}%</b>
        —— 跨渠道客户通常忠诚度与价值更高，适合全渠道会员权益打通</div>
      <table><tr><th>购买渠道数</th><th>客户数</th><th></th></tr>
      ${d.dist.map(r => `<tr><td>${r.label}</td><td>${r.n}</td>
        <td style="width:40%"><div style="height:8px;background:#EDF1FB;border-radius:4px">
          <div style="height:8px;width:${(r.n / maxD * 100).toFixed(0)}%;background:#4C6FFF;border-radius:4px"></div></div></td>
      </tr>`).join("")}</table></div>
    <div class="panel"><h3>跨渠道高价值客户 TOP10</h3>
      <table><tr><th>买家</th><th>订单</th><th>累计消费</th><th>分层</th><th>主渠道</th></tr>
      ${d.top.map(c => `<tr>
        <td><a href="javascript:void(0)" onclick="crm_open(${c.id})">${esc(c.buyer)}</a></td>
        <td>${c.order_count}</td><td>¥${Number(c.total_amount).toFixed(2)}</td>
        <td>${crmSegPill(c.segment)}</td><td class="muted">${esc(c.main_shop || "-")}</td></tr>`).join("") ||
        '<tr><td colspan="5" class="muted">暂无跨渠道客户</td></tr>'}</table></div>
  </div>`;
}

/* 沉睡客户召回清单 */
async function crmRenderDormant() {
  const days = state.crm_dormant_days || 30;
  const d = await api(`/crm/dormant?days=${days}`);
  return `<div class="panel">
    <div class="row" style="gap:8px">
      <h3 style="margin:0">😴 沉睡客户召回清单</h3>
      <select onchange="crm_setDormantDays(this.value)" style="padding:6px;border:1px solid #E1E9F8;border-radius:8px">
        ${[7, 14, 30, 60, 90].map(v => `<option value="${v}" ${days == v ? "selected" : ""}>超过 ${v} 天未购买</option>`).join("")}
      </select>
      <span class="spacer"></span>
      <span class="muted">共 <b>${d.dormant_n}</b> 位沉睡客户 · 历史贡献 GMV <b>¥${Number(d.gmv_at_risk).toFixed(0)}</b> 面临流失</span>
    </div>
    <table><tr><th>买家</th><th>沉睡天数</th><th>历史订单</th><th>累计消费</th><th>预估 CLV</th><th>分层</th><th>常购类目</th><th>操作</th></tr>
    ${d.rows.map(c => `<tr>
      <td><b>${esc(c.buyer)}</b></td>
      <td style="color:#B77800">${c.days_since} 天</td>
      <td>${c.order_count}</td>
      <td>¥${Number(c.total_amount).toFixed(2)}</td>
      <td class="muted">¥${Number(c.clv).toFixed(0)}</td>
      <td>${crmSegPill(c.segment)}</td>
      <td class="muted">${esc(c.top_category || "-")}</td>
      <td><button class="btn sm ghost" onclick="crm_open(${c.id})">详情</button></td></tr>`).join("")}</table>
    ${d.rows.length ? "" : '<div class="muted" style="padding:16px">该时间窗内没有沉睡客户 ✓</div>'}
  </div>`;
}

/* ---------------- 黑名单 ---------------- */
async function crmRenderBlacklist() {
  const d = await api("/crm/blacklist");
  return `<div class="panel">
    <div class="row" style="gap:8px">
      <h3 style="margin:0">🚫 黑名单买家（${d.total}）</h3>
      <span class="spacer"></span>
      <input id="crm-bl-in" placeholder="买家名…" style="padding:7px 10px;border:1px solid #E1E9F8;border-radius:8px"
        onkeydown="if(event.key==='Enter')crm_blackInput()">
      <button class="btn sm red" onclick="crm_blackInput()">加入黑名单</button>
    </div>
    <div class="summary" style="margin-top:10px">加入黑名单会实时写入核心「AUDIT 审单规则」的 blacklist_buyers，
      该买家的新订单将被审单引擎自动拦截进入例外池（累计已拦截 <b>${d.blocked_orders}</b> 单）；移出后立即恢复放行。</div>
    <table><tr><th>买家</th><th>档案</th><th>累计订单</th><th>累计消费</th><th>分层</th><th>末单时间</th><th>操作</th></tr>
    ${d.rows.map(r => `<tr>
      <td><b>${esc(r.buyer)}</b></td>
      <td>${r.customer ? `<a href="javascript:void(0)" onclick="crm_open(${r.customer.id})">查看详情</a>` : '<span class="muted">未建档</span>'}</td>
      <td>${r.customer ? r.customer.order_count : "-"}</td>
      <td>${r.customer ? "¥" + Number(r.customer.total_amount).toFixed(2) : "-"}</td>
      <td>${r.customer ? crmSegPill(r.customer.segment) : "-"}</td>
      <td class="muted">${r.last_str}</td>
      <td><button class="btn sm" onclick="crm_unblack('${crmJs(r.buyer)}')">移出</button></td>
    </tr>`).join("")}</table>
    ${d.rows.length ? "" : '<div class="muted" style="padding:20px">黑名单为空。</div>'}
  </div>
  <div class="panel"><h3>最近拦截记录（审单规则命中黑名单）</h3>
    <table><tr><th>时间</th><th>平台单号</th><th>买家</th><th>店铺</th><th>金额</th><th>拦截原因</th></tr>
    ${(d.recent_blocked || []).map(o => `<tr>
      <td class="muted">${o.created}</td>
      <td class="muted">${esc(o.platform_no)}</td>
      <td><b>${esc(o.buyer)}</b></td>
      <td>${esc(o.shop || "-")}</td>
      <td>¥${o.amount}</td>
      <td style="color:#E5484D">${esc(o.exception_reason || "")}</td></tr>`).join("")}</table>
    ${(d.recent_blocked || []).length ? "" : '<div class="muted" style="padding:14px">暂无拦截记录（黑名单买家未再下单）。</div>'}
  </div>`;
}

/* ---------------- 页面注册 ---------------- */
registerPage("crm", "会员 CRM", "👥", async () => {
  const ov = await api("/crm/overview");
  const tab = state.crm_tab || "list";
  let body;
  if (state.crm_detail && tab === "list") body = await crmRenderDetail(state.crm_detail);
  else if (tab === "rfm") body = await crmRenderRfm();
  else if (tab === "repurchase") body = await crmRenderRepurchase(ov.trend);
  else if (tab === "blacklist") body = await crmRenderBlacklist();
  else body = await crmRenderList();
  const tabs = [["list", "👤 客户列表"], ["rfm", "🧭 RFM 分层"], ["repurchase", "🔁 复购分析"], ["blacklist", "🚫 黑名单"]];
  const k = ov.cards;
  return `<div class="topbar"><div><h1>会员 CRM</h1>
      <div class="sub">订单自动建档 · RFM 分位数分层 · 复购洞察 · 黑名单直写审单规则 · 上次同步 ${ov.last_sync}</div></div>
    <div class="row"><button class="btn mint sm" onclick="crm_sync()">🔄 立即同步</button></div></div>
    <div class="cards">
      <div class="card"><div class="v">${k.customers}</div><div class="t">客户总数</div></div>
      <div class="card"><div class="v mint">${k.repurchase_rate}%</div><div class="t">复购率（复购客 ${k.repeat_n}）</div></div>
      <div class="card"><div class="v">${k.vip_n}</div><div class="t">重要价值客户</div></div>
      <div class="card"><div class="v ${k.blacklist_n ? "red" : ""}">${k.blacklist_n}</div><div class="t">黑名单买家</div></div>
      <div class="card"><div class="v">¥${Number(k.gmv).toFixed(0)}</div><div class="t">会员累计 GMV</div></div>
      <div class="card"><div class="v" style="font-size:15px;line-height:1.7">${(ov.levels || [])
        .map(l => `${esc(l.name.replace("会员", ""))} ${l.n}`).join(" · ")}</div><div class="t">会员等级分布</div></div>
    </div>
    <div class="tabs">${tabs.map(([key, label]) =>
      `<button class="${tab === key ? "on" : ""}" onclick="crm_setTab('${key}')">${label}</button>`).join("")}</div>
    ${body}`;
}, { order: 14, noRefresh: true });

/* ---------------- 动作（全部挂 window，crm_ 前缀） ---------------- */
window.crm_setTab = (t) => { state.crm_tab = t; state.crm_detail = null; route(); };
window.crm_setPage = (p) => { state.crm_page = p; route(); };
window.crm_doSearch = () => { state.crm_q = $("#crm-q").value.trim(); state.crm_page = 1; route(); };
window.crm_setSeg = (v) => { state.crm_seg = v; state.crm_page = 1; route(); };
window.crm_setTag = (v) => { state.crm_tag = v; state.crm_page = 1; route(); };
window.crm_setSort = (v) => { state.crm_sort = v; state.crm_page = 1; route(); };
window.crm_gotoSeg = (seg) => { state.crm_tab = "list"; state.crm_seg = seg; state.crm_detail = null; state.crm_page = 1; route(); };
window.crm_open = (id) => { state.crm_tab = "list"; state.crm_detail = id; route(); };
window.crm_back = () => { state.crm_detail = null; route(); };
window.crm_export = () => { location.href = "/api/crm/customers/export"; };

window.crm_sync = async () => {
  const r = await api("/crm/sync", { method: "POST" });
  if (r.ok) route();
};
window.crm_addTag = async (cid) => {
  const v = $("#crm-tag-in").value.trim();
  if (!v) return;
  const r = await api(`/crm/customers/${cid}/tags`, { method: "POST", body: { tag: v } });
  if (!r.ok) alert(r.msg || "添加失败");
  route();
};
window.crm_delTag = async (cid, tag) => {
  await api(`/crm/customers/${cid}/tags/remove`, { method: "POST", body: { tag } });
  route();
};
window.crm_addNote = async (cid) => {
  const v = $("#crm-note-in").value.trim();
  if (!v) return;
  const r = await api(`/crm/customers/${cid}/notes`, { method: "POST", body: { note: v } });
  if (!r.ok) alert(r.msg || "添加失败");
  route();
};
window.crm_delNote = async (cid, nid) => {
  await api(`/crm/customers/${cid}/notes/${nid}/delete`, { method: "POST" });
  route();
};
window.crm_setDormantDays = (v) => { state.crm_dormant_days = +v; route(); };

function crmAudRules() {
  const val = (id) => ($(id) ? $(id).value.trim() : "");
  const rules = {};
  if (val("#crm-aud-seg")) rules.segments = [val("#crm-aud-seg")];
  if (val("#crm-aud-tag")) rules.tags = [val("#crm-aud-tag")];
  if (val("#crm-aud-min-total")) rules.min_total = +val("#crm-aud-min-total");
  if (val("#crm-aud-min-orders")) rules.min_orders = +val("#crm-aud-min-orders");
  if (val("#crm-aud-dormant")) rules.dormant_days = +val("#crm-aud-dormant");
  return rules;
}
window.crm_audPreview = async () => {
  const r = await api("/crm/audiences/preview", { method: "POST", body: { rules: crmAudRules() } });
  $("#crm-aud-preview").innerHTML = `命中 <b>${r.count}</b> 人（${esc(r.summary)}）` +
    (r.sample.length ? " 如：" + r.sample.slice(0, 3).map(s => esc(s.buyer)).join("、") : "");
};
window.crm_audSave = async () => {
  const name = $("#crm-aud-name").value.trim();
  if (!name) { alert("请先填写客群名称"); return; }
  const r = await api("/crm/audiences", { method: "POST", body: { name, rules: crmAudRules() } });
  if (!r.ok) alert(r.msg || "保存失败");
  route();
};
window.crm_audDel = async (id) => {
  if (!confirm("确认删除该客群？（仅删除圈选条件，不影响客户档案）")) return;
  await api(`/crm/audiences/${id}/delete`, { method: "POST" });
  route();
};
window.crm_black = async (buyer) => {
  if (!confirm(`确认将「${buyer}」加入黑名单？\n该买家的新订单将被审单规则自动拦截进入例外池。`)) return;
  const r = await api("/crm/blacklist/add", { method: "POST", body: { buyer } });
  if (!r.ok) alert(r.msg || "操作失败");
  route();
};
window.crm_unblack = async (buyer) => {
  await api("/crm/blacklist/remove", { method: "POST", body: { buyer } });
  route();
};
window.crm_blackInput = async () => {
  const v = $("#crm-bl-in").value.trim();
  if (!v) return;
  const r = await api("/crm/blacklist/add", { method: "POST", body: { buyer: v } });
  if (!r.ok) alert(r.msg || "操作失败");
  route();
};
