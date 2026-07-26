/* 运维中心页面：健康自检 / 备份 / 诊断包 */
registerPage("ops", "运维中心", "🛠️", async () => {
  const [h, b] = await Promise.all([api("/ops/health"), api("/ops/backups")]);
  const dot = (s) => s === "ok" ? "🟢" : s === "warn" ? "🟡" : "🔴";
  const head = `<div class="topbar"><div><h1>运维中心</h1>
    <div class="sub">健康自检 · 自动备份 · 诊断包 —— 私有部署，出问题一页看清</div></div>
    <div><span style="font-size:26px">${dot(h.overall)}</span></div></div>`;
  const health = `<div class="panel"><h3>健康自检</h3>
    <table><tr><th></th><th>检查项</th><th>状态说明</th></tr>
    ${h.checks.map((c) => `<tr><td>${dot(c.status)}</td><td>${esc(c.label)}</td>
      <td class="muted">${esc(c.detail)}</td></tr>`).join("")}</table></div>`;
  const backup = `<div class="panel"><h3>数据库备份（目录 ${esc(b.dir)}）</h3>
    <div class="row" style="gap:8px;flex-wrap:wrap">
      <button class="btn mint" onclick="ops_backupNow()">立即备份</button>
      每 <input id="ops-int" type="number" value="${b.config.interval_h}" style="width:60px"> 小时 ·
      保留 <input id="ops-keep" type="number" value="${b.config.keep_n}" style="width:60px"> 份 ·
      <label><input type="checkbox" id="ops-en" ${b.config.enabled ? "checked" : ""}> 自动备份</label>
      <button class="btn" onclick="ops_saveCfg()">保存策略</button>
      <span id="ops-msg" class="muted"></span></div>
    <table><tr><th>时间</th><th>文件</th><th>大小</th><th>类型</th><th></th></tr>
    ${b.rows.map((r) => `<tr><td>${esc(r.time)}</td><td><code>${esc(r.filename)}</code></td>
      <td>${r.size_kb} KB</td><td>${esc(r.kind)}</td>
      <td>${r.exists ? `<a href="/api/ops/backups/${r.id}/download">下载</a>` : '<span class="muted">已清理</span>'}</td></tr>`).join("") ||
      '<tr><td colspan="5" class="muted">暂无备份</td></tr>'}</table></div>`;
  const diag = `<div class="panel"><h3>诊断包</h3>
    <p class="muted">出问题时一键导出脱敏诊断包（事件日志/健康快照/表统计/环境摘要，不含任何密钥与业务明细），发给支持方即可，无需远程。</p>
    <button class="btn" onclick="window.open('/api/ops/diagnostics.zip','_blank')">导出诊断包</button></div>`;
  return head + health + backup + diag;
}, { order: 90, noRefresh: true });

window.ops_backupNow = async () => {
  const d = await api("/ops/backups", { method: "POST", body: {} });
  document.querySelector("#ops-msg").textContent = d.ok ? `已备份 ${d.filename}` : d.msg;
  route();
};
window.ops_saveCfg = async () => {
  const d = await api("/ops/backups/config", { method: "POST", body: { config: {
    interval_h: +document.querySelector("#ops-int").value,
    keep_n: +document.querySelector("#ops-keep").value,
    enabled: document.querySelector("#ops-en").checked } } });
  document.querySelector("#ops-msg").textContent = d.ok ? "策略已保存" : d.msg;
};
