/* 用户与审计（RBAC）页面：用户管理 / 角色权限矩阵 / 审计日志 / 登录历史
 * 依赖全局助手 api/esc/badge/route/state；所有 window 动作函数均以 rbac_ 前缀命名。
 * 前端权限控制：按 /api/rbac/me 返回的权限表隐藏无权按钮与导航项（后端强拦截
 * 目前覆盖本模块自身接口，全局强拦截见 rbac.py 文档待办）。 */

window.rbacState = {
  tab: "users",
  kw: "",                                                        // 用户搜索
  au: { user: "", path: "", sensitive: 0, range: "", page: 1 }, // 审计筛选
  lg: { user: "", result: "", range: "", page: 1 },             // 登录历史筛选
};

/* ---------------- 小助手 ---------------- */
const rbacRoleBadge = (role, label) => {
  const cls = { admin: "b-ROUTED", ops: "b-AUDITED", finance: "b-SHIPPED", viewer: "b-CANCELLED" }[role] || "b-NEW";
  return `<span class="badge ${cls}">${esc(label || role)}</span>`;
};
const rbacMethodBadge = (m) => {
  const cls = { POST: "b-AUDITED", PUT: "b-SUGGESTED", DELETE: "b-EXCEPTION" }[m] || "b-NEW";
  return `<span class="badge ${cls}">${esc(m)}</span>`;
};
const rbacStatusColor = (code) => (code >= 400 ? "#E5484D" : code >= 300 ? "#B77800" : "#02997A");

const rbacSvg = (data, unit, color = "#02C39A", w = 560, h = 110) => {
  const max = Math.max(...data, 1), step = w / (data.length - 1 || 1);
  const pts = data.map((v, i) => `${(i * step).toFixed(1)},${(h - 14 - (v / max) * (h - 28)).toFixed(1)}`).join(" ");
  return `<svg viewBox="0 0 ${w} ${h}" style="width:100%">
    <polyline points="${pts}" fill="none" stroke="${color}" stroke-width="2.5"/>
    <polyline points="0,${h - 14} ${w},${h - 14}" stroke="#E1E9F8" stroke-width="1"/>
    <text x="2" y="12" font-size="10" fill="#9AA6C0">峰值 ${max} ${unit}</text></svg>`;
};

