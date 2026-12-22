/* 接入联调：五平台凭证向导 / 只读连接测试 / 验收清单（模拟与真实分开记录） */
const pilotState = { platform: "ozon" };

registerPage("pilot", "接入联调", "🔗", async () => {
  const d = await api("/pilot/overview");
  const cur = d.rows.find(r => r.platform === pilotState.platform) || d.rows[0];
  const cards = d.rows.map(r => `<div class="card" style="cursor:pointer" onclick="pilot_tab('${r.platform}')">
      <div class="v">${esc(r.label)}</div>
      <div class="t">${r.state === "configured"
        ? '<span class="badge b-DELIVERED">已配置凭证</span>'
        : '<span class="badge b-PENDING">未配置 · 模拟</span>'}</div>
      <div class="muted">真实通过 ${r.real_passed} 项 · 模拟通过 ${r.mock_passed} 项</div>
    </div>`).join("");
  const fieldRows = cur.fields.map(f => `<tr>
      <td>${esc(f.label)}${f.required ? ' <span class="badge b-HIGH">必填</span>' : ""}</td>
      <td class="muted">${esc(f.hint || "")}</td>
      <td>${esc(cur.credentials_masked[f.key] || "未填")}</td>
      <td><button class="btn sm ghost" onclick="pilot_fill('${cur.platform}','${f.key}','${esc(f.label)}')">填写</button></td>
    </tr>`).join("");
  const shopRows = cur.shops.map(s => `<tr>
      <td>${esc(s.name)}</td><td>${s.configured
        ? '<span class="badge b-DELIVERED">凭证齐全</span>'
        : `<span class="badge b-PENDING">缺 ${esc(s.missing.join("、"))}</span>`}</td>
      <td><button class="btn sm" onclick="pilot_test('${cur.platform}',${s.id})">连接测试</button></td>
    </tr>`).join("");
  const checkRows = cur.checks.map(c => `<tr>
      <td>${esc(c.label)}</td>
      <td>${c.status === "pass" ? '<span class="badge b-DELIVERED">通过</span>'
        : c.status === "fail" ? '<span class="badge b-HIGH">未通过</span>'
        : '<span class="badge b-ACKED">待验收</span>'}</td>
      <td>${c.mode === "real" ? "真实" : "模拟"}</td>
      <td class="muted">${esc(c.note || "")}</td>
      <td>
        <button class="btn sm ghost" onclick="pilot_check('${cur.platform}','${c.item}','mock')">模拟通过</button>
        <button class="btn sm" onclick="pilot_check('${cur.platform}','${c.item}','real')">真实通过</button>
      </td></tr>`).join("");
  return `<div class="topbar"><div><h1>接入联调</h1>
      <div class="sub">${esc(d.note)}</div></div></div>
    <div class="cards">${cards}</div>
    <div class="panel"><h3>${esc(cur.label)} · ${esc(cur.state_label)}</h3>
      <div class="muted">凭证申请入口：${esc(cur.apply_url)}。${esc(cur.apply_note)}</div>
      <div class="muted">接入步骤：${cur.guide.map(esc).join(" → ")}</div>
      <table style="margin-top:12px"><tr><th>凭证</th><th>去哪拿</th><th>当前值（脱敏）</th><th>操作</th></tr>
      ${fieldRows}</table>
      ${cur.platform === "ali1688"
        ? '<div class="row" style="margin-top:12px"><button class="btn" onclick="pilot_test(\'ali1688\',0)">连接测试（只读搜货源）</button></div>'
        : `<table style="margin-top:12px"><tr><th>店铺</th><th>凭证状态</th><th>操作</th></tr>
           ${shopRows || '<tr><td colspan="3" class="empty">还没有这个平台的店铺</td></tr>'}</table>
           <div class="row" style="margin-top:12px">
             <button class="btn ghost" onclick="pilot_new_shop('${cur.platform}')">＋ 新建试点店铺</button></div>`}
    </div>
    <div class="panel"><h3>联调验收清单</h3>
      <table><tr><th>验收项</th><th>结果</th><th>模拟/真实</th><th>备注</th><th>记录</th></tr>
      ${checkRows}</table></div>`;
}, { order: 21, noRefresh: true });

window.pilot_tab = (p) => { pilotState.platform = p; route(); };
window.pilot_fill = async (platform, key, label) => {
  const v = prompt(`填写 ${label}（加密保存，页面只显示脱敏值）：`);
  if (!v) return;
  let r;
  if (platform === "ali1688") {
    r = await api("/pilot/ali1688/credentials", { method: "POST", body: { credentials: { [key]: v } } });
  } else {
    const d = await api("/pilot/overview");
    const cur = d.rows.find(x => x.platform === platform);
    if (!cur.shops.length) { toast("先新建试点店铺，再填凭证", true); return; }
    r = await api(`/pilot/shops/${cur.shops[0].id}/credentials`,
      { method: "POST", body: { credentials: { [key]: v } } });
  }
  toast(r.ok ? "凭证已加密保存" : r.msg, !r.ok); route();
};
window.pilot_new_shop = async (platform) => {
  const name = prompt("店铺名称：", "试点店"); if (!name) return;
  const r = await api("/pilot/shops", { method: "POST", body: { platform, name } });
  toast(r.ok ? "店铺已建，接着逐项填写凭证" : r.msg, !r.ok); route();
};
window.pilot_test = async (platform, shopId) => {
  const r = await api("/pilot/test", { method: "POST", body: { platform, shop_id: shopId || null } });
  alert(r.detail || r.msg || "测试完成"); route();
};
window.pilot_check = async (platform, item, mode) => {
  const note = prompt(mode === "real" ? "真实联调备注（店铺/单号/结果）：" : "模拟验收备注：", "") || "";
  await api("/pilot/checks", { method: "POST", body: { platform, item, mode, status: "pass", note } });
  toast("已记录"); route();
};
