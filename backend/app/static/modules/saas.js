/* 客户与套餐：企业工作空间 / 试用 / 订阅 / 配额计量 / 账单（演示流程，无真实支付） */
registerPage("saas", "客户与套餐", "🏢", async () => {
  const d = await api("/saas/overview");
  const p = d.plan || {}, u = d.usage;
  const meter = (label, used, max) => `<div class="card"><div class="v">${used} / ${max ?? "-"}</div>
    <div class="t">${label}${max && used > max ? ' <span class="badge b-HIGH">超额</span>' : ""}</div></div>`;
  return `<div class="topbar"><div><h1>客户与套餐</h1>
      <div class="sub">${esc(d.workspace.name)} · ${d.subscription?.status === "TRIAL" ? "试用中" : esc(d.workspace.status)}${d.days_left != null ? ` · 剩余 ${d.days_left} 天` : ""}</div></div>
      <div class="row">
        <button class="btn" onclick="saas_renew()">续费</button>
        <button class="btn ghost" onclick="saas_extend()">管理员延期</button>
        <a class="btn ghost" href="/api/saas/export.csv">导出数据</a>
        <button class="btn ghost" onclick="saas_rename()">企业资料</button></div></div>
    ${d.expired ? '<div class="panel"><span class="badge b-HIGH">已到期 · 只读模式</span> 可查看和导出数据，续费登记支付后恢复全部功能。</div>'
      : d.renewal_due ? `<div class="panel"><span class="badge b-PENDING">即将到期</span> 剩余 ${d.days_left} 天，请提前续费。</div>` : ""}
    <div class="cards">
      <div class="card"><div class="v">${esc(p.name || "-")}</div><div class="t">当前套餐</div></div>
      ${meter("本月订单量", u.orders_month, p.max_orders_month)}
      ${meter("启用店铺", u.shops, p.max_shops)}
      ${meter("成员用户", u.users, p.max_users)}
    </div>
    <div class="panel"><h3>套餐</h3><div class="grid4">
      ${d.plans.map(pl => `<div class="card"><div class="v">${esc(pl.name)}</div>
        <div class="t">${pl.price_month ? `¥${pl.price_month}/月（建议价）` : "协商定价"}</div>
        <div>${pl.max_shops} 店铺 · ${pl.max_users} 成员 · 月订单 ${pl.max_orders_month}</div>
        <div class="muted">${esc(pl.features)}</div>
        <button class="btn sm" style="margin-top:10px" onclick="saas_subscribe('${pl.code}')">开通 / 续费</button></div>`).join("")}
    </div></div>
    <div class="panel"><h3>账单</h3>
    <table><tr><th>编号</th><th>套餐</th><th>金额</th><th>周期</th><th>状态</th><th>操作</th></tr>
    ${d.bills.map(b => `<tr><td>#${b.id}</td><td>${esc(b.plan_code)}</td><td>¥${b.amount}</td><td>${esc(b.period)}</td>
      <td>${b.status === "PAID" ? "已付" : "待付"}</td>
      <td>${b.status === "UNPAID" ? `<button class="btn sm" onclick="saas_pay(${b.id})">登记支付</button>` : ""}</td></tr>`).join("")
      || '<tr><td colspan="6" class="empty">暂无账单</td></tr>'}</table></div>`;
}, { order: 3, noRefresh: true });

window.saas_rename = async () => {
  const name = prompt("企业名称："); if (!name) return;
  await api("/saas/workspace", { method: "POST", body: { name } }); route();
};
window.saas_subscribe = async (code) => {
  const months = prompt("开通月数：", "1"); if (!months) return;
  const r = await api("/saas/subscribe", { method: "POST", body: { plan_code: code, months: Number(months) } });
  toast(r.ok ? `账单 #${r.bill_id} 已生成，登记支付后生效` : r.msg, !r.ok); route();
};
window.saas_pay = async (id) => {
  const months = prompt("对应月数：", "1") || "1";
  await api(`/saas/bills/${id}/pay`, { method: "POST", body: { months: Number(months) } });
  toast("订阅已生效"); route();
};

window.saas_renew = async () => {
  const months = prompt("续费月数：", "1"); if (!months) return;
  const r = await api("/saas/renew", { method: "POST", body: { months: Number(months) } });
  toast(r.ok ? `续费账单 #${r.bill_id} 已生成，登记支付后自动续期` : r.msg, !r.ok); route();
};
window.saas_extend = async () => {
  const days = prompt("管理员手动延期天数（线下收款/赠送）：", "30"); if (!days) return;
  const r = await api("/saas/extend", { method: "POST", body: { days: Number(days) } });
  toast(r.ok ? `已延期 ${r.days} 天` : r.msg, !r.ok); route();
};
