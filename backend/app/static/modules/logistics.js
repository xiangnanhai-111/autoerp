/* 物流管理：包裹列表 / 运费模板 / 承运商对比分析 / 异常件 */
(() => {
  const LG_ST = { IN_TRANSIT: ["在途", "b-SHIPPED"], SIGNED: ["已签收", "b-DELIVERED"], EXCEPTION: ["异常", "b-EXCEPTION"] };
  const lgBadge = (s) => { const [t, c] = LG_ST[s] || [s, "b-NEW"]; return `<span class="badge ${c}">${t}</span>`; };
  const lgMode = { cheapest: "默认最便宜", fastest: "指定时效优先" };

  function lgCards(s) {
    return `<div class="cards">
      <div class="card"><div class="v">${s.in_transit}</div><div class="t">在途包裹</div></div>
      <div class="card"><div class="v mint">${s.signed_today}</div><div class="t">今日签收</div></div>
      <div class="card"><div class="v ${s.exceptions ? "red" : "mint"}">${s.exceptions}</div><div class="t">异常件</div></div>
      <div class="card"><div class="v">¥${Number(s.total_fee).toFixed(2)}</div><div class="t">运费支出 · 单均 ¥${Number(s.avg_fee).toFixed(2)}</div></div>
    </div>`;
  }

  /* ---------------- tab1 包裹列表 ---------------- */
  async function lgTabPkg() {
    const kw = state.lg_kw || "", st = state.lg_status || "", page = state.lg_page || 1;
    const cr = state.lg_carrier || "";
    const [d, tr, bt, cs] = await Promise.all([
      api(`/logistics/shipments?status=${st}&kw=${encodeURIComponent(kw)}&page=${page}&carrier=${cr}`),
      api("/logistics/trend"), api("/logistics/batches"), api("/logistics/carriers")]);
    return `<div class="grid2">
      <div class="panel"><h3>近 ${tr.window_min} 分钟发货曲线</h3>${svgLine(tr.shipped)}</div>
      <div class="panel"><h3>近 ${tr.window_min} 分钟签收曲线</h3>${svgLine(tr.signed)}</div>
    </div>
    <div class="panel">
      <div class="row" style="margin-bottom:10px">
        <input id="lg-kw" placeholder="搜运单号 / 平台单号" value="${esc(kw)}" style="max-width:220px"
          onkeydown="if(event.key==='Enter')logistics_search()">
        <select id="lg-st" onchange="logistics_filter(this.value)">
          <option value="" ${st === "" ? "selected" : ""}>全部状态</option>
          <option value="IN_TRANSIT" ${st === "IN_TRANSIT" ? "selected" : ""}>在途</option>
          <option value="SIGNED" ${st === "SIGNED" ? "selected" : ""}>已签收</option>
          <option value="EXCEPTION" ${st === "EXCEPTION" ? "selected" : ""}>异常</option>
        </select>
        <select onchange="logistics_carrierFilter(this.value)">
          <option value="">全部承运商</option>
          ${cs.rows.map(x => `<option value="${x.id}" ${String(cr) === String(x.id) ? "selected" : ""}>${esc(x.name)}</option>`).join("")}
        </select>
        <button class="btn sm" onclick="logistics_search()">搜索</button>
        <span class="spacer"></span>
        <button class="btn sm ghost" onclick="logistics_export()">⬇ 导出 CSV</button>
        <button class="btn sm ghost" onclick="logistics_runNow()">⚡ 立即调度一轮</button>
        <button class="btn sm ghost" onclick="route()">刷新</button>
      </div>
      <table><tr><th>运单号</th><th>平台单号</th><th>承运商</th><th>区域</th><th>计费重</th><th>运费</th><th>当前节点</th><th>状态</th><th>发货时间</th><th>操作</th></tr>
      ${d.rows.map(s => `<tr>
        <td>${esc(s.waybill)}</td><td class="muted">${esc(s.platform_no || "-")}</td>
        <td>${esc(s.carrier_name || "-")}</td><td>${esc(s.region)}</td>
        <td>${s.bill_weight}kg</td><td>¥${s.fee}<div class="muted">时效 ${s.eta_hours}h</div></td>
        <td><span class="pill">${esc(s.node)}</span>${s.urged ? '<span class="pill" style="color:#B77800">已催单</span>' : ""}</td>
        <td>${lgBadge(s.status)}${s.exception_reason ? `<div class="muted" style="color:#E5484D">${esc(s.exception_reason)}</div>` : ""}</td>
        <td class="muted">${s.created}</td>
        <td><button class="btn sm ghost" onclick="logistics_showTracks(${s.id})">轨迹</button>
          <button class="btn sm ghost" onclick="logistics_showWaybill(${s.id})">面单</button></td></tr>`).join("")}
      </table>
      ${d.rows.length ? "" : '<div class="muted" style="padding:20px">暂无包裹：等待订单发货后，智能选快递任务会自动补记运单。</div>'}
      <div class="pager"><span class="muted">共 ${d.total} 条</span>
        <button class="btn ghost sm" ${page <= 1 ? "disabled" : ""} onclick="logistics_page(${page - 1})">上一页</button>
        <span>${page}</span>
        <button class="btn ghost sm" ${page * d.size >= d.total ? "disabled" : ""} onclick="logistics_page(${page + 1})">下一页</button></div>
    </div>
    <div class="panel">
      <div class="row"><h3 style="margin:0">📑 揽收交接单（按承运商归集未交接包裹，供网点核对）</h3>
        <span class="spacer"></span>
        <button class="btn sm mint" onclick="logistics_genBatches()">＋ 生成交接单</button></div>
      <table><tr><th>交接单号</th><th>承运商</th><th>包裹数</th><th>总计费重</th><th>运费合计</th><th>生成时间</th><th></th></tr>
      ${bt.rows.map(b => `<tr><td>${esc(b.batch_no)}</td><td>${esc(b.carrier_name)}</td>
        <td>${b.n}</td><td class="muted">${b.total_weight}kg</td><td>¥${b.total_fee}</td>
        <td class="muted">${b.created}</td>
        <td><button class="btn sm ghost" onclick="logistics_showBatch(${b.id})">明细</button></td></tr>`).join("")}
      </table>
      ${bt.rows.length ? "" : '<div class="muted" style="padding:14px">尚未生成交接单：有待交接包裹时点上方按钮按承运商归集。</div>'}</div>`;
  }

  /* ---------------- tab2 运费模板 ---------------- */
  async function lgTabFreight() {
    const [f, cfg] = await Promise.all([api("/logistics/freight"), api("/logistics/config")]);
    const byCarrier = {};
    for (const r of f.rows) (byCarrier[r.carrier_id] = byCarrier[r.carrier_id] || { name: r.carrier_name, code: r.code, enabled: r.enabled, rules: {} }).rules[r.region] = r;
    const carrierOpts = Object.values(byCarrier).map(c => ({ code: c.code, name: c.name }));
    return `<div class="grid2">
      <div class="panel"><h3>🧮 运费试算 · 承运商比价</h3>
        <div class="row" style="margin-bottom:10px">
          <input id="lg-qw" type="number" step="0.1" min="0.1" value="1.5" style="max-width:110px"> kg
          <select id="lg-qr">${f.regions.map(r => `<option>${r}</option>`).join("")}</select>
          <button class="btn sm mint" onclick="logistics_quote()">对比报价</button>
        </div>
        <div id="lg-quote-result" class="muted">输入 SKU 重量合计与收货区域，查看各承运商报价（从低到高）。</div>
      </div>
      <div class="panel"><h3>⚙️ 智能选快递策略与异常阈值</h3>
        <div class="row" style="margin-bottom:8px">
          <label><input type="radio" name="lg-mode" value="cheapest" ${cfg.strategy.mode === "cheapest" ? "checked" : ""}> ${lgMode.cheapest}</label>
          <label><input type="radio" name="lg-mode" value="fastest" ${cfg.strategy.mode === "fastest" ? "checked" : ""}> ${lgMode.fastest}</label>
        </div>
        <div class="row" style="margin-bottom:8px">
          <span class="muted">滞留阈值(秒)</span><input id="lg-stall" type="number" value="${cfg.thresholds.stall_sec}" style="max-width:90px">
          <span class="muted">超时未签收(秒)</span><input id="lg-timeout" type="number" value="${cfg.thresholds.timeout_sec}" style="max-width:90px">
        </div>
        <div style="margin-bottom:8px"><b style="font-size:13px">区域指定承运商</b><span class="muted">（指定后该区域强制使用，优先于比价策略）</span>
          <div class="row" style="margin-top:6px;flex-wrap:wrap">
          ${f.regions.map(rg => `<span class="muted">${rg}</span>
            <select id="lg-pref-${rg}" data-lg-pref="${rg}">
              <option value="">不指定</option>
              ${carrierOpts.map(c => `<option value="${c.code}" ${cfg.region_pref[rg] === c.code ? "selected" : ""}>${esc(c.name)}</option>`).join("")}
            </select>`).join("")}
          </div></div>
        <div class="row"><button class="btn sm mint" onclick="logistics_saveConfig()">保存策略与阈值</button></div>
        <p class="muted" style="margin-top:8px">当前策略：<b>${lgMode[cfg.strategy.mode]}</b>。定时任务对每笔已发货订单自动比价选承运商、从号段取电子面单号并补记运费；节点滞留或超时未签收将自动标异常并写入告警。</p>
      </div>
    </div>
    <div class="panel"><h3>📋 运费模板（承运商 × 区域 · 首重/续重计价，改后立即生效）</h3>
      <table><tr><th>承运商</th><th>区域</th><th>首重(kg)</th><th>首重费(元)</th><th>续重单位(kg)</th><th>续重费(元)</th><th></th></tr>
      ${Object.entries(byCarrier).map(([cid, c]) => f.regions.map((rg, i) => {
        const r = c.rules[rg] || { first_weight: 1, first_fee: 8, cont_weight: 1, cont_fee: 3 };
        const p = `lgf-${cid}-${i}`;
        return `<tr>${i === 0 ? `<td rowspan="${f.regions.length}"><b>${esc(c.name)}</b><div class="muted">${esc(c.code)}${c.enabled ? "" : " · 已停用"}</div></td>` : ""}
          <td>${rg}</td>
          <td><input id="${p}-fw" type="number" step="0.1" value="${r.first_weight}" style="max-width:80px"></td>
          <td><input id="${p}-ff" type="number" step="0.1" value="${r.first_fee}" style="max-width:80px"></td>
          <td><input id="${p}-cw" type="number" step="0.1" value="${r.cont_weight}" style="max-width:80px"></td>
          <td><input id="${p}-cf" type="number" step="0.1" value="${r.cont_fee}" style="max-width:80px"></td>
          <td><button class="btn sm" onclick="logistics_saveFreight(${cid},'${rg}','${p}')">保存</button></td></tr>`;
      }).join("")).join("")}
      </table></div>`;
  }

  /* ---------------- tab3 承运商与对比分析 ---------------- */
  async function lgTabCarriers() {
    const [c, a, m, cov, cd, pl, dr, bc, ins] = await Promise.all([
      api("/logistics/carriers"), api("/logistics/analysis"), api("/logistics/matrix"),
      api("/logistics/coverage"), api("/logistics/cost_daily"), api("/logistics/pools"),
      api("/logistics/daily_report"), api("/logistics/bill_checks"), api("/logistics/insights")]);
    const miniBar = (rows) => {
      const mx = Math.max(...rows.map(r => r.n), 1);
      return rows.map(r => `<div class="row" style="margin-bottom:4px">
        <span class="muted" style="width:86px;display:inline-block">${esc(r.label)}</span>
        <span style="display:inline-block;height:8px;border-radius:4px;background:#02C39A;width:${Math.max(2, Math.round(r.n / mx * 120))}px"></span>
        <span>${r.n}</span>${r.fee != null ? `<span class="muted">¥${r.fee}</span>` : ""}</div>`).join("");
    };
    const maxN = Math.max(...a.by_carrier.map(r => r.n), 1);
    const covWarn = cov.ok_all ? "" : `<div class="summary" style="margin-bottom:12px">⚠️ 模板缺口：
      ${cov.rows.map(r => `<b>${esc(r.name)}</b> 缺 ${r.regions.join("/")}`).join("；")}（缺失区域不参与该区比价）</div>`;
    return `<div class="summary" style="margin-bottom:12px">🚚 ${esc(dr.text)}</div>
    ${covWarn}<div class="panel"><h3>🚚 承运商管理</h3>
      <table><tr><th>编码</th><th>名称</th><th>时效均值(小时)</th><th>模板数</th><th>包裹数</th><th>状态</th><th>操作</th></tr>
      ${c.rows.map(r => `<tr><td>${esc(r.code)}</td>
        <td><input id="lgc-name-${r.id}" value="${esc(r.name)}" style="max-width:140px"></td>
        <td><input id="lgc-eta-${r.id}" type="number" value="${r.avg_hours}" style="max-width:90px"></td>
        <td class="muted">${r.n_rule}</td><td class="muted">${r.n_ship}</td>
        <td>${r.enabled ? '<span class="badge b-DELIVERED">启用中</span>' : '<span class="badge b-CANCELLED">已停用</span>'}</td>
        <td><button class="btn sm" onclick="logistics_saveCarrier(${r.id})">保存</button>
          <button class="btn sm ghost" onclick="logistics_toggleCarrier(${r.id})">${r.enabled ? "停用" : "启用"}</button>
          <button class="btn sm red" onclick="logistics_delCarrier(${r.id})">删除</button></td></tr>`).join("")}
      </table>
      <div class="row" style="margin-top:10px">
        <input id="lgc-new-code" placeholder="编码 如 DBL" style="max-width:110px">
        <input id="lgc-new-name" placeholder="名称 如 德邦快递" style="max-width:150px">
        <input id="lgc-new-eta" type="number" placeholder="时效(小时)" value="48" style="max-width:100px">
        <button class="btn sm mint" onclick="logistics_addCarrier()">＋ 新增承运商</button>
        <span class="muted">新增后请到「运费模板」为其配置各区域计价，否则不参与比价。</span>
      </div></div>
    <div class="grid2">
      <div class="panel"><h3>📊 承运商对比（发货量 / 平均时效 / 达成率 / 异常率 / 运费）</h3>
        <table><tr><th>承运商</th><th>发货量</th><th>标称时效</th><th>实际平均(演示分)</th><th>时效达成</th><th>异常率</th><th>运费合计</th></tr>
        ${a.by_carrier.map(r => `<tr><td>${esc(r.name)}${r.enabled ? "" : '<span class="pill">停用</span>'}</td>
          <td><div class="row"><span style="display:inline-block;height:8px;border-radius:4px;background:#02C39A;width:${Math.round(r.n / maxN * 90)}px"></span> ${r.n}</div></td>
          <td class="muted">${r.avg_hours}h</td>
          <td>${r.avg_min == null ? '<span class="muted">-</span>' : r.avg_min + " 分"}</td>
          <td>${r.ontime_rate == null ? '<span class="muted">-</span>' : `<b style="color:${r.ontime_rate >= 80 ? "#02997A" : "#B77800"}">${r.ontime_rate}%</b>`}</td>
          <td style="color:${r.ex_rate > 15 ? "#E5484D" : "#02997A"}">${r.ex_rate}%</td>
          <td>¥${r.fee}</td></tr>`).join("")}</table></div>
      <div class="panel"><h3>🗺 区域时效热度</h3>
        <table><tr><th>区域</th><th>包裹</th><th>已签收</th><th>异常</th><th>平均签收时长(演示分)</th><th>运费</th></tr>
        ${a.by_region.map(r => `<tr><td>${esc(r.region)}</td><td>${r.n}</td><td class="muted">${r.signed}</td>
          <td style="color:${r.ex ? "#E5484D" : "#02997A"}">${r.ex}</td>
          <td>${r.avg_min == null ? '<span class="muted">-</span>' : `<b style="color:${r.avg_min > 3 ? "#B77800" : "#02997A"}">${r.avg_min} 分</b>`}</td>
          <td class="muted">¥${r.fee}</td></tr>`).join("")}</table>
        <p class="muted" style="margin-top:8px">运费总支出 <b>¥${a.summary.total_fee}</b> · 单均运费 <b>¥${a.summary.avg_fee}</b> · 占已发货 GMV <b>${a.summary.fee_ratio}%</b>（计入成本分析）</p></div>
    </div>
    <div class="grid2">
      <div class="panel"><h3>🧭 承运商 × 区域发货矩阵</h3>
        <table><tr><th>承运商</th>${m.regions.map(r => `<th>${r}</th>`).join("")}</tr>
        ${m.carriers.map(cr => `<tr><td>${esc(cr.name)}${cr.enabled ? "" : '<span class="pill">停用</span>'}</td>
          ${m.regions.map(rg => {
            const cell = m.cells[cr.id + ":" + rg];
            return `<td>${cell ? `<b>${cell.n}</b> 单<div class="muted">¥${cell.fee}</div>` : '<span class="muted">-</span>'}</td>`;
          }).join("")}</tr>`).join("")}</table></div>
      <div class="panel"><h3>📅 每日运费支出（近 7 天）</h3>
        <table><tr><th>日期</th><th>发货单量</th><th>运费支出</th><th>单均运费</th></tr>
        ${cd.rows.map(r => `<tr><td>${esc(r.day)}</td><td>${r.n}</td><td>¥${r.fee}</td><td class="muted">¥${r.avg_fee}</td></tr>`).join("")}</table>
        ${cd.rows.length ? "" : '<div class="muted" style="padding:14px">暂无发货记录</div>'}
        <p class="muted" style="margin-top:8px">已发起理赔 <b>${a.summary.claims_n}</b> 笔 · 已赔付 <b>¥${a.summary.claims_total}</b> · 理赔冲抵后净运费成本 <b>¥${a.summary.net_fee}</b></p></div>
    </div>
    <div class="grid2">
      <div class="panel"><h3>⚖️ 包裹重量分布（计费重 · 桶内运费）</h3>${miniBar(ins.weight_dist)}
        <p class="muted" style="margin-top:6px">共 ${ins.total} 个包裹</p></div>
      <div class="panel"><h3>🧭 在途节点分布 / 异常原因分布</h3>
        ${miniBar(ins.node_dist)}
        <div style="border-top:1px solid #E1E9F8;margin:8px 0"></div>
        ${miniBar(ins.ex_reasons)}</div>
    </div>
    <div class="panel"><h3>🎫 电子面单号段（智能选快递自动顺序取号，低水位/耗尽自动告警）</h3>
      <table><tr><th>承运商</th><th>号段</th><th>总量</th><th>剩余</th><th>使用进度</th></tr>
      ${pl.rows.map(p => `<tr><td>${esc(p.carrier_name)}（${esc(p.code)}）</td>
        <td class="muted">${esc(p.prefix)}${p.start_no} ~ ${esc(p.prefix)}${p.end_no}</td>
        <td>${p.total}</td>
        <td><b style="color:${p.remaining < 100 ? "#E5484D" : "#02997A"}">${p.remaining}</b></td>
        <td><div class="row"><span style="display:inline-block;height:8px;border-radius:4px;background:${p.used_pct > 90 ? "#E5484D" : "#02C39A"};width:${Math.max(2, Math.round(p.used_pct))}px;max-width:100px"></span> ${p.used_pct}%</div></td></tr>`).join("")}
      </table>
      <div class="row" style="margin-top:10px">
        <select id="lg-pool-carrier">${c.rows.map(r => `<option value="${r.id}">${esc(r.name)}</option>`).join("")}</select>
        <input id="lg-pool-prefix" placeholder="前缀(默认编码)" style="max-width:120px">
        <input id="lg-pool-start" type="number" placeholder="起始单号" style="max-width:140px">
        <input id="lg-pool-count" type="number" placeholder="数量" value="100000" style="max-width:100px">
        <button class="btn sm mint" onclick="logistics_addPool()">＋ 补充号段</button>
      </div></div>
    <div class="panel"><h3>🧾 运费对账（承运商账单 vs 模板应收，差异自动告警）</h3>
      <div class="row" style="margin-bottom:8px">
        <span class="pill">已核对 ${bc.summary.n} 票</span>
        <span class="pill" style="color:#02997A">匹配率 ${bc.summary.match_rate}%</span>
        <span class="pill" style="color:${bc.summary.diff_n ? "#E5484D" : "#02997A"}">差异 ${bc.summary.diff_n} 票 / ¥${bc.summary.diff_amount}</span>
      </div>
      <table><tr><th>运单号</th><th>承运商</th><th>账单金额</th><th>模板应收</th><th>差异</th><th>结果</th><th>核对时间</th></tr>
      ${bc.rows.map(r => `<tr><td>${esc(r.waybill)}</td><td>${esc(r.carrier_name || "-")}</td>
        <td>¥${r.billed}</td><td class="muted">¥${r.expected}</td>
        <td style="color:${r.diff ? "#E5484D" : "#02997A"}">${r.diff > 0 ? "+" : ""}${r.diff}</td>
        <td><span class="badge ${r.status === "MATCH" ? "b-MATCHED" : "b-DIFF"}">${r.status === "MATCH" ? "已匹配" : "差异"}</span></td>
        <td class="muted">${r.created}</td></tr>`).join("")}</table>
      ${bc.rows.length ? "" : '<div class="muted" style="padding:14px">暂无核对记录：包裹签收后运费对账任务会自动逐票核对。</div>'}</div>`;
  }

  /* ---------------- tab4 异常件 ---------------- */
  async function lgTabEx() {
    const [d, cl] = await Promise.all([
      api("/logistics/shipments?status=EXCEPTION&page=" + (state.lg_page || 1)),
      api("/logistics/claims")]);
    const CL_ST = { PENDING: ["待处理", "b-PENDING"], APPROVED: ["已赔付", "b-DELIVERED"], REJECTED: ["已驳回", "b-CANCELLED"] };
    return `<div class="panel">
      <div class="row"><h3 style="margin:0">⚠️ 异常包裹（滞留 / 超时未签收，已同步写入经营告警）</h3>
        <span class="spacer"></span>
        <button class="btn sm mint" onclick="logistics_urgeAll()">📣 一键批量催单</button></div>
      <table><tr><th>运单号</th><th>平台单号</th><th>承运商</th><th>当前节点</th><th>异常原因</th><th>发货时间</th><th>处理</th></tr>
      ${d.rows.map(s => `<tr><td>${esc(s.waybill)}</td><td class="muted">${esc(s.platform_no || "-")}</td>
        <td>${esc(s.carrier_name || "-")}</td><td><span class="pill">${esc(s.node)}</span></td>
        <td style="color:#E5484D">${esc(s.exception_reason || "")}</td>
        <td class="muted">${s.created}</td>
        <td>${s.urged ? '<span class="badge b-ACKED">已催单</span>' : `<button class="btn sm mint" onclick="logistics_urge(${s.id})">催单处理</button>`}
          <button class="btn sm" onclick="logistics_resume(${s.id})">恢复在途</button>
          <button class="btn sm ghost" onclick="logistics_claim(${s.id})">理赔</button>
          <button class="btn sm ghost" onclick="logistics_showTracks(${s.id})">轨迹</button></td></tr>`).join("")}
      </table>
      ${d.rows.length ? "" : '<div class="muted" style="padding:20px">暂无异常件，物流运行平稳 ✓</div>'}</div>
    <div class="panel"><h3>💼 理赔单（赔付金额冲抵运费成本）</h3>
      <table><tr><th>理赔单</th><th>运单号</th><th>承运商</th><th>订单</th><th>理赔金额</th><th>原因</th><th>状态</th><th>发起/处理时间</th><th>操作</th></tr>
      ${cl.rows.map(r => {
        const [t, cls] = CL_ST[r.status] || [r.status, "b-NEW"];
        return `<tr><td>CL-${r.id}</td><td>${esc(r.waybill)}</td><td>${esc(r.carrier_name || "-")}</td>
          <td class="muted">${esc(r.platform_no || "-")}</td><td><b>¥${r.amount}</b></td>
          <td class="muted">${esc(r.reason)}</td><td><span class="badge ${cls}">${t}</span></td>
          <td class="muted">${r.created}<br>${r.resolved}</td>
          <td>${r.status === "PENDING" ? `<button class="btn sm mint" onclick="logistics_claimAct(${r.id},'approve')">赔付</button>
            <button class="btn sm red" onclick="logistics_claimAct(${r.id},'reject')">驳回</button>` : ""}</td></tr>`;
      }).join("")}</table>
      ${cl.rows.length ? "" : '<div class="muted" style="padding:14px">暂无理赔单：可在上方异常包裹点「理赔」发起。</div>'}</div>`;
  }

  /* ---------------- 页面注册 ---------------- */
  registerPage("logistics", "物流管理", "🚚", async () => {
    const tab = state.tab || "pkg";
    const s = await api("/logistics/stats");
    const tabs = [["pkg", "📦 包裹列表"], ["freight", "💴 运费模板"], ["carriers", "🚚 承运商对比"], ["ex", "⚠️ 异常件"]];
    const body = await ({ pkg: lgTabPkg, freight: lgTabFreight, carriers: lgTabCarriers, ex: lgTabEx }[tab] || lgTabPkg)();
    return `<div class="topbar"><div><h1>物流管理</h1><div class="sub">智能选快递 · 运费比价 · 轨迹跟踪 · 异常监控（定时任务自动运行）</div></div></div>
      ${lgCards(s)}
      <div class="tabs">${tabs.map(([k, v]) => `<button class="${tab === k ? "on" : ""}" onclick="logistics_tab('${k}')">${v}</button>`).join("")}</div>
      ${body}`;
  }, { order: 18, noRefresh: true });

  /* ---------------- 动作 ---------------- */
  window.logistics_tab = (t) => { state.tab = t; state.lg_page = 1; route(); };
  window.logistics_page = (p) => { state.lg_page = p; route(); };
  window.logistics_filter = (v) => { state.lg_status = v; state.lg_page = 1; route(); };
  window.logistics_carrierFilter = (v) => { state.lg_carrier = v; state.lg_page = 1; route(); };
  window.logistics_search = () => { state.lg_kw = $("#lg-kw").value.trim(); state.lg_page = 1; route(); };
  window.logistics_runNow = async () => {
    const r = await api("/logistics/run", { method: "POST" });
    alert(`已执行一轮：补记运单 ${r.assigned} / 轨迹推进 ${r.advanced} / 新异常 ${r.exceptions} / 运费核对 ${r.reconciled}`);
    route();
  };
  window.logistics_genBatches = async () => {
    const r = await api("/logistics/batches/generate", { method: "POST" });
    alert(r.n ? `已生成 ${r.n} 份交接单：\n${r.batch_nos.join("\n")}` : "暂无待交接包裹");
    route();
  };
  window.logistics_showBatch = async (id) => {
    const d = await api(`/logistics/batches/${id}`);
    if (!d.ok) { alert(d.msg || "加载失败"); return; }
    const old = document.getElementById("lg-modal");
    if (old) old.remove();
    const div = document.createElement("div");
    div.id = "lg-modal";
    div.style.cssText = "position:fixed;inset:0;background:rgba(30,39,97,.45);z-index:99;display:flex;align-items:center;justify-content:center";
    div.innerHTML = `<div class="panel" style="width:640px;max-height:80vh;overflow:auto;margin:0" onclick="event.stopPropagation()">
      <div class="row"><h3 style="margin:0">📑 ${esc(d.batch.batch_no)} · ${esc(d.batch.carrier_name)}</h3>
        <span class="spacer"></span><button class="btn sm ghost" onclick="logistics_closeModal()">✕ 关闭</button></div>
      <div class="muted" style="margin:6px 0 10px">共 ${d.batch.n} 件 · 总计费重 ${d.batch.total_weight}kg · 运费合计 ¥${d.batch.total_fee} · ${d.batch.created}</div>
      <table><tr><th>运单号</th><th>订单</th><th>收件人</th><th>区域</th><th>计费重</th><th>运费</th><th>状态</th></tr>
      ${d.items.map(i => `<tr><td>${esc(i.waybill)}</td><td class="muted">${esc(i.platform_no || "-")}</td>
        <td>${esc(i.receiver || "-")}</td><td>${esc(i.region)}</td><td>${i.bill_weight}kg</td>
        <td>¥${i.fee}</td><td>${lgBadge(i.status)}</td></tr>`).join("")}</table></div>`;
    div.onclick = () => window.logistics_closeModal();
    document.body.appendChild(div);
  };
  window.logistics_urge = async (id) => {
    const r = await api(`/logistics/shipments/${id}/urge`, { method: "POST" });
    if (!r.ok) alert(r.msg || "操作失败");
    route();
  };
  window.logistics_urgeAll = async () => {
    const r = await api("/logistics/exceptions/urge_all", { method: "POST" });
    alert(`已批量催单 ${r.n} 个异常包裹`);
    route();
  };
  window.logistics_resume = async (id) => {
    if (!confirm("确认异常已处理完成，恢复该包裹在途状态？")) return;
    const r = await api(`/logistics/shipments/${id}/resume`, { method: "POST" });
    if (!r.ok) alert(r.msg || "操作失败");
    route();
  };
  window.logistics_export = async () => {
    const kw = state.lg_kw || "", st = state.lg_status || "";
    const r = await api(`/logistics/export?status=${st}&kw=${encodeURIComponent(kw)}`);
    if (!r.ok) { alert("导出失败"); return; }
    const blob = new Blob(["﻿" + r.csv], { type: "text/csv;charset=utf-8" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = r.filename;
    a.click();
    URL.revokeObjectURL(a.href);
  };
  window.logistics_showWaybill = async (id) => {
    const d = await api(`/logistics/waybill/${id}`);
    if (!d.ok) { alert(d.msg || "加载失败"); return; }
    const old = document.getElementById("lg-modal");
    if (old) old.remove();
    const div = document.createElement("div");
    div.id = "lg-modal";
    div.style.cssText = "position:fixed;inset:0;background:rgba(30,39,97,.45);z-index:99;display:flex;align-items:center;justify-content:center";
    div.innerHTML = `<div class="panel" style="width:420px;margin:0" onclick="event.stopPropagation()">
      <div class="row"><h3 style="margin:0">🖨 电子面单 ${esc(d.waybill)}</h3><span class="spacer"></span>
        <button class="btn sm ghost" onclick="logistics_closeModal()">✕ 关闭</button></div>
      <div style="margin-top:10px" id="lg-waybill-body">${d.html}</div>
      <div class="row" style="margin-top:10px"><span class="spacer"></span>
        <button class="btn sm" onclick="logistics_printWaybill()">打印面单</button></div></div>`;
    div.onclick = () => window.logistics_closeModal();
    document.body.appendChild(div);
  };
  window.logistics_printWaybill = () => {
    const body = document.getElementById("lg-waybill-body");
    if (!body) return;
    const w = window.open("", "_blank", "width=460,height=640");
    w.document.write(`<html><head><title>电子面单</title></head><body>${body.innerHTML}</body></html>`);
    w.document.close();
    w.print();
  };

  window.logistics_quote = async () => {
    const weight = parseFloat($("#lg-qw").value) || 1;
    const region = $("#lg-qr").value;
    const r = await api("/logistics/quote", { method: "POST", body: { weight, region } });
    if (!r.ok) { $("#lg-quote-result").innerHTML = `<span style="color:#E5484D">${esc(r.msg)}</span>`; return; }
    $("#lg-quote-result").innerHTML = r.rows.length
      ? `<div class="muted" style="margin-bottom:6px">计费重 ${r.bill_weight}kg · ${esc(r.region)}</div>
        <table><tr><th>承运商</th><th>首重</th><th>续重</th><th>时效</th><th>运费</th></tr>
        ${r.rows.map((a, i) => `<tr><td>${esc(a.name)}${i === 0 ? ' <span class="pill" style="color:#02997A">最便宜</span>' : ""}</td>
          <td class="muted">${esc(a.first)}</td><td class="muted">${esc(a.cont)}</td>
          <td class="muted">${a.avg_hours}h</td><td><b style="color:${i === 0 ? "#02997A" : "inherit"}">¥${a.fee}</b></td></tr>`).join("")}</table>`
      : '<span class="muted">该区域暂无可用承运商模板</span>';
  };

  window.logistics_saveConfig = async () => {
    const mode = document.querySelector('input[name="lg-mode"]:checked')?.value || "cheapest";
    const region_pref = {};
    document.querySelectorAll("[data-lg-pref]").forEach(el => {
      if (el.value) region_pref[el.dataset.lgPref] = el.value;
    });
    const r = await api("/logistics/config", { method: "POST",
      body: { mode, stall_sec: +$("#lg-stall").value, timeout_sec: +$("#lg-timeout").value, region_pref } });
    alert(r.ok ? "已保存，定时任务立即按新策略执行" : "保存失败：" + (r.msg || ""));
    if (r.ok) route();
  };

  window.logistics_saveFreight = async (cid, region, p) => {
    const r = await api("/logistics/freight/save", { method: "POST", body: {
      carrier_id: cid, region,
      first_weight: +$(`#${p}-fw`).value, first_fee: +$(`#${p}-ff`).value,
      cont_weight: +$(`#${p}-cw`).value, cont_fee: +$(`#${p}-cf`).value } });
    if (!r.ok) alert("保存失败：" + (r.msg || ""));
    else route();
  };

  window.logistics_addCarrier = async () => {
    const r = await api("/logistics/carriers", { method: "POST", body: {
      code: $("#lgc-new-code").value, name: $("#lgc-new-name").value, avg_hours: +$("#lgc-new-eta").value } });
    if (!r.ok) alert(r.msg || "新增失败");
    route();
  };
  window.logistics_saveCarrier = async (id) => {
    const r = await api(`/logistics/carriers/${id}`, { method: "POST", body: {
      name: $(`#lgc-name-${id}`).value, avg_hours: +$(`#lgc-eta-${id}`).value } });
    if (!r.ok) alert(r.msg || "保存失败");
    route();
  };
  window.logistics_toggleCarrier = async (id) => { await api(`/logistics/carriers/${id}/toggle`, { method: "POST" }); route(); };
  window.logistics_addPool = async () => {
    const r = await api("/logistics/pools", { method: "POST", body: {
      carrier_id: +$("#lg-pool-carrier").value, prefix: $("#lg-pool-prefix").value,
      start_no: +$("#lg-pool-start").value, count: +$("#lg-pool-count").value } });
    if (!r.ok) alert(r.msg || "补充号段失败");
    route();
  };
  window.logistics_claim = async (sid) => {
    const amount = prompt("理赔金额（元，不超过货值+运费）", "50");
    if (!amount) return;
    const reason = prompt("理赔原因", "包裹滞留超时，客户投诉") || "包裹异常理赔";
    const r = await api("/logistics/claims", { method: "POST", body: { shipment_id: sid, amount: +amount, reason } });
    if (!r.ok) alert(r.msg || "发起理赔失败");
    route();
  };
  window.logistics_claimAct = async (id, act) => {
    const r = await api(`/logistics/claims/${id}/${act}`, { method: "POST" });
    if (!r.ok) alert(r.msg || "操作失败");
    route();
  };
  window.logistics_delCarrier = async (id) => {
    if (!confirm("确认删除该承运商及其运费模板？")) return;
    const r = await api(`/logistics/carriers/${id}/delete`, { method: "POST" });
    if (!r.ok) alert(r.msg || "删除失败");
    route();
  };

  /* ---------------- 轨迹弹层 ---------------- */
  window.logistics_showTracks = async (id) => {
    const d = await api(`/logistics/shipments/${id}`);
    if (!d.ok) { alert(d.msg || "加载失败"); return; }
    const s = d.shipment;
    const doneIdx = s.node_idx;
    const old = document.getElementById("lg-modal");
    if (old) old.remove();
    const div = document.createElement("div");
    div.id = "lg-modal";
    div.style.cssText = "position:fixed;inset:0;background:rgba(30,39,97,.45);z-index:99;display:flex;align-items:center;justify-content:center";
    div.innerHTML = `<div class="panel" style="width:520px;max-height:80vh;overflow:auto;margin:0" onclick="event.stopPropagation()">
      <div class="row"><h3 style="margin:0">📦 ${esc(s.waybill)} · ${esc(s.carrier_name || "")}</h3>
        <span class="spacer"></span><button class="btn sm ghost" onclick="logistics_closeModal()">✕ 关闭</button></div>
      <div class="muted" style="margin:6px 0 10px">
        订单 ${esc(s.platform_no || "-")} · ${esc(s.receiver || "")} · ${esc(s.region)} · 计费重 ${s.bill_weight}kg · 运费 ¥${s.fee}
        ${lgBadge(s.status)}${s.exception_reason ? ` <span style="color:#E5484D">${esc(s.exception_reason)}</span>` : ""}</div>
      <div class="row" style="margin-bottom:12px">${d.stages.map((st, i) =>
        `<span class="pill" style="${i <= doneIdx ? "background:#E0F7F1;color:#02997A" : ""}">${i <= doneIdx ? "✓ " : ""}${st}</span>${i < d.stages.length - 1 ? '<span class="muted">→</span>' : ""}`).join("")}</div>
      <div class="feed">${d.tracks.slice().reverse().map(t =>
        `<div class="it"><span class="tm">${t.time}</span><span><b>${esc(t.node)}</b> · ${esc(t.info)}</span></div>`).join("")}</div>
    </div>`;
    div.onclick = () => window.logistics_closeModal();
    document.body.appendChild(div);
  };
  window.logistics_closeModal = () => { const m = document.getElementById("lg-modal"); if (m) m.remove(); };
})();