/* ---------------- Tab 1：用户管理 ---------------- */
const rbacUsersTab = async (canWrite) => {
  const d = await api(`/rbac/users?kw=${encodeURIComponent(rbacState.kw)}`);
  const roleOpts = (cur) => d.roles.map(r => `<option value="${r.key}" ${r.key === cur ? "selected" : ""}>${esc(r.label)}</option>`).join("");
  const addForm = canWrite ? `
    <div class="panel"><h3>➕ 新建用户</h3>
      <div class="row" style="flex-wrap:wrap;gap:8px">
        <input id="rbac-nu-username" placeholder="用户名（2-32位字母/数字/_-.）" style="width:200px">
        <input id="rbac-nu-password" type="password" placeholder="初始密码（≥6位）" style="width:170px">
        <input id="rbac-nu-name" placeholder="姓名" style="width:140px">
        <select id="rbac-nu-role">${roleOpts("viewer")}</select>
        <button class="btn mint" onclick="rbac_addUser()">创建用户</button>
      </div>
      <p class="muted" style="margin:8px 0 0">密码以 pbkdf2_hmac(sha256, 12万次迭代 + 随机盐) 哈希存储，不可逆。</p>
    </div>` : "";
  return `${addForm}
    <div class="panel"><div class="row"><h3>👤 用户列表（${d.rows.length} 人）</h3><span class="spacer"></span>
      <input id="rbac-user-kw" placeholder="搜索用户名/姓名" value="${esc(rbacState.kw)}" style="width:160px">
      <button class="btn sm ghost" onclick="rbac_userSearch()">搜索</button>
      <a class="btn sm ghost" href="/api/rbac/users/export" target="_blank">导出 CSV</a></div>
    ${canWrite ? `<div class="row" style="gap:8px;margin-bottom:8px">
      <span class="muted">勾选后批量：</span>
      <button class="btn sm ghost" onclick="rbac_batch('enable')">启用</button>
      <button class="btn sm ghost" onclick="rbac_batch('disable')">停用</button>
      <button class="btn sm ghost" onclick="rbac_batch('unlock')">解锁</button></div>` : ""}
    <table><tr>${canWrite ? "<th></th>" : ""}<th>ID</th><th>用户名</th><th>姓名</th><th>角色</th><th>状态</th><th>在线</th><th>登录失败</th><th>最近登录</th><th>创建时间</th>${canWrite ? "<th>操作</th>" : ""}</tr>
    ${d.rows.map(u => {
      const builtin = u.username === "admin";
      const lockInfo = u.locked_remain > 0
        ? `<span class="badge b-EXCEPTION">锁定中 ${u.locked_remain}s</span>`
        : (u.fails > 0 ? `<span class="badge b-SUGGESTED">失败 ${u.fails} 次</span>` : '<span class="muted">-</span>');
      const nameCell = canWrite && !builtin
        ? `<input id="rbac-un-${u.id}" value="${esc(u.name)}" style="width:110px">`
        : esc(u.name);
      const roleCell = canWrite && !builtin
        ? `<select id="rbac-ur-${u.id}">${roleOpts(u.role)}</select>`
        : rbacRoleBadge(u.role, u.role_label);
      const actions = canWrite ? `<td>
          ${builtin ? "" : `<button class="btn sm ghost" onclick="rbac_saveUser(${u.id})">保存</button>`}
          <button class="btn sm ghost" onclick="rbac_resetPw(${u.id}, '${esc(u.username)}')">重置密码</button>
          ${builtin ? "" : `<button class="btn sm ${u.enabled ? "red" : "mint"}" onclick="rbac_toggleUser(${u.id})">${u.enabled ? "停用" : "启用"}</button>`}
          ${(u.fails > 0 || u.locked_remain > 0) ? `<button class="btn sm ghost" onclick="rbac_unlock('${esc(u.username)}')">解锁</button>` : ""}
          ${builtin ? "" : `<button class="btn sm red" onclick="rbac_delUser(${u.id}, '${esc(u.username)}')">删除</button>`}
        </td>` : "";
      return `<tr>${canWrite ? `<td>${builtin ? "" : `<input type="checkbox" data-rbacid="${u.id}">`}</td>` : ""}<td class="muted">${u.id}</td>
        <td><b>${esc(u.username)}</b>${builtin ? ' <span class="pill">内置</span>' : ""}</td>
        <td>${nameCell}</td><td>${roleCell}</td>
        <td>${u.enabled ? '<span class="badge b-DELIVERED">启用</span>' : '<span class="badge b-CANCELLED">已停用</span>'}</td>
        <td>${u.online ? '<span class="badge b-SHIPPED">● 在线</span>' : `<span class="muted" title="最近活跃 ${esc(u.last_seen)}">离线</span>`}</td>
        <td>${lockInfo}</td><td class="muted">${u.last_login}</td><td class="muted">${u.created}</td>${actions}</tr>`;
    }).join("")}</table>
    <p class="muted" style="margin:10px 0 0">内置角色说明：${d.roles.map(r => `<b>${esc(r.label)}</b>（${esc(r.desc)}）`).join("　")}</p></div>`;
};

