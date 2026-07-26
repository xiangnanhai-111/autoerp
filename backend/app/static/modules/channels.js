/* 渠道接入 页面：接入向导 / 适配器总览 / 抓单监控 / 限流配置 / 接入文档 */
registerPage("channels", "渠道接入", "🔌", async () => {
  const tab = state.channels_tab || "wizard";
  const tabs = [["wizard", "🧭 接入向导"], ["overview", "🧩 适配器总览"], ["monitor", "📡 抓单监控"],
                ["ratelimit", "🚦 API 限流"], ["signtool", "🔧 签名工具"], ["docs", "📖 接入文档"]];
  const head = `<div class="topbar"><div><h1>渠道接入</h1>
      <div class="sub">多平台适配器统一管理 · 向导式店铺接入 · 抓单监控与限流配置</div></div></div>
    <div class="tabs">${tabs.map(([k, v]) =>
      `<button class="${tab === k ? "on" : ""}" onclick="channels_setTab('${k}')">${v}</button>`).join("")}</div>`;
  const body = await ({ wizard: channels_wizard, overview: channels_overview, monitor: channels_monitor,
                        ratelimit: channels_ratelimit, signtool: channels_signtool,
                        docs: channels_docs }[tab] || channels_wizard)();
  return head + body;
}, { order: 20, noRefresh: true });

window.channels_setTab = (t) => { state.channels_tab = t; route(); };

/* ---------------- 1. 接入向导 ---------------- */
async function channels_wizard() {
  const d = await api("/channels/platforms");
  const sel = state.channels_platform;
  const pf = d.rows.find((r) => r.key === sel);
  const step1 = `<div class="panel"><h3>第一步 · 选择平台</h3>
    <div class="cards">${d.rows.map((r) => `
      <div class="card" style="cursor:pointer;${r.key === sel ? "outline:2px solid #02C39A" : ""}"
           onclick="channels_pick('${r.key}')">
        <div class="v">${esc(r.label)}</div>
        <div class="t">${esc(r.key)} 适配器${r.key === "mock" ? " · 演示" : ""}</div>
      </div>`).join("")}</div></div>`;
  if (!pf) return step1 + `<div class="panel"><div class="muted" style="padding:14px">点击上方平台卡片开始接入。</div></div>`;
  const step2 = `<div class="panel"><h3>第二步 · ${esc(pf.label)} 所需凭证与申请入口</h3>
    <p class="muted">${esc(pf.apply_note)}　申请入口：${pf.apply_url === "-" ? "无需申请" :
      `<a href="${esc(pf.apply_url)}" target="_blank">${esc(pf.apply_url)}</a>`}</p>
    <table><tr><th>凭证字段</th><th>说明</th><th>必填</th></tr>
    ${pf.fields.map((f) => `<tr><td><code>${esc(f.key)}</code></td><td class="muted">${esc(f.label)} · ${esc(f.hint)}</td>
      <td>${f.required ? '<span class="badge b-HIGH">必填</span>' : '<span class="muted">可选</span>'}</td></tr>`).join("")}
    </table></div>`;
  const step3 = `<div class="panel"><h3>第三步 · 填写并保存店铺</h3>
    <div class="grid2">
      <div><div class="muted">店铺编码（唯一，如 ${esc(pf.key.toUpperCase())}02）</div>
        <input id="ch-code" placeholder="店铺编码" style="width:100%;margin:4px 0 10px"/></div>
      <div><div class="muted">店铺名称</div>
        <input id="ch-name" placeholder="店铺名称" style="width:100%;margin:4px 0 10px"/></div>
    </div>
    ${pf.fields.map((f) => `<div><div class="muted">${esc(f.label)}${f.required ? " *" : ""}
        <span style="color:#9AA6C0">（${esc(f.hint)}）</span></div>
      <input id="ch-f-${esc(f.key)}" placeholder="${esc(f.key)}" style="width:100%;margin:4px 0 10px"/></div>`).join("")}
    <div class="row"><button class="btn mint" onclick="channels_save('${esc(pf.key)}')">保存并接入</button>
      <span class="muted" id="ch-msg"></span></div></div>`;
  return step1 + step2 + step3;
}

window.channels_pick = (k) => { state.channels_platform = k; route(); };

