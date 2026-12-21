/* 通知中心页面：收件箱 / 订阅规则 / 渠道配置 / 发送日志 */

const notifyState = { tab: "inbox", sub: "unread", page: 1, logStatus: "", logPage: 1, receiver: "" };

const NOTIFY_ST = {
  QUEUED: ["b-NEW", "排队中"], SENT: ["b-DELIVERED", "已发送"], DEGRADED: ["b-SUGGESTED", "降级待发"],
  DELAYED: ["b-AUDITED", "延迟中"], FAILED: ["b-EXCEPTION", "失败"],
};
const NOTIFY_LV = { HIGH: ["b-HIGH", "高"], MED: ["b-MED", "中"], LOW: ["b-CANCELLED", "低"] };
const notifyBadge = (s, map = NOTIFY_ST) => {
  const [cls, label] = map[s] || ["b-CANCELLED", s];
  return `<span class="badge ${cls}">${label}</span>`;
};

/* ---------------- 主页面 ---------------- */
registerPage("notify", "通知中心", "🔔", async () => {
  const ov = await api("/notify/overview");
  const tabs = [["inbox", "📥 收件箱"], ["subs", "🧩 订阅规则"], ["channels", "📡 渠道配置"], ["logs", "🧾 发送日志"]];
  const body = await ({ inbox: notifyRenderInbox, subs: notifyRenderSubs, channels: notifyRenderChannels, logs: notifyRenderLogs }[notifyState.tab] || notifyRenderInbox)();
  return `<div class="topbar"><div><h1>通知中心</h1>
      <div class="sub">告警/例外单/采购/对账事件 → 订阅矩阵分发 → 站内信/企微/钉钉/邮件 · 免打扰与聚合防轰炸</div></div>
      <div class="row">${ov.dnd_active ? `<span class="pill">🌙 免打扰中，${esc(ov.dnd_until)} 结束</span>` : ""}
      <button class="btn ghost" onclick="notify_scan()">⚡ 立即扫描分发</button></div></div>
    <div class="cards">
      <div class="card"><div class="v ${ov.unread ? "red" : "mint"}">${ov.unread}</div><div class="t">未读站内信</div></div>
      <div class="card"><div class="v">${ov.today_sent}</div><div class="t">今日已发送</div></div>
      <div class="card"><div class="v ${ov.degraded ? "red" : "mint"}">${ov.degraded}</div><div class="t">降级待发（可重试）</div></div>
      <div class="card"><div class="v">${ov.delayed}</div><div class="t">免打扰延迟中</div></div>
      <div class="card"><div class="v mint">${ov.agg_blocked}</div><div class="t">聚合拦截（防轰炸）</div></div>
      <div class="card"><div class="v ${ov.high_unread ? "red" : "mint"}">${ov.high_unread}</div>
        <div class="t">HIGH 未读${ov.escalated_today ? ` · 今日升级 ${ov.escalated_today}` : ""}</div></div>
    </div>
    <div class="tabs">${tabs.map(([k, v]) =>
      `<button class="${notifyState.tab === k ? "on" : ""}" onclick="notify_tab('${k}')">${v}</button>`).join("")}</div>
    ${body}`;
}, { order: 19, noRefresh: true });