/* ---------------- Tab 2：角色权限矩阵 + 登录安全策略 ---------------- */
const rbacPolicyPanel = async (canWrite) => {
  const d = await api("/rbac/policy");
  const p = d.policy;
  return `<div class="panel"><h3>🛡 登录安全策略（保存后立即生效）</h3>
    <div class="row" style="flex-wrap:wrap;gap:12px">
      <label class="muted">密码最短长度 <input id="rbac-po-minlen" type="number" min="4" max="64" value="${p.min_len}" style="width:64px" ${canWrite ? "" : "disabled"}></label>
      <label class="muted"><input type="checkbox" id="rbac-po-digit" ${p.require_digit ? "checked" : ""} ${canWrite ? "" : "disabled"}> 必须含数字</label>
      <label class="muted"><input type="checkbox" id="rbac-po-letter" ${p.require_letter ? "checked" : ""} ${canWrite ? "" : "disabled"}> 必须含字母</label>
      <label class="muted">连续失败锁定阈值 <input id="rbac-po-fails" type="number" min="3" max="20" value="${p.lock_max_fails}" style="width:56px" ${canWrite ? "" : "disabled"}> 次</label>
      <label class="muted">锁定时长 <input id="rbac-po-secs" type="number" min="60" max="86400" value="${p.lock_seconds}" style="width:80px" ${canWrite ? "" : "disabled"}> 秒</label>
      <label class="muted">会话空闲超时 <input id="rbac-po-timeout" type="number" min="0" max="28800" value="${p.session_timeout}" style="width:80px" ${canWrite ? "" : "disabled"}> 秒（0=不限）</label>
      <label class="muted">日志保留 <input id="rbac-po-retention" type="number" min="7" max="365" value="${p.retention_days}" style="width:64px" ${canWrite ? "" : "disabled"}> 天</label>
      ${canWrite ? '<button class="btn sm mint" onclick="rbac_savePolicy()">保存策略</button>' : ""}
    </div>
    <p class="muted" style="margin:8px 0 0">默认：${d.defaults.min_len} 位起、连续 ${d.defaults.lock_max_fails} 次失败锁定 ${d.defaults.lock_seconds / 60} 分钟；锁定状态为内存 + rbac_lockouts 表双记录。</p></div>`;
};

const rbacPermsTab = async (canWrite) => {
  const d = await api("/rbac/perms");
  const map = {};
  d.rows.forEach(r => { map[`${r.role}|${r.resource}|${r.action}`] = r.allowed; });
  window.rbacPermMeta = {
    roles: d.roles.filter(r => r.key !== "admin").map(r => r.key),
    resources: d.resources.map(r => r.key),
  };
  const cell = (role, res, act) => {
    const isAdmin = role === "admin";
    const on = isAdmin ? true : !!map[`${role}|${res}|${act}`];
    return `<td style="text-align:center"><input type="checkbox" id="rbac-pm-${role}-${res}-${act}"
      ${on ? "checked" : ""} ${isAdmin || !canWrite ? "disabled" : ""}></td>`;
  };
  const head1 = d.roles.map(r => `<th colspan="2" style="text-align:center">${esc(r.label)}<div class="muted" style="font-weight:400">${r.key}</div></th>`).join("");
  const head2 = d.roles.map(() => `<th style="text-align:center">读</th><th style="text-align:center">写</th>`).join("");
  return `<div class="panel"><h3>🧩 角色 × 资源 × 动作 权限矩阵</h3>
    <table><tr><th rowspan="2">资源（模块）</th>${head1}</tr><tr>${head2}</tr>
    ${d.resources.map(res => `<tr><td><b>${esc(res.label)}</b> <span class="muted">${res.key}</span></td>
      ${d.roles.map(r => cell(r.key, res.key, "read") + cell(r.key, res.key, "write")).join("")}</tr>`).join("")}</table>
    ${canWrite ? `<div class="row" style="margin-top:12px;gap:8px;flex-wrap:wrap">
      <button class="btn mint" onclick="rbac_savePerms()">保存权限矩阵</button>
      ${d.roles.filter(r => r.key !== "admin").map(r => `<button class="btn ghost sm" onclick="rbac_resetPerms('${r.key}')">恢复${esc(r.label)}默认</button>`).join("")}
      <button class="btn ghost sm" onclick="rbac_resetPerms('')">全部恢复默认</button>
      <span class="spacer"></span>
      <span class="muted">权限复制</span>
      <select id="rbac-clone-src">${d.roles.map(r => `<option value="${r.key}">${esc(r.label)}</option>`).join("")}</select>
      <span class="muted">→</span>
      <select id="rbac-clone-dst">${d.roles.filter(r => r.key !== "admin").map(r => `<option value="${r.key}">${esc(r.label)}</option>`).join("")}</select>
      <button class="btn ghost sm" onclick="rbac_clonePerms()">复制</button>
    </div>` : '<p class="muted" style="margin-top:10px">当前角色为只读，无法修改权限矩阵。</p>'}
    <p class="muted" style="margin-top:10px">说明：admin 为代码级全权角色（不可勾选修改）。勾选保存后立即生效：
    后端对本模块接口强制拦截；其他模块由前端按矩阵隐藏按钮/导航（校验接口 GET /api/rbac/can?res=模块key&act=read|write）。</p></div>
    ${await rbacPolicyPanel(canWrite)}`;
};

