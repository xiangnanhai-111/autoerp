/* service worker：捕获数据暂存 + 发送到本地 ERP（扩展环境不受页面 CORS 限制）。
 * 数据只发往用户自己配置的 ERP 地址，令牌存 chrome.storage.local，不外传。 */

const DEFAULTS = { erpUrl: "http://127.0.0.1:8000", token: "", autoSend: true };

async function cfg() {
  return { ...DEFAULTS, ...(await chrome.storage.local.get(Object.keys(DEFAULTS))) };
}

// 捕获缓冲：platform -> 最近一批 payload（popup 展示 + 手动重发用）
async function remember(msg) {
  const key = `cap_${msg.platform}`;
  const item = { url: msg.url, payload: msg.payload, ts: msg.ts, page: msg.page, sent: false };
  await chrome.storage.local.set({ [key]: item, last_capture: { platform: msg.platform, ts: msg.ts } });
  return item;
}

async function sendToErp(platform, payload) {
  const c = await cfg();
  if (!c.token) return { ok: false, msg: "未配置令牌：打开 ERP「通道B·插件」页复制接入令牌" };
  try {
    const r = await fetch(`${c.erpUrl}/api/ingest/${platform}`, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-ERP-Token": c.token },
      body: JSON.stringify({ payload }),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) return { ok: false, msg: d.msg || `ERP 返回 ${r.status}` };
    return { ok: true, ...d };
  } catch (e) {
    return { ok: false, msg: `连不上 ERP（${c.erpUrl}）：${e.message}` };
  }
}

chrome.runtime.onMessage.addListener((msg, sender, respond) => {
  (async () => {
    if (msg.type === "captured") {
      const item = await remember(msg);
      const c = await cfg();
      let result = { ok: false, msg: "自动发送已关闭，去弹窗手动发送" };
      if (c.autoSend) {
        result = await sendToErp(msg.platform, msg.payload);
        item.sent = result.ok;
        item.result = result;
        await chrome.storage.local.set({ [`cap_${msg.platform}`]: item });
        await chrome.action.setBadgeText({ text: result.ok ? String(result.imported ?? "✓") : "!" });
        await chrome.action.setBadgeBackgroundColor({ color: result.ok ? "#02C39A" : "#E5484D" });
      }
      respond(result);
    } else if (msg.type === "send_now") {
      const store = await chrome.storage.local.get(`cap_${msg.platform}`);
      const item = store[`cap_${msg.platform}`];
      if (!item) { respond({ ok: false, msg: "该平台暂无捕获数据" }); return; }
      const result = await sendToErp(msg.platform, item.payload);
      item.sent = result.ok;
      item.result = result;
      await chrome.storage.local.set({ [`cap_${msg.platform}`]: item });
      respond(result);
    } else if (msg.type === "get_shipments") {
      const c = await cfg();
      try {
        const r = await fetch(`${c.erpUrl}/api/ingest/shipments`, {
          headers: { "X-ERP-Token": c.token } });
        respond(await r.json());
      } catch (e) {
        respond({ ok: false, msg: `连不上 ERP：${e.message}` });
      }
    }
  })();
  return true; // 异步 respond
});
