/* AI 员工页面：一句话总览 / 待确认 / 运行轨迹 / 记忆 */
registerPage("aiagent", "AI 员工", "🤖", async () => {
  const tab = state.agent_tab || "home";
  const tabs = [["home", "🤖 总览"], ["tasks", "✅ 待确认"], ["runs", "🧾 运行轨迹"], ["memory", "🧠 记忆"]];
  const head = `<div class="topbar"><div><h1>AI 员工</h1>
    <div class="sub">不是给建议，是自己干完 · 绿黄红权限分级 · 红级动作永远人工确认</div></div></div>
    <div class="tabs">${tabs.map(([k, v]) =>
      `<button class="${tab === k ? "on" : ""}" onclick="agent_setTab('${k}')">${v}</button>`).join("")}</div>`;
  const body = await ({ home: agent_home, tasks: agent_tasks,
                        runs: agent_runs, memory: agent_memory }[tab] || agent_home)();
  return head + body;
}, { order: 5, noRefresh: true });

window.agent_setTab = (t) => { state.agent_tab = t; route(); };

async function agent_home() {
  const d = await api("/aiagent/overview");
  return `<div class="panel" style="border-left:4px solid #027A63">
      <h3>${esc(d.headline)}</h3>
      <p class="muted">决策引擎：${d.llm_available ? "claude-opus-5（已配置密钥）" : "规则引擎（配置 ANTHROPIC_API_KEY 后自动切换 claude-opus-5）"}
        · 自动化率 <b>${d.auto_rate}%</b>（无人干预完成的订单占比）
        · 自主采购阈值 ¥${d.params.auto_po_limit_amount} · 记忆 ${d.memory_n} 条</p>
      <div class="row" style="flex-wrap:wrap;gap:6px">
        <button class="btn mint" onclick="agent_run('all')">全场景巡检</button>
        ${(d.scenarios || []).map((s) => `<button class="btn" onclick="agent_run('${s}')">${{
          restock: "断货比价采购", exceptions: "异常单处理", pricing: "改价决策",
          rebalance: "库存调拨", aftersale: "售后判定" }[s] || s}</button>`).join("")}
        <span id="agent-run-msg" class="muted"></span></div></div>
    <div class="panel"><h3>权限分级（红级永不自主）</h3>
      <table><tr><th>级别</th><th>动作</th><th>处理</th></tr>
      <tr><td><span class="badge b-MATCHED">绿</span></td><td>查询 / 比价 / 检索与写入记忆</td><td>直接做，事后可查轨迹</td></tr>
      <tr><td><span class="badge b-PENDING">黄</span></td><td>下采购单（金额 &lt; 阈值）</td><td>阈值内自主，写回记忆</td></tr>
      <tr><td><span class="badge b-HIGH">红</span></td><td>超阈值采购 / 全部货源有负面记录</td><td>生成待确认，人不点头不执行</td></tr></table></div>`;
}

window.agent_run = async (scenario) => {
  const el = document.querySelector("#agent-run-msg");
  el.textContent = "运行中…";
  const d = await api("/aiagent/run", { method: "POST", body: { mode: "auto", scenario: scenario || "all" } });
  el.textContent = d.ok ? `[${d.engine}] ${d.summary}` : d.msg;
};

async function agent_tasks() {
  const d = await api("/aiagent/tasks?status=PENDING");
  return `<div class="panel"><h3>需要你确认的事（${d.rows.length}）</h3>
    <table><tr><th>时间</th><th>事项</th><th>原因</th><th>级别</th><th>操作</th></tr>
    ${d.rows.map((t) => `<tr><td>${esc(t.time)}</td><td><b>${esc(t.title)}</b></td>
      <td class="muted">${esc(t.detail)}</td><td><span class="badge b-HIGH">红</span></td>
      <td><button class="btn mint" onclick="agent_approve(${t.id})">批准执行</button>
          <button class="btn" onclick="agent_reject(${t.id})">驳回</button></td></tr>`).join("") ||
      '<tr><td colspan="5" class="muted">没有待确认事项——AI 都处理完了</td></tr>'}</table></div>`;
}

window.agent_approve = async (id) => { await api(`/aiagent/tasks/${id}/approve`, { method: "POST", body: {} }); route(); };
window.agent_reject = async (id) => {
  const note = prompt("驳回原因（会写入 AI 记忆，帮它下次做对）：") || "人工驳回";
  await api(`/aiagent/tasks/${id}/reject`, { method: "POST", body: { note } });
  route();
};

async function agent_runs() {
  const d = await api("/aiagent/runs");
  return `<div class="panel"><h3>运行轨迹（每一步都可解释）</h3>${d.rows.map((r) => `
    <div class="cap" style="background:#F6F8FE;border-radius:8px;padding:10px;margin:8px 0">
      <b>#${r.id}</b> ${esc(r.time)} · ${esc(r.scenario)} · ${esc(r.engine)} · 触发:${esc(r.trigger_src)}
      <span class="badge b-${r.status === "DONE" ? "MATCHED" : r.status === "NEED_CONFIRM" ? "PENDING" : "HIGH"}">${esc(r.status)}</span>
      <div>${esc(r.summary)}</div>
      <details><summary class="muted">决策步骤（${r.steps.length}）</summary>
        <pre style="font-size:15px;overflow:auto;max-height:300px">${esc(JSON.stringify(r.steps, null, 2))}</pre></details>
    </div>`).join("") || '<span class="muted">还没有运行记录</span>'}</div>`;
}

async function agent_memory() {
  const d = await api("/aiagent/memory");
  return `<div class="panel"><h3>长期记忆（决策与后果，不是流水账）</h3>
    <div class="row" style="gap:8px;margin-bottom:8px">
      <input id="am-subject" placeholder="主题（供应商/SKU/买家）" style="width:200px">
      <input id="am-content" placeholder="内容，如：XX供应商发货慢3天，客诉2单，不再优先选" style="flex:1">
      <button class="btn mint" onclick="agent_addMem()">写入</button></div>
    <table><tr><th>时间</th><th>类型</th><th>主题</th><th>内容</th><th></th></tr>
    ${d.rows.map((m) => `<tr><td>${esc(m.time)}</td><td>${esc(m.kind)}</td>
      <td><code>${esc(m.subject)}</code></td><td>${esc(m.content)}</td>
      <td><a href="javascript:void(0)" style="color:#C81E2B" onclick="agent_delMem(${m.id})">删</a></td></tr>`).join("")}
    </table></div>`;
}

window.agent_addMem = async () => {
  await api("/aiagent/memory", { method: "POST", body: {
    subject: document.querySelector("#am-subject").value,
    content: document.querySelector("#am-content").value } });
  route();
};
window.agent_delMem = async (id) => { await api(`/aiagent/memory/${id}`, { method: "DELETE" }); route(); };