/* ---------------- Tab 3：审计日志 ---------------- */
const rbacAuditsTab = async (canWrite) => {
  const f = rbacState.au;
  const qs = `user=${encodeURIComponent(f.user)}&path=${encodeURIComponent(f.path)}&sensitive=${f.sensitive ? 1 : 0}&rng=${f.range}&page=${f.page}`;
  const [d, sm] = await Promise.all([api(`/rbac/audits?${qs}`), api("/rbac/audits/summary")]);
  const delta = sm.today_n - sm.yesterday_n;
  const summaryPanel = `<div class="grid2">
    <div class="panel"><h3>今日操作 TOP 用户 / 路径</h3>
      <table><tr><th>用户</th><th>操作数</th><th>路径</th><th>次数</th></tr>
      ${Array.from({ length: Math.max(sm.by_user.length, sm.by_path.length) }, (_, i) => {
        const u = sm.by_user[i], p = sm.by_path[i];
        return `<tr><td>${u ? esc(u.k) : ""}</td><td class="muted">${u ? u.n : ""}</td>
          <td class="muted">${p ? esc(p.k) : ""}</td><td class="muted">${p ? p.n : ""}</td></tr>`;
      }).join("") || ""}</table>
      ${sm.by_user.length ? "" : '<div class="muted" style="padding:10px">今日暂无写操作。</div>'}</div>
    <div class="panel"><h3>今日操作概况</h3>
      <div class="cards" style="grid-template-columns:repeat(2,1fr)">
        <div class="card"><div class="v">${sm.today_n}</div><div class="t">今日写操作（昨日 ${sm.yesterday_n}，${delta >= 0 ? "+" : ""}${delta}）</div></div>
        <div class="card"><div class="v ${sm.error_n ? "red" : "mint"}">${sm.error_n}</div><div class="t">失败请求（≥400）· 失败率 ${sm.error_rate}%</div></div>
      </div>
      <div class="row" style="margin-top:8px;flex-wrap:wrap;gap:6px">
        ${sm.by_method.map(m => `<span class="pill">${esc(m.k)} × ${m.n}</span>`).join("") || '<span class="muted">-</span>'}
      </div></div>
  </div>`;
  const rngOpts = [["", "全部时间"], ["1h", "近 1 小时"], ["24h", "近 24 小时"], ["today", "今天"]]
    .map(([k, v]) => `<option value="${k}" ${f.range === k ? "selected" : ""}>${v}</option>`).join("");
  return `${summaryPanel}
    <div class="panel"><h3>📜 操作审计（/api/* 写操作自动记录，共 ${d.total} 条）</h3>
    <div class="row" style="flex-wrap:wrap;gap:8px;margin-bottom:10px">
      <input id="rbac-au-user" placeholder="筛选用户" value="${esc(f.user)}" style="width:130px">
      <input id="rbac-au-path" placeholder="筛选路径（如 /orders）" value="${esc(f.path)}" style="width:190px">
      <select id="rbac-au-range">${rngOpts}</select>
      <label class="muted"><input type="checkbox" id="rbac-au-sens" ${f.sensitive ? "checked" : ""}> 仅敏感操作</label>
      <button class="btn sm" onclick="rbac_auSearch()">查询</button>
      <button class="btn sm ghost" onclick="rbac_auReset()">重置</button>
      <a class="btn sm ghost" href="/api/rbac/audits/export?${qs}" target="_blank">导出 CSV</a>
      ${canWrite ? '<button class="btn sm red" onclick="rbac_clearAudits()">清空日志</button>' : ""}
    </div>
    <table><tr><th>时间</th><th>用户</th><th>角色</th><th>方法</th><th>路径</th><th>状态码</th><th>IP</th><th>详情（密码已脱敏）</th></tr>
    ${d.rows.map(a => `<tr ${a.sensitive ? 'style="background:#FDF3F3"' : ""} title="客户端: ${esc(a.ua || "-")}">
      <td class="muted">${a.time}</td><td><b>${esc(a.user)}</b></td>
      <td>${rbacRoleBadge(a.role, a.role)}</td><td>${rbacMethodBadge(a.method)}</td>
      <td ${a.sensitive ? 'style="color:#E5484D"' : ""}>${esc(a.path)}${a.sensitive ? ' <span class="badge b-EXCEPTION">敏感</span>' : ""}</td>
      <td style="color:${rbacStatusColor(a.status)}"><b>${a.status}</b></td>
      <td class="muted">${esc(a.ip)}</td><td class="muted">${esc(a.detail || "")}</td></tr>`).join("")}</table>
    ${d.rows.length ? "" : '<div class="muted" style="padding:14px">没有匹配的审计记录。</div>'}
    <div class="pager"><span class="muted">共 ${d.total} 条</span>
      <button class="btn ghost sm" ${f.page <= 1 ? "disabled" : ""} onclick="rbac_auPage(${f.page - 1})">上一页</button>
      <span>${f.page}</span>
      <button class="btn ghost sm" ${f.page * d.size >= d.total ? "disabled" : ""} onclick="rbac_auPage(${f.page + 1})">下一页</button></div></div>`;
};

