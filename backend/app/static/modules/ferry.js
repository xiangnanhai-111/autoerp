/* 文件摆渡（通道C）页面：上传导入 / 发货单导出 / 摆渡区 / 列名映射 */
registerPage("ferry", "文件摆渡", "📁", async () => {
  const tab = state.ferry_tab || "import";
  const tabs = [["import", "📥 上传导入"], ["export", "📤 导出回传"],
                ["files", "🗂 摆渡区"], ["mapping", "🧩 列名映射"]];
  const head = `<div class="topbar"><div><h1>文件摆渡（通道C）</h1>
      <div class="sub">平台后台导出文件 ⇄ ERP · 零授权零门槛 · 永不失效的兜底通道</div></div></div>
    <div class="tabs">${tabs.map(([k, v]) =>
      `<button class="${tab === k ? "on" : ""}" onclick="ferry_setTab('${k}')">${v}</button>`).join("")}</div>`;
  const body = await ({ import: ferry_import, export: ferry_export,
                        files: ferry_files, mapping: ferry_mapping }[tab] || ferry_import)();
  return head + body;
}, { order: 16, noRefresh: true });

window.ferry_setTab = (t) => { state.ferry_tab = t; route(); };

async function ferry_shopSelect(d, id) {
  return `<select id="${id}" style="min-width:220px">
    ${d.rows.map((s) => `<option value="${s.id}">${esc(s.name)}（${esc(s.code)} · ${esc(s.platform)} 映射）</option>`).join("")}
  </select>`;
}

/* ---------------- 1. 上传导入 ---------------- */
async function ferry_import() {
  const d = await api("/ferry/overview");
  if (!d.rows.length) {
    return `<div class="panel"><h3>还没有文件摆渡店铺</h3>
      <p class="muted">在「渠道接入」新建店铺时选择 csv 适配器，或把现有店铺切到 csv 通道，即可用文件摆渡零门槛接入。</p></div>`;
  }
  const fresh = `<div class="cards">${d.rows.map((s) => `
    <div class="card"><div class="v">${esc(s.name)}</div>
      <div class="t">通道 ${esc(s.channel)} · 最近导入 ${esc(s.last_import)} ·
        <span style="color:${s.stale ? "#E5484D" : "#02C39A"}">${esc(s.freshness)}</span>
        · 累计订单 ${s.orders_total} · 待回传发货 ${s.pending_shipments}</div></div>`).join("")}</div>`;
  return `${fresh}<div class="panel"><h3>上传平台导出文件</h3>
    <div class="row" style="gap:10px;flex-wrap:wrap">
      ${await ferry_shopSelect(d, "ferry-shop")}
      <select id="ferry-kind">
        <option value="orders">订单文件</option>
        <option value="cancel">取消/退款文件</option>
        <option value="settlement">结算账单文件</option>
      </select>
      <input type="file" id="ferry-file" accept=".csv,.txt" onchange="ferry_readFile(this)"/>
      <button class="btn mint" onclick="ferry_upload()">导入并触发流水线</button>
      <a href="javascript:void(0)" onclick="ferry_template()" class="muted">下载导入模板</a>
    </div>
    <div class="muted" style="margin:8px 0 4px">或直接粘贴 CSV 内容（Excel 里全选复制即可）：</div>
    <textarea id="ferry-text" style="width:100%;min-height:140px;font-family:monospace;font-size:12px"
      placeholder="Номер отправления,Артикул,Количество,Ваша цена&#10;12345-0001-1,SKU-A001,2,199"></textarea>
    <div id="ferry-result" style="margin-top:10px"></div></div>`;
}

window.ferry_readFile = (input) => {
  const f = input.files[0];
  if (!f) return;
  const r = new FileReader();
  r.onload = () => { document.querySelector("#ferry-text").value = r.result; };
  r.readAsText(f, "utf-8");
};

window.ferry_template = () => {
  const kind = document.querySelector("#ferry-kind").value;
  window.open(`/api/ferry/template/${kind}.csv?platform=generic`, "_blank");
};

window.ferry_upload = async () => {
  const box = document.querySelector("#ferry-result");
  const csvText = document.querySelector("#ferry-text").value.trim();
  if (!csvText) { box.innerHTML = '<span style="color:#E5484D">请先选择文件或粘贴内容</span>'; return; }
  box.innerHTML = "导入中…";
  const fileEl = document.querySelector("#ferry-file");
  const d = await api("/ferry/upload", { method: "POST", body: {
    shop_id: +document.querySelector("#ferry-shop").value,
    kind: document.querySelector("#ferry-kind").value,
    filename: fileEl.files[0] ? fileEl.files[0].name : "",
    csv: csvText } });
  if (!d.ok) { box.innerHTML = `<span style="color:#E5484D">${esc(d.msg || "导入失败")}</span>`; return; }
  const rows = (d.results || []).map((r) => `<tr>
      <td>${r.line || "-"}</td><td>${esc(r.platform_no || "-")}</td>
      <td>${r.ok ? '<span class="badge b-MATCHED">✓</span>' : '<span class="badge b-HIGH">✗</span>'}</td>
      <td>${r.status ? badge(r.status) + " " : ""}${esc(r.msg || "")}</td></tr>`).join("");
  box.innerHTML = `<p><b>${d.ok_n}/${d.total}</b> 行有效，新增订单 <b>${d.imported ?? 0}</b> 笔
    （重复上传自动幂等跳过）</p>
    <table><tr><th>行</th><th>单号</th><th>结果</th><th>说明</th></tr>${rows}</table>`;
};

