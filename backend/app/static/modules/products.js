/* 商品中心页面：商品列表 / 组合装 / 平台映射 / 导入导出 */
registerPage("products", "商品中心", "🏷️", async () => {
  const tab = state.tab || "list";
  const ov = await api("/products/overview");
  const tabs = [["list", "📋 商品列表"], ["bom", "🧩 组合装"], ["mapping", "🔗 平台映射"], ["impexp", "📤 导入导出"]];
  const body = await ({ list: products_tabList, bom: products_tabBom, mapping: products_tabMapping, impexp: products_tabImpexp }[tab] || products_tabList)();
  return `<div class="topbar"><div><h1>商品中心</h1>
      <div class="sub">类目/品牌 · 多规格 SPU-SKU · 组合装 BOM · 平台映射 · 上下架管理</div></div></div>
    <div class="cards">
      <div class="card"><div class="v">${ov.spu_n}</div><div class="t">SPU 数</div></div>
      <div class="card"><div class="v">${ov.sku_n}</div><div class="t">SKU 数</div></div>
      <div class="card"><div class="v mint">${ov.bom_n}</div><div class="t">组合装</div></div>
      <div class="card"><div class="v ${ov.unmapped_n ? "red" : "mint"}">${ov.unmapped_n}</div><div class="t">未映射预警 SKU</div></div>
      <div class="card"><div class="v">${ov.expand_n}</div><div class="t">已展开组合订单项</div></div>
    </div>
    <div class="tabs">${tabs.map(([k, v]) => `<button class="${tab === k ? "on" : ""}" onclick="products_setTab('${k}')">${v}</button>`).join("")}</div>
    ${body}`;
}, { order: 12, noRefresh: true });

window.products_setTab = (t) => { state.tab = t; state.page = 1; route(); };
window.products_setPage = (p) => { state.page = p; route(); };
window.products_setKw = () => { state.pKw = $("#pd-kw").value; state.page = 1; route(); };
window.products_setCat = () => { state.pCat = $("#pd-cat").value; state.page = 1; route(); };

const products_specs = (s) => Object.entries(s || {}).map(([k, v]) => `<span class="pill">${esc(k)}:${esc(v)}</span>`).join(" ");
const products_catOpts = (flat, sel) =>
  `<option value="">全部类目</option>` + flat.map(c =>
    `<option value="${c.id}" ${String(sel) === String(c.id) ? "selected" : ""}>${"　".repeat(c.level - 1)}${esc(c.name)}</option>`).join("");