/* ---------------- 收件箱 ---------------- */
async function notifyRenderInbox() {
  const d = await api(`/notify/inbox?tab=${notifyState.sub}&page=${notifyState.page}&kw=${encodeURIComponent(notifyState.kw || "")}`);
  const subs = [["unread", "未读"], ["read", "已读"], ["all", "全部"]];
  return `<div class="panel">
    <div class="row" style="margin-bottom:10px">
      ${subs.map(([k, v]) => `<button class="btn sm ${notifyState.sub === k ? "mint" : "ghost"}"
        onclick="notify_inboxTab('${k}')">${v} ${d.counts[k] ?? 0}</button>`).join("")}
      <input id="notify-inbox-kw" value="${esc(notifyState.kw || "")}" placeholder="搜索标题/内容"
        style="width:160px" onkeydown="if(event.key==='Enter')notify_inboxSearch()">
      <button class="btn sm ghost" onclick="notify_inboxSearch()">搜索</button>
      <span class="spacer"></span>
      <button class="btn sm ghost" onclick="notify_readAll()">✓ 全部已读</button>
      <button class="btn sm ghost" onclick="notify_clearRead()">🗑 清空已读</button>
    </div>
    ${d.rows.length ? d.rows.map(m => `
      <div class="feed" style="max-height:none"><div class="it" style="align-items:flex-start">
        <span class="tm">${m.time}</span>
        <div style="flex:1">
          <div class="row">
            ${m.unread ? '<span class="pill" style="background:#FDECEC;color:#C81E2B">未读</span>' : ""}
            ${notifyBadge(m.level, NOTIFY_LV)}
            <b>${esc(m.title)}</b>
            ${m.agg_count > 1 ? `<span class="pill">聚合 ×${m.agg_count}</span>` : ""}
            <span class="pill">${esc(m.event_label)}</span>
            <span class="spacer"></span>
            <button class="btn sm ghost" onclick="notify_detail(${m.id})">详情</button>
            ${m.unread ? `<button class="btn sm ghost" onclick="notify_read(${m.id})">标为已读</button>` : ""}
          </div>
          <div class="muted" style="margin-top:3px">${esc(m.body)}</div>
        </div>
      </div></div>`).join("")
      : '<div class="muted" style="padding:20px">暂无消息 ✓</div>'}
    <div class="pager"><span class="muted">共 ${d.total} 条</span>
      <button class="btn ghost sm" ${notifyState.page <= 1 ? "disabled" : ""} onclick="notify_inboxPage(${notifyState.page - 1})">上一页</button>
      <span>${notifyState.page}</span>
      <button class="btn ghost sm" ${notifyState.page * d.size >= d.total ? "disabled" : ""} onclick="notify_inboxPage(${notifyState.page + 1})">下一页</button>
    </div></div>`;
}

/* ---------------- 订阅规则（矩阵 + 联系人 + 模板） ---------------- */
async function notifyRenderSubs() {
  const rcv = notifyState.receiver ? `?receiver=${encodeURIComponent(notifyState.receiver)}` : "";
  const [d, tp, ct] = await Promise.all([api(`/notify/subs${rcv}`), api("/notify/templates"), api("/notify/contacts")]);
  notifyState.receiver = d.receiver;
  return `<div class="panel"><h3>订阅矩阵：事件类型 × 渠道 × 接收人</h3>
    <div class="row" style="margin-bottom:10px">
      <span class="muted">接收人</span>
      <input id="notify-rcv" value="${esc(d.receiver)}" style="width:140px">
      <button class="btn sm ghost" onclick="notify_switchReceiver()">切换</button>
      ${d.receivers.map(r => `<span class="pill" style="cursor:pointer" onclick="notify_pickReceiver('${esc(r)}')">${esc(r)}</span>`).join("")}
      <span class="spacer"></span><span class="muted">点击格子勾选/取消订阅，立即生效</span>
    </div>
    <table><tr><th>事件类型</th><th>级别</th>
      ${d.channels.map(c => `<th>${esc(c.name)}${c.enabled ? "" : ' <span class="muted">(停用)</span>'}</th>`).join("")}</tr>
    ${d.events.map(e => `<tr><td>${esc(e.label)}<div class="muted">${e.key}</div></td>
      <td>${notifyBadge(e.level, NOTIFY_LV)}</td>
      ${d.channels.map(c => {
        const on = d.active[`${e.key}:${c.id}`] === 1;
        return `<td><button class="btn sm ${on ? "mint" : "ghost"}"
          onclick="notify_subToggle('${e.key}',${c.id})">${on ? "✓ 已订阅" : "○ 未订阅"}</button></td>`;
      }).join("")}</tr>`).join("")}</table></div>
  <div class="panel"><h3>接收人通讯录（企微 @提醒 / 钉钉 @手机号 / 邮件按联系人邮箱投递）</h3>
    <table><tr><th>接收人</th><th>邮箱</th><th>手机号（钉钉@）</th><th>企微 UserID（@）</th><th>备注</th><th>订阅数</th><th>操作</th></tr>
    ${ct.rows.map(c => `<tr>
      <td><b>${esc(c.name)}</b><div class="muted">${c.created}</div></td>
      <td><input id="notify-ce-${c.id}" value="${esc(c.email)}" style="width:170px"></td>
      <td><input id="notify-cm-${c.id}" value="${esc(c.mobile)}" style="width:120px"></td>
      <td><input id="notify-cw-${c.id}" value="${esc(c.wecom_uid)}" style="width:120px"></td>
      <td><input id="notify-cn-${c.id}" value="${esc(c.note)}" style="width:140px"></td>
      <td class="muted">${c.subs}</td>
      <td><button class="btn sm" onclick="notify_saveContact(${c.id})">保存</button>
        <button class="btn sm red" onclick="notify_delContact(${c.id},'${esc(c.name)}')">删除</button></td></tr>`).join("")}
    </table>
    <div class="row" style="margin-top:10px">
      <input id="notify-nc-name" placeholder="接收人名称" style="width:110px">
      <input id="notify-nc-email" placeholder="邮箱（可空）" style="width:170px">
      <input id="notify-nc-mobile" placeholder="手机号（可空）" style="width:120px">
      <input id="notify-nc-wecom" placeholder="企微UserID（可空）" style="width:130px">
      <button class="btn sm mint" onclick="notify_addContact()">添加联系人</button>
      <span class="muted">添加后即可在上方矩阵中切换该接收人配置订阅</span>
    </div></div>
  <div class="panel"><h3>🧪 事件模拟台（联调渠道 / 模板 / 订阅，走完整分发管道）</h3>
    <div class="row">
      <select id="notify-sim-et">${d.events.map(e => `<option value="${e.key}">${esc(e.label)}（${e.key}）</option>`).join("")}</select>
      <input id="notify-sim-vars" placeholder='模板变量 JSON，如 {"title":"演练告警","atype":"drill"}' style="width:360px">
      <button class="btn sm mint" onclick="notify_simulate()">发送模拟事件</button>
      <span class="muted">生成的消息会出现在收件箱与发送日志中</span>
    </div></div>
  <div class="panel"><h3>消息模板（{变量} 自动替换，企微/钉钉按 markdown 拼装）</h3>
    <table><tr><th>事件</th><th>标题模板</th><th>正文模板</th><th></th></tr>
    ${tp.rows.map(t => `<tr><td>${esc(t.label)}<div class="muted">${esc(t.event_type)}</div></td>
      <td><input id="notify-tt-${t.id}" value="${esc(t.title_tpl)}" style="width:95%"></td>
      <td><input id="notify-tb-${t.id}" value="${esc(t.body_tpl)}" style="width:95%"></td>
      <td><button class="btn sm" onclick="notify_saveTpl(${t.id})">保存</button></td></tr>`).join("")}</table></div>`;
}