/* ---------------- Tab 4：登录历史 ---------------- */
const rbacLoginsTab = async (st) => {
  const f = rbacState.lg;
  const lgQs = `user=${encodeURIComponent(f.user)}&result=${f.result}&rng=${f.range}&page=${f.page}`;
  const d = await api(`/rbac/login_logs?${lgQs}`);
  const lockedPanel = st.locked_list.length ? `
    <div class="panel"><h3>🔒 当前锁定中的账号（连续 5 次失败锁定 10 分钟）</h3>
    <table><tr><th>用户名</th><th>失败次数</th><th>剩余锁定</th><th>操作</th></tr>
    ${st.locked_list.map(l => `<tr><td><b>${esc(l.username)}</b></td><td style="color:#E5484D">${l.fail_count}</td>
      <td>${l.remain} 秒</td><td><button class="btn sm ghost" onclick="rbac_unlock('${esc(l.username)}')">解锁</button></td></tr>`).join("")}</table></div>` : "";
  const topPanel = (st.top_fail_user.length || st.top_fail_ip.length) ? `
    <div class="grid2">
      <div class="panel"><h3>今日失败登录 TOP 用户</h3><table><tr><th>用户名</th><th>失败次数</th></tr>
        ${st.top_fail_user.map(t => `<tr><td>${esc(t.k)}</td><td style="color:#E5484D">${t.n}</td></tr>`).join("")}</table></div>
      <div class="panel"><h3>今日失败登录 TOP IP</h3><table><tr><th>IP</th><th>失败次数</th></tr>
        ${st.top_fail_ip.map(t => `<tr><td>${esc(t.k)}</td><td style="color:#E5484D">${t.n}</td></tr>`).join("")}</table></div>
    </div>` : "";
  return `${lockedPanel}${topPanel}
    <div class="panel"><h3>🔑 登录历史（共 ${d.total} 条）</h3>
    <div class="row" style="gap:8px;margin-bottom:10px">
      <input id="rbac-lg-user" placeholder="筛选用户名" value="${esc(f.user)}" style="width:150px">
      <select id="rbac-lg-result">
        <option value="" ${f.result === "" ? "selected" : ""}>全部结果</option>
        <option value="1" ${f.result === "1" ? "selected" : ""}>仅成功</option>
        <option value="0" ${f.result === "0" ? "selected" : ""}>仅失败</option></select>
      <select id="rbac-lg-range">
        ${[["", "全部时间"], ["1h", "近 1 小时"], ["24h", "近 24 小时"], ["today", "今天"]]
          .map(([k, v]) => `<option value="${k}" ${f.range === k ? "selected" : ""}>${v}</option>`).join("")}</select>
      <button class="btn sm" onclick="rbac_lgSearch()">查询</button>
      <a class="btn sm ghost" href="/api/rbac/login_logs/export?${lgQs}" target="_blank">导出 CSV</a>
    </div>
    <table><tr><th>时间</th><th>用户名</th><th>IP</th><th>结果</th><th>说明</th></tr>
    ${d.rows.map(l => `<tr><td class="muted">${l.time}</td><td><b>${esc(l.username)}</b></td>
      <td class="muted">${esc(l.ip)}</td>
      <td>${l.success ? '<span class="badge b-DELIVERED">成功</span>' : '<span class="badge b-EXCEPTION">失败</span>'}</td>
      <td class="${l.success ? "muted" : ""}" ${l.success ? "" : 'style="color:#E5484D"'}>${esc(l.reason)}</td></tr>`).join("")}</table>
    <div class="pager"><span class="muted">共 ${d.total} 条</span>
      <button class="btn ghost sm" ${f.page <= 1 ? "disabled" : ""} onclick="rbac_lgPage(${f.page - 1})">上一页</button>
      <span>${f.page}</span>
      <button class="btn ghost sm" ${f.page * d.size >= d.total ? "disabled" : ""} onclick="rbac_lgPage(${f.page + 1})">下一页</button></div></div>`;
};

