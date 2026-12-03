/* 多平台铺货：从本地商品一键发布到 Amazon / Ozon / TikTok Shop / Shopee */

const PUB_ST = {
  PENDING: ["", "待执行"], SUBMITTED: ["INFO", "已提交"],
  PUBLISHED: ["DELIVERED", "已发布"], FAILED: ["EXCEPTION", "失败"],
  RUNNING: ["INFO", "执行中"], PARTIAL: ["AUDITED", "部分成功"],
  DONE: ["DELIVERED", "完成"],
};
const pubBadge = (s) => {
  const [c, t] = PUB_ST[s] || ["", s];
  return `<span class="badge b-${c}">${esc(t)}</span>`;
};

async function pubAct(path, body) {
  const r = await api(path, { method: "POST", body });
  if (r && r.ok === false) alert(r.msg || "操作失败");
  else route();
  return r;
}
window.pub_retry = (id) => pubAct(`/publish/tasks/${id}/retry`);

window.pub_newBatch = async () => {
  const pid = prompt("要铺货的本地商品 ID（商品中心可查）");
  if (!pid) return;
  const shopsRaw = prompt("目标店铺 ID，多个用逗号分隔（渠道接入页可查）");
  if (!shopsRaw) return;
  const shop_ids = shopsRaw.split(/[,，\s]+/).filter(Boolean).map(Number);
  const name = prompt("图片 URL（多个用逗号分隔，须平台可公网访问）");
  if (!name) return alert("缺少图片：铺货必须提供平台可访问的图片 URL");
  const images = name.split(/[,，\s]+/).filter(Boolean);
  const category = prompt("统一类目 ID（各平台不同则留空，改在 JSON 高级配置里写 category_map）", "");
  const listing = { images };
  if (category) listing.category_id = Number(category);
  if (!category) {
    const cm = prompt("各平台类目 ID（JSON，如 {\"amazon\":\"xxx\",\"ozon\":123}）", "{}");
    if (cm) { try { listing.category_map = JSON.parse(cm); } catch (e) { return alert("类目 JSON 格式错误"); } }
  }
  const r = await api("/publish/batch", { method: "POST", body: {
    product_id: Number(pid), shop_ids, listing,
  }});
  if (r.ok === false) return alert(r.msg);
  if (r.missing_category && r.missing_category.length)
    alert("警告：以下平台缺少类目 ID，可能发布失败：" + r.missing_category.join(", "));
  route();
};

registerPage("listing_publish", "多平台铺货", "🚀", async () => {
  const [summary, batches, tasks, platforms] = await Promise.all([
    api("/publish/summary"), api("/publish/batches"), api("/publish/tasks"), api("/publish/platforms"),
  ]);
  const st = summary.status || {};
  const plat = (platforms.rows || []).map(p =>
    `<span class="badge b-${p.publish ? 'DELIVERED' : 'EXCEPTION'}" title="${p.async_submit ? '异步提交，需轮询确认' : '同步返回商品ID'}">${esc(p.label)}</span>`
  ).join(" ");

  const cards = `
    <div class="grid4">
      <div class="card"><div class="muted">待执行</div><div class="big">${st.PENDING || 0}</div></div>
      <div class="card"><div class="muted">已提交待确认</div><div class="big">${st.SUBMITTED || 0}</div></div>
      <div class="card"><div class="muted">已发布</div><div class="big">${st.PUBLISHED || 0}</div></div>
      <div class="card"><div class="muted">失败</div><div class="big">${st.FAILED || 0}</div></div>
    </div>`;

  const batchRows = (batches.rows || []).map(b => `
    <tr>
      <td>#${b.id}</td>
      <td>${esc(b.name || "")}</td>
      <td>${pubBadge(b.status)}</td>
      <td>${(b.shop_ids || []).length} 店</td>
      <td>${esc(b.created || "")}</td>
      <td>${esc(b.finished || "-")}</td>
    </tr>`).join("");

  const taskRows = (tasks.rows || []).map(t => `
    <tr>
      <td>#${t.id}</td>
      <td>${esc(t.shop_name || t.shop_code || ("店铺#" + t.shop_id))}</td>
      <td>${esc(t.platform)}</td>
      <td>${pubBadge(t.status)}</td>
      <td>${esc(t.platform_product_id || t.task_id || "-")}</td>
      <td>${t.attempts || 0}</td>
      <td class="muted" title="${esc(t.error || "")}">${esc((t.error || "").slice(0, 40))}</td>
      <td>${t.status === "FAILED" ? `<button onclick="pub_retry(${t.id})">重试</button>` : ""}</td>
    </tr>`).join("");

  return `
    <div class="row" style="justify-content:space-between;align-items:center">
      <h2>🚀 多平台铺货</h2>
      <div><button onclick="pub_newBatch()">+ 新建铺货任务</button></div>
    </div>
    <div class="card" style="margin:8px 0">
      <div class="muted">支持平台：</div>${plat}
      <div class="muted" style="margin-top:6px">
        铺货链路：本地商品 → 标准化 listing → 各平台适配器（自带真实签名）→ 发布结果落库；
        Amazon/Ozon 异步提交后每 60 秒自动轮询确认。失败任务可单店重试，不影响其他平台。
      </div>
    </div>
    ${cards}
    <h3>铺货批次</h3>
    <div class="card"><table><thead><tr>
      <th>批次</th><th>名称</th><th>状态</th><th>目标店铺</th><th>创建</th><th>完成</th>
    </tr></thead><tbody>${batchRows || '<tr><td colspan="6" class="muted">暂无批次</td></tr>'}</tbody></table></div>
    <h3>发布子任务</h3>
    <div class="card"><table><thead><tr>
      <th>任务</th><th>店铺</th><th>平台</th><th>状态</th><th>平台商品/任务ID</th>
      <th>尝试</th><th>错误</th><th>操作</th>
    </tr></thead><tbody>${taskRows || '<tr><td colspan="8" class="muted">暂无任务</td></tr>'}</tbody></table></div>
  `;
}, { order: 24 });