/* ---------------- 渠道配置 + 免打扰/聚合 ---------------- */
async function notifyRenderChannels() {
  const [d, st, hl] = await Promise.all([api("/notify/channels"), api("/notify/settings"), api("/notify/channels/health")]);
  const health = Object.fromEntries(hl.rows.map(h => [h.id, h]));
  const dot = (h) => !h ? "" : h.state === "ok"
    ? '<span title="正常" style="color:#027A63">●</span>'
    : h.state === "degraded"
      ? `<span title="近1小时降级 ${h.recent_fail} 条${h.backoff_left ? `，退避 ${h.backoff_left}s` : ""}" style="color:#C81E2B">●</span>`
      : '<span title="已停用" style="color:#44546E">●</span>';
  return `<div class="panel"><h3>通知渠道</h3>
    <table><tr><th>渠道</th><th>类型</th><th>配置（config_json）</th><th>发送/降级</th><th>状态</th><th>操作</th></tr>
    ${d.rows.map(c => `<tr>
      <td>${dot(health[c.id])} <b>${esc(c.name)}</b>
        <div class="muted">创建于 ${c.created}${health[c.id] && health[c.id].last_sent ? ` · 最近成功 ${health[c.id].last_sent}` : ""}</div></td>
      <td><span class="pill">${esc(c.type_label)}</span></td>
      <td>${c.ctype === "inbox" ? '<span class="muted">无需配置，直接投递收件箱</span>'
          : `<textarea id="notify-cfg-${c.id}" style="width:100%;min-height:56px;font-size:15px">${esc(c.config_json)}</textarea>`}</td>
      <td class="muted">${c.sent} / <span style="color:${c.degraded ? "#C81E2B" : "inherit"}">${c.degraded}</span></td>
      <td>${c.enabled ? '<span class="badge b-DELIVERED">已启用</span>' : '<span class="badge b-CANCELLED">已停用</span>'}</td>
      <td>${c.ctype !== "inbox" ? `<button class="btn sm" onclick="notify_saveChannel(${c.id})">保存</button>` : ""}
        <button class="btn sm mint" onclick="notify_testChannel(${c.id})">发送测试</button>
        <button class="btn sm ghost" onclick="notify_toggleChannel(${c.id})">${c.enabled ? "停用" : "启用"}</button></td></tr>`).join("")}
    </table>
    <div class="row" style="margin-top:12px">
      <span class="muted">新增渠道</span>
      <select id="notify-new-type">${Object.entries(d.types).filter(([k]) => k !== "inbox")
        .map(([k, v]) => `<option value="${k}">${v}</option>`).join("")}</select>
      <input id="notify-new-name" placeholder="渠道名称，如：企微·客服群" style="width:180px">
      <input id="notify-new-cfg" placeholder='config_json，如 {"webhook":"https://..."}' style="width:320px">
      <button class="btn sm mint" onclick="notify_addChannel()">添加</button>
    </div>
    <p class="muted" style="margin-top:8px">企微/钉钉：填机器人 webhook（钉钉可加 secret 加签）；邮件：host/port/ssl/user/password/to；
    自定义 Webhook：任意 http(s) 地址收标准 JSON（可配 secret 出 HMAC-SHA256 签名头）。任意渠道可加 "max_per_min" 限流。
    无外网或配置未就绪时消息降级为「降级待发」，自动按退避策略重试，也可在发送日志中手工重试，不影响业务流程。</p></div>
  <div class="panel"><h3>🌙 免打扰、聚合与每日摘要</h3>
    <div class="row">
      <label><input type="checkbox" id="notify-dnd-en" ${st.dnd.enabled ? "checked" : ""}> 启用夜间免打扰</label>
      <span class="muted">时段</span><input id="notify-dnd-s" value="${esc(st.dnd.start)}" style="width:70px">
      <span class="muted">至</span><input id="notify-dnd-e" value="${esc(st.dnd.end)}" style="width:70px">
      <span class="muted" style="margin-left:16px">相同事件聚合窗口</span>
      <input id="notify-agg" type="number" min="0" max="120" value="${st.agg_window}" style="width:60px"><span class="muted">分钟</span>
    </div>
    <div class="row" style="margin-top:8px">
      <label><input type="checkbox" id="notify-dg-en" ${st.digest.enabled ? "checked" : ""}> 启用每日摘要</label>
      <span class="muted">每天</span>
      <input id="notify-dg-h" type="number" min="0" max="23" value="${st.digest.hour}" style="width:56px">
      <span class="muted">点后自动生成（走「每日摘要」事件的订阅矩阵分发）</span>
      <button class="btn sm ghost" onclick="notify_runDigest()">立即生成摘要</button>
    </div>
    <div class="row" style="margin-top:8px">
      <label><input type="checkbox" id="notify-es-en" ${st.escalate.enabled ? "checked" : ""}> HIGH 通知超时未读升级</label>
      <input id="notify-es-min" type="number" min="0" max="1440" value="${st.escalate.minutes}" style="width:60px">
      <span class="muted">分钟未读 → 触发「升级提醒」事件（可在订阅矩阵配置升级接收渠道）</span>
    </div>
    <div class="row" style="margin-top:8px">
      <span class="muted">降级自动重试：最多</span>
      <input id="notify-rt-max" type="number" min="0" max="10" value="${st.retry.max}" style="width:52px">
      <span class="muted">次，退避间隔</span>
      <input id="notify-rt-bo" type="number" min="0" max="3600" value="${st.retry.backoff}" style="width:70px">
      <span class="muted">秒 × 已试次数（线性退避）</span>
      <span class="spacer"></span>
      <button class="btn sm" onclick="notify_saveSettings()">保存全部设置</button>
    </div>
    <p class="muted" style="margin-top:8px">免打扰时段内仅 HIGH 级别（高危告警/亏损单）即时送达，其余延迟到时段结束自动补发；
    聚合窗口内同「事件×渠道×接收人」只发一条，后续同类事件累加到该条的聚合计数上。</p></div>`;
}

