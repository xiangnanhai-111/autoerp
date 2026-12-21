/* 仓储 WMS 页面：波次/拣货 · 复核装箱 · 盘点 · 仓间调拨（含库位管理面板） */

const WMS_ST = {
  PICKING: ["ROUTED", "拣货中"], PICKED: ["SHIPPED", "已拣货"], CHECKED: ["DELIVERED", "复核完成"],
  PENDING: ["PENDING", "待处理"], DONE: ["DELIVERED", "已完成"], PASSED: ["DELIVERED", "复核通过"],
  COUNTING: ["ROUTED", "盘点中"], ADJUSTED: ["DELIVERED", "已调整库存"],
  CREATED: ["NEW", "待出库"], TRANSIT: ["SHIPPED", "在途"], CANCELLED: ["CANCELLED", "已取消"],
  FULL: ["NEW", "全盘"], PART: ["PENDING", "抽盘"], PICK: ["SHIPPED", "拣选位"], STORE: ["NEW", "存储位"],
  SHORT: ["EXCEPTION", "缺货"], HANDOVER: ["DELIVERED", "已交接"], FAILED: ["EXCEPTION", "复核异常"],
};
const wmsBadge = (s) => {
  const [cls, txt] = WMS_ST[s] || [s, s];
  return `<span class="badge b-${cls}">${txt}</span>`;
};

async function wmsAct(path, body) {
  const r = await api(path, { method: "POST", body });
  if (r && r.ok === false) alert(r.msg || "操作失败");
  route();
  return r;
}

/* 巷道热力条：宽度=绑定率，附待拣任务数 */
function wmsHeatBar(h) {
  return `<div class="row" style="gap:8px;margin-bottom:4px">
    <span class="muted" style="width:34px">${esc(h.aisle)}巷</span>
    <div style="flex:1;background:#EDF1FB;border-radius:6px;height:14px;overflow:hidden">
      <div style="width:${h.rate}%;height:100%;background:${h.pending ? "#92580A" : "#027A63"}"></div></div>
    <span class="muted" style="width:130px">绑定 ${h.bound}/${h.total}${h.pending ? ` · 待拣 ${h.pending}` : ""}</span>
  </div>`;
}

