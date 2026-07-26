/* 通道B·浏览器插件 页面：接入令牌 / 捕获日志 / 安装指引 */
registerPage("ingest", "通道B·插件", "🧲", async () => {
  const d = await api("/ingest/status");
  const head = `<div class="topbar"><div><h1>通道B · 浏览器插件</h1>
    <div class="sub">拦截卖家后台自己的接口响应 · 只读不点 · 关掉浏览器它就停——不是爬虫</div></div></div>`;
  const cards = `<div class="cards">
    <div class="card"><div class="v">${d.captures}</div><div class="t">累计捕获批次</div></div>
    <div class="card"><div class="v">${d.imported}</div><div class="t">累计入库订单</div></div>
    <div class="card"><div class="v">${d.pending_shipments}</div><div class="t">待回填运单（插件弹窗可拉取）</div></div></div>`;
  const token = `<div class="panel"><h3>🔑 接入令牌（插件弹窗里粘贴）</h3>
    <div class="row"><code style="font-size:13px">${esc(d.token)}</code>
      <button class="btn" onclick="ingest_rotate()">轮换令牌</button>
      <span class="muted">来源：${d.token_source === "env" ? "环境变量 ERP_INGEST_TOKEN" : "系统自动生成（存 settings）"}</span></div>
    <p class="muted">令牌等同数据入库权限：只给自己的浏览器插件用，泄露就轮换。</p></div>`;
  const guide = `<div class="panel"><h3>📦 安装与使用（3 分钟）</h3><div class="feed">
    <div class="it"><span class="pill">1</span><span>Chrome 打开 <code>chrome://extensions</code> → 开发者模式 → 「加载已解压的扩展程序」→ 选仓库里的 <code>extension/</code> 目录</span></div>
    <div class="it"><span class="pill">2</span><span>点插件图标 → 填 ERP 地址（默认 <code>http://127.0.0.1:8000</code>）和上面的令牌 → 保存</span></div>
    <div class="it"><span class="pill">3</span><span>打开卖家后台订单列表页（Ozon / Amazon / TikTok）→ 插件自动捕获接口 JSON → 自动送入 ERP（图标出现绿色角标）</span></div>
    <div class="it"><span class="pill">4</span><span>发货后：插件弹窗「拉取待回填运单」→ 在平台后台点中运单输入框 → 「填入」→ 自己点提交</span></div></div>
    <p class="muted">边界（诚实说明）：插件只读取你屏幕上已渲染的数据，不自动翻页、不后台抓取；平台条款通常不允许第三方工具介入后台，是否使用由你判断。</p></div>`;
  const logs = `<div class="panel"><h3>📡 捕获日志（最近 30 条）</h3>
    <table><tr><th>时间</th><th>平台</th><th>店铺</th><th>批内单数</th><th>新增入库</th><th>备注</th><th>来源IP</th></tr>
    ${d.logs.map((l) => `<tr><td>${esc(l.time)}</td><td>${esc(l.platform)}</td><td>${esc(l.shop_code)}</td>
      <td>${l.items_n}</td><td><b>${l.imported_n}</b></td><td class="muted">${esc(l.note || "")}</td>
      <td class="muted">${esc(l.ip || "")}</td></tr>`).join("") ||
      '<tr><td colspan="7" class="muted">还没有捕获记录：装好插件后打开卖家后台订单页即可</td></tr>'}</table></div>`;
  return head + cards + token + guide + logs;
}, { order: 17, noRefresh: true });

window.ingest_rotate = async () => {
  if (!confirm("轮换后旧令牌立即失效，所有浏览器插件需重新配置。继续？")) return;
  const d = await api("/ingest/token/rotate", { method: "POST", body: {} });
  alert(d.ok ? "已轮换，新令牌：" + d.token : d.msg);
  route();
};
