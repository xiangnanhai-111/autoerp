/* 多平台铺货：1688 货源直铺 + 本地商品铺货 → Amazon / Ozon / TikTok Shop / Shopee */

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

const pubVal = (id, dflt = "") => (document.getElementById(id) || {}).value || dflt;

function pubShopIds(raw) {
  return (raw || "").split(/[,，\s]+/).filter(Boolean).map(Number).filter((n) => n > 0);
}

/* 表单 → listing 覆盖参数；类目 JSON 非法时抛出，由调用方提示 */
function pubListingFromForm() {
  const markup = parseFloat(pubVal("ali-markup", "2.5"));
  const listing = { markup: !markup || markup <= 0 ? 2.5 : markup };
  const cat = pubVal("ali-cat").trim();
  if (cat) listing.category_map = JSON.parse(cat);
  const price = parseFloat(pubVal("ali-price"));
  if (price > 0) listing.price = price;
  const cur = pubVal("ali-currency").trim();
  if (cur) listing.currency = cur;
  const imgs = pubVal("ali-images").trim();
  if (imgs) listing.images = imgs.split(/[,，\s]+/).filter(Boolean);
  return listing;
}

window.pub_preview1688 = async () => {
  const offer = pubVal("ali-offer").trim();
  if (!offer) return alert("请填 1688 商品 ID（详情页 URL 里的数字）");
  let listing;
  try { listing = pubListingFromForm(); }
  catch (e) { return alert("类目 JSON 格式错误"); }
  const box = document.getElementById("ali-preview");
  box.innerHTML = "拉取中…";
  const r = await api("/publish/preview-1688", { method: "POST", body: { offer_id: offer, listing } });
  if (r.ok === false) { box.textContent = r.msg; return; }
  const l = r.listing, s = r.source || {};
  const warn = r.missing && r.missing.length
    ? `<div class="badge b-EXCEPTION" style="padding:4px 6px">待补：${esc(r.missing.join("；"))}</div>` : "";
  box.innerHTML = `
    <div><b>${esc(l.name)}</b></div>
    <div class="muted">供应商 ${esc(s.supplier || "-")} ｜ 1688 价 ¥${s.price} ｜ 起订 ${s.moq} ｜
      主图 ${(l.images || []).length} 张 ｜ 变体 ${(l.variants || []).length} 个 ｜
      售价 ${esc(l.currency)} ${l.price}</div>
    <div class="muted">${s.mock
      ? "⚠ 1688 处于 mock 模式（未配凭证或未授权），图片是占位地址，不可真实发布"
      : "✅ 使用真实 1688 数据"}</div>
    ${warn}`;
};

window.pub_from1688 = async () => {
  const offer = pubVal("ali-offer").trim();
  if (!offer) return alert("请填 1688 商品 ID");
  const shop_ids = pubShopIds(pubVal("ali-shops"));
  if (!shop_ids.length) return alert("请填目标店铺 ID（逗号分隔，渠道接入页可查）");
  let listing;
  try { listing = pubListingFromForm(); }
  catch (e) { return alert("类目 JSON 格式错误"); }
  if (!confirm(`确把 1688 商品 ${offer} 发布到 ${shop_ids.length} 个店铺？`)) return;
  const r = await api("/publish/from-1688", {
    method: "POST", body: { offer_id: offer, shop_ids, listing },
  });
  if (r.ok === false) return alert(r.msg);
  const c = (r.result && r.result.counts) || {};
  alert(`批次 #${r.batch_id} 已提交\n成功 ${(c.PUBLISHED || 0) + (c.SUBMITTED || 0)}，失败 ${c.FAILED || 0}`
    + (r.missing_category && r.missing_category.length
      ? `\n缺类目：${r.missing_category.join("、")}` : ""));
  route();
};

