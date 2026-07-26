const $ = (s) => document.querySelector(s);
const esc = (t) => String(t ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));

async function init() {
  const c = await chrome.storage.local.get(["erpUrl", "token", "autoSend"]);
  $("#erp-url").value = c.erpUrl || "http://127.0.0.1:8000";
  $("#erp-token").value = c.token || "";
  $("#auto-send").checked = c.autoSend !== false;
  renderCaptures();
}

$("#save").onclick = async () => {
  await chrome.storage.local.set({
    erpUrl: $("#erp-url").value.trim().replace(/\/+$/, ""),
    token: $("#erp-token").value.trim(),
    autoSend: $("#auto-send").checked,
  });
  $("#save-msg").textContent = "已保存 ✓";
  setTimeout(() => ($("#save-msg").textContent = ""), 1500);
};

async function renderCaptures() {
  const all = await chrome.storage.local.get(null);
  const caps = Object.entries(all).filter(([k]) => k.startsWith("cap_"));
  if (!caps.length) return;
  $("#captures").innerHTML = caps.map(([k, v]) => {
    const platform = k.slice(4);
    const n = Array.isArray(v.payload) ? v.payload.length : "?";
    const st = v.sent ? `<span class="ok">已入 ERP：${v.result?.imported ?? 0} 单新增</span>`
      : `<span class="err">${esc(v.result?.msg || "未发送")}</span>`;
    return `<div class="cap"><b>${esc(platform)}</b> · ${new Date(v.ts).toLocaleTimeString()} 捕获
      <div class="muted" style="word-break:break-all">${esc((v.url || "").slice(0, 80))}</div>
      <div>${st} <button data-p="${esc(platform)}" class="send mint">发送到 ERP</button></div></div>`;
  }).join("");
  document.querySelectorAll(".send").forEach((b) => {
    b.onclick = async () => {
      b.textContent = "发送中…";
      const r = await chrome.runtime.sendMessage({ type: "send_now", platform: b.dataset.p });
      b.textContent = "发送到 ERP";
      alert(r.ok ? `成功：新增 ${r.imported} 单（共 ${r.total} 单，重复已幂等跳过）` : `失败：${r.msg}`);
      renderCaptures();
    };
  });
}

$("#load-ship").onclick = async () => {
  const r = await chrome.runtime.sendMessage({ type: "get_shipments" });
  if (!r || !r.ok) { $("#shipments").innerHTML = `<div class="err">${esc(r?.msg || "拉取失败")}</div>`; return; }
  if (!r.rows.length) { $("#shipments").innerHTML = '<div class="muted">没有待回填的运单。</div>'; return; }
  $("#shipments").innerHTML = `<table><tr><th>平台单号</th><th>运单号</th><th></th></tr>
    ${r.rows.map((s) => `<tr><td><code>${esc(s.platform_no)}</code></td><td>${esc(s.waybill)}</td>
      <td><button class="fill" data-v="${esc(s.waybill)}">填入</button>
          <button class="copy" data-v="${esc(s.waybill)}">复制</button></td></tr>`).join("")}</table>`;
  document.querySelectorAll(".fill").forEach((b) => {
    b.onclick = async () => {
      const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
      await chrome.tabs.sendMessage(tab.id, { type: "fill", value: b.dataset.v });
      window.close(); // 关弹窗让用户回到页面确认并自己点提交
    };
  });
  document.querySelectorAll(".copy").forEach((b) => {
    b.onclick = () => navigator.clipboard.writeText(b.dataset.v);
  });
};

init();