window.channels_save = async (platform) => {
  const d = await api("/channels/platforms");
  const pf = d.rows.find((r) => r.key === platform);
  const credentials = {};
  for (const f of pf.fields) {
    const el = document.querySelector(`#ch-f-${f.key}`);
    if (el && el.value.trim()) credentials[f.key] = el.value.trim();
  }
  try {
    const r = await api("/channels/shops", { method: "POST", body: {
      code: document.querySelector("#ch-code").value.trim(),
      name: document.querySelector("#ch-name").value.trim(),
      platform, credentials } });
    if (r.ok) {
      alert(`店铺已接入（自检：${r.selftest.label}）\n${r.selftest.detail}`);
      state.channels_tab = "overview"; route();
    }
  } catch (e) { /* 401 已由 api() 处理 */ }
};

/* ---------------- 2. 适配器总览 ---------------- */
async function channels_overview() {
  const d = await api("/channels/overview");
  const stBadge = (st) => ({ ok: '<span class="badge b-DELIVERED">ok</span>',
    pending: '<span class="badge b-PENDING">待配置</span>',
    configured: '<span class="badge b-MATCHED">已配置</span>' }[st.status] ||
    `<span class="badge b-EXCEPTION">${esc(st.label)}</span>`);
  return `<div class="cards">
      <div class="card"><div class="v">${d.rows.length}</div><div class="t">已注册适配器</div></div>
      <div class="card"><div class="v">${d.rows.reduce((s, r) => s + r.shop_count, 0)}</div><div class="t">绑定店铺总数</div></div>
      <div class="card"><div class="v mint">${d.rows.filter((r) => r.kind === "模拟").length}</div><div class="t">模拟适配器</div></div>
      <div class="card"><div class="v">${d.rows.filter((r) => r.kind !== "模拟").length}</div><div class="t">真实平台骨架</div></div>
    </div>
    <div class="panel"><h3>REGISTRY 适配器 × 店铺绑定 × 连通性自检</h3>
    <table><tr><th>适配器</th><th>平台</th><th>类型</th><th>实现类</th><th>绑定店铺</th><th>自检</th><th>操作</th></tr>
    ${d.rows.map((r) => r.shop_count === 0 ? `<tr>
        <td><code>${esc(r.adapter)}</code></td><td>${esc(r.label)}</td>
        <td>${r.kind === "模拟" ? '<span class="pill">模拟</span>' : '<span class="pill">真实骨架</span>'}</td>
        <td class="muted">${esc(r.class_name)}</td>
        <td class="muted">未绑定</td><td class="muted">-</td>
        <td><button class="btn sm ghost" onclick="channels_gotoWizard('${esc(r.adapter)}')">去接入</button></td></tr>`
      : r.shops.map((s, i) => `<tr>
        ${i === 0 ? `<td rowspan="${r.shop_count}"><code>${esc(r.adapter)}</code></td>
        <td rowspan="${r.shop_count}">${esc(r.label)}</td>
        <td rowspan="${r.shop_count}">${r.kind === "模拟" ? '<span class="pill">模拟</span>' : '<span class="pill">真实骨架</span>'}</td>
        <td rowspan="${r.shop_count}" class="muted">${esc(r.class_name)}</td>` : ""}
        <td>${esc(s.name)}（${esc(s.code)}）${s.enabled ? "" : ' <span class="badge b-CANCELLED">停用</span>'}</td>
        <td>${stBadge(s.selftest)}<div class="muted">${esc(s.selftest.detail)}</div></td>
        <td><button class="btn sm ghost" onclick="channels_selftest(${s.id})">重新自检</button>
            ${s.selftest.status === "pending" ? `<button class="btn sm mint" onclick="channels_fillCreds(${s.id}, '${esc(r.adapter)}')">补凭证</button>` : ""}
        </td></tr>`).join("")).join("")}
    </table></div>`;
}