/* ---------------- 页面注册 ---------------- */
registerPage("rbac", "用户与审计", "🔐", async () => {
  const [st, me] = await Promise.all([api("/rbac/stats"), api("/rbac/me")]);
  window.rbacMe = me;
  if (st && st.ok === false) {
    return `<div class="topbar"><div><h1>用户与审计</h1><div class="sub">RBAC 多用户 · 权限矩阵 · 操作审计 · 登录安全</div></div></div>
      <div class="panel"><p style="color:#E5484D">⛔ ${esc(st.msg || "当前角色无本模块访问权限")}</p></div>`;
  }
  const canWrite = !!(me.perms && me.perms.rbac && me.perms.rbac.write);
  const tabs = [["users", "👤 用户管理"], ["perms", "🧩 角色权限矩阵"], ["audits", "📜 审计日志"], ["logins", "🔑 登录历史"]];
  let body;
  if (rbacState.tab === "perms") body = await rbacPermsTab(canWrite);
  else if (rbacState.tab === "audits") body = await rbacAuditsTab(canWrite);
  else if (rbacState.tab === "logins") body = await rbacLoginsTab(st);
  else body = await rbacUsersTab(canWrite);
  return `<div class="topbar"><div><h1>用户与审计</h1>
      <div class="sub">RBAC 多用户 · 权限矩阵 · 操作审计（after_request 钩子自动记录）· 登录安全</div></div>
    <div class="row" style="gap:8px">
      <span class="pill">👤 ${esc(me.name || me.user)} · ${esc(me.role_label)}</span>
      <button class="btn ghost sm" onclick="rbac_changePw()">修改密码</button>
      <button class="btn ghost sm" onclick="rbac_logout()">登出</button></div></div>
    <div class="cards">
      <div class="card"><div class="v">${st.users_total}</div><div class="t">用户数（启用 ${st.users_enabled}）</div></div>
      <div class="card"><div class="v mint">${st.online_n}</div><div class="t">在线用户（5 分钟内活跃）</div></div>
      <div class="card"><div class="v">${st.ops_today}</div><div class="t">今日操作数</div></div>
      <div class="card"><div class="v ${st.sens_today ? "red" : "mint"}">${st.sens_today}</div><div class="t">今日敏感操作</div></div>
      <div class="card"><div class="v ${st.fail_today ? "red" : "mint"}">${st.fail_today}</div><div class="t">今日失败登录</div></div>
      <div class="card"><div class="v ${st.locked_n ? "red" : "mint"}">${st.locked_n}</div><div class="t">锁定中账号</div></div>
    </div>
    <div class="grid2">
      <div class="panel"><h3>近 24 小时写操作趋势</h3>${rbacSvg(st.series_ops, "次/小时")}</div>
      <div class="panel"><h3>近 24 小时失败登录趋势</h3>${rbacSvg(st.series_fail, "次/小时", "#E5484D")}</div>
    </div>
    <div class="tabs">${tabs.map(([k, v]) => `<button class="${rbacState.tab === k ? "on" : ""}" onclick="rbac_setTab('${k}')">${v}</button>`).join("")}</div>
    ${body}`;
}, { order: 15, noRefresh: true });