/* ---------------- 波次 / 拣货 tab（含 KPI 与库位管理） ---------------- */
async function wmsWaveTab(s) {
  const [wv, loc, k, heat, rp, cfg] = await Promise.all([
    api("/wms/waves"), api("/wms/locations"), api("/wms/kpi"), api("/wms/locations/heat"),
    api("/wms/replens"), api("/wms/config")]);

  const kpi = `<div class="grid2">
    <div class="panel"><h3>近 12 小时波次曲线</h3>${svgLine(k.series)}
      <div class="row" style="margin-top:6px">
        <span class="pill">今日拣货 ${k.picked_today} 件次</span>
        <span class="pill">缺货上报 ${k.short_today}</span>
        <span class="pill">平均波次拣货 ${k.avg_wave_min} 分钟</span>
        <span class="pill">平均包裹 ${k.avg_weight} kg</span>
        <span class="pill">复核完成率 ${k.check_rate}%</span></div></div>
    <div class="panel"><h3>巷道热力（绑定率 / 待拣压力）</h3>
      ${heat.rows.map(wmsHeatBar).join("")}
      ${k.aisle_dist.length ? `<div class="muted" style="margin-top:6px">待拣任务分布：${k.aisle_dist.map(a => `${esc(a.aisle)}巷 ${a.n}`).join(" · ")}</div>` : ""}
      ${k.by_picker.length ? `<div style="margin-top:8px"><b style="font-size:15px">拣货员绩效</b><div>
        ${k.by_picker.map(p => `<span class="pill">${esc(p.name)}（${esc(p.wh_name)}）：${p.waves} 波 / ${p.picked} 件次</span>`).join("")}</div></div>` : ""}</div>
  </div>`;

  const waves = `<div class="panel">
    <div class="row"><h3>波次列表</h3>
      <span class="pill">单波上限 ${cfg.wave_max_orders} 单 · 自动生成${cfg.auto_wave ? "开" : "关"}</span>
      <span class="spacer"></span>
      <button class="btn sm ghost" onclick="wms_cfg(${cfg.wave_max_orders},${cfg.auto_wave})">波次策略</button>
      <button class="btn sm mint" onclick="wms_gen()">立即生成波次</button></div>
    <table><tr><th>波次号</th><th>仓库</th><th>拣货员</th><th>订单数</th><th>拣货任务</th><th>待拣</th><th>状态</th><th>创建时间</th><th>操作</th></tr>
    ${wv.rows.map(w => `<tr>
      <td><b>${esc(w.code)}</b></td><td>${esc(w.wh_name)}</td>
      <td>${esc(w.picker || "-")}</td>
      <td>${w.order_count}</td><td>${w.task_count}</td>
      <td>${w.pending ? `<b style="color:#92580A">${w.pending}</b>` : '<span class="muted">0</span>'}</td>
      <td>${wmsBadge(w.status)}</td><td class="muted">${w.created}</td>
      <td><button class="btn sm ghost" onclick="wms_wave(${w.id})">明细</button>
        ${w.status === "PICKING" ? `<button class="btn sm mint" onclick="wms_pickAll(${w.id})">整波拣完</button>` : ""}
        ${w.status === "CHECKED" ? `<button class="btn sm" onclick="wms_handover(${w.id})">出库交接</button>` : ""}</td>
    </tr>`).join("")}</table>
    ${wv.rows.length ? "" : '<div class="muted" style="padding:16px">暂无波次：系统每 15 秒扫描已分仓(ROUTED)订单自动聚合生成，也可点「立即生成波次」。</div>'}</div>`;

  let detail = "";
  if (state.wms_wave) {
    try {
      const d = await api(`/wms/waves/${state.wms_wave}`);
      const path = d.tasks.filter(t => t.status === "PENDING").map(t => esc(t.loc_code || "未绑库位"));
      detail = `<div class="panel">
        <div class="row"><h3>波次 ${esc(d.wave.code)} 拣货明细 · ${esc(d.wave.wh_name)}</h3>
          <span class="pill">按 巷道→货架→层 排序 = 最短拣货路径</span><span class="spacer"></span>
          <button class="btn sm ghost" onclick="wms_picklist(${d.wave.id})">拣货单</button>
          <button class="btn sm ghost" onclick="wms_wave(0)">收起</button></div>
        ${path.length ? `<div class="muted" style="margin-bottom:8px">拣货路径：${path.join(" → ")}</div>` : ""}
        <table><tr><th>顺序</th><th>库位</th><th>巷道</th><th>SKU / 商品</th><th>数量</th><th>订单</th><th>状态</th><th>操作</th></tr>
        ${d.tasks.map(t => `<tr>
          <td><b>#${t.seq}</b></td><td>${esc(t.loc_code || "-")}</td>
          <td class="muted">${esc(t.aisle || "?")}巷 ${t.rack ?? "-"}架 ${t.level ?? "-"}层</td>
          <td>${esc(t.sku)}<div class="muted">${esc(t.pname)}</div></td>
          <td>×${t.qty}</td><td class="muted">${esc(t.platform_no)}</td>
          <td>${wmsBadge(t.status)}</td>
          <td>${t.status === "PENDING" ? `<button class="btn sm mint" onclick="wms_pick(${t.id})">拣货完成</button>
               <button class="btn sm red" onclick="wms_short(${t.id})">缺货</button>` : ""}</td>
        </tr>`).join("")}</table></div>`;
    } catch (e) { state.wms_wave = 0; }
  }

  const lwh = state.wms_lwh || (s.warehouses[0] && s.warehouses[0].id);
  const locRows = loc.rows.filter(l => l.warehouse_id === lwh);
  const locations = `<div class="panel">
    <div class="row"><h3>库位管理</h3>
      ${loc.util.map(u => `<span class="pill">${esc(u.name)}：${u.used}/${u.total} 位 · 利用率 <b>${u.rate}%</b></span>`).join("")}
      <span class="spacer"></span>
      ${s.warehouses.map(w => `<button class="btn sm ${w.id === lwh ? "" : "ghost"}" onclick="wms_lwh(${w.id})">${esc(w.name)}</button>`).join(" ")}</div>
    <table><tr><th>库位编码</th><th>巷道/货架/层</th><th>类型</th><th>绑定 SKU</th><th>容量</th><th>操作</th></tr>
    ${locRows.map(l => `<tr>
      <td><b>${esc(l.code)}</b></td>
      <td class="muted">${esc(l.aisle)}巷 ${l.rack}架 ${l.level}层</td>
      <td>${wmsBadge(l.ltype)}</td>
      <td>${l.sku ? `${esc(l.sku)}<div class="muted">${esc(l.pname)}</div>` : '<span class="muted">空闲</span>'}</td>
      <td class="muted">${l.capacity}</td>
      <td><button class="btn sm ghost" onclick="wms_bind(${l.id})">${l.sku ? "改绑" : "绑定"}</button></td>
    </tr>`).join("")}</table></div>`;

  const replens = `<div class="panel">
    <div class="row"><h3>补货上架任务</h3>
      <span class="pill">缺货上报自动生成 · 存储位 → 拣选位</span><span class="spacer"></span>
      <button class="btn sm ghost" onclick="wms_newReplen()">＋ 手工补货</button></div>
    <table><tr><th>SKU / 商品</th><th>仓库</th><th>从（存储位）</th><th>到（拣选位）</th><th>数量</th><th>来源</th><th>状态</th><th>创建</th><th>操作</th></tr>
    ${rp.rows.map(r => `<tr>
      <td>${esc(r.sku)}<div class="muted">${esc(r.pname)}</div></td>
      <td>${esc(r.wh_name)}</td>
      <td class="muted">${esc(r.from_code || "-")}</td><td class="muted">${esc(r.to_code || "-")}</td>
      <td>×${r.qty}</td><td class="muted">${esc(r.src)}</td>
      <td>${wmsBadge(r.status)}</td><td class="muted">${r.created}</td>
      <td>${r.status === "PENDING" ? `<button class="btn sm mint" onclick="wms_replenDone(${r.id})">完成上架</button>` : ""}</td>
    </tr>`).join("")}</table>
    ${rp.rows.length ? "" : '<div class="muted" style="padding:14px">暂无补货任务：拣货缺货上报后会自动生成。</div>'}</div>`;

  return kpi + waves + detail + replens + locations;
}