/* ---------------- 发送日志（含 7 天趋势统计与导出） ---------------- */
async function notifyRenderLogs() {
  const [d, st] = await Promise.all([
    api(`/notify/logs?status=${notifyState.logStatus}&page=${notifyState.logPage}&kw=${encodeURIComponent(notifyState.logKw || "")}`),
    api("/notify/stats")]);
  const fl = [["", "全部"], ["SENT", "已发送"], ["DEGRADED", "降级待发"], ["DELAYED", "延迟中"], ["FAILED", "失败"]];
  return `<div class="grid2">
    <div class="panel"><h3>近 7 天发送趋势（成功投递）</h3>${svgLine(st.days.map(x => x.sent))}
      <div class="row" style="margin-top:6px">${st.days.map(x =>
        `<span class="pill">${x.date}: ${x.sent}${x.degraded ? `<span style="color:#C81E2B">/${x.degraded}降</span>` : ""}</span>`).join("")}</div></div>
    <div class="panel"><h3>渠道与事件分布</h3>
      <div style="margin-bottom:8px">${st.by_channel.map(c =>
        `<span class="pill">${esc(c.name || "-")}：${c.sent}/${c.n}</span>`).join("") || '<span class="muted">暂无数据</span>'}</div>
      <div>${st.by_event.map(e => `<span class="pill">${esc(e.label)} ×${e.n}</span>`).join("")}</div>
      <p class="muted" style="margin-top:8px">渠道格式：成功/总量；含降级与延迟消息。</p></div>
  </div>
  <div class="panel">
    <div class="row" style="margin-bottom:10px">${fl.map(([k, v]) =>
      `<button class="btn sm ${notifyState.logStatus === k ? "mint" : "ghost"}" onclick="notify_logFilter('${k}')">${v}</button>`).join("")}
      <input id="notify-log-kw" value="${esc(notifyState.logKw || "")}" placeholder="搜索标题/内容/接收人"
        style="width:170px" onkeydown="if(event.key==='Enter')notify_logSearch()">
      <button class="btn sm ghost" onclick="notify_logSearch()">搜索</button>
      <span class="spacer"></span>
      <button class="btn sm ghost" onclick="notify_export()">⬇ 导出 CSV</button></div>
    <table><tr><th>时间</th><th>事件</th><th>渠道</th><th>接收人</th><th>消息</th><th>状态</th><th>操作</th></tr>
    ${d.rows.map(m => `<tr>
      <td class="muted">${m.time}${m.sent_time ? `<br>发:${m.sent_time}` : ""}</td>
      <td><span class="pill">${esc(m.event_label)}</span><br>${notifyBadge(m.level, NOTIFY_LV)}</td>
      <td>${esc(m.cname || "-")}<div class="muted">${esc(m.type_label)}</div></td>
      <td>${esc(m.receiver)}</td>
      <td style="max-width:340px">${esc(m.title)}${m.agg_count > 1 ? ` <span class="pill">×${m.agg_count}</span>` : ""}
        ${m.rendered && m.ctype !== "inbox" ? `<details><summary class="muted" style="cursor:pointer">查看报文</summary>
          <pre style="white-space:pre-wrap;font-size:15px;background:#F6F8FD;padding:6px;border-radius:6px">${esc(m.rendered)}</pre></details>`
        : `<div class="muted">${esc(m.body)}</div>`}
        ${m.fail_reason ? `<div class="muted" style="color:#C81E2B">${esc(m.fail_reason)}${m.retries ? `（已试 ${m.retries} 次）` : ""}</div>` : ""}</td>
      <td>${notifyBadge(m.status)}</td>
      <td>${["DEGRADED", "FAILED", "DELAYED"].includes(m.status)
        ? `<button class="btn sm mint" onclick="notify_retry(${m.id})">重试</button>` : ""}</td></tr>`).join("")}
    </table>
    ${d.rows.length ? "" : '<div class="muted" style="padding:20px">暂无发送记录</div>'}
    <div class="pager"><span class="muted">共 ${d.total} 条</span>
      <button class="btn ghost sm" ${notifyState.logPage <= 1 ? "disabled" : ""} onclick="notify_logPage(${notifyState.logPage - 1})">上一页</button>
      <span>${notifyState.logPage}</span>
      <button class="btn ghost sm" ${notifyState.logPage * d.size >= d.total ? "disabled" : ""} onclick="notify_logPage(${notifyState.logPage + 1})">下一页</button>
    </div></div>`;
}