/* ---------------- 动作函数（全部 rbac_ 前缀并挂 window） ---------------- */
window.rbac_setTab = (t) => { rbacState.tab = t; route(); };

window.rbac_addUser = async () => {
  const body = {
    username: document.getElementById("rbac-nu-username").value.trim(),
    password: document.getElementById("rbac-nu-password").value,
    name: document.getElementById("rbac-nu-name").value.trim(),
    role: document.getElementById("rbac-nu-role").value,
  };
  if (!body.username || !body.password) return alert("请填写用户名和初始密码");
  const r = await api("/rbac/users", { method: "POST", body });
  if (!r.ok) return alert("创建失败：" + (r.msg || ""));
  route();
};

window.rbac_saveUser = async (id) => {
  const r = await api(`/rbac/users/${id}`, { method: "POST", body: {
    name: document.getElementById(`rbac-un-${id}`).value.trim(),
    role: document.getElementById(`rbac-ur-${id}`).value,
  } });
  if (!r.ok) return alert("保存失败：" + (r.msg || ""));
  route();
};

window.rbac_resetPw = async (id, uname) => {
  const pw = prompt(`为用户「${uname}」设置新密码（至少 6 位）：`);
  if (pw === null) return;
  const r = await api(`/rbac/users/${id}/reset_password`, { method: "POST", body: { password: pw } });
  alert(r.ok ? "密码已重置（并已解除该账号的登录锁定）" : "重置失败：" + (r.msg || ""));
  route();
};

window.rbac_toggleUser = async (id) => {
  const r = await api(`/rbac/users/${id}/toggle`, { method: "POST" });
  if (!r.ok) return alert(r.msg || "操作失败");
  route();
};

window.rbac_delUser = async (id, uname) => {
  if (!confirm(`确认删除用户「${uname}」？此操作不可恢复。`)) return;
  const r = await api(`/rbac/users/${id}`, { method: "DELETE" });
  if (!r.ok) return alert("删除失败：" + (r.msg || ""));
  route();
};

window.rbac_unlock = async (uname) => {
  const r = await api("/rbac/unlock", { method: "POST", body: { username: uname } });
  alert(r.ok ? `账号「${uname}」已解锁` : "解锁失败：" + (r.msg || ""));
  route();
};

window.rbac_savePerms = async () => {
  const m = window.rbacPermMeta || { roles: [], resources: [] };
  const perms = [];
  for (const role of m.roles) for (const res of m.resources) for (const act of ["read", "write"]) {
    const el = document.getElementById(`rbac-pm-${role}-${res}-${act}`);
    if (el) perms.push({ role, resource: res, action: act, allowed: el.checked ? 1 : 0 });
  }
  const r = await api("/rbac/perms", { method: "POST", body: { perms } });
  alert(r.ok ? `已保存 ${r.saved} 项权限，立即生效` : "保存失败：" + (r.msg || ""));
  route();
};

window.rbac_resetPerms = async (role) => {
  if (!confirm(role ? `确认将角色「${role}」恢复为内置默认权限？` : "确认将全部角色恢复为内置默认权限？")) return;
  const r = await api("/rbac/perms/reset", { method: "POST", body: { role } });
  alert(r.ok ? `已恢复默认（${r.saved} 项）` : "操作失败：" + (r.msg || ""));
  route();
};

window.rbac_auSearch = () => {
  rbacState.au = {
    user: document.getElementById("rbac-au-user").value.trim(),
    path: document.getElementById("rbac-au-path").value.trim(),
    sensitive: document.getElementById("rbac-au-sens").checked ? 1 : 0,
    range: document.getElementById("rbac-au-range").value,
    page: 1,
  };
  route();
};
window.rbac_auReset = () => { rbacState.au = { user: "", path: "", sensitive: 0, range: "", page: 1 }; route(); };
window.rbac_auPage = (p) => { rbacState.au.page = Math.max(1, p); route(); };

window.rbac_lgSearch = () => {
  rbacState.lg = {
    user: document.getElementById("rbac-lg-user").value.trim(),
    result: document.getElementById("rbac-lg-result").value,
    range: document.getElementById("rbac-lg-range").value,
    page: 1,
  };
  route();
};
window.rbac_lgPage = (p) => { rbacState.lg.page = Math.max(1, p); route(); };