/* ---------------- 复核装箱 tab（含出库交接单） ---------------- */
async function wmsCheckTab() {
  const [d, ho] = await Promise.all([api("/wms/checks"), api("/wms/handovers")]);
  const handovers = `<div class="panel"><h3>出库交接单</h3>
    <table><tr><th>波次</th><th>仓库</th><th>承运商</th><th>包裹数</th><th>总重</th><th>交接时间</th></tr>
    ${ho.rows.map(h => `<tr>
      <td><b>${esc(h.wave_code)}</b></td><td>${esc(h.wh_name)}</td><td>${esc(h.carrier)}</td>
      <td>${h.parcel_count}</td><td>${h.total_weight} kg</td><td class="muted">${h.created}</td>
    </tr>`).join("")}</table>
    ${ho.rows.length ? "" : '<div class="muted" style="padding:14px">暂无交接单：波次复核完成后在波次列表点「出库交接」。</div>'}</div>`;
  return `<div class="panel">
    <div class="row"><h3>复核装箱任务</h3>
      <span class="pill">逐单扫描复核 · 通过后按商品重量汇总记录包裹重量</span></div>
    <table><tr><th>波次</th><th>订单</th><th>收件人</th><th>状态</th><th>包裹重量</th><th>复核时间</th><th>操作</th></tr>
    ${d.rows.map(c => `<tr>
      <td>${esc(c.wave_code)}</td><td class="muted">${esc(c.platform_no)}</td>
      <td>${esc(c.receiver)}</td><td>${wmsBadge(c.status)}</td>
      <td>${c.weight != null ? `<b>${c.weight} kg</b>` : '<span class="muted">-</span>'}</td>
      <td class="muted">${c.checked || "-"}</td>
      <td>${c.status === "PENDING" ? `<button class="btn sm mint" onclick="wms_scan(${c.id})">扫描复核</button>
           <button class="btn sm red" onclick="wms_checkFail(${c.id})">异常</button>` : ""}</td>
    </tr>`).join("")}</table>
    ${d.rows.length ? "" : '<div class="muted" style="padding:16px">暂无复核任务：波次整波拣货完成后会自动按订单生成复核任务。</div>'}</div>` + handovers;
}