/* ---------------- 动作 ---------------- */
window.notify_tab = (t) => { notifyState.tab = t; route(); };
window.notify_inboxTab = (t) => { notifyState.sub = t; notifyState.page = 1; route(); };
window.notify_inboxPage = (p) => { notifyState.page = p; route(); };
window.notify_inboxSearch = () => { notifyState.kw = document.querySelector("#notify-inbox-kw").value.trim(); notifyState.page = 1; route(); };
window.notify_logFilter = (s) => { notifyState.logStatus = s; notifyState.logPage = 1; route(); };
window.notify_logPage = (p) => { notifyState.logPage = p; route(); };
window.notify_logSearch = () => { notifyState.logKw = document.querySelector("#notify-log-kw").value.trim(); notifyState.logPage = 1; route(); };
window.notify_clearRead = async () => {
  if (!confirm("将从收件箱移除全部已读消息（发送日志保留流水），确认？")) return;
  const r = await api("/notify/inbox/clear_read", { method: "POST" });
  alert(`已清空 ${r.removed} 条已读消息`);
  route();
};
window.notify_detail = async (id) => {
  const r = await api(`/notify/messages/${id}`);
  if (!r.ok) return alert("消息不存在");
  const m = r.row;
  const lines = [
    `【${m.event_label}】${m.title}`, "",
    m.body, "",
    `渠道：${m.cname || "-"}（${m.type_label}） 接收人：${m.receiver}`,
    `创建：${m.time}  发送：${m.sent_time || "-"}  已读：${m.read_time || "未读"}`,
    `状态：${m.status}  聚合：×${m.agg_count}  重试：${m.retries} 次`,
    m.fail_reason ? `失败原因：${m.fail_reason}` : "",
    r.related.length ? `\n同聚合键近期消息：\n${r.related.map(x => `#${x.id} ${x.time} [${x.status}] ${x.title}`).join("\n")}` : "",
  ];
  alert(lines.filter(Boolean).join("\n"));
};
window.notify_simulate = async () => {
  const r = await api("/notify/simulate", { method: "POST", body: {
    event_type: document.querySelector("#notify-sim-et").value,
    vars: document.querySelector("#notify-sim-vars").value || "{}" } });
  alert(r.ok ? `模拟事件已分发，生成 ${r.created} 条通知` : "模拟失败：" + (r.msg || ""));
  if (r.ok) { route(); notify_updateBadge(); }
};