/* ---------------- 2. 导出回传 ---------------- */
async function ferry_export() {
  const d = await api("/ferry/overview");
  if (!d.rows.length) return '<div class="panel"><p class="muted">暂无文件摆渡店铺。</p></div>';
  return `<div class="panel"><h3>发货单回传（平台批量发货模板）</h3>
    <p class="muted">系统发货后运单号进入出箱队列；导出为平台格式模板，上传到平台后台即完成单号回填。</p>
    <div class="row" style="gap:10px">
      ${await ferry_shopSelect(d, "ferry-exp-shop")}
      <button class="btn mint" onclick="ferry_expShip(0)">导出待回传发货单</button>
      <button class="btn" onclick="ferry_expShip(1)">重导最近 500 条</button>
    </div>
    <div class="muted" style="margin-top:6px">${d.rows.map((s) =>
      `${esc(s.code)}：待回传 ${s.pending_shipments} 条`).join(" · ")}</div></div>
  <div class="panel"><h3>库存表导出</h3>
    <p class="muted">文件通道无法自动推库存：导出当前可售库存，上传平台后台调整在售数量。</p>
    <button class="btn" onclick="window.open('/api/ferry/export/inventory.csv','_blank')">导出可售库存表</button></div>`;
}

window.ferry_expShip = (all) => {
  const sid = document.querySelector("#ferry-exp-shop").value;
  window.open(`/api/ferry/export/shipments.csv?shop_id=${sid}${all ? "&all=1" : ""}`, "_blank");
};

/* ---------------- 3. 摆渡区 ---------------- */
async function ferry_files() {
  const d = await api("/ferry/files");
  const st = { PENDING: "待消费", CONSUMED: "已入库", FAILED: "解析失败" };
  return `<div class="panel"><h3>摆渡区文件（最近 50 个）</h3>
    <table><tr><th>ID</th><th>店铺</th><th>类型</th><th>文件名</th><th>状态</th>
      <th>有效行</th><th>上传</th><th>消费</th><th>备注</th></tr>
    ${d.rows.map((f) => `<tr><td>${f.id}</td><td>${esc(f.shop_code || "-")}</td>
      <td>${esc(f.kind_label)}</td><td>${esc(f.filename)}</td>
      <td><span class="badge b-${f.status === "CONSUMED" ? "MATCHED" : f.status === "FAILED" ? "HIGH" : "PENDING"}">${st[f.status] || f.status}</span></td>
      <td>${f.rows_ok}</td><td>${esc(f.uploaded)}</td><td>${esc(f.consumed)}</td>
      <td class="muted">${esc(f.note || "")}</td></tr>`).join("") ||
      '<tr><td colspan="9" class="muted">暂无文件</td></tr>'}</table></div>`;
}

/* ---------------- 4. 列名映射 ---------------- */
async function ferry_mapping() {
  const d = await api("/ferry/mappings");
  const cur = state.ferry_map_platform || Object.keys(d.platforms)[0];
  const p = d.platforms[cur];
  return `<div class="panel"><h3>列名映射（新平台只加一套映射，无需改代码）</h3>
    <div class="tabs">${Object.keys(d.platforms).map((k) =>
      `<button class="${k === cur ? "on" : ""}" onclick="ferry_pickMap('${k}')">${k}${d.platforms[k].customized ? " ✎" : ""}</button>`).join("")}</div>
    <p class="muted">逻辑字段 → 平台导出文件里可能出现的表头别名（命中第一个即用，大小写不敏感）。</p>
    <textarea id="ferry-map-json" style="width:100%;min-height:220px;font-family:monospace;font-size:12px">${esc(JSON.stringify(p.mapping, null, 2))}</textarea>
    <div class="row" style="margin-top:8px">
      <button class="btn mint" onclick="ferry_saveMap('${cur}')">保存映射</button>
      <button class="btn" onclick="ferry_resetMap('${cur}')">恢复默认</button>
      <span class="muted" id="ferry-map-msg">${p.customized ? "当前为自定义映射" : "当前为内置默认"}</span></div></div>`;
}

window.ferry_pickMap = (k) => { state.ferry_map_platform = k; route(); };
window.ferry_saveMap = async (k) => {
  let m;
  try { m = JSON.parse(document.querySelector("#ferry-map-json").value); }
  catch (e) { document.querySelector("#ferry-map-msg").textContent = "JSON 不合法：" + e.message; return; }
  const d = await api(`/ferry/mappings/${k}`, { method: "POST", body: { mapping: m } });
  document.querySelector("#ferry-map-msg").textContent = d.ok ? "已保存 ✓" : d.msg;
};
window.ferry_resetMap = async (k) => {
  await api(`/ferry/mappings/${k}`, { method: "POST", body: { mapping: null } });
  route();
};
