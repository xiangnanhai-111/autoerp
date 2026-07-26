/* ISOLATED world：把 MAIN world 捕获的数据转发到扩展环境（service worker）。
 * 页面环境与扩展环境隔离，postMessage 是唯一桥。 */
window.addEventListener("message", (ev) => {
  const d = ev.data;
  if (!d || !d.__autoerp || ev.source !== window) return;
  chrome.runtime.sendMessage({
    type: "captured",
    platform: d.platform,
    url: d.url,
    payload: d.payload,
    ts: d.ts,
    page: location.href,
  }).catch(() => { /* service worker 未唤醒时静默，下次捕获重试 */ });
});

/* popup → 页面：单号回填指令转发进 MAIN world */
chrome.runtime.onMessage.addListener((msg) => {
  if (msg && msg.type === "fill") {
    window.postMessage({ __autoerp_fill: true, value: msg.value }, "*");
  }
});