window.notify_scan = async () => {
  const r = await api("/notify/scan", { method: "POST" });
  alert(`扫描完成：新增 ${r.created} 条通知，补发延迟 ${r.flushed} 条`);
  route(); notify_updateBadge();
};
window.notify_read = async (id) => { await api(`/notify/inbox/${id}/read`, { method: "POST" }); route(); notify_updateBadge(); };
window.notify_readAll = async () => { await api("/notify/inbox/read_all", { method: "POST" }); route(); notify_updateBadge(); };

window.notify_switchReceiver = () => {
  notifyState.receiver = document.querySelector("#notify-rcv").value.trim() || "admin";
  route();
};
window.notify_pickReceiver = (r) => { notifyState.receiver = r; route(); };
window.notify_subToggle = async (et, cid) => {
  await api("/notify/subs/toggle", { method: "POST", body: { event_type: et, channel_id: cid, receiver: notifyState.receiver } });
  route();
};
window.notify_saveTpl = async (id) => {
  const r = await api(`/notify/templates/${id}`, { method: "POST", body: {
    title_tpl: document.querySelector(`#notify-tt-${id}`).value,
    body_tpl: document.querySelector(`#notify-tb-${id}`).value } });
  alert(r.ok ? "模板已保存，立即生效" : "保存失败：" + (r.msg || ""));
};