/* ---------------- 盘点 tab ---------------- */
async function wmsCountTab(s) {
  const d = await api("/wms/counts");
  const list = `<div class="panel">
    <div class="row"><h3>盘点任务</h3><span class="spacer"></span>
      <button class="btn sm mint" onclick="wms_newCount()">＋ 新建盘点</button></div>
    <table><tr><th>盘点单</th><th>仓库</th><th>类型</th><th>SKU 数</th><th>已录入</th><th>差异</th><th>状态</th><th>创建时间</th><th>操作</th></tr>
    ${d.rows.map(c => `<tr>
      <td><b>${esc(c.code)}</b></td><td>${esc(c.wh_name)}</td>
      <td>${wmsBadge(c.ctype)}${c.category ? `<div class="muted">${esc(c.category)}</div>` : ""}</td>
      <td>${c.n_items}</td><td class="muted">${c.n_recorded}/${c.n_items}</td>
      <td>${c.n_diff ? `<b style="color:#C81E2B">${c.n_diff}</b>` : '<span class="muted">0</span>'}</td>
      <td>${wmsBadge(c.status)}</td><td class="muted">${c.created}</td>
      <td><button class="btn sm ghost" onclick="wms_count(${c.id})">明细</button></td>
    </tr>`).join("")}</table>
    ${d.rows.length ? "" : `<div class="muted" style="padding:16px">暂无盘点任务。类目可选：${s.categories.map(esc).join(" / ")}</div>`}</div>`;

  let detail = "";
  if (state.wms_count) {
    try {
      const cd = await api(`/wms/counts/${state.wms_count}`);
      const c = cd.count, r = cd.report;
      const acts = [];
      if (c.status === "COUNTING") {
        acts.push(`<button class="btn sm ghost" onclick="wms_simCount(${c.id})">模拟录入剩余</button>`);
        acts.push(`<button class="btn sm mint" onclick="wms_finishCount(${c.id})">完成盘点</button>`);
      }
      if (c.status === "DONE") acts.push(`<button class="btn sm red" onclick="wms_adjustCount(${c.id})">一键调整库存</button>`);
      if (c.status !== "COUNTING") acts.push(`<button class="btn sm ghost" onclick="wms_report(${c.id})">文字报告</button>`);
      detail = `<div class="panel">
        <div class="row"><h3>盘点 ${esc(c.code)} · ${esc(c.wh_name)}</h3>${wmsBadge(c.status)}
          <span class="spacer"></span>${acts.join(" ")}
          <button class="btn sm ghost" onclick="wms_count(0)">收起</button></div>
        <div class="summary">📋 盘点报告：共 ${r.n_items} SKU，已录入 ${r.n_recorded}，差异 <b>${r.n_diff}</b> 项
          · 盘盈 ${r.surplus} 件 / 盘亏 ${r.shortage} 件
          ${c.status === "ADJUSTED" ? " · 库存已按差异修正（stock_logs 类型 ADJ）" : ""}</div>
        <table><tr><th>SKU</th><th>商品</th><th>类目</th><th>账面</th><th>实盘</th><th>差异</th><th>操作</th></tr>
        ${cd.items.map(i => `<tr>
          <td>${esc(i.sku)}</td><td>${esc(i.pname)}</td><td class="muted">${esc(i.category)}</td>
          <td>${i.book_qty}</td>
          <td>${i.real_qty != null ? `<b>${i.real_qty}</b>` : '<span class="muted">未录入</span>'}</td>
          <td>${i.diff ? `<b style="color:${i.diff < 0 ? "#C81E2B" : "#027A63"}">${i.diff > 0 ? "+" : ""}${i.diff}</b>` : '<span class="muted">0</span>'}</td>
          <td>${c.status === "COUNTING" ? `<button class="btn sm ghost" onclick="wms_record(${c.id},${i.id},${i.book_qty})">录入</button>` : ""}</td>
        </tr>`).join("")}</table></div>`;
    } catch (e) { state.wms_count = 0; }
  }
  return list + detail;
}