window.channels_gotoWizard = (k) => { state.channels_platform = k; state.channels_tab = "wizard"; route(); };
window.channels_selftest = async (sid) => {
  const r = await api(`/channels/selftest/${sid}`);
  alert(`自检结果：${r.label}\n${r.detail}`); route();
};
window.channels_fillCreds = async (sid, adapter) => {
  const d = await api("/channels/platforms");
  const pf = d.rows.find((r) => r.key === adapter);
  const credentials = {};
  for (const f of pf.fields.filter((f) => f.required)) {
    const v = prompt(`${pf.label} · ${f.label}（${f.hint}）`, "");
    if (v === null) return;                 // 用户取消
    if (v.trim()) credentials[f.key] = v.trim();
  }
  if (!Object.keys(credentials).length) return;
  const r = await api(`/channels/shops/${sid}/credentials`, { method: "POST", body: { credentials } });
  if (r.ok) alert(`凭证已更新（${r.changed.join(", ")}）\n自检：${r.selftest.label} · ${r.selftest.detail}`);
  route();
};

/* ---------------- 3. 抓单监控 ---------------- */
async function channels_monitor() {
  const d = await api("/channels/monitor");
  let detail = "";
  if (state.channels_monitor_shop) {
    const dd = await api(`/channels/monitor/${state.channels_monitor_shop}`).catch(() => null);
    if (dd && dd.ok) {
      detail = `<div class="panel"><h3>📈 ${esc(dd.shop.name)}（${esc(dd.shop.code)}）抓单采样趋势
          <button class="btn sm ghost" onclick="channels_closeDetail()" style="float:right">收起</button></h3>
        ${dd.series.length > 1 ? svgLine(dd.series) : '<div class="muted" style="padding:10px">采样不足，稍后再看。</div>'}
        <table><tr><th>采样时间</th><th>新增单量</th><th>失败</th><th>备注</th></tr>
        ${dd.samples.slice(-10).map((s) => `<tr><td class="muted">${esc(s.time)}</td><td>${s.fetched}</td>
          <td style="color:${s.failed ? "#E5484D" : "#02997A"}">${s.failed}</td>
          <td class="muted">${esc(s.note)}</td></tr>`).join("")}</table></div>`;
    }
  }
  return `<div class="cards">
      <div class="card"><div class="v">${d.total.shops}</div><div class="t">接入店铺（启用 ${d.total.enabled}）</div></div>
      <div class="card"><div class="v">${d.total.orders}</div><div class="t">全渠道累计单量</div></div>
      <div class="card"><div class="v ${d.total.failed ? "red" : "mint"}">${d.total.failed}</div><div class="t">抓单失败次数（凭证缺失等）</div></div>
    </div>
    <div class="panel"><h3>各店铺抓单监控（每 20 秒采样一次）</h3>
    <table><tr><th>店铺</th><th>适配器</th><th>累计单量</th><th>24h 单量</th><th>GMV</th>
      <th>最近下单</th><th>采样次数</th><th>失败次数</th><th>最近采样</th><th></th></tr>
    ${d.rows.map((r) => `<tr>
      <td>${esc(r.name)}（${esc(r.code)}）${r.enabled ? "" : ' <span class="badge b-CANCELLED">停用</span>'}</td>
      <td><code>${esc(r.adapter)}</code></td>
      <td><b>${r.total_orders}</b></td><td>${r.orders_24h}</td><td class="muted">¥${r.gmv}</td>
      <td class="muted">${esc(r.last_order)}</td><td class="muted">${r.checks}</td>
      <td style="color:${r.failed ? "#E5484D" : "#02997A"}">${r.failed}</td>
      <td class="muted">${esc(r.last_check)}</td>
      <td><button class="btn sm ghost" onclick="channels_showDetail(${r.shop_id})">趋势</button></td></tr>`).join("")}
    </table>
    <p class="muted" style="margin-top:8px">失败次数：采样时该店铺适配器自检为「待配置」记 1 次；真实平台接通后将替换为实际抓单异常计数。</p></div>
    ${detail}
    ${await channels_pushLog()}`;
}

async function channels_pushLog() {
  const d = await api("/channels/push/log").catch(() => ({ rows: [] }));
  if (!d.rows.length) return "";
  return `<div class="panel"><h3>📨 消息推送日志（抖店等推送式平台回调，最近 50 条）</h3>
    <table><tr><th>时间</th><th>店铺</th><th>平台</th><th>Topic</th><th>验签</th><th>报文摘要</th></tr>
    ${d.rows.map((r) => `<tr><td class="muted">${esc(r.time)}</td><td>${esc(r.shop_name || r.shop_id)}</td>
      <td><code>${esc(r.platform)}</code></td><td class="muted">${esc(r.topic || "-")}</td>
      <td>${r.verified ? '<span class="badge b-DELIVERED">通过</span>' : '<span class="badge b-EXCEPTION">失败</span>'}</td>
      <td class="muted" style="max-width:340px;word-break:break-all">${esc(r.body)}</td></tr>`).join("")}
    </table></div>`;
}

