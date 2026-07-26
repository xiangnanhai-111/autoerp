/* MAIN world：接管页面自己的 fetch / XMLHttpRequest，捕获订单类接口的 JSON 响应。
 *
 * 两条铁律（任务书 §5.3）：
 * 1) resp.clone()：响应体只能读一次，直接 .json() 会让页面自己拿不到数据 → 后台白屏。
 * 2) 只读不写：本脚本不发起任何请求、不点击任何按钮，只旁路复制已发生的响应。
 */
(() => {
  // 命中这些 URL 特征的响应才捕获（按平台后台内部接口维护，可持续补充）
  const CAPTURE_PATTERNS = [
    { platform: "ozon", re: /\/api\/(v\d+\/)?posting\/(fbs|fbo)\/list|\/postings\/list/i },
    { platform: "ozon", re: /seller\.ozon\.ru\/api\/.*orders?/i },
    { platform: "tiktok", re: /(order\/list|order_list|getOrderList|orders\/search)/i },
    { platform: "amazon", re: /(orders-api|\/orders\/v0\/orders|orders\/list|ajax\/orders)/i },
  ];

  const match = (url) => {
    for (const p of CAPTURE_PATTERNS) if (p.re.test(url)) return p.platform;
    return null;
  };

  const forward = (platform, url, payload) => {
    try {
      window.postMessage({ __autoerp: true, platform, url, payload, ts: Date.now() }, "*");
    } catch (e) { /* 序列化失败的响应直接放弃，不影响页面 */ }
  };

  // ---- fetch ----
  const origFetch = window.fetch;
  window.fetch = async function (...args) {
    const resp = await origFetch.apply(this, args);
    try {
      const url = typeof args[0] === "string" ? args[0] : (args[0] && args[0].url) || "";
      const platform = match(url);
      if (platform) {
        resp.clone().json().then((data) => forward(platform, url, data)).catch(() => {});
      }
    } catch (e) { /* 捕获失败不影响页面 */ }
    return resp;
  };

  // ---- XMLHttpRequest ----
  const origOpen = XMLHttpRequest.prototype.open;
  XMLHttpRequest.prototype.open = function (method, url, ...rest) {
    this.__autoerp_url = url;
    return origOpen.call(this, method, url, ...rest);
  };
  const origSend = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.send = function (...args) {
    this.addEventListener("load", () => {
      try {
        const platform = match(this.__autoerp_url || "");
        if (platform && this.responseType !== "blob" && this.responseType !== "arraybuffer") {
          const data = JSON.parse(this.responseText);
          forward(platform, this.__autoerp_url, data);
        }
      } catch (e) { /* 非 JSON 响应忽略 */ }
    });
    return origSend.apply(this, args);
  };

  // ---- 单号回填（由 bridge 转发指令）：只填输入框，绝不代点提交 ----
  window.addEventListener("message", (ev) => {
    const d = ev.data;
    if (!d || !d.__autoerp_fill) return;
    const el = document.activeElement;
    if (el && (el.tagName === "INPUT" || el.tagName === "TEXTAREA")) {
      el.value = d.value;
      // React/Vue 不认直接改 .value，必须派发 input 事件（任务书 §5.3 第二个坑）
      el.dispatchEvent(new Event("input", { bubbles: true }));
      el.dispatchEvent(new Event("change", { bubbles: true }));
    }
  });
})();