/* ---------------- 仓间调拨 tab（含 WMS 库存流水） ---------------- */
async function wmsTransferTab(s) {
  const [d, lg, sg] = await Promise.all([
    api("/wms/transfers"), api("/wms/stock_logs"), api("/wms/transfers/suggest")]);
  const suggest = `<div class="panel"><h3>调拨智能建议（两仓可用库存失衡自动识别）</h3>
    <table><tr><th>SKU / 商品</th><th>富余仓（可用）</th><th>紧缺仓（可用）</th><th>建议调拨</th><th>操作</th></tr>
    ${sg.rows.map(r => `<tr>
      <td>${esc(r.sku)}<div class="muted">${esc(r.name)}</div></td>
      <td>${esc(r.from_name)}（${r.from_avail}）</td>
      <td style="color:#C81E2B">${esc(r.to_name)}（${r.to_avail}）</td>
      <td><b>×${r.qty}</b></td>
      <td><button class="btn sm mint" onclick="wms_accept(${r.product_id},${r.from_wh},${r.to_wh},${r.qty})">采纳建单</button></td>
    </tr>`).join("")}</table>
    ${sg.rows.length ? "" : '<div class="muted" style="padding:14px">两仓库存均衡，暂无调拨建议 ✓</div>'}</div>`;
  const logs = `<div class="panel"><h3>WMS 库存流水（盘点调整 / 调拨出入库）</h3>
    <table><tr><th>时间</th><th>SKU</th><th>仓库</th><th>变动</th><th>类型</th><th>关联单据</th></tr>
    ${lg.rows.map(l => `<tr>
      <td class="muted">${l.time}</td><td>${esc(l.sku)}</td><td>${esc(l.wh_name)}</td>
      <td style="color:${l.delta < 0 ? "#C81E2B" : "#027A63"}">${l.delta > 0 ? "+" : ""}${l.delta}</td>
      <td class="muted">${{ ADJ: "盘点调整", OUT: "调拨出库", IN: "调拨入库" }[l.type] || l.type}</td>
      <td class="muted">${esc(l.ref)}</td></tr>`).join("")}</table>
    ${lg.rows.length ? "" : '<div class="muted" style="padding:14px">暂无流水：完成盘点调整或调拨出入库后展示。</div>'}</div>`;
  return `<div class="panel">
    <div class="row"><h3>仓间调拨</h3>
      <span class="pill">出库 → 在途 → 入库 · 全程写库存流水 · 总量守恒</span><span class="spacer"></span>
      <button class="btn sm mint" onclick="wms_newTransfer()">＋ 新建调拨</button></div>
    <table><tr><th>调拨单</th><th>SKU / 商品</th><th>数量</th><th>路线</th><th>状态</th><th>创建</th><th>出库</th><th>入库</th><th>操作</th></tr>
    ${d.rows.map(t => `<tr>
      <td><b>${esc(t.code)}</b></td>
      <td>${esc(t.sku)}<div class="muted">${esc(t.pname)}</div></td>
      <td>×${t.qty}</td>
      <td class="muted">${esc(t.from_name)} → ${esc(t.to_name)}</td>
      <td>${wmsBadge(t.status)}</td>
      <td class="muted">${t.created}</td><td class="muted">${t.outed || "-"}</td><td class="muted">${t.ined || "-"}</td>
      <td>${t.status === "CREATED" ? `<button class="btn sm mint" onclick="wms_out(${t.id})">确认出库</button>
            <button class="btn sm ghost" onclick="wms_cancel(${t.id})">取消</button>` : ""}
          ${t.status === "TRANSIT" ? `<button class="btn sm" onclick="wms_in(${t.id})">确认入库</button>` : ""}</td>
    </tr>`).join("")}</table>
    ${d.rows.length ? "" : `<div class="muted" style="padding:16px">暂无调拨单。仓库：${s.warehouses.map(w => `${w.id}=${esc(w.name)}`).join("，")}</div>`}</div>` + suggest + logs;
}