window.channels_showDetail = (sid) => { state.channels_monitor_shop = sid; route(); };
window.channels_closeDetail = () => { state.channels_monitor_shop = null; route(); };

/* ---------------- 4. API 限流配置 ---------------- */
async function channels_ratelimit() {
  const d = await api("/channels/ratelimits");
  return `<div class="panel"><h3>各平台 API 限流参数（真实调用前置约束，抓单/推库存任务按此节流）</h3>
    <table><tr><th>平台</th><th>QPS</th><th>日配额</th><th>突发上限</th><th>说明</th><th>更新时间</th><th>操作</th></tr>
    ${d.rows.map((r) => `<tr><td>${esc(r.label)} <code>${esc(r.platform)}</code></td>
      <td><input id="rl-qps-${esc(r.platform)}" value="${r.qps}" style="width:70px"/></td>
      <td><input id="rl-day-${esc(r.platform)}" value="${r.daily_quota}" style="width:100px"/></td>
      <td><input id="rl-burst-${esc(r.platform)}" value="${r.burst}" style="width:70px"/></td>
      <td><input id="rl-note-${esc(r.platform)}" value="${esc(r.note || "")}" style="width:100%"/></td>
      <td class="muted">${esc(r.updated)}</td>
      <td><button class="btn sm mint" onclick="channels_saveLimit('${esc(r.platform)}')">保存</button>
          <button class="btn sm ghost" onclick="channels_probe('${esc(r.platform)}')">自测</button></td></tr>`).join("")}
    </table>
    <p class="muted" style="margin-top:8px">建议：拼多多/Amazon 限流最严，触发限流按指数退避（0.5s/1s/2s）重试并降低轮询频率。</p></div>`;
}

window.channels_saveLimit = async (pf) => {
  const v = (id) => document.querySelector(`#rl-${id}-${pf}`).value;
  const r = await api(`/channels/ratelimits/${pf}`, { method: "POST", body: {
    qps: +v("qps"), daily_quota: +v("day"), burst: +v("burst"), note: v("note") } });
  alert(r.ok ? "限流配置已保存" : "保存失败：" + (r.msg || "")); route();
};

window.channels_probe = async (pf) => {
  const n = prompt("模拟瞬时连发次数（验证突发上限 burst 生效）", "20");
  if (!n) return;
  const r = await api(`/channels/ratelimits/${pf}/probe`, { method: "POST", body: { calls: +n } });
  if (r.ok) alert(`限流自测（${pf}）：${r.calls} 连发 → 放行 ${r.allowed} / 拒绝 ${r.denied}\n（放行数≈突发上限 burst）`);
};

/* ---------------- 签名联调工具 ---------------- */
const CH_SIGN_EXAMPLES = {
  jd: { secret: "testsecret", params: { method: "jingdong.pop.order.search", app_key: "testkey",
        access_token: "tok", timestamp: "2026-01-01 12:00:00", format: "json", v: "2.0",
        sign_method: "md5", "360buy_param_json": '{"page":1}' } },
  pdd: { secret: "csecret", params: { type: "pdd.order.list.get", client_id: "cid",
         access_token: "tok", timestamp: "1760000000", data_type: "JSON", version: "V1" } },
  taobao: { secret: "tbsecret", params: { method: "taobao.trades.sold.get", app_key: "ak",
            session: "sess", timestamp: "2026-01-01 12:00:00", format: "json", v: "2.0", sign_method: "md5" } },
  douyin: { secret: "dysecret", params: { app_key: "dyak", method: "order.searchList",
            timestamp: "2026-01-01 12:00:00", biz: { page: 0, size: 10, order_status: 2 } } },
  shopee: { secret: "pkey", params: { partner_id: "100001", path: "/api/v2/order/get_order_list",
            timestamp: "1760000000", access_token: "atok", shop_id: "200001" } },
  amazon: { secret: "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY",
            params: { http_method: "GET", host: "iam.amazonaws.com", path: "/",
                      query: { Action: "ListUsers", Version: "2010-05-08" },
                      headers: { "content-type": "application/x-www-form-urlencoded; charset=utf-8",
                                 "x-amz-date": "20150830T123600Z" },
                      amzdate: "20150830T123600Z", region: "us-east-1", service: "iam" } },
};