window.rbac_userSearch = () => {
  rbacState.kw = document.getElementById("rbac-user-kw").value.trim();
  route();
};

window.rbac_batch = async (op) => {
  const ids = Array.from(document.querySelectorAll("input[data-rbacid]:checked"))
    .map(el => +el.getAttribute("data-rbacid"));
  if (!ids.length) return alert("请先勾选要操作的用户");
  const label = { enable: "启用", disable: "停用", unlock: "解锁" }[op];
  if (!confirm(`确认批量${label} ${ids.length} 个用户？`)) return;
  const r = await api("/rbac/users/batch", { method: "POST", body: { op, ids } });
  alert(r.ok ? `已${label} ${r.done} 个（跳过 ${r.skipped} 个）` : "操作失败：" + (r.msg || ""));
  route();
};

/* 供其他模块复用的权限判断助手：rbac_can('orders','write') → bool
 * 基于 /api/rbac/me 的缓存（rbacApplyNav 启动时拉取），无缓存时放行以免误伤。 */
window.rbac_can = (res, act) => {
  const p = window.rbacMe && window.rbacMe.perms && window.rbacMe.perms[res];
  return p ? !!p[act || "read"] : true;
};

window.rbac_savePolicy = async () => {
  const policy = {
    min_len: +document.getElementById("rbac-po-minlen").value,
    require_digit: document.getElementById("rbac-po-digit").checked ? 1 : 0,
    require_letter: document.getElementById("rbac-po-letter").checked ? 1 : 0,
    lock_max_fails: +document.getElementById("rbac-po-fails").value,
    lock_seconds: +document.getElementById("rbac-po-secs").value,
    session_timeout: +document.getElementById("rbac-po-timeout").value,
    retention_days: +document.getElementById("rbac-po-retention").value,
  };
  const r = await api("/rbac/policy", { method: "POST", body: { policy } });
  alert(r.ok ? "安全策略已保存，立即生效" : "保存失败：" + (r.msg || ""));
  route();
};

window.rbac_clonePerms = async () => {
  const src = document.getElementById("rbac-clone-src").value;
  const dst = document.getElementById("rbac-clone-dst").value;
  if (!confirm(`确认把「${src}」的全部权限复制给「${dst}」？将覆盖其现有配置。`)) return;
  const r = await api("/rbac/perms/clone", { method: "POST", body: { src, dst } });
  alert(r.ok ? `已复制 ${r.saved} 项权限` : "复制失败：" + (r.msg || ""));
  route();
};

window.rbac_changePw = async () => {
  const old = prompt("请输入当前密码：");
  if (old === null) return;
  const pw = prompt("请输入新密码（至少 6 位）：");
  if (pw === null) return;
  const r = await api("/rbac/change_password", { method: "POST", body: { old, new: pw } });
  alert(r.ok ? "密码修改成功，下次登录请使用新密码" : "修改失败：" + (r.msg || ""));
};

window.rbac_clearAudits = async () => {
  if (!confirm("确认清空全部审计日志？此操作不可恢复（清空动作自身会被记入新日志与系统动态）。")) return;
  const r = await api("/rbac/audits/clear", { method: "POST" });
  alert(r.ok ? `已清空 ${r.cleared} 条审计日志` : "操作失败：" + (r.msg || ""));
  route();
};

window.rbac_logout = async () => {
  await api("/rbac/logout", { method: "POST" });
  location.reload();
};

/* ---------------- 按权限过滤左侧导航（前端显隐控制） ---------------- */
const rbacApplyNav = async () => {
  try {
    const me = await api("/rbac/me");
    if (!me || !me.perms) return;
    window.rbacMe = me;
    for (let i = NAV.length - 1; i >= 0; i--) {
      const p = me.perms[NAV[i].key];
      if (p && !p.read) NAV.splice(i, 1); // 仅隐藏矩阵中明确无读权限的模块
    }
    renderNav();
  } catch (e) { /* 未登录等场景静默 */ }
};
setTimeout(rbacApplyNav, 400); // 等其余模块脚本注册完导航后再过滤
