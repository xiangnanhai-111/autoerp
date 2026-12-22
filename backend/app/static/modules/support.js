/* 支持工单：提交 / 分派 / 回复 / 解决 / 满意度关闭（自动进统一待办） */
const supState = { status: "" };
const SUP_ST = { OPEN: ["b-OPEN", "待受理"], PROCESSING: ["b-PENDING", "处理中"],
  WAITING: ["b-PENDING", "等客户回复"], RESOLVED: ["b-DELIVERED", "已解决"],
  CLOSED: ["b-ACKED", "已关闭"] };
const supBadge = (s) => `<span class="badge ${SUP_ST[s]?.[0] || "b-ACKED"}">${SUP_ST[s]?.[1] || s}</span>`;
const supFmt = (ts) => ts ? new Date(ts * 1000).toLocaleString("zh-CN", { hour12: false }) : "-";

registerPage("support", "支持工单", "🎧", async () => {
  const [ov, d] = await Promise.all([
    api("/support/overview"),
    api(`/support/tickets${supState.status ? `?status=${supState.status}` : ""}`)]);
  const tabs = [["", "全部"], ["OPEN", "待受理"], ["PROCESSING", "处理中"],
                ["RESOLVED", "已解决"], ["CLOSED", "已关闭"]];
  const rows = d.rows.map(t => `<tr>
    <td>#${t.id} ${esc(t.title)}${t.overdue ? ' <span class="badge b-HIGH">已超时</span>' : ""}
      <div class="muted">${esc(t.detail || "")}</div></td>
    <td>${esc(t.category)}</td><td>${esc(t.priority_label)}</td>
    <td>${esc(t.shop_name || "-")}${t.order_no ? `<div class="muted">${esc(t.order_no)}</div>` : ""}</td>
    <td>${esc(t.assignee || "未分派")}</td><td>${supFmt(t.sla_due_at)}</td>
    <td>${supBadge(t.status)}${t.satisfaction ? `<div class="muted">满意度 ${t.satisfaction} 星</div>` : ""}</td>
    <td>
      <button class="btn sm ghost" onclick="sup_assign(${t.id})">分派</button>
      <button class="btn sm ghost" onclick="sup_reply(${t.id})">回复</button>
      <button class="btn sm" onclick="sup_resolve(${t.id})">解决</button>
      <button class="btn sm ghost" onclick="sup_close(${t.id})">关闭</button>
      <button class="btn sm ghost" onclick="sup_history(${t.id})">历史</button>
    </td></tr>`).join("");
  return `<div class="topbar"><div><h1>支持工单</h1>
      <div class="sub">提交后自动进运营待办 · 超时提醒 · 满意度关闭</div></div>
      <div class="row"><button class="btn" onclick="sup_new()">＋ 提交工单</button></div></div>
    <div class="cards">
      <div class="card"><div class="v">${ov.open}</div><div class="t">待受理</div></div>
      <div class="card"><div class="v">${ov.processing + ov.waiting}</div><div class="t">处理中</div></div>
      <div class="card"><div class="v ${ov.overdue ? "red" : "mint"}">${ov.overdue}</div><div class="t">已超时</div></div>
      <div class="card"><div class="v">${ov.resolved + ov.closed}</div><div class="t">已解决/关闭</div></div>
      <div class="card"><div class="v">${ov.satisfaction_avg ?? "-"}</div><div class="t">满意度（${ov.satisfaction_n} 次评分）</div></div>
    </div>
    <div class="tabs">${tabs.map(([k, v]) =>
      `<button class="${supState.status === k ? "on" : ""}" onclick="sup_tab('${k}')">${v}</button>`).join("")}</div>
    <div class="panel"><table>
      <tr><th>工单</th><th>分类</th><th>优先级</th><th>店铺/订单</th><th>受理人</th><th>处理期限</th><th>状态</th><th>操作</th></tr>
      ${rows || '<tr><td colspan="8" class="empty">暂无工单</td></tr>'}
    </table></div>`;
}, { order: 5, noRefresh: true });

window.sup_tab = (s) => { supState.status = s; route(); };
window.sup_new = async () => {
  const title = prompt("工单标题："); if (!title) return;
  const category = prompt("分类（订单履约/商品铺货/财务结算/账号与套餐/平台接入/其他）：", "其他") || "其他";
  const priority = prompt("优先级（urgent紧急/high高/normal普通/low低）：", "normal") || "normal";
  const order_no = prompt("关联订单号（可留空）：", "") || "";
  const detail = prompt("问题描述：", "") || "";
  const r = await api("/support/tickets", { method: "POST",
    body: { title, category, priority, order_no, detail } });
  toast(r.ok ? `工单 #${r.id} 已提交，已进运营待办` : r.msg, !r.ok); route();
};
window.sup_assign = async (id) => {
  const assignee = prompt("受理人（用户名）："); if (!assignee) return;
  await api(`/support/tickets/${id}/assign`, { method: "POST", body: { assignee } }); route();
};
window.sup_reply = async (id) => {
  const note = prompt("回复内容："); if (!note) return;
  await api(`/support/tickets/${id}/reply`, { method: "POST", body: { note } }); route();
};
window.sup_resolve = async (id) => {
  const note = prompt("解决说明：", "") || "";
  await api(`/support/tickets/${id}/resolve`, { method: "POST", body: { note } });
  toast("工单已解决"); route();
};
window.sup_close = async (id) => {
  const sat = prompt("满意度评分 1-5（可留空）：", "5");
  await api(`/support/tickets/${id}/close`, { method: "POST",
    body: { satisfaction: sat ? Number(sat) : null } });
  toast("工单已关闭"); route();
};
window.sup_history = async (id) => {
  const d = await api(`/support/tickets/${id}`);
  alert((d.history || []).map(h =>
    `${supFmt(h.ts)} ${h.actor} ${h.action}${h.note ? "：" + h.note : ""}`).join("\n") || "暂无历史");
};