/* ---------------- 页面注册 ---------------- */
registerPage("wms", "仓储 WMS", "🏭", async () => {
  const tab = state.tab || "wave";
  const s = await api("/wms/stats");
  const cards = `<div class="cards">
    <div class="card"><div class="v">${s.waves_today}</div><div class="t">今日波次数（已交接 ${s.handover_today}）</div></div>
    <div class="card"><div class="v ${s.pending_picks ? "" : "mint"}">${s.pending_picks}</div><div class="t">待拣任务（待复核 ${s.pending_checks} · 待补货 ${s.replen_pending}）</div></div>
    <div class="card"><div class="v ${s.count_diffs ? "red" : "mint"}">${s.count_diffs}</div><div class="t">盘点差异数（未调整）</div></div>
    <div class="card"><div class="v ${s.transit ? "" : "mint"}">${s.transit}</div><div class="t">在途调拨（在岗拣货员 ${s.pickers_on}）</div></div>
  </div>`;
  const tabs = [["wave", "🌊 波次/拣货"], ["check", "📦 复核装箱"], ["count", "📋 盘点"], ["transfer", "🔁 仓间调拨"]];
  let body;
  if (tab === "check") body = await wmsCheckTab();
  else if (tab === "count") body = await wmsCountTab(s);
  else if (tab === "transfer") body = await wmsTransferTab(s);
  else body = await wmsWaveTab(s);
  return `<div class="topbar"><div><h1>仓储 WMS</h1>
      <div class="sub">波次拣货（路径优化）· 复核装箱 · 盘点 · 仓间调拨 · 库位管理</div></div></div>
    ${cards}
    <div class="tabs">${tabs.map(([k, v]) => `<button class="${tab === k || (!state.tab && k === "wave") ? "on" : ""}" onclick="wms_tab('${k}')">${v}</button>`).join("")}</div>
    ${body}`;
}, { order: 10 });

/* ---------------- 动作 ---------------- */
window.wms_tab = (t) => { state.tab = t; route(); };
window.wms_lwh = (id) => { state.wms_lwh = id; route(); };
window.wms_wave = (id) => { state.wms_wave = id; route(); };
window.wms_count = (id) => { state.wms_count = id; route(); };