async function channels_signtool() {
  const pf = state.channels_sign_pf || "jd";
  const ex = CH_SIGN_EXAMPLES[pf];
  const r = state.channels_sign_result;
  return `<div class="panel"><h3>签名联调工具（与各平台官方签名验证工具互验，排查联调验签失败）</h3>
    <div class="row" style="margin-bottom:10px">
      ${Object.keys(CH_SIGN_EXAMPLES).map((k) =>
        `<button class="btn sm ${k === pf ? "mint" : "ghost"}" onclick="channels_signPf('${k}')">${k}</button>`).join("")}
    </div>
    <div class="grid2">
      <div><div class="muted">密钥（app_secret / client_secret / partner_key / AWS SecretKey）</div>
        <input id="ch-sign-secret" value="${esc(ex.secret)}" style="width:100%;margin:4px 0 10px"/>
        <div class="muted">参数（JSON，含 timestamp 等全部参与签名的字段）</div>
        <textarea id="ch-sign-params" style="width:100%;height:220px">${esc(JSON.stringify(ex.params, null, 2))}</textarea>
        <div class="row" style="margin-top:8px"><button class="btn mint" onclick="channels_calcSign('${pf}')">计算签名</button></div></div>
      <div><div class="muted">计算结果</div>
        ${r ? `<div class="summary" style="word-break:break-all">sign = <b>${esc(r.sign)}</b></div>
               <p class="muted">算法：${esc(r.algo)}</p>
               <p class="muted">对照方法：把同样的参数填入平台官方签名工具，两边 sign 应逐字符一致；
               不一致时优先检查 参数排序 / 大小写 / 时间戳格式 / JSON 序列化空格。</p>`
            : '<div class="muted" style="padding:14px">填好密钥与参数后点「计算签名」。</div>'}</div>
    </div></div>`;
}

window.channels_signPf = (k) => { state.channels_sign_pf = k; state.channels_sign_result = null; route(); };
window.channels_calcSign = async (pf) => {
  let params;
  try { params = JSON.parse(document.querySelector("#ch-sign-params").value); }
  catch (e) { alert("参数不是合法 JSON：" + e.message); return; }
  const r = await api("/channels/signtool", { method: "POST", body: {
    platform: pf, secret: document.querySelector("#ch-sign-secret").value, params } });
  if (r.ok) { state.channels_sign_result = r; route(); }
  else alert("计算失败：" + (r.msg || ""));
};

/* ---------------- 5. 接入文档 ---------------- */
async function channels_docs() {
  const d = await api("/channels/docs");
  return d.rows.map((r) => `<div class="panel">
    <h3>${esc(r.label)} <code>${esc(r.key)}</code> 接入指引</h3>
    <p class="muted">${esc(r.apply_note)}</p>
    <p>申请入口：${r.apply_url === "-" ? '<span class="muted">无需申请（本地模拟）</span>' :
      `<a href="${esc(r.apply_url)}" target="_blank">${esc(r.apply_url)}</a>`}
      　必备凭证：${r.fields.length ? r.fields.map((f) => `<code>${esc(f)}</code>`).join(" ") : '<span class="muted">无</span>'}</p>
    <p class="muted">签名算法：${esc(r.sign_algo)}
      ${r.rate_limit && r.rate_limit.qps ? `　·　限流基线：QPS ${r.rate_limit.qps} / 日配额 ${r.rate_limit.daily_quota} / 突发 ${r.rate_limit.burst}（可在「API 限流」页调整）` : ""}</p>
    <div class="feed">${r.checklist.map((c, i) => `<div class="it">
      <span class="pill">Step ${i + 1}</span><span>${esc(c)}</span></div>`).join("")}</div>
  </div>`).join("");
}