window.pub_newBatch = () => { $("#pub-local-form").hidden = !$("#pub-local-form").hidden; };
window.pub_loadContent = async () => {
  const id = Number($("#pub-product").value);
  if (!id) return toast("请填写商品 ID", true);
  const r = await api(`/workbench/content/${id}`);
  $("#pub-content").innerHTML = '<option value="">使用商品默认资料</option>' +
    (r.rows || []).map(v => `<option value="${v.id}">${esc(v.locale)} · ${esc(v.platform)} · v${v.version}</option>`).join("");
  if (!r.ok) toast(r.msg || "商品不存在", true);
};
window.pub_submitLocal = async () => {
  const product_id = Number($("#pub-product").value), shop_ids = pubShopIds($("#pub-local-shops").value);
  const images = $("#pub-local-images").value.split(/[,，\s]+/).filter(Boolean);
  if (!product_id || !shop_ids.length || !images.length) return toast("请填写商品、店铺和图片", true);
  let category_map;
  try { category_map = JSON.parse($("#pub-local-cat").value || "{}"); }
  catch { return toast("类目格式应为 JSON 对象", true); }
  const content_id = Number($("#pub-content").value) || undefined;
  if (!confirm("确认创建铺货批次并提交到所选店铺？")) return;
  const r = await api("/publish/batch", {method:"POST", body:{product_id, shop_ids, listing:{images, category_map, content_id}}});
  if (!r.ok) return toast(r.msg || "创建失败", true);
  toast("铺货批次已创建"); route();
};

registerPage("listing_publish", "多平台铺货", "🚀", async () => {
  const [summary, batches, tasks, platforms] = await Promise.all([
    api("/publish/summary"), api("/publish/batches"), api("/publish/tasks"), api("/publish/platforms"),
  ]);
  const st = summary.status || {};
  const plat = (platforms.rows || []).map(p =>
    `<span class="badge b-${p.publish ? 'DELIVERED' : 'EXCEPTION'}" title="${p.async_submit ? '异步提交，需轮询确认' : '同步返回商品ID'}">${esc(p.label)}</span>`
  ).join(" ");
  const aliMock = platforms.ali1688_mock;
  const aliBadge = `<span class="badge b-${aliMock ? 'EXCEPTION' : 'DELIVERED'}">1688 货源：${aliMock ? "mock（未配凭证）" : "真实 API"}</span>`;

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
      <div><button onclick="pub_newBatch()">+ 本地商品铺货</button></div>
    </div>
    <div class="panel" id="pub-local-form" hidden>
      <h3>本地商品铺货</h3><div class="row">
      <input id="pub-product" type="number" min="1" placeholder="商品 ID" onchange="$('#pub-content').innerHTML='<option value=\"\">使用商品默认资料</option>'">
      <button class="btn ghost" onclick="pub_loadContent()">读取资料版本</button>
      <select id="pub-content"><option value="">使用商品默认资料</option></select>
      <input id="pub-local-shops" placeholder="目标店铺 ID，逗号分隔">
      <input id="pub-local-images" placeholder="图片 URL，空格分隔">
      <input id="pub-local-cat" placeholder='平台类目 JSON，如 {"ozon":"123"}'>
      <button onclick="pub_submitLocal()">创建铺货批次</button></div>
    </div>
    <div class="card" style="margin:8px 0">
      <div class="muted">支持平台：</div>${plat} ${aliBadge}

    </div>

    <div class="card" style="margin:8px 0">
      <div style="font-size:19px;font-weight:700">1688 一键直铺</div>
      <div class="row" style="gap:8px;flex-wrap:wrap;margin-top:8px">
        <input id="ali-offer" placeholder="1688 商品ID" style="width:180px">
        <input id="ali-shops" placeholder="目标店铺ID，逗号分隔" style="width:260px">
        <input id="ali-markup" placeholder="加价倍数" value="2.5" style="width:110px">
        <input id="ali-price" placeholder="固定售价(可选)" style="width:150px">
        <input id="ali-currency" placeholder="币种 USD" style="width:110px">
        <input id="ali-cat" placeholder='类目 {"ozon":"17028922"}' style="width:260px">
        <input id="ali-images" placeholder="图片URL(可选，覆盖1688主图)" style="width:280px">
        <button onclick="pub_preview1688()">预览转换</button>
        <button onclick="pub_from1688()">一键铺货</button>
      </div>
      <div id="ali-preview" class="muted" style="margin-top:8px">
        填 1688 商品 ID 后点「预览转换」，先确认图片、定价、类目再发布。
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
}, { order: 24, noRefresh: true });