window.wms_gen = async () => {
  const r = await api("/wms/waves/generate", { method: "POST" });
  if (!r.created || !r.created.length) alert("暂无待生成波次的已分仓(ROUTED)订单，等自动化流水线产生新订单后重试。");
  route();
};
window.wms_pick = (tid) => wmsAct(`/wms/pick/${tid}/done`);
window.wms_pickAll = (wid) => wmsAct(`/wms/waves/${wid}/pick_all`);
window.wms_short = async (tid) => {
  if (!confirm("确认库位缺货？将上报经营哨兵告警并提示补货上架。")) return;
  await wmsAct(`/wms/pick/${tid}/short`);
};
window.wms_handover = async (wid) => {
  const r = await wmsAct(`/wms/waves/${wid}/handover`);
  if (r && r.ok && r.total_weight != null) alert(`已交接干线物流，总重 ${r.total_weight} kg`);
};
window.wms_report = async (cid) => {
  const r = await api(`/wms/counts/${cid}/report_text`);
  if (r.ok) alert(r.text);
};
window.wms_scan = async (tid) => {
  const r = await wmsAct(`/wms/checks/${tid}/scan`);
  if (r && r.ok && r.weight != null) alert(`复核通过 ✓ 包裹重量 ${r.weight} kg`);
};
window.wms_bind = async (lid) => {
  const sku = prompt("绑定 SKU（留空解绑）", "SKU-");
  if (sku === null) return;
  await wmsAct(`/wms/locations/${lid}/bind`, { sku: sku.trim() === "SKU-" ? "" : sku.trim() });
};
window.wms_newCount = async () => {
  const wh = prompt("盘点仓库 ID（1=上海中心仓，2=广州分仓）", "1");
  if (wh === null) return;
  const ctype = (prompt("盘点类型：FULL=全盘 / PART=按类目抽盘", "FULL") || "").toUpperCase();
  if (!ctype) return;
  let category = "";
  if (ctype === "PART") {
    category = prompt("抽盘类目（服饰/家居/数码/美妆）", "数码") || "";
    if (!category) return;
  }
  const r = await wmsAct("/wms/counts/create", { warehouse_id: +wh, ctype, category });
  if (r && r.ok) state.wms_count = r.id;
  route();
};
window.wms_record = async (cid, iid, book) => {
  const v = prompt(`实盘数量（账面 ${book}）`, String(book));
  if (v === null) return;
  await wmsAct(`/wms/counts/${cid}/record`, { item_id: iid, real_qty: +v });
};
window.wms_simCount = (cid) => wmsAct(`/wms/counts/${cid}/simulate`);
window.wms_finishCount = (cid) => wmsAct(`/wms/counts/${cid}/finish`);
window.wms_adjustCount = async (cid) => {
  if (!confirm("将按差异修正 stocks 库存并写入 ADJ 流水，确认调整？")) return;
  const r = await wmsAct(`/wms/counts/${cid}/adjust`);
  if (r && r.ok) alert(`已调整 ${r.adjusted} 条库存差异`);
};
window.wms_newTransfer = async () => {
  const sku = prompt("调拨 SKU", "SKU-T001");
  if (!sku) return;
  const from = prompt("来源仓 ID（1=上海中心仓，2=广州分仓）", "1");
  if (from === null) return;
  const to = prompt("目标仓 ID", "2");
  if (to === null) return;
  const qty = prompt("调拨数量", "10");
  if (qty === null) return;
  await wmsAct("/wms/transfers/create", { sku: sku.trim(), from_wh: +from, to_wh: +to, qty: +qty });
};
window.wms_out = (tid) => wmsAct(`/wms/transfers/${tid}/out`);
window.wms_in = (tid) => wmsAct(`/wms/transfers/${tid}/in`);
window.wms_cancel = async (tid) => {
  if (!confirm("取消该调拨单？（仅未出库可取消，库存不变动）")) return;
  await wmsAct(`/wms/transfers/${tid}/cancel`);
};
window.wms_cfg = async (curMax, curAuto) => {
  const v = prompt("单波次最大订单数（1~100）", String(curMax));
  if (v === null) return;
  const auto = confirm("确定 = 开启波次自动生成；取消 = 关闭（仅手动生成）");
  await wmsAct("/wms/config", { wave_max_orders: +v, auto_wave: auto });
};
window.wms_newReplen = async () => {
  const sku = prompt("补货 SKU", "SKU-T001");
  if (!sku) return;
  const wh = prompt("仓库 ID（1=上海中心仓，2=广州分仓）", "1");
  if (wh === null) return;
  const qty = prompt("补货数量", "50");
  if (qty === null) return;
  await wmsAct("/wms/replens/create", { sku: sku.trim(), warehouse_id: +wh, qty: +qty });
};
window.wms_replenDone = (rid) => wmsAct(`/wms/replens/${rid}/done`);
window.wms_picklist = async (wid) => {
  const r = await api(`/wms/waves/${wid}/picklist_text`);
  if (r.ok) alert(r.text);
};
window.wms_checkFail = async (cid) => {
  const reason = prompt("复核异常原因（缺件/错件/重量不符）", "缺件");
  if (reason === null) return;
  await wmsAct(`/wms/checks/${cid}/fail`, { reason });
};
window.wms_accept = (pid, from, to, qty) => wmsAct("/wms/transfers/suggest/accept",
  { product_id: pid, from_wh: from, to_wh: to, qty });