/* ---------------- Tab 1：商品列表（搜索 / 类目筛选 / 规格展示 / SPU 创建 / 类目品牌管理） ---------------- */
async function products_tabList() {
  const page = state.page || 1, kw = state.pKw || "", cat = state.pCat || "";
  const [d, cats, brands, spus, tpls, st] = await Promise.all([
    api(`/products/sku/list?kw=${encodeURIComponent(kw)}&category_id=${cat || 0}&page=${page}`),
    api("/products/categories"), api("/products/brands"), api("/products/spu/list"),
    api("/products/dim-templates"), api("/products/stats")]);
  const spuOpen = state.pSpuOpen ? await api(`/products/spu/${state.pSpuOpen}`) : null;
  const maxCat = Math.max(1, ...st.by_cat.map(c => c.sku_n));
  const catTree = (nodes) => nodes.map(n => `
    <div style="margin-left:${(n.level - 1) * 18}px;padding:3px 0" class="row">
      <span>${n.level > 1 ? "└ " : ""}${esc(n.name)} <span class="muted">#${n.id}</span></span>
      <span class="pill">${n.spu_n} SPU</span><span class="spacer"></span>
      <button class="btn sm ghost" onclick="products_sortCat(${n.id},'up')">↑</button>
      <button class="btn sm ghost" onclick="products_sortCat(${n.id},'down')">↓</button>
      ${n.level < 3 ? `<button class="btn sm ghost" onclick="products_addCat(${n.id})">+子类目</button>` : ""}
      <button class="btn sm ghost" onclick="products_renameCat(${n.id},'${esc(n.name)}')">改名</button>
      <button class="btn sm ghost" onclick="products_moveCat(${n.id})">移动</button>
      <button class="btn sm red" onclick="products_delCat(${n.id})">删除</button>
    </div>${catTree(n.children)}`).join("");
  return `
    <div class="panel">
      <div class="row" style="margin-bottom:10px">
        <input id="pd-kw" placeholder="搜索 SKU / 名称" value="${esc(kw)}" style="max-width:220px"
          onkeydown="if(event.key==='Enter')products_setKw()">
        <button class="btn sm" onclick="products_setKw()">搜索</button>
        <select id="pd-cat" onchange="products_setCat()" style="max-width:200px">${products_catOpts(cats.flat, cat)}</select>
        <span class="spacer"></span><span class="muted">共 ${d.total} 个 SKU</span>
      </div>
      <table><tr><th>SKU</th><th>名称</th><th>SPU / 规格</th><th>类目 / 品牌</th><th>成本 / 售价</th><th>可售</th><th>映射</th><th>上架店铺</th><th>操作</th></tr>
      ${d.rows.map(p => `<tr>
        <td>${esc(p.sku)}${p.is_combo ? ' <span class="pill">组合</span>' : ""}</td>
        <td>${esc(p.name)}</td>
        <td>${p.spu_code ? `<div class="muted">${esc(p.spu_code)}</div>` : '<span class="muted">-</span>'}${products_specs(p.specs)}</td>
        <td>${esc(p.category || "-")}${p.brand ? `<div class="muted">${esc(p.brand)}</div>` : ""}</td>
        <td class="muted">¥${p.cost} / ¥${p.price}</td>
        <td><b style="color:${p.available > 0 ? "#027A63" : "#C81E2B"}">${p.available}</b></td>
        <td>${p.mapped_n >= d.shop_n ? '<span class="badge b-DELIVERED">全映射</span>' : `<span class="badge b-EXCEPTION">${p.mapped_n}/${d.shop_n}</span>`}</td>
        <td class="muted">${p.on_n} 家上架</td>
        <td><button class="btn sm ghost" onclick="products_editSku(${p.id},${p.price},${p.cost})">改价</button></td></tr>`).join("")}
      </table>
      <div class="pager"><span class="muted">共 ${d.total} 条</span>
        <button class="btn ghost sm" ${page <= 1 ? "disabled" : ""} onclick="products_setPage(${page - 1})">上一页</button>
        <span>${page}</span>
        <button class="btn ghost sm" ${page * d.size >= d.total ? "disabled" : ""} onclick="products_setPage(${page + 1})">下一页</button></div>
    </div>
    <div class="grid2">
      <div class="panel"><h3>🌳 类目树（三级）</h3>
        <div class="row" style="margin-bottom:8px"><button class="btn sm mint" onclick="products_addCat(0)">+ 一级类目</button></div>
        ${catTree(cats.tree) || '<div class="muted">暂无类目</div>'}
        <h3 style="margin-top:16px">🏆 品牌</h3>
        <div class="row" style="margin-bottom:8px"><button class="btn sm mint" onclick="products_addBrand()">+ 品牌</button></div>
        ${brands.rows.map(b => `<div class="row" style="padding:3px 0"><b>${esc(b.name)}</b>
          <span class="muted">${esc(b.note || "")}</span><span class="pill">${b.spu_n} SPU</span>
          <span class="spacer"></span><button class="btn sm red" onclick="products_delBrand(${b.id})">删除</button></div>`).join("")}
      </div>
      <div class="panel"><h3>✨ 新建多规格 SPU（自动组合生成 SKU）</h3>
        <div class="row" style="margin-bottom:8px">
          <input id="pd-spu-code" placeholder="SPU编码 如 SPU-TS20" style="max-width:170px">
          <input id="pd-spu-name" placeholder="SPU名称" style="max-width:200px"></div>
        <div class="row" style="margin-bottom:8px">
          <select id="pd-spu-cat" style="max-width:170px">${products_catOpts(cats.flat, "")}</select>
          <select id="pd-spu-brand" style="max-width:150px"><option value="">无品牌</option>
            ${brands.rows.map(b => `<option value="${b.id}">${esc(b.name)}</option>`).join("")}</select>
          <input id="pd-spu-cost" placeholder="成本" style="max-width:80px">
          <input id="pd-spu-price" placeholder="售价" style="max-width:80px"></div>
        <div class="row" style="margin-bottom:6px"><span class="muted">规格维度（每行一个：维度名:值1,值2,...）</span>
          <span class="spacer"></span>
          <select id="pd-spu-tpl" onchange="products_applyTpl()" style="max-width:150px">
            <option value="">套用模板...</option>
            ${tpls.rows.map(t => `<option value="${t.id}">${esc(t.name)}</option>`).join("")}</select>
          <button class="btn sm ghost" onclick="products_saveTpl()">存为模板</button></div>
        <textarea id="pd-spu-dims" rows="3" placeholder="颜色:白,黑&#10;尺码:S,M,L"></textarea>
        <div class="row" style="margin-top:8px"><button class="btn mint" onclick="products_createSpu()">生成 SKU</button>
          <span class="muted" id="pd-spu-msg"></span></div>
      </div>
    </div>
    ${(() => { window.products_tplCache = tpls.rows; return ""; })()}
    <div class="grid2">
      <div class="panel"><h3>📊 一级类目 SKU 分布</h3>
        ${st.by_cat.map(c => `<div class="row" style="padding:3px 0">
          <span style="min-width:70px">${esc(c.name)}</span>
          <div style="flex:1;background:#EDF1FB;border-radius:6px;height:14px;overflow:hidden">
            <div style="width:${Math.round(c.sku_n * 100 / maxCat)}%;height:100%;background:#027A63"></div></div>
          <b style="min-width:40px;text-align:right">${c.sku_n}</b></div>`).join("")}
        <div class="muted" style="margin-top:6px">全部 SKU：${st.total}</div>
      </div>
      <div class="panel"><h3>🏆 品牌 SKU 分布 / 店铺映射覆盖率</h3>
        <div style="margin-bottom:10px">${st.by_brand.map(b =>
          `<span class="pill">${esc(b.name)}: ${b.sku_n}</span>`).join(" ")}</div>
        <table><tr><th>店铺</th><th>已映射</th><th>覆盖率</th></tr>
        ${st.coverage.map(c => `<tr><td>${esc(c.shop)} <span class="muted">${esc(c.name)}</span></td>
          <td>${c.mapped} / ${c.total}</td>
          <td><b style="color:${c.pct >= 100 ? "#027A63" : "#92580A"}">${c.pct}%</b></td></tr>`).join("")}
        </table>
      </div>
    </div>
    <div class="panel"><h3>📚 SPU 列表（多规格款）</h3>
      <table><tr><th>SPU 编码</th><th>名称</th><th>类目 / 品牌</th><th>规格维度</th><th>SKU 数</th><th>创建时间</th><th>操作</th></tr>
      ${spus.rows.map(s => `<tr><td>${esc(s.code)}</td><td>${esc(s.name)}</td>
        <td>${esc(s.category)}${s.brand ? `<div class="muted">${esc(s.brand)}</div>` : ""}</td>
        <td>${s.dims.map(dm => `<span class="pill">${esc(dm.name)}: ${dm.values.map(esc).join("/")}</span>`).join(" ")}</td>
        <td><b>${s.sku_n}</b></td><td class="muted">${s.created}</td>
        <td><button class="btn sm ghost" onclick="products_toggleSpu(${s.id})">${String(state.pSpuOpen) === String(s.id) ? "收起" : "明细"}</button>
          <button class="btn sm" onclick="products_addSpecValue(${s.id})">补充规格值</button></td></tr>`).join("")}
      </table>${spus.rows.length ? "" : '<div class="muted" style="padding:14px">暂无 SPU，可在上方表单创建。</div>'}
      ${spuOpen && spuOpen.ok ? `<h3 style="margin-top:12px">「${esc(spuOpen.spu.name)}」的 SKU 明细</h3>
        <table><tr><th>SKU</th><th>规格</th><th>成本 / 售价</th><th>可售</th></tr>
        ${spuOpen.skus.map(k => `<tr><td>${esc(k.sku)}</td><td>${products_specs(k.specs)}</td>
          <td class="muted">¥${k.cost} / ¥${k.price}</td>
          <td><b style="color:${k.available > 0 ? "#027A63" : "#C81E2B"}">${k.available}</b></td></tr>`).join("")}
        </table>` : ""}
    </div>`;
}

window.products_addCat = async (pid) => {
  const name = prompt(pid ? "子类目名称" : "一级类目名称");
  if (!name) return;
  const r = await api("/products/categories", { method: "POST", body: { name, parent_id: pid } });
  if (!r.ok) alert(r.msg); route();
};
window.products_renameCat = async (id, old) => {
  const name = prompt("新名称", old);
  if (!name || name === old) return;
  const r = await api(`/products/categories/${id}/update`, { method: "POST", body: { name } });
  if (!r.ok) alert(r.msg); route();
};
window.products_delCat = async (id) => {
  if (!confirm("确认删除该类目？")) return;
  const r = await api(`/products/categories/${id}/delete`, { method: "POST" });
  if (!r.ok) alert(r.msg); route();
};
window.products_sortCat = async (id, direction) => {
  const r = await api(`/products/categories/${id}/sort`, { method: "POST", body: { direction } });
  if (!r.ok && r.msg !== "已经在边界位置") alert(r.msg);
  route();
};
window.products_moveCat = async (id) => {
  const pid = prompt("目标父类目 ID（0 = 移到一级；类目名后的 # 号即 ID）", "0");
  if (pid === null) return;
  const r = await api(`/products/categories/${id}/move`, { method: "POST", body: { parent_id: +pid } });
  if (!r.ok) alert(r.msg); route();
};
window.products_applyTpl = () => {
  const id = $("#pd-spu-tpl").value;
  const t = (window.products_tplCache || []).find(v => String(v.id) === String(id));
  if (t) $("#pd-spu-dims").value = t.dims.map(dm => `${dm.name}:${dm.values.join(",")}`).join("\n");
};
window.products_saveTpl = async () => {
  const name = prompt("模板名称");
  if (!name) return;
  const dims = $("#pd-spu-dims").value.split("\n").map(l => l.trim()).filter(Boolean).map(l => {
    const [n, vals] = l.split(/[:：]/);
    return { name: (n || "").trim(), values: (vals || "").split(/[,，]/).map(v => v.trim()).filter(Boolean) };
  });
  const r = await api("/products/dim-templates", { method: "POST", body: { name, dims } });
  if (!r.ok) alert(r.msg); route();
};
window.products_addBrand = async () => {
  const name = prompt("品牌名称");
  if (!name) return;
  const r = await api("/products/brands", { method: "POST", body: { name, note: prompt("品牌备注（可空）") || "" } });
  if (!r.ok) alert(r.msg); route();
};
window.products_delBrand = async (id) => {
  if (!confirm("确认删除该品牌？")) return;
  const r = await api(`/products/brands/${id}/delete`, { method: "POST" });
  if (!r.ok) alert(r.msg); route();
};
window.products_toggleSpu = (id) => {
  state.pSpuOpen = String(state.pSpuOpen) === String(id) ? null : id;
  route();
};
window.products_addSpecValue = async (id) => {
  const dim = prompt("要补充的维度名（如 颜色 / 尺码）");
  if (!dim) return;
  const value = prompt(`维度「${dim}」的新规格值（如 XL / 灰）`);
  if (!value) return;
  const r = await api(`/products/spu/${id}/add-value`, { method: "POST", body: { dim, value } });
  if (r.ok) alert(`增量生成 ${r.skus.length} 个 SKU：\n${r.skus.join(", ")}`);
  else alert(r.msg);
  route();
};
window.products_editSku = async (pid, price, cost) => {
  const np = prompt("新售价", price);
  if (np === null) return;
  const nc = prompt("新成本", cost);
  if (nc === null) return;
  const r = await api(`/products/sku/${pid}/update`, { method: "POST", body: { price: +np, cost: +nc } });
  if (!r.ok) alert(r.msg);
  route();
};
window.products_createSpu = async () => {
  const dims = $("#pd-spu-dims").value.split("\n").map(l => l.trim()).filter(Boolean).map(l => {
    const [name, vals] = l.split(/[:：]/);
    return { name: (name || "").trim(), values: (vals || "").split(/[,，]/).map(v => v.trim()).filter(Boolean) };
  });
  const r = await api("/products/spu", { method: "POST", body: {
    code: $("#pd-spu-code").value, name: $("#pd-spu-name").value,
    category_id: $("#pd-spu-cat").value || 0, brand_id: $("#pd-spu-brand").value || 0,
    cost: parseFloat($("#pd-spu-cost").value) || 0, price: parseFloat($("#pd-spu-price").value) || 0, dims } });
  if (r.ok) { alert(`已生成 ${r.skus.length} 个 SKU：\n${r.skus.join(", ")}`); route(); }
  else $("#pd-spu-msg").textContent = "❌ " + r.msg;
};

/* ---------------- Tab 2：组合装 BOM（成分 × 用量、min 可售、订单展开明细） ---------------- */
async function products_tabBom() {
  const [d, ex, al] = await Promise.all([api("/products/bom/list"), api("/products/bom/expansions"),
    api("/products/bom/alerts")]);
  return `
    <div class="grid2">
      <div class="panel"><h3>🧩 组合装清单（可售 = min(成分可售 ÷ 用量)，实时计算）</h3>
        <table><tr><th>组合 SKU</th><th>名称 / 售价</th><th>成分（SKU × 用量）</th><th>组合可售</th><th></th></tr>
        ${d.rows.map(b => `<tr><td>${esc(b.sku)}</td>
          <td>${esc(b.name)}<div class="muted">¥${b.price}</div></td>
          <td>${b.items.map(i => `<div class="muted">${esc(i.sku)} ×${i.qty}
            <span class="pill">成分可售 ${i.avail}</span></div>`).join("")}</td>
          <td><b style="color:${b.available > 0 ? "#027A63" : "#C81E2B"}">${b.available}</b></td>
          <td><button class="btn sm ghost" onclick="products_editBom(${b.id},'${esc(b.sku)}')">改配方</button>
            <button class="btn sm red" onclick="products_delBom(${b.id})">删除</button></td></tr>`).join("")}
        </table>${d.rows.length ? "" : '<div class="muted" style="padding:14px">暂无组合装</div>'}
        <h3 style="margin-top:16px">➕ 新建组合装</h3>
        <div class="row" style="margin-bottom:8px">
          <input id="pd-bom-sku" placeholder="组合SKU 如 CMB-X1" style="max-width:150px">
          <input id="pd-bom-name" placeholder="组合装名称" style="max-width:190px">
          <input id="pd-bom-price" placeholder="售价" style="max-width:80px"></div>
        <div class="muted" style="margin-bottom:6px">成分清单（每行：基础SKU*数量）</div>
        <textarea id="pd-bom-comps" rows="3" placeholder="SKU-T001*3&#10;SKU-H101*1"></textarea>
        <div class="row" style="margin-top:8px"><button class="btn mint" onclick="products_createBom()">创建组合装</button>
          <span class="muted" id="pd-bom-msg"></span></div>
      </div>
      <div class="panel"><h3>📜 订单组合展开明细（定时任务自动扫描，不改核心订单）</h3>
        <div class="row" style="margin-bottom:8px">
          <button class="btn sm ghost" onclick="products_expandNow()">立即扫描一次</button></div>
        <table><tr><th>时间</th><th>订单</th><th>组合 SKU</th><th>展开成分</th><th>数量</th></tr>
        ${ex.rows.map(e => `<tr><td class="muted">${e.time}</td><td class="muted">${esc(e.platform_no || "#" + e.order_id)}</td>
          <td>${esc(e.combo_sku || "-")}</td><td>${esc(e.comp_sku || "-")}<div class="muted">${esc(e.comp_name || "")}</div></td>
          <td><b>×${e.qty}</b></td></tr>`).join("")}
        </table>${ex.rows.length ? "" : '<div class="muted" style="padding:14px">暂无展开记录：组合装被下单后 20 秒内自动展开。</div>'}
        <h3 style="margin-top:16px">🚨 组合装库存预警（可售 &lt; ${al.threshold} 时自动生成告警）</h3>
        <table><tr><th>时间</th><th>级别</th><th>内容</th><th>状态</th></tr>
        ${al.rows.map(a => `<tr><td class="muted">${a.time}</td><td>${badge(a.level)}</td>
          <td>${esc(a.title)}<div class="muted">${esc(a.detail)}</div></td><td>${badge(a.status)}</td></tr>`).join("")}
        </table>${al.rows.length ? "" : '<div class="muted" style="padding:14px">暂无预警，成分库存充足 ✓</div>'}
      </div>
    </div>`;
}

window.products_createBom = async () => {
  const components = $("#pd-bom-comps").value.split("\n").map(l => l.trim()).filter(Boolean).map(l => {
    const [sku, qty] = l.split(/[*×xX]/);
    return { sku: (sku || "").trim(), qty: parseInt(qty) || 0 };
  });
  const r = await api("/products/bom", { method: "POST", body: {
    sku: $("#pd-bom-sku").value, name: $("#pd-bom-name").value,
    price: parseFloat($("#pd-bom-price").value) || 0, components } });
  if (r.ok) { alert("组合装已创建"); route(); }
  else $("#pd-bom-msg").textContent = "❌ " + r.msg;
};
window.products_editBom = async (id, sku) => {
  const text = prompt(`调整 ${sku} 配方（格式：基础SKU*数量，多个用逗号分隔）`, "SKU-T001*3");
  if (!text) return;
  const components = text.split(/[,，\n]/).map(l => l.trim()).filter(Boolean).map(l => {
    const [s, qty] = l.split(/[*×xX]/);
    return { sku: (s || "").trim(), qty: parseInt(qty) || 0 };
  });
  const r = await api(`/products/bom/${id}/update`, { method: "POST", body: { components } });
  if (r.ok) alert(`配方已更新，成本重算 ¥${r.cost}，组合可售 ${r.available}`);
  else alert(r.msg);
  route();
};
window.products_delBom = async (id) => {
  if (!confirm("确认删除该组合装？")) return;
  const r = await api(`/products/bom/${id}/delete`, { method: "POST" });
  if (!r.ok) alert(r.msg); route();
};
window.products_expandNow = async () => {
  const r = await api("/products/bom/expand-now", { method: "POST" });
  alert(`扫描完成，本次展开 ${r.expanded} 个订单项`); route();
};

/* ---------------- Tab 3：平台映射 + 上下架矩阵 ---------------- */
async function products_tabMapping() {
  const shopSel = state.pShop || "";
  const [mp, um, mx] = await Promise.all([
    api(`/products/mappings?shop_id=${shopSel || 0}`), api("/products/mappings/unmapped"),
    api("/products/listing/matrix")]);
  return `
    <div class="grid2">
      <div class="panel"><h3>🔗 平台商品映射（本地 SKU ↔ 平台商品ID/规格ID）</h3>
        <div class="row" style="margin-bottom:8px">
          <select id="pd-map-shop" onchange="state.pShop=this.value;route()" style="max-width:200px">
            <option value="">全部店铺</option>
            ${mp.shops.map(s => `<option value="${s.id}" ${String(shopSel) === String(s.id) ? "selected" : ""}>${esc(s.name)}（${esc(s.platform)}）</option>`).join("")}
          </select><span class="muted">共 ${mp.rows.length} 条映射</span><span class="spacer"></span>
          <button class="btn sm ghost" onclick="window.open('/api/products/mappings/export.csv','_blank')">导出映射 CSV</button></div>
        <table><tr><th>SKU</th><th>店铺</th><th>平台商品ID</th><th>平台规格ID</th><th>时间</th><th></th></tr>
        ${mp.rows.map(m => `<tr><td>${esc(m.sku)}<div class="muted">${esc(m.pname)}</div></td>
          <td>${esc(m.shop_name)}<div class="muted">${esc(m.platform)}</div></td>
          <td class="muted">${esc(m.platform_item_id)}</td><td class="muted">${esc(m.platform_sku_id || "-")}</td>
          <td class="muted">${m.created}</td>
          <td><button class="btn sm red" onclick="products_delMap(${m.id})">解绑</button></td></tr>`).join("")}
        </table>
        <h3 style="margin-top:16px">📥 批量绑定（每行：SKU,店铺代码,平台商品ID,平台规格ID）</h3>
        <textarea id="pd-map-batch" rows="4" placeholder="SKU-T001,TB01,TB-ITEM-888001,TB-SKU-01&#10;SKU-T002,JD01,JD-ITEM-777002,"></textarea>
        <div class="row" style="margin-top:8px"><button class="btn mint" onclick="products_bindBatch()">提交绑定</button></div>
        <div id="pd-map-result"></div>
      </div>
      <div class="panel"><h3>⚠️ 未映射预警（启用店铺中缺失映射的 SKU）</h3>
        <table><tr><th>SKU</th><th>名称</th><th>缺失店铺</th></tr>
        ${um.rows.map(r => `<tr><td>${esc(r.sku)}</td><td>${esc(r.name)}</td>
          <td>${r.missing.map(c => `<span class="badge b-EXCEPTION">${esc(c)}</span>`).join(" ")}</td></tr>`).join("")}
        </table>${um.rows.length ? "" : '<div class="muted" style="padding:14px">全部 SKU 已完成映射 ✓</div>'}
      </div>
    </div>
    <div class="panel"><h3>🚦 上下架状态矩阵（下架店铺不再分配库存）</h3>
      <div class="row" style="margin-bottom:8px">
        ${mx.shops.map(s => `<span class="pill">${esc(s.code)}
          <button class="btn sm mint" onclick="products_batchListing(${s.id},'ON')">全上架</button>
          <button class="btn sm red" onclick="products_batchListing(${s.id},'OFF')">全下架</button></span>`).join(" ")}
      </div>
      <table><tr><th>SKU</th><th>可售</th>${mx.shops.map(s => `<th>${esc(s.code)}</th>`).join("")}</tr>
      ${mx.rows.map(p => `<tr><td>${esc(p.sku)}<div class="muted">${esc(p.name)}</div></td><td>${p.available}</td>
        ${p.cells.map(c => `<td>
          <span class="badge ${c.status === "ON" ? "b-DELIVERED" : "b-CANCELLED"}">${c.status === "ON" ? "上架" : "下架"}</span>
          <div class="muted">可分配 ${c.allocatable}</div>
          <button class="btn sm ghost" onclick="products_toggleListing(${p.id},${c.shop_id},'${c.status === "ON" ? "OFF" : "ON"}')">
            ${c.status === "ON" ? "下架" : "上架"}</button></td>`).join("")}</tr>`).join("")}
      </table>
      <h3 style="margin-top:14px">操作记录</h3>
      <div class="feed">${mx.logs.map(g => `<div class="it"><span class="tm">${g.time}</span>
        <span>${g.action === "ON" ? "⬆ 上架" : "⬇ 下架"} ${esc(g.sku || "?")} @ ${esc(g.shop || "?")}
        <span class="muted">by ${esc(g.operator)}</span></span></div>`).join("")}</div>
    </div>`;
}

window.products_delMap = async (id) => {
  const r = await api(`/products/mappings/${id}/delete`, { method: "POST" });
  if (!r.ok) alert(r.msg); route();
};
window.products_bindBatch = async () => {
  const rows = $("#pd-map-batch").value.split("\n").map(l => l.trim()).filter(Boolean).map(l => {
    const [sku, shop_code, platform_item_id, platform_sku_id] = l.split(/[,，]/).map(v => (v || "").trim());
    return { sku, shop_code, platform_item_id, platform_sku_id: platform_sku_id || "" };
  });
  if (!rows.length) return alert("请粘贴绑定数据");
  const r = await api("/products/mappings/bind", { method: "POST", body: { rows } });
  $("#pd-map-result").innerHTML = `<div class="muted" style="margin-top:8px">成功 ${r.ok_n}/${r.total}</div>
    <table><tr><th>行</th><th>SKU</th><th>结果</th></tr>
    ${r.results.map(t => `<tr><td>${t.line}</td><td>${esc(t.sku)}</td>
      <td style="color:${t.ok ? "#027A63" : "#C81E2B"}">${t.ok ? "✓" : "✗"} ${esc(t.msg)}</td></tr>`).join("")}</table>`;
};
window.products_toggleListing = async (pid, sid, action) => {
  const r = await api("/products/listing/set", { method: "POST", body: { product_id: pid, shop_id: sid, action } });
  if (!r.ok) alert(r.msg); route();
};
window.products_batchListing = async (sid, action) => {
  if (!confirm(`确认对该店铺全部 SKU 执行一键${action === "ON" ? "上架" : "下架"}？`)) return;
  const r = await api("/products/listing/batch", { method: "POST", body: { shop_id: sid, action } });
  if (r.ok) alert(`已${action === "ON" ? "上架" : "下架"} ${r.n} 个 SKU`); route();
};

/* ---------------- Tab 4：CSV 导入导出 ---------------- */
async function products_tabImpexp() {
  return `
    <div class="grid2">
      <div class="panel"><h3>📤 导出商品资料</h3>
        <p class="muted">导出全部 SKU（含类目、成本/售价、安全库存、规格、所属 SPU），CSV 格式，可直接用 Excel 打开。</p>
        <button class="btn mint" onclick="products_export()">下载 products.csv</button>
      </div>
      <div class="panel"><h3>📥 CSV 导入批量建 SKU</h3>
        <p class="muted">粘贴 CSV 文本提交。必填列：sku,name,category,price；可选列：cost,safety_stock,specs（格式 颜色=白;尺码=M）。
        重复 SKU 会被拒绝，逐行返回校验结果；导入成功的 SKU 自动初始化各仓库存为 0。</p>
        <textarea id="pd-imp" rows="7" placeholder="sku,name,category,price,cost,specs&#10;SKU-N001,新款帆布包 米白,家居,79.9,25,颜色=米白&#10;SKU-N002,新款帆布包 军绿,家居,79.9,25,颜色=军绿"></textarea>
        <div class="row" style="margin-top:8px"><button class="btn mint" onclick="products_import()">提交导入</button>
          <label class="muted"><input type="checkbox" id="pd-imp-upd"> 已存在的 SKU 改为更新资料（价格/成本/安全库存）</label></div>
        <div id="pd-imp-result"></div>
      </div>
    </div>`;
}

window.products_export = () => { window.open("/api/products/export.csv", "_blank"); };
window.products_import = async () => {
  const text = $("#pd-imp").value.trim();
  if (!text) return alert("请粘贴 CSV 内容");
  const r = await api("/products/import", { method: "POST",
    body: { csv: text, update_existing: $("#pd-imp-upd").checked } });
  if (!r.ok) { $("#pd-imp-result").innerHTML = `<div style="color:#C81E2B;margin-top:8px">${esc(r.msg)}</div>`; return; }
  $("#pd-imp-result").innerHTML = `<div class="muted" style="margin-top:8px">导入完成：成功 ${r.ok_n}/${r.total} 行</div>
    <table><tr><th>行号</th><th>SKU</th><th>结果</th></tr>
    ${r.results.map(t => `<tr><td>${t.line}</td><td>${esc(t.sku)}</td>
      <td style="color:${t.ok ? "#027A63" : "#C81E2B"}">${t.ok ? "✓" : "✗"} ${esc(t.msg)}</td></tr>`).join("")}</table>`;
};