window.notify_saveChannel = async (id) => {
  const r = await api(`/notify/channels/${id}`, { method: "POST",
    body: { config_json: document.querySelector(`#notify-cfg-${id}`).value } });
  alert(r.ok ? "渠道配置已保存" : "保存失败：" + (r.msg || ""));
  if (r.ok) route();
};
window.notify_toggleChannel = async (id) => { await api(`/notify/channels/${id}/toggle`, { method: "POST" }); route(); };
window.notify_testChannel = async (id) => {
  const r = await api(`/notify/channels/${id}/test`, { method: "POST" });
  alert(r.ok ? "✓ 测试消息已投递（站内信请到收件箱查看）"
             : `渠道暂不可达，已降级为「降级待发」：${r.msg || ""}\n可在发送日志中重试。`);
  route(); notify_updateBadge();
};
window.notify_addChannel = async () => {
  const r = await api("/notify/channels", { method: "POST", body: {
    ctype: document.querySelector("#notify-new-type").value,
    name: document.querySelector("#notify-new-name").value,
    config_json: document.querySelector("#notify-new-cfg").value || "{}" } });
  alert(r.ok ? "渠道已添加" : "添加失败：" + (r.msg || ""));
  if (r.ok) route();
};
window.notify_retry = async (id) => {
  const r = await api(`/notify/logs/${id}/retry`, { method: "POST" });
  alert(r.status === "SENT" ? "✓ 重试成功，已发送" : `仍未成功：${r.msg || r.status}`);
  route();
};
window.notify_saveSettings = async () => {
  const r = await api("/notify/settings", { method: "POST", body: {
    dnd: { enabled: document.querySelector("#notify-dnd-en").checked,
           start: document.querySelector("#notify-dnd-s").value.trim(),
           end: document.querySelector("#notify-dnd-e").value.trim() },
    digest: { enabled: document.querySelector("#notify-dg-en").checked,
              hour: +document.querySelector("#notify-dg-h").value },
    retry: { max: +document.querySelector("#notify-rt-max").value,
             backoff: +document.querySelector("#notify-rt-bo").value },
    escalate: { enabled: document.querySelector("#notify-es-en").checked,
                minutes: +document.querySelector("#notify-es-min").value },
    agg_window: +document.querySelector("#notify-agg").value } });
  alert(r.ok ? "已保存，立即生效" : "保存失败：" + (r.msg || ""));
  if (r.ok) route();
};

window.notify_addContact = async () => {
  const r = await api("/notify/contacts", { method: "POST", body: {
    name: document.querySelector("#notify-nc-name").value,
    email: document.querySelector("#notify-nc-email").value,
    mobile: document.querySelector("#notify-nc-mobile").value,
    wecom_uid: document.querySelector("#notify-nc-wecom").value } });
  alert(r.ok ? "联系人已添加" : "添加失败：" + (r.msg || ""));
  if (r.ok) route();
};
window.notify_saveContact = async (id) => {
  const r = await api(`/notify/contacts/${id}`, { method: "POST", body: {
    email: document.querySelector(`#notify-ce-${id}`).value,
    mobile: document.querySelector(`#notify-cm-${id}`).value,
    wecom_uid: document.querySelector(`#notify-cw-${id}`).value,
    note: document.querySelector(`#notify-cn-${id}`).value } });
  alert(r.ok ? "联系人已保存" : "保存失败：" + (r.msg || ""));
};
window.notify_delContact = async (id, name) => {
  if (!confirm(`删除联系人「${name}」及其全部订阅？`)) return;
  await api(`/notify/contacts/${id}/delete`, { method: "POST" });
  route();
};
window.notify_runDigest = async () => {
  const r = await api("/notify/digest/run", { method: "POST", body: { force: true } });
  alert(r.created ? `摘要已生成并分发 ${r.created} 条（收件箱可查看）` : "摘要未产生消息：请确认「每日摘要」事件已订阅");
  route(); notify_updateBadge();
};
window.notify_export = async () => {
  const r = await api(`/notify/logs/export?status=${notifyState.logStatus}`);
  const blob = new Blob(["﻿" + r.csv], { type: "text/csv;charset=utf-8" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = r.filename;
  a.click();
  URL.revokeObjectURL(a.href);
};

/* ---------------- 导航未读徽标（供导航显示，30 秒轮询） ---------------- */
window.notify_updateBadge = async () => {
  try {
    const d = await api("/notify/unread_count");
    const a = document.querySelector('a[data-p="notify"]');
    if (!a) return;
    a.innerHTML = `🔔 通知中心${d.unread ? ` <span style="background:#C81E2B;color:#fff;border-radius:9px;padding:0 6px;font-size:15px">${d.unread > 99 ? "99+" : d.unread}</span>` : ""}`;
  } catch (e) { /* 未登录等场景静默 */ }
};
setTimeout(notify_updateBadge, 1200);
setInterval(notify_updateBadge, 30000);
