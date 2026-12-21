/* 报表中心 + 数据大屏
 *
 * 本文件包含：
 *  1) 自研纯 SVG 图表库（柱状图 / 横向条形图 / 饼图 / 多序列折线图，零依赖）
 *  2) registerPage("reports")  报表中心：销售 / 库存 / 履约 / 财务 四张报表 + CSV 导出
 *  3) registerPage("bigscreen") 数据大屏：深色投屏布局 + 大数字滚动 + 实时事件流
 * 所有全局符号均以 reports_ / reports- 前缀，避免与核心及其他模块冲突。
 */

/* ================================================================
 * 一、SVG 图表库
 *
 * 七个纯函数，输入数据返回 <svg> 字符串，可直接插入任意页面模板：
 *   reports_chartBar(items, opts)        柱状图；items=[{label,value,color?}]
 *   reports_chartHBar(items, opts)       横向条形图（排行）；opts.fmt 自定义数值格式
 *   reports_chartPie(items, opts)        饼/环图；opts.center 中心大字、donut:false 实心
 *   reports_chartLines(series, labels, opts)
 *                                        多序列折线；series=[{name,data,color?,axis:"y2"?,
 *                                        fill?,dots?,dash?}]，支持双 Y 轴/面积/虚线
 *   reports_chartStack(series, labels, opts)  堆叠柱状（结构随时间变化）
 *   reports_chartGauge(value, opts)      半圆仪表盘；opts.invert 表示「越低越好」
 *   reports_chartSpark(data, opts)       迷你走势，可嵌入表格单元格
 * 公共 opts：w/h 画布尺寸、dark 深色模式（数据大屏用）、maxLabels X 轴标签上限。
 * 所有文本经 esc() 转义；配色取 REPORTS_PALETTE，与系统藏青/薄荷绿风格一致。
 * ================================================================ */

const REPORTS_PALETTE = ["#0B5FA5", "#02C39A", "#F5A623", "#E5484D", "#7B61FF", "#1565C0", "#0FA3B1", "#92580A"];
const REPORTS_GRADE_COLOR = { A: "#02C39A", B: "#F5A623", C: "#44546E" };

/* 数字格式化：金额缩写（万）与千分位 */
function reports_fmtShort(v) {
  if (v == null || isNaN(v)) return "0";
  const n = Number(v);
  if (Math.abs(n) >= 100000000) return (n / 100000000).toFixed(1) + "亿";
  if (Math.abs(n) >= 10000) return (n / 10000).toFixed(1) + "万";
  if (Math.abs(n) >= 1000) return Math.round(n).toLocaleString("en-US");
  return Number.isInteger(n) ? String(n) : n.toFixed(1);
}
function reports_fmtInt(v) {
  return Math.round(Number(v) || 0).toLocaleString("en-US");
}

/* 坐标轴「好看的」最大值：1/2/2.5/5×10^k 向上取整 */
function reports_niceMax(v) {
  if (!v || v <= 0) return 1;
  const p = Math.pow(10, Math.floor(Math.log10(v)));
  const d = v / p;
  const m = d <= 1 ? 1 : d <= 2 ? 2 : d <= 2.5 ? 2.5 : d <= 5 ? 5 : 10;
  return m * p;
}

/* 环比徽标：↑绿 ↓红（invert=true 时相反，如取消率涨了是坏事） */
function reports_mom(v, invert = false) {
  if (v === null || v === undefined) return '<span class="muted">—</span>';
  const up = v >= 0;
  const good = invert ? !up : up;
  const color = good ? "#027A63" : "#E5484D";
  return `<span style="color:${color};font-weight:600">${up ? "↑" : "↓"}${Math.abs(v)}%</span>`;
}

/* ---------- 1. 柱状图（垂直，带 Y 轴刻度线 / X 标签 / 顶部数值） ---------- */
function reports_chartBar(items, o = {}) {
  const w = o.w || 560, h = o.h || 220, padL = 46, padR = 12, padT = 18, padB = 36;
  const dark = !!o.dark;
  const gridC = dark ? "#1D2A4A" : "#EDF1FB", axisC = dark ? "#5A6B99" : "#D7E0F2",
    textC = dark ? "#A9BCD9" : "#44546E", labelC = dark ? "#C6D2F0" : "#33415E";
  if (!items || !items.length) return reports_chartEmpty(w, h, dark);
  const plotW = w - padL - padR, plotH = h - padT - padB;
  const max = reports_niceMax(Math.max(...items.map((i) => i.value || 0)));
  const n = items.length, slot = plotW / n, bw = Math.max(Math.min(slot * 0.62, 46), 4);
  let g = "";
  for (let i = 0; i <= 4; i++) {
    const val = (max * i) / 4, y = padT + plotH - (plotH * i) / 4;
    g += `<line x1="${padL}" y1="${y.toFixed(1)}" x2="${w - padR}" y2="${y.toFixed(1)}" stroke="${i === 0 ? axisC : gridC}" stroke-width="1"/>`;
    g += `<text x="${padL - 6}" y="${(y + 3).toFixed(1)}" font-size="12.5" fill="${textC}" text-anchor="end">${reports_fmtShort(val)}</text>`;
  }
  const showEvery = Math.ceil(n / (o.maxLabels || 12));
  items.forEach((it, i) => {
    const v = it.value || 0, bh = max ? (v / max) * plotH : 0;
    const x = padL + i * slot + (slot - bw) / 2, y = padT + plotH - bh;
    const color = it.color || o.color || "#02C39A";
    g += `<rect x="${x.toFixed(1)}" y="${y.toFixed(1)}" width="${bw.toFixed(1)}" height="${Math.max(bh, 0.5).toFixed(1)}" rx="3" fill="${color}"><title>${esc(it.label)}: ${reports_fmtShort(v)}</title></rect>`;
    if (n <= 16 && v > 0)
      g += `<text x="${(x + bw / 2).toFixed(1)}" y="${(y - 4).toFixed(1)}" font-size="12.5" fill="${labelC}" text-anchor="middle">${reports_fmtShort(v)}</text>`;
    if (i % showEvery === 0) {
      const lbl = String(it.label).length > 9 ? String(it.label).slice(-9) : String(it.label);
      g += `<text x="${(x + bw / 2).toFixed(1)}" y="${h - padB + 14}" font-size="12.5" fill="${textC}" text-anchor="middle">${esc(lbl)}</text>`;
    }
  });
  if (o.title) g += `<text x="${padL}" y="12" font-size="16" fill="${labelC}">${esc(o.title)}</text>`;
  return `<svg viewBox="0 0 ${w} ${h}" style="width:100%">${g}</svg>`;
}

/* ---------- 2. 横向条形图（排行类，自适应高度） ---------- */
function reports_chartHBar(items, o = {}) {
  const w = o.w || 560, rowH = o.rowH || 28, padT = 8, padB = 8;
  const labelW = o.labelW || 118, valueW = 64;
  const dark = !!o.dark;
  const textC = dark ? "#AEBBDD" : "#5A6478", subC = dark ? "#7F8DB3" : "#44546E",
    trackC = dark ? "#16223F" : "#F2F6FE";
  if (!items || !items.length) return reports_chartEmpty(w, 90, dark);
  const h = items.length * rowH + padT + padB;
  const barW = w - labelW - valueW - 16;
  const max = Math.max(...items.map((i) => Math.abs(i.value || 0)), 1e-9);
  let g = "";
  items.forEach((it, i) => {
    const y = padT + i * rowH, v = it.value || 0;
    const bw = Math.max((Math.abs(v) / max) * barW, v ? 2 : 0);
    const color = it.color || (v < 0 ? "#E5484D" : o.color || REPORTS_PALETTE[i % REPORTS_PALETTE.length]);
    const lbl = String(it.label).length > 10 ? String(it.label).slice(0, 10) + "…" : String(it.label);
    g += `<text x="${labelW - 6}" y="${y + rowH / 2 + 3}" font-size="13.5" fill="${textC}" text-anchor="end">${esc(lbl)}</text>`;
    g += `<rect x="${labelW}" y="${y + 6}" width="${barW}" height="${rowH - 12}" rx="4" fill="${trackC}"/>`;
    g += `<rect x="${labelW}" y="${y + 6}" width="${bw.toFixed(1)}" height="${rowH - 12}" rx="4" fill="${color}"><title>${esc(it.label)}: ${reports_fmtShort(v)}</title></rect>`;
    g += `<text x="${labelW + barW + 8}" y="${y + rowH / 2 + 3}" font-size="16" fill="${subC}">${(o.fmt || reports_fmtShort)(v)}</text>`;
  });
  return `<svg viewBox="0 0 ${w} ${h}" style="width:100%">${g}</svg>`;
}

/* ---------- 3. 饼图 / 环形图（含图例与占比标注） ---------- */
function reports_chartPie(items, o = {}) {
  const size = o.size || 180, r = size / 2 - 6, cx = size / 2, cy = size / 2;
  const legendW = o.legendW || 190, w = size + legendW, dark = !!o.dark;
  const textC = dark ? "#AEBBDD" : "#5A6478", subC = dark ? "#7F8DB3" : "#44546E";
  const data = (items || []).filter((i) => (i.value || 0) > 0);
  const total = data.reduce((s, i) => s + i.value, 0);
  if (!total) return reports_chartEmpty(w, size, dark);
  let g = "", ang = -90;
  data.forEach((it, i) => {
    const frac = it.value / total, sweep = frac * 360;
    const color = it.color || REPORTS_PALETTE[i % REPORTS_PALETTE.length];
    if (frac > 0.9999) {
      g += `<circle cx="${cx}" cy="${cy}" r="${r}" fill="${color}"/>`;
    } else {
      const a0 = (ang * Math.PI) / 180, a1 = ((ang + sweep) * Math.PI) / 180;
      const x0 = cx + r * Math.cos(a0), y0 = cy + r * Math.sin(a0);
      const x1 = cx + r * Math.cos(a1), y1 = cy + r * Math.sin(a1);
      g += `<path d="M${cx} ${cy} L${x0.toFixed(2)} ${y0.toFixed(2)} A${r} ${r} 0 ${sweep > 180 ? 1 : 0} 1 ${x1.toFixed(2)} ${y1.toFixed(2)} Z" fill="${color}" stroke="${dark ? "#0B1026" : "#fff"}" stroke-width="1.5"><title>${esc(it.label)}: ${reports_fmtShort(it.value)} (${(frac * 100).toFixed(1)}%)</title></path>`;
    }
    if (frac > 0.06) { // 大扇区内嵌占比
      const mid = ((ang + sweep / 2) * Math.PI) / 180, lr = r * 0.62;
      g += `<text x="${(cx + lr * Math.cos(mid)).toFixed(1)}" y="${(cy + lr * Math.sin(mid)).toFixed(1)}" font-size="13" fill="#fff" text-anchor="middle" font-weight="600">${(frac * 100).toFixed(0)}%</text>`;
    }
    ang += sweep;
  });
  if (o.donut !== false)
    g += `<circle cx="${cx}" cy="${cy}" r="${r * 0.45}" fill="${dark ? "#0F1733" : "#fff"}"/>` +
      (o.center ? `<text x="${cx}" y="${cy - 2}" font-size="16" font-weight="700" fill="${dark ? "#E6ECFF" : "#0B5FA5"}" text-anchor="middle">${esc(o.center)}</text>
       <text x="${cx}" y="${cy + 12}" font-size="12" fill="${subC}" text-anchor="middle">${esc(o.centerSub || "")}</text>` : "");
  const lh = Math.min(20, (size - 16) / data.length);
  data.forEach((it, i) => {
    const y = cy - ((data.length - 1) * lh) / 2 + i * lh;
    const color = it.color || REPORTS_PALETTE[i % REPORTS_PALETTE.length];
    const lbl = String(it.label).length > 8 ? String(it.label).slice(0, 8) + "…" : String(it.label);
    g += `<rect x="${size + 6}" y="${y - 5}" width="10" height="10" rx="2" fill="${color}"/>`;
    g += `<text x="${size + 22}" y="${y + 4}" font-size="13.5" fill="${textC}">${esc(lbl)}</text>`;
    g += `<text x="${w - 4}" y="${y + 4}" font-size="16" fill="${subC}" text-anchor="end">${((it.value / total) * 100).toFixed(1)}%</text>`;
  });
  return `<svg viewBox="0 0 ${w} ${size}" style="width:100%;max-width:${w}px">${g}</svg>`;
}

/* ---------- 4. 多序列折线图（双 Y 轴 / 图例 / 网格 / 面积填充） ---------- */
function reports_chartLines(series, labels, o = {}) {
  const w = o.w || 620, h = o.h || 230, padT = 20, padB = 30, padL = 46;
  const hasY2 = (series || []).some((s) => s.axis === "y2");
  const padR = hasY2 ? 50 : 14;
  const dark = !!o.dark;
  const gridC = dark ? "#1D2A4A" : "#EDF1FB", axisC = dark ? "#5A6B99" : "#D7E0F2",
    textC = dark ? "#A9BCD9" : "#44546E", labelC = dark ? "#C6D2F0" : "#33415E";
  const valid = (series || []).filter((s) => s.data && s.data.length);
  if (!valid.length) return reports_chartEmpty(w, h, dark);
  const plotW = w - padL - padR, plotH = h - padT - padB;
  const n = Math.max(...valid.map((s) => s.data.length));
  const maxOf = (axis) => reports_niceMax(Math.max(...valid.filter((s) => (s.axis === "y2") === (axis === "y2")).flatMap((s) => s.data), 0));
  const y1max = maxOf("y1"), y2max = hasY2 ? maxOf("y2") : 1;
  const X = (i) => padL + (n > 1 ? (i * plotW) / (n - 1) : plotW / 2);
  const Y = (v, axis) => padT + plotH - (v / (axis === "y2" ? y2max : y1max)) * plotH;
  let g = "";
  for (let i = 0; i <= 4; i++) {
    const y = padT + plotH - (plotH * i) / 4;
    g += `<line x1="${padL}" y1="${y.toFixed(1)}" x2="${w - padR}" y2="${y.toFixed(1)}" stroke="${i === 0 ? axisC : gridC}"/>`;
    g += `<text x="${padL - 6}" y="${(y + 3).toFixed(1)}" font-size="12.5" fill="${textC}" text-anchor="end">${reports_fmtShort((y1max * i) / 4)}</text>`;
    if (hasY2)
      g += `<text x="${w - padR + 6}" y="${(y + 3).toFixed(1)}" font-size="12.5" fill="${textC}">${reports_fmtShort((y2max * i) / 4)}</text>`;
  }
  if (labels && labels.length) {
    const every = Math.ceil(labels.length / (o.maxLabels || 8));
    labels.forEach((lb, i) => {
      if (i % every === 0)
        g += `<text x="${X(i).toFixed(1)}" y="${h - padB + 14}" font-size="12.5" fill="${textC}" text-anchor="middle">${esc(String(lb))}</text>`;
    });
  }
  valid.forEach((s, si) => {
    const color = s.color || REPORTS_PALETTE[si % REPORTS_PALETTE.length];
    const pts = s.data.map((v, i) => `${X(i).toFixed(1)},${Y(v || 0, s.axis).toFixed(1)}`).join(" ");
    if (s.fill)
      g += `<polygon points="${X(0).toFixed(1)},${(padT + plotH).toFixed(1)} ${pts} ${X(s.data.length - 1).toFixed(1)},${(padT + plotH).toFixed(1)}" fill="${color}" opacity="0.12"/>`;
    g += `<polyline points="${pts}" fill="none" stroke="${color}" stroke-width="2.2" stroke-linejoin="round" ${s.dash ? 'stroke-dasharray="5 4"' : ""}/>`;
    if (s.dots && s.data.length <= 40)
      s.data.forEach((v, i) => { g += `<circle cx="${X(i).toFixed(1)}" cy="${Y(v || 0, s.axis).toFixed(1)}" r="2.2" fill="${color}"/>`; });
    const lx = padL + 8 + si * 110;
    g += `<line x1="${lx}" y1="10" x2="${lx + 16}" y2="10" stroke="${color}" stroke-width="2.5"/>`;
    g += `<text x="${lx + 21}" y="13" font-size="13" fill="${labelC}">${esc(s.name || "")}${s.axis === "y2" ? "(右轴)" : ""}</text>`;
  });
  return `<svg viewBox="0 0 ${w} ${h}" style="width:100%">${g}</svg>`;
}

/* ---------- 5. 堆叠柱状图（时段 × 序列，展示结构占比随时间变化） ---------- */
function reports_chartStack(series, labels, o = {}) {
  const w = o.w || 620, h = o.h || 230, padT = 22, padB = 30, padL = 46, padR = 14;
  const dark = !!o.dark;
  const gridC = dark ? "#1D2A4A" : "#EDF1FB", axisC = dark ? "#5A6B99" : "#D7E0F2",
    textC = dark ? "#A9BCD9" : "#44546E", labelC = dark ? "#C6D2F0" : "#33415E";
  const valid = (series || []).filter((s) => s.data && s.data.length);
  if (!valid.length || !labels || !labels.length) return reports_chartEmpty(w, h, dark);
  const n = labels.length;
  const totals = labels.map((_, i) => valid.reduce((s, sr) => s + (sr.data[i] || 0), 0));
  const max = reports_niceMax(Math.max(...totals));
  const plotW = w - padL - padR, plotH = h - padT - padB;
  const slot = plotW / n, bw = Math.max(Math.min(slot * 0.6, 44), 4);
  let g = "";
  for (let i = 0; i <= 4; i++) {
    const y = padT + plotH - (plotH * i) / 4;
    g += `<line x1="${padL}" y1="${y.toFixed(1)}" x2="${w - padR}" y2="${y.toFixed(1)}" stroke="${i === 0 ? axisC : gridC}"/>`;
    g += `<text x="${padL - 6}" y="${(y + 3).toFixed(1)}" font-size="12.5" fill="${textC}" text-anchor="end">${reports_fmtShort((max * i) / 4)}</text>`;
  }
  const showEvery = Math.ceil(n / (o.maxLabels || 10));
  labels.forEach((lb, i) => {
    const x = padL + i * slot + (slot - bw) / 2;
    let yTop = padT + plotH;
    valid.forEach((sr, si) => {
      const v = sr.data[i] || 0;
      if (v <= 0) return;
      const bh = (v / max) * plotH;
      yTop -= bh;
      const color = sr.color || REPORTS_PALETTE[si % REPORTS_PALETTE.length];
      g += `<rect x="${x.toFixed(1)}" y="${yTop.toFixed(1)}" width="${bw.toFixed(1)}" height="${bh.toFixed(1)}" fill="${color}"><title>${esc(String(lb))} · ${esc(sr.name)}: ${reports_fmtShort(v)}</title></rect>`;
    });
    if (totals[i] > 0 && n <= 14)
      g += `<text x="${(x + bw / 2).toFixed(1)}" y="${(yTop - 4).toFixed(1)}" font-size="12" fill="${labelC}" text-anchor="middle">${reports_fmtShort(totals[i])}</text>`;
    if (i % showEvery === 0) {
      const s = String(lb).length > 9 ? String(lb).slice(-9) : String(lb);
      g += `<text x="${(x + bw / 2).toFixed(1)}" y="${h - padB + 14}" font-size="12.5" fill="${textC}" text-anchor="middle">${esc(s)}</text>`;
    }
  });
  valid.forEach((sr, si) => {
    const color = sr.color || REPORTS_PALETTE[si % REPORTS_PALETTE.length];
    const lx = padL + 4 + si * 104;
    g += `<rect x="${lx}" y="4" width="9" height="9" rx="2" fill="${color}"/>`;
    g += `<text x="${lx + 13}" y="12" font-size="12.5" fill="${labelC}">${esc(String(sr.name).slice(0, 7))}</text>`;
  });
  return `<svg viewBox="0 0 ${w} ${h}" style="width:100%">${g}</svg>`;
}

/* ---------- 6. 半圆仪表盘（比率类指标：自动化率 / 毛利率 / 超时占比） ---------- */
function reports_chartGauge(value, o = {}) {
  const w = o.w || 200, h = o.h || 120, cx = w / 2, cy = h - 16, r = Math.min(w / 2 - 14, h - 32);
  const dark = !!o.dark;
  const trackC = dark ? "#1D2A4A" : "#EDF1FB", textC = dark ? "#E6ECFF" : "#0B5FA5",
    subC = dark ? "#7F8DB3" : "#44546E";
  const min = o.min ?? 0, max = o.max ?? 100;
  const v = Math.max(min, Math.min(max, Number(value) || 0));
  const frac = (v - min) / (max - min || 1);
  const color = o.color || (o.invert ? (frac > 0.5 ? "#E5484D" : frac > 0.2 ? "#F5A623" : "#02C39A")
    : (frac >= 0.8 ? "#02C39A" : frac >= 0.5 ? "#F5A623" : "#E5484D"));
  const arc = (f) => {
    const a = Math.PI * (1 - f);
    return { x: cx + r * Math.cos(a), y: cy - r * Math.sin(a) };
  };
  const end = arc(frac);
  let g = `<path d="M${cx - r} ${cy} A${r} ${r} 0 0 1 ${cx + r} ${cy}" fill="none" stroke="${trackC}" stroke-width="12" stroke-linecap="round"/>`;
  if (frac > 0.005)
    g += `<path d="M${cx - r} ${cy} A${r} ${r} 0 ${frac > 0.5 ? 1 : 0} 1 ${end.x.toFixed(1)} ${end.y.toFixed(1)}" fill="none" stroke="${color}" stroke-width="12" stroke-linecap="round"/>`;
  g += `<text x="${cx}" y="${cy - 8}" font-size="20" font-weight="800" fill="${textC}" text-anchor="middle">${(Number(value) || 0).toFixed(o.dec ?? 1)}${o.suffix || "%"}</text>`;
  if (o.label) g += `<text x="${cx}" y="${cy + 12}" font-size="16" fill="${subC}" text-anchor="middle">${esc(o.label)}</text>`;
  g += `<text x="${cx - r}" y="${cy + 12}" font-size="12" fill="${subC}" text-anchor="middle">${min}</text>`;
  g += `<text x="${cx + r}" y="${cy + 12}" font-size="12" fill="${subC}" text-anchor="middle">${max}</text>`;
  return `<svg viewBox="0 0 ${w} ${h}" style="width:100%;max-width:${w * 1.6}px">${g}</svg>`;
}

/* ---------- 7. 迷你走势 sparkline（嵌入表格单元格的微型面积线） ---------- */
function reports_chartSpark(data, o = {}) {
  const w = o.w || 90, h = o.h || 24, color = o.color || "#02C39A";
  if (!data || data.length < 2 || !data.some((v) => v > 0))
    return `<span class="muted" style="font-size:16px">—</span>`;
  const max = Math.max(...data, 1e-9);
  const pts = data.map((v, i) => `${((i / (data.length - 1)) * w).toFixed(1)},${(h - 2 - ((v || 0) / max) * (h - 5)).toFixed(1)}`);
  return `<svg viewBox="0 0 ${w} ${h}" style="width:${w}px;height:${h}px;vertical-align:middle">
    <polygon points="0,${h} ${pts.join(" ")} ${w},${h}" fill="${color}" opacity="0.15"/>
    <polyline points="${pts.join(" ")}" fill="none" stroke="${color}" stroke-width="1.5"/>
    <circle cx="${pts[pts.length - 1].split(",")[0]}" cy="${pts[pts.length - 1].split(",")[1]}" r="2" fill="${color}"/></svg>`;
}

function reports_chartEmpty(w, h, dark) {
  return `<svg viewBox="0 0 ${w} ${h}" style="width:100%"><text x="${w / 2}" y="${h / 2}" text-anchor="middle" font-size="15" fill="${dark ? "#4A5A85" : "#44546E"}">暂无数据</text></svg>`;
}

/* ================================================================
 * 二、报表中心页面
 * ================================================================ */

let reports_tab = "sales";
let reports_gran = "hour";

window.reports_setTab = (t) => { reports_tab = t; route(); };
window.reports_setGran = (g) => { reports_gran = g; route(); };
window.reports_refresh = () => route();

function reports_exportBtn(kind, extra = "") {
  return `<a class="btn ghost sm" style="text-decoration:none" href="/api/reports/export/${kind}.csv${extra}" download>⬇ 导出 CSV</a>`;
}

function reports_card(v, t, cls = "", momHtml = "") {
  return `<div class="card"><div class="v ${cls}">${v}</div><div class="t">${t}${momHtml ? ` · 环比 ${momHtml}` : ""}</div></div>`;
}

/* ---------- 销售报表 ---------- */
async function reports_salesView() {
  const d = await api(`/reports/sales?granularity=${reports_gran}`);
  const s = d.summary, cur = s.cur, mom = s.mom;
  const winLabel = reports_gran === "hour" ? "近 1 小时" : "近 1 天";
  const buckets = d.buckets;
  const sparkOf = {};  // 店铺 → 时段序列（供店铺透视表内嵌迷你走势）
  for (const s of d.matrix.series) sparkOf[s.name] = s.data;
  const pivotTable = (title, rows, extraCol, withSpark) => `
    <div class="panel"><h3>${title}</h3>
    <div class="grid2" style="grid-template-columns:1fr 1.2fr;align-items:start">
      <div>${reports_chartHBar(rows.slice(0, 8).map((r, i) => ({ label: r.dim, value: r.gmv, color: REPORTS_PALETTE[i % REPORTS_PALETTE.length] })), { fmt: (v) => "¥" + reports_fmtShort(v) })}</div>
      <table><tr><th>${title.slice(0, 2)}</th><th>订单</th>${extraCol ? "<th>件数</th>" : ""}<th>GMV</th><th>客单价</th><th>取消率</th><th>窗口GMV环比</th>${withSpark ? "<th>走势</th>" : ""}</tr>
      ${rows.map((r) => `<tr><td>${esc(r.dim)}</td><td>${r.n}</td>${extraCol ? `<td class="muted">${r.units}</td>` : ""}
        <td>¥${reports_fmtInt(r.gmv)}</td><td class="muted">¥${r.aov}</td>
        <td style="color:${r.cancel_rate > 5 ? "#E5484D" : "inherit"}">${r.cancel_rate}%</td>
        <td>${reports_mom(r.win_gmv_mom)} <span class="muted">(¥${reports_fmtShort(r.win_gmv)})</span></td>
        ${withSpark ? `<td>${reports_chartSpark(sparkOf[r.dim])}</td>` : ""}</tr>`).join("")}
      </table></div></div>`;
  return `
    <div class="cards">
      ${reports_card(cur.n, `${winLabel}订单数`, "", reports_mom(mom.n))}
      ${reports_card("¥" + reports_fmtInt(cur.gmv), `${winLabel} GMV`, "mint", reports_mom(mom.gmv))}
      ${reports_card("¥" + cur.aov, "客单价", "", reports_mom(mom.aov))}
      ${reports_card(cur.cancel_rate + "%", "取消率", cur.cancel_rate > 5 ? "red" : "", reports_mom(mom.cancel_rate, true))}
    </div>
    <div class="panel"><div class="row"><h3>销售趋势（${reports_gran === "hour" ? "按小时" : "按天"}）</h3><span class="spacer"></span>
      <div class="tabs" style="margin:0">
        <button class="${reports_gran === "hour" ? "on" : ""}" onclick="reports_setGran('hour')">按小时</button>
        <button class="${reports_gran === "day" ? "on" : ""}" onclick="reports_setGran('day')">按天</button>
      </div>${reports_exportBtn("sales", `?granularity=${reports_gran}`)}</div>
      ${reports_chartLines(
        [{ name: "GMV", color: "#02C39A", data: buckets.map((b) => b.gmv), fill: true, dots: true },
         { name: "订单数", color: "#0B5FA5", data: buckets.map((b) => b.n), axis: "y2", dots: true }],
        buckets.map((b) => b.bucket.slice(5)), { h: 240 })}
      <table style="margin-top:10px"><tr><th>时间段</th><th>订单数</th><th>有效单</th><th>GMV</th><th>客单价</th><th>取消率</th><th>GMV环比</th><th>单量环比</th></tr>
      ${buckets.slice(-12).reverse().map((b) => `<tr><td>${esc(b.bucket)}</td><td>${b.n}</td><td class="muted">${b.valid}</td>
        <td>¥${reports_fmtInt(b.gmv)}</td><td class="muted">¥${b.aov}</td><td>${b.cancel_rate}%</td>
        <td>${reports_mom(b.gmv_mom)}</td><td>${reports_mom(b.n_mom)}</td></tr>`).join("")}</table></div>
    <div class="grid2">
      <div class="panel"><h3>店铺 × 时段 GMV 结构（堆叠柱状）</h3>
        ${reports_chartStack(d.matrix.series, d.matrix.buckets.map((b) => b.slice(5)), { h: 240 })}</div>
      <div class="panel"><h3>${winLabel} Top SKU</h3>
        ${reports_chartHBar(d.top_skus.slice(0, 6).map((r) => ({ label: r.sku, value: r.gmv, color: "#02C39A" })), { fmt: (v) => "¥" + reports_fmtShort(v) })}
        <table style="margin-top:8px"><tr><th>SKU</th><th>件数</th><th>窗口GMV</th><th>占比</th><th>累计GMV</th></tr>
        ${d.top_skus.map((r) => `<tr><td>${esc(r.sku)}<div class="muted">${esc(r.name)}</div></td>
          <td>${r.units}</td><td>¥${reports_fmtInt(r.gmv)}</td><td class="muted">${r.share_pct}%</td>
          <td class="muted">¥${reports_fmtInt(r.gmv_alltime)}</td></tr>`).join("")}
        ${d.top_skus.length ? "" : '<div class="muted" style="padding:12px">窗口内暂无成交</div>'}</table></div>
    </div>
    ${pivotTable("店铺维度透视", d.by_shop, false, true)}
    ${pivotTable("类目维度透视", d.by_category, true)}
    ${pivotTable("地区维度透视", d.by_region)}
    <div class="panel"><h3>24 小时时段画像（历史全量 · 峰值 ${d.hour_profile.peak_hour != null ? d.hour_profile.peak_hour + " 时" : "—"}）</h3>
      ${reports_chartBar(d.hour_profile.hours.map((hh) => ({
        label: hh.hour + "时", value: hh.n,
        color: hh.hour === d.hour_profile.peak_hour ? "#F5A623" : "#0B5FA5",
      })), { h: 170, maxLabels: 24, title: "单量（橙色为峰值时段）" })}</div>
    <div class="panel"><h3>取消原因分布（GMV 流失归因）</h3>
      <div class="grid2" style="grid-template-columns:1fr 1.2fr;align-items:start">
        <div>${reports_chartPie(d.cancel_reasons.map((c) => ({ label: c.reason, value: c.n })), { legendW: 200 })}</div>
        <table><tr><th>取消原因</th><th>单数</th><th>流失 GMV</th></tr>
        ${d.cancel_reasons.map((c) => `<tr><td>${esc(c.reason)}</td><td>${c.n}</td>
          <td style="color:#E5484D">¥${reports_fmtInt(c.gmv_lost)}</td></tr>`).join("")}
        ${d.cancel_reasons.length ? "" : '<tr><td colspan="3" class="muted">暂无取消订单 ✓</td></tr>'}</table>
      </div></div>`;
}

/* 库存报表参数保存：读取表单 → POST /reports/config → 重新渲染 */
window.reports_saveCfg = async () => {
  const read = (id) => document.querySelector(id)?.value;
  const body = {
    stale_min: +read("#reports-cfg-stalemin"), stale_qty: +read("#reports-cfg-staleqty"),
    turnover_window_min: +read("#reports-cfg-window"),
    abc_a_pct: +read("#reports-cfg-abca"), abc_b_pct: +read("#reports-cfg-abcb"),
  };
  const r = await api("/reports/config", { method: "POST", body });
  if (r.ok === false) { alert("保存失败：" + (r.msg || "参数不合法")); return; }
  route();
};

/* ---------- 库存报表 ---------- */
async function reports_invView() {
  const d = await api("/reports/inventory");
  const cfg = (await api("/reports/config")).config;
  const v = d.value, gc = d.grade_count;
  const gradeBadge = (g) => `<span class="pill" style="background:${REPORTS_GRADE_COLOR[g]}22;color:${REPORTS_GRADE_COLOR[g]};font-weight:700">${g} 级</span>`;
  return `
    <div class="cards">
      ${reports_card("¥" + reports_fmtInt(v.total_cost), "库存价值（成本口径）")}
      ${reports_card("¥" + reports_fmtInt(v.total_retail), "库存价值（售价口径）", "mint")}
      ${reports_card(v.markup_pct + "%", "整体加价率")}
      ${reports_card(`${gc.A} / ${gc.B} / ${gc.C}`, "ABC 分级（A/B/C 款数）")}
      ${reports_card(d.stale.length, "呆滞 SKU 预警", d.stale.length ? "red" : "mint")}
    </div>
    <div class="grid2">
      <div class="panel"><div class="row"><h3>ABC 分析（近 ${d.window_min} 分钟 GMV 累计占比 70/90 分级）</h3>
        <span class="spacer"></span>${reports_exportBtn("inventory")}</div>
        ${reports_chartHBar(d.abc.map((r) => ({ label: r.sku, value: r.gmv, color: REPORTS_GRADE_COLOR[r.grade] })), { fmt: (x) => "¥" + reports_fmtShort(x) })}
        <table style="margin-top:8px"><tr><th>SKU</th><th>商品</th><th>窗口GMV</th><th>占比</th><th>累计占比</th><th>分级</th></tr>
        ${d.abc.map((r) => `<tr><td>${esc(r.sku)}</td><td class="muted">${esc(r.name)}</td>
          <td>¥${reports_fmtInt(r.gmv)}</td><td class="muted">${r.share_pct}%</td><td>${r.cum_pct}%</td><td>${gradeBadge(r.grade)}</td></tr>`).join("")}</table></div>
      <div>
        <div class="panel"><h3>库存价值构成（成本口径 · 按类目）</h3>
          ${reports_chartPie(Object.values(v.rows.reduce((m, r) => {
            (m[r.category] = m[r.category] || { label: r.category, value: 0 }).value += r.cost_value; return m;
          }, {})), { center: "¥" + reports_fmtShort(v.total_cost), centerSub: "成本合计" })}</div>
        <div class="panel"><h3>ABC 结构（款数）</h3>
          ${reports_chartPie([
            { label: "A 级（核心款）", value: gc.A, color: REPORTS_GRADE_COLOR.A },
            { label: "B 级（腰部款）", value: gc.B, color: REPORTS_GRADE_COLOR.B },
            { label: "C 级（长尾款）", value: gc.C, color: REPORTS_GRADE_COLOR.C }])}</div>
      </div>
    </div>
    <div class="panel"><h3>库存周转估算（窗口销量 ÷ 平均库存，窗口 ${d.window_min} 分钟）</h3>
      ${reports_chartBar(d.turnover.map((r) => ({ label: r.sku, value: r.turnover || 0 })), { color: "#0B5FA5", h: 190 })}
      <table style="margin-top:8px"><tr><th>SKU</th><th>商品</th><th>期初→期末库存</th><th>平均库存</th><th>窗口销量</th><th>周转率</th><th>成本价值</th><th>售价价值</th></tr>
      ${d.turnover.map((r) => `<tr><td>${esc(r.sku)}</td><td class="muted">${esc(r.name)}</td>
        <td class="muted">${r.begin_qty} → ${r.qty}</td><td>${r.avg_stock}</td><td>${r.sold_units}</td>
        <td><b style="color:${(r.turnover || 0) > 0.3 ? "#027A63" : "#92580A"}">${r.turnover ?? "—"}</b></td>
        <td class="muted">¥${reports_fmtInt(r.qty * r.cost)}</td><td class="muted">¥${reports_fmtInt(r.qty * r.price)}</td></tr>`).join("")}</table></div>
    <div class="grid2">
      <div class="panel"><h3>呆滞预警（近 ${d.stale_min} 分钟无销量 且 库存 > ${d.stale_qty}）</h3>
        ${d.stale.length ? `<table><tr><th>SKU</th><th>商品</th><th>类目</th><th>在库</th><th>最近一次销售</th><th>已闲置</th></tr>
        ${d.stale.map((r) => `<tr><td>${esc(r.sku)}</td><td>${esc(r.name)}</td><td class="muted">${esc(r.category)}</td>
          <td><b>${r.qty}</b></td><td class="muted">${r.last_sale_at || "从未售出"}</td>
          <td style="color:#E5484D">${r.idle_min != null ? r.idle_min + " 分钟" : "—"}</td></tr>`).join("")}</table>`
        : '<div class="muted" style="padding:14px">暂无呆滞库存，货品流转健康 ✓</div>'}</div>
      <div class="panel"><h3>仓库维度库存价值</h3>
        ${reports_chartHBar(d.by_warehouse.map((w2, i) => ({ label: w2.dim, value: w2.cost_value, color: REPORTS_PALETTE[i] })), { fmt: (x) => "¥" + reports_fmtShort(x) })}
        <table style="margin-top:8px"><tr><th>仓库</th><th>在库件数</th><th>锁定</th><th>成本价值</th><th>售价价值</th><th>占比</th></tr>
        ${d.by_warehouse.map((w2) => `<tr><td>${esc(w2.dim)} <span class="pill">${esc(w2.code)}</span></td>
          <td>${w2.qty}</td><td class="muted">${w2.locked}</td><td>¥${reports_fmtInt(w2.cost_value)}</td>
          <td class="muted">¥${reports_fmtInt(w2.retail_value)}</td><td class="muted">${w2.share_pct}%</td></tr>`).join("")}</table></div>
    </div>
    <div class="panel"><div class="row"><h3>补货风险（可售 < 安全库存 · 结合在途采购评估）</h3>
      <span class="spacer"></span>${reports_exportBtn("risk")}</div>
      ${d.replenish_risk.length ? `<table><tr><th>SKU</th><th>商品</th><th>可售</th><th>安全库存</th><th>缺口</th><th>在途采购</th><th>风险</th></tr>
      ${d.replenish_risk.map((r) => `<tr><td>${esc(r.sku)}</td><td class="muted">${esc(r.name)}</td>
        <td><b style="color:${r.available <= 0 ? "#E5484D" : "#92580A"}">${r.available}</b></td>
        <td class="muted">${r.safety_stock}</td><td>${r.gap}</td><td class="muted">${r.inbound}</td>
        <td><span class="pill" style="color:${{ LOW: "#027A63", MED: "#92580A", HIGH: "#E5484D" }[r.risk]};font-weight:700">${{ LOW: "低（在途可覆盖）", MED: "中", HIGH: "高（已卖超）" }[r.risk]}</span></td></tr>`).join("")}</table>`
      : '<div class="muted" style="padding:14px">全部 SKU 可售量高于安全库存 ✓</div>'}</div>
    <div class="panel"><h3>报表参数（保存后立即生效，作为各报表的默认口径）</h3>
      <div class="row">
        <span class="muted">呆滞窗口(分)</span><input id="reports-cfg-stalemin" type="number" style="width:76px" value="${cfg.stale_min}">
        <span class="muted">呆滞库存阈值</span><input id="reports-cfg-staleqty" type="number" style="width:76px" value="${cfg.stale_qty}">
        <span class="muted">周转取样窗口(分)</span><input id="reports-cfg-window" type="number" style="width:76px" value="${cfg.turnover_window_min}">
        <span class="muted">ABC 阈值 A(%)</span><input id="reports-cfg-abca" type="number" style="width:70px" value="${cfg.abc_a_pct}">
        <span class="muted">B(%)</span><input id="reports-cfg-abcb" type="number" style="width:70px" value="${cfg.abc_b_pct}">
        <span class="spacer"></span><button class="btn mint" onclick="reports_saveCfg()">保存参数</button>
      </div></div>`;
}

/* ---------- 履约效率报表 ---------- */
async function reports_fulView() {
  const d = await api("/reports/fulfillment");
  const du = d.durations;
  const fmtS = (v) => (v == null ? "—" : v >= 60 ? (v / 60).toFixed(1) + " 分" : v + " 秒");
  return `
    <div class="cards">
      ${reports_card(fmtS(du.audit.avg_s), "平均审单时长")}
      ${reports_card(fmtS(du.ship.avg_s), "平均发货时长")}
      ${reports_card(fmtS(du.deliver.avg_s), "平均签收时长")}
      ${reports_card(fmtS(d.e2e.avg_s), "全链路（下单→签收）", "mint")}
      ${reports_card(d.exception_open, "例外池待处理", d.exception_open ? "red" : "mint")}
    </div>
    <div class="grid2">
      <div class="panel"><div class="row"><h3>各环节时长与超时占比</h3><span class="spacer"></span>${reports_exportBtn("fulfillment")}</div>
        ${reports_chartBar([
          { label: "审单", value: du.audit.avg_s || 0, color: "#0B5FA5" },
          { label: "发货", value: du.ship.avg_s || 0, color: "#02C39A" },
          { label: "签收", value: du.deliver.avg_s || 0, color: "#F5A623" },
        ], { h: 180, title: "平均耗时（秒）" })}
        <table style="margin-top:8px"><tr><th>环节</th><th>样本</th><th>平均</th><th>P50</th><th>P90</th><th>最长</th><th>超时阈值</th><th>超时单</th><th>超时占比</th></tr>
        ${Object.values(du).map((s) => `<tr><td>${esc(s.label)}</td><td class="muted">${s.n}</td>
          <td>${fmtS(s.avg_s)}</td><td class="muted">${fmtS(s.p50_s)}</td><td class="muted">${fmtS(s.p90_s)}</td>
          <td class="muted">${fmtS(s.max_s)}</td><td class="muted">${s.limit_s}秒</td>
          <td>${s.over_n}</td><td style="color:${s.over_pct > 10 ? "#E5484D" : "#027A63"}"><b>${s.over_pct}%</b></td></tr>`).join("")}</table></div>
      <div class="panel"><h3>例外单原因分布</h3>
        ${reports_chartPie(d.exceptions.map((e) => ({ label: e.reason, value: e.n })), { legendW: 210 })}
        <table style="margin-top:8px"><tr><th>原因</th><th>单数</th></tr>
        ${d.exceptions.map((e) => `<tr><td>${esc(e.reason)}</td><td><b>${e.n}</b></td></tr>`).join("")}
        ${d.exceptions.length ? "" : '<tr><td colspan="2" class="muted">尚无例外单记录 ✓</td></tr>'}</table>
        <div class="muted" style="margin-top:6px">人工介入过的订单：${d.manual_touched} 笔</div></div>
    </div>
    <div class="grid2">
      <div class="panel"><h3>各仓发货量对比</h3>
        ${reports_chartHBar(d.by_warehouse.map((w2, i) => ({ label: w2.dim, value: w2.shipped, color: REPORTS_PALETTE[i] })), { fmt: (v) => v + " 单" })}
        <table style="margin-top:8px"><tr><th>仓库</th><th>发货量</th><th>已签收</th><th>平均出库时长</th><th>承接GMV</th></tr>
        ${d.by_warehouse.map((w2) => `<tr><td>${esc(w2.dim)} <span class="pill">${esc(w2.code)}</span></td>
          <td><b>${w2.shipped}</b></td><td class="muted">${w2.delivered}</td>
          <td class="muted">${fmtS(w2.avg_ship_s)}</td><td>¥${reports_fmtInt(w2.gmv)}</td></tr>`).join("")}</table></div>
      <div class="panel"><h3>各环节超时率仪表</h3>
        <div style="display:grid;grid-template-columns:repeat(3,1fr);gap:8px;align-items:end">
          <div>${reports_chartGauge(d.timeout.audit.over_pct, { label: "审单超时率", invert: true })}</div>
          <div>${reports_chartGauge(d.timeout.ship.over_pct, { label: "发货超时率", invert: true })}</div>
          <div>${reports_chartGauge(d.timeout.deliver.over_pct, { label: "签收超时率", invert: true })}</div>
        </div>
        <h3 style="margin-top:14px">时长分布直方图（各环节单量落区间）</h3>
        ${reports_chartStack([
          { name: "审单", color: "#0B5FA5", data: d.histogram.audit.map((b) => b.n) },
          { name: "发货", color: "#02C39A", data: d.histogram.ship.map((b) => b.n) },
          { name: "签收", color: "#F5A623", data: d.histogram.deliver.map((b) => b.n) },
        ], d.histogram.audit.map((b) => b.label), { h: 200 })}</div>
    </div>
    <div class="grid2">
      <div class="panel"><h3>地区履约表现（全链路 = 下单→签收）</h3>
        <table><tr><th>地区</th><th>订单量</th><th>已签收</th><th>平均全链路时长</th></tr>
        ${d.by_region.map((r) => `<tr><td>${esc(r.dim)}</td><td>${r.n}</td><td class="muted">${r.delivered}</td>
          <td>${fmtS(r.avg_e2e_s)}</td></tr>`).join("")}
        ${d.by_region.length ? "" : '<tr><td colspan="4" class="muted">暂无订单</td></tr>'}</table></div>
      <div class="panel"><h3>自动直通 vs 人工介入</h3>
        ${reports_chartBar([
          { label: "自动·下单→发货", value: d.auto_vs_manual.auto?.avg_to_ship_s || 0, color: "#02C39A" },
          { label: "人工·下单→发货", value: d.auto_vs_manual.manual?.avg_to_ship_s || 0, color: "#E5484D" },
          { label: "自动·全链路", value: d.auto_vs_manual.auto?.avg_e2e_s || 0, color: "#02C39A" },
          { label: "人工·全链路", value: d.auto_vs_manual.manual?.avg_e2e_s || 0, color: "#E5484D" },
        ], { h: 170, title: "平均耗时（秒）· 人工介入单通常显著更慢" })}
        <div class="muted" style="margin-top:6px">自动直通 ${d.auto_vs_manual.auto?.n || 0} 单 ·
          人工介入 ${d.auto_vs_manual.manual?.n || 0} 单（含例外池放行）</div></div>
    </div>`;
}

/* ---------- 财务报表（损益） ---------- */
async function reports_finView() {
  const d = await api("/reports/finance");
  const t = d.total, rc = d.recon;
  return `
    <div class="cards">
      ${reports_card("¥" + reports_fmtInt(t.revenue), `已勾对收入（${t.n} 单）`)}
      ${reports_card("¥" + reports_fmtInt(t.cogs), `商品成本（占 ${t.cogs_pct}%）`)}
      ${reports_card("¥" + reports_fmtInt(t.fees), `平台费（占 ${t.fees_pct}%）`)}
      ${reports_card("¥" + reports_fmtInt(t.gross), "毛利", t.gross < 0 ? "red" : "mint")}
      ${reports_card(t.margin_pct + "%", "毛利率", t.margin_pct < 0 ? "red" : "mint")}
    </div>
    <div class="grid2">
      <div class="panel"><div class="row"><h3>损益表（收入 − 商品成本 − 平台费 = 毛利）</h3><span class="spacer"></span>${reports_exportBtn("finance")}</div>
        ${reports_chartHBar([
          { label: "收入", value: t.revenue, color: "#0B5FA5" },
          { label: "商品成本", value: -t.cogs, color: "#F5A623" },
          { label: "平台费", value: -t.fees, color: "#E5484D" },
          { label: "毛利", value: t.gross, color: "#02C39A" },
        ], { fmt: (v) => "¥" + reports_fmtShort(v) })}
        <table style="margin-top:8px"><tr><th>科目</th><th style="text-align:right">金额</th><th style="text-align:right">占收入</th></tr>
          <tr><td>营业收入</td><td style="text-align:right">¥${reports_fmtInt(t.revenue)}</td><td style="text-align:right" class="muted">100%</td></tr>
          <tr><td>减：商品成本</td><td style="text-align:right;color:#92580A">−¥${reports_fmtInt(t.cogs)}</td><td style="text-align:right" class="muted">${t.cogs_pct}%</td></tr>
          <tr><td>减：平台费（佣金+广告+杂费）</td><td style="text-align:right;color:#E5484D">−¥${reports_fmtInt(t.fees)}</td><td style="text-align:right" class="muted">${t.fees_pct}%</td></tr>
          <tr><td><b>毛利</b></td><td style="text-align:right"><b style="color:${t.gross < 0 ? "#E5484D" : "#027A63"}">¥${reports_fmtInt(t.gross)}</b></td>
            <td style="text-align:right"><b>${t.margin_pct}%</b></td></tr></table>
        <div class="muted" style="margin-top:6px">另有 ${d.pending.n} 笔已签收订单（¥${reports_fmtInt(d.pending.gmv)}）待平台账单勾对后计入。</div></div>
      <div class="panel"><h3>差异单统计（勾对匹配率 ${rc.match_rate}%）</h3>
        ${reports_chartPie([
          { label: "自动匹配", value: rc.matched, color: "#02C39A" },
          { label: "存在差异", value: rc.diff_n, color: "#E5484D" }], { center: rc.match_rate + "%", centerSub: "匹配率" })}
        <table style="margin-top:8px"><tr><th>差异归类</th><th>笔数</th><th>差异金额</th></tr>
        ${d.diff_categories.map((c) => `<tr><td>${esc(c.reason)}</td><td>${c.n}</td>
          <td style="color:${c.amount < 0 ? "#E5484D" : "#027A63"}">¥${c.amount}</td></tr>`).join("")}
        ${d.diff_categories.length ? "" : '<tr><td colspan="3" class="muted">全部账单自动匹配，无差异 ✓</td></tr>'}</table></div>
    </div>
    <div class="grid2">
      <div class="panel"><h3>损益走势（按下单时段 · 已勾对口径）</h3>
        ${reports_chartLines(
          [{ name: "收入", color: "#0B5FA5", data: d.trend.map((t2) => t2.revenue), dots: true },
           { name: "毛利", color: "#02C39A", data: d.trend.map((t2) => t2.gross), fill: true, dots: true },
           { name: "毛利率%", color: "#F5A623", data: d.trend.map((t2) => t2.margin_pct), axis: "y2", dash: true }],
          d.trend.map((t2) => t2.bucket.slice(5)), { h: 220 })}</div>
      <div class="panel"><h3>盈利健康度</h3>
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;align-items:end">
          <div>${reports_chartGauge(t.margin_pct, { label: "整体毛利率", max: 60 })}</div>
          <div>${reports_chartGauge(rc.match_rate, { label: "勾对匹配率" })}</div>
        </div>
        <div class="muted" style="margin-top:10px;line-height:1.8">毛利率 =（收入 − 商品成本 − 平台费）÷ 收入。
        电商常态参考区间 15%~40%；勾对匹配率低说明平台扣费与预期偏差多，需盯差异归类。</div></div>
    </div>
    <div class="panel"><h3>按店铺损益</h3>
      ${reports_chartBar(d.by_shop.map((r) => ({ label: r.dim, value: r.gross, color: r.gross < 0 ? "#E5484D" : "#02C39A" })), { h: 180, title: "毛利（元）" })}
      <table style="margin-top:8px"><tr><th>店铺</th><th>订单</th><th>收入</th><th>商品成本</th><th>平台费</th><th>毛利</th><th>毛利率</th></tr>
      ${d.by_shop.map((r) => `<tr><td>${esc(r.dim)}</td><td class="muted">${r.n}</td><td>¥${reports_fmtInt(r.revenue)}</td>
        <td class="muted">¥${reports_fmtInt(r.cogs)}</td><td class="muted">¥${reports_fmtInt(r.fees)}</td>
        <td style="color:${r.gross < 0 ? "#E5484D" : "#027A63"}"><b>¥${reports_fmtInt(r.gross)}</b></td>
        <td>${r.margin_pct}%</td></tr>`).join("")}
      ${d.by_shop.length ? "" : '<tr><td colspan="7" class="muted">暂无已勾对订单，等财务对账任务跑一轮后这里会出现数据。</td></tr>'}</table></div>`;
}

/* ---------- KPI 快照回看 ---------- */
async function reports_kpiView() {
  const d = await api("/reports/kpis?limit=180");
  const rows = d.rows, s = d.stats;
  if (!rows.length)
    return `<div class="panel"><div class="muted" style="padding:20px">暂无 KPI 快照。快照任务每 20 秒采样一次，稍等片刻或让系统先跑一会儿。</div></div>`;
  const times = rows.map((r) => r.time.slice(0, 5));
  return `
    <div class="cards">
      ${reports_card(s.n, `快照样本（跨度 ${s.span_min} 分钟）`)}
      ${reports_card("+" + s.orders_delta, "区间新增订单", "mint")}
      ${reports_card("¥" + reports_fmtInt(s.gmv_delta), "区间新增 GMV", "mint")}
      ${reports_card("¥" + reports_fmtInt(s.profit_delta), "区间利润变动", s.profit_delta < 0 ? "red" : "mint")}
      ${reports_card(s.auto_rate_last + "%", `自动化率（区间 ${s.auto_rate_min}~${s.auto_rate_max}%）`)}
    </div>
    <div class="grid2">
      <div class="panel"><div class="row"><h3>今日订单 / GMV 走势（每 20 秒采样）</h3>
        <span class="spacer"></span>${reports_exportBtn("kpis")}</div>
        ${reports_chartLines(
          [{ name: "今日GMV", color: "#02C39A", data: rows.map((r) => r.gmv_today), fill: true },
           { name: "今日订单", color: "#0B5FA5", data: rows.map((r) => r.orders_today), axis: "y2" }],
          times, { h: 230 })}</div>
      <div class="panel"><h3>自动化率与例外走势</h3>
        ${reports_chartLines(
          [{ name: "自动化率%", color: "#02C39A", data: rows.map((r) => r.auto_rate) },
           { name: "例外单", color: "#E5484D", data: rows.map((r) => r.exceptions), axis: "y2" },
           { name: "未处理告警", color: "#F5A623", data: rows.map((r) => r.alerts_open), axis: "y2", dash: true }],
          times, { h: 230 })}</div>
    </div>
    <div class="panel"><h3>累计利润走势</h3>
      ${reports_chartLines([{ name: "累计利润", color: "#7B61FF", data: rows.map((r) => r.profit_total), fill: true }],
        times, { h: 170 })}
      <table style="margin-top:10px"><tr><th>采样时间</th><th>累计订单</th><th>今日订单</th><th>今日GMV</th><th>累计利润</th><th>自动化率</th><th>告警</th><th>例外</th></tr>
      ${rows.slice(-10).reverse().map((r) => `<tr><td class="muted">${esc(r.time)}</td><td>${r.orders_total}</td>
        <td>${r.orders_today}</td><td>¥${reports_fmtInt(r.gmv_today)}</td><td>¥${reports_fmtInt(r.profit_total)}</td>
        <td>${r.auto_rate}%</td><td class="${r.alerts_open ? "" : "muted"}">${r.alerts_open}</td>
        <td class="${r.exceptions ? "" : "muted"}">${r.exceptions}</td></tr>`).join("")}</table></div>`;
}

registerPage("reports", "报表中心", "📈", async () => {
  const tabs = [["sales", "📈 销售报表"], ["inventory", "📦 库存报表"], ["fulfillment", "🚚 履约效率"], ["finance", "💰 财务损益"], ["kpis", "📸 KPI 走势"]];
  const views = { sales: reports_salesView, inventory: reports_invView, fulfillment: reports_fulView, finance: reports_finView, kpis: reports_kpiView };
  const body = await views[reports_tab]();
  return `<div class="topbar"><div><h1>报表中心</h1>
      <div class="sub">销售 / 库存 / 履约 / 损益 四大报表 · 环比分析 · 一键导出 CSV</div></div>
      <div class="row">
        <a class="btn ghost sm" style="text-decoration:none" href="/api/reports/export/kpis.csv" download>⬇ KPI 快照留档</a>
        <button class="btn ghost" onclick="reports_refresh()">↻ 刷新数据</button></div></div>
    <div class="tabs">${tabs.map(([k, v]) => `<button class="${reports_tab === k ? "on" : ""}" onclick="reports_setTab('${k}')">${v}</button>`).join("")}</div>
    ${body}`;
}, { order: 16, noRefresh: true });

/* ================================================================
 * 三、数据大屏（深色投屏页）
 * ================================================================ */

const REPORTS_BS_CSS = `
.reports-bs{margin:-26px -30px;min-height:100vh;background:radial-gradient(1200px 600px at 70% -10%,#16224A 0%,#0B1026 55%);color:#E6ECFF;padding:26px 30px;font-family:"Microsoft YaHei","PingFang SC",sans-serif}
.reports-bs-head{display:flex;justify-content:space-between;align-items:baseline;margin-bottom:20px;border-bottom:1px solid #1D2A4A;padding-bottom:14px}
.reports-bs-title{font-size:24px;font-weight:800;letter-spacing:2px;color:#fff}
.reports-bs-title small{color:#02C39A;font-weight:400;font-size:15px;letter-spacing:1px;margin-left:12px}
.reports-bs-clock{font-size:16px;color:#B9C8E8;font-variant-numeric:tabular-nums}
.reports-bs-kpis{display:grid;grid-template-columns:repeat(5,1fr);gap:16px;margin-bottom:20px}
.reports-bs-kpi{background:linear-gradient(160deg,#131D3D,#0E1630);border:1px solid #1D2A4A;border-radius:14px;padding:18px 20px;position:relative;overflow:hidden}
.reports-bs-kpi::before{content:"";position:absolute;left:0;top:0;bottom:0;width:3px;background:#02C39A}
.reports-bs-kpi.warn::before{background:#E5484D}
.reports-bs-num{font-size:34px;font-weight:800;color:#fff;font-variant-numeric:tabular-nums;line-height:1.15}
.reports-bs-num.mint{color:#02E3B2}.reports-bs-num.red{color:#FF6B70}
.reports-bs-kpi .t{color:#B9C8E8;font-size:15px;margin-top:6px;letter-spacing:1px}
.reports-bs-grid{display:grid;grid-template-columns:1.5fr 1fr 1fr;gap:16px}
.reports-bs-panel{background:#0F1733;border:1px solid #1D2A4A;border-radius:14px;padding:16px 18px}
.reports-bs-panel h4{color:#AEBBDD;font-size:16px;font-weight:600;letter-spacing:1px;margin-bottom:12px}
.reports-bs-feed{max-height:300px;overflow:hidden}
.reports-bs-feed .it{display:flex;gap:10px;padding:6px 0;border-bottom:1px dashed #1A2547;font-size:15px;color:#C6D2F0}
.reports-bs-feed .tm{color:#A9BCD9;font-variant-numeric:tabular-nums;white-space:nowrap}
.reports-bs-feed .dot{width:7px;height:7px;border-radius:50%;background:#02C39A;margin-top:4px;flex:none}
.reports-bs-feed .dot.exception,.reports-bs-feed .dot.error,.reports-bs-feed .dot.alert{background:#FF6B70}
.reports-bs-feed .dot.manual{background:#F5A623}
.reports-bs-foot{margin-top:16px;color:#A9BCD9;font-size:15px;text-align:center;letter-spacing:2px}
`;

/* 大数字滚动动画：从上一次的值缓动到新值 */
window.reports_bsPrev = window.reports_bsPrev || {};
window.reports_bsAnimate = () => {
  document.querySelectorAll(".reports-bs-num[data-key]").forEach((el) => {
    const key = el.dataset.key, target = parseFloat(el.dataset.val) || 0;
    const decimals = parseInt(el.dataset.dec || "0", 10);
    const prefix = el.dataset.prefix || "", suffix = el.dataset.suffix || "";
    const from = window.reports_bsPrev[key] ?? 0;
    window.reports_bsPrev[key] = target;
    const t0 = performance.now(), dur = 750;
    const step = (t) => {
      const p = Math.min((t - t0) / dur, 1);
      const eased = 1 - Math.pow(1 - p, 3); // ease-out cubic
      const v = from + (target - from) * eased;
      el.textContent = prefix + (decimals ? v.toFixed(decimals) : Math.round(v).toLocaleString("en-US")) + suffix;
      if (p < 1) requestAnimationFrame(step);
    };
    requestAnimationFrame(step);
  });
};

function reports_bsNum(key, val, t, opts = {}) {
  const cls = opts.cls || "", warn = opts.warn ? " warn" : "";
  return `<div class="reports-bs-kpi${warn}">
    <div class="reports-bs-num ${cls}" data-key="${key}" data-val="${val}" data-dec="${opts.dec || 0}"
      data-prefix="${opts.prefix || ""}" data-suffix="${opts.suffix || ""}">${opts.prefix || ""}0${opts.suffix || ""}</div>
    <div class="t">${t}</div></div>`;
}

registerPage("bigscreen", "数据大屏", "🖥️", async () => {
  const d = await api("/reports/bigscreen");
  const k = d.kpi;
  const minLabels = Array.from({ length: 30 }, (_, i) => (i % 5 === 0 ? `${30 - i}分前` : ""));
  setTimeout(() => window.reports_bsAnimate(), 60);
  return `<style>${REPORTS_BS_CSS}</style><div class="reports-bs">
    <div class="reports-bs-head">
      <div class="reports-bs-title">跃航 ERP 实时经营大屏<small>REAL-TIME OPERATIONS</small></div>
      <div class="reports-bs-clock">${esc(d.clock)} · 每 5 秒自动刷新</div>
    </div>
    <div class="reports-bs-kpis">
      ${reports_bsNum("orders_today", k.orders_today, "今日订单量")}
      ${reports_bsNum("gmv_today", k.gmv_today, "今日 GMV", { cls: "mint", prefix: "¥", dec: 0 })}
      ${reports_bsNum("auto_rate", k.auto_rate, "订单自动化率", { cls: "mint", suffix: "%", dec: 1 })}
      ${reports_bsNum("profit", k.profit_total, "已核算利润", { cls: k.profit_total < 0 ? "red" : "", prefix: "¥", dec: 0, warn: k.profit_total < 0 })}
      ${reports_bsNum("alerts", k.alerts_open, "未处理告警", { cls: k.alerts_open ? "red" : "", warn: !!k.alerts_open })}
    </div>
    <div class="reports-bs-grid">
      <div class="reports-bs-panel"><h4>📈 近 30 分钟：GMV 与订单量（双轴）</h4>
        ${reports_chartLines(
          [{ name: "GMV", color: "#02E3B2", data: d.gmv_series, fill: true },
           { name: "订单量", color: "#7B9DFF", data: d.orders_series, axis: "y2" }],
          minLabels, { dark: true, h: 250, maxLabels: 30 })}
        <h4 style="margin-top:14px">🏆 KPI 走势（快照 · 每 20 秒采样）</h4>
        ${reports_chartLines(
          [{ name: "今日GMV", color: "#F5A623", data: d.trend.map((t) => t.gmv_today), fill: true },
           { name: "今日订单", color: "#02E3B2", data: d.trend.map((t) => t.orders_today), axis: "y2" }],
          d.trend.map(() => ""), { dark: true, h: 160 })}
      </div>
      <div class="reports-bs-panel"><h4>🏪 今日店铺 GMV 贡献</h4>
        ${reports_chartHBar(d.shop_gmv.map((s, i) => ({ label: s.dim, value: s.gmv, color: ["#02E3B2", "#7B9DFF", "#F5A623", "#FF6B70", "#B78CFF"][i % 5] })), { dark: true, fmt: (v) => "¥" + reports_fmtShort(v), rowH: 32 })}
        <h4 style="margin-top:14px">🗺 今日地区分布</h4>
        ${reports_chartHBar(d.region_gmv.map((s, i) => ({ label: s.dim, value: s.gmv, color: ["#7B9DFF", "#02E3B2", "#F5A623", "#B78CFF", "#FF6B70"][i % 5] })), { dark: true, fmt: (v) => "¥" + reports_fmtShort(v), rowH: 28 })}
        <h4 style="margin-top:14px">📦 订单状态分布</h4>
        ${reports_chartPie(d.status_dist.map((s) => ({ label: ({ NEW: "新单", AUDITED: "已审单", ROUTED: "已分仓", SHIPPED: "已发货", DELIVERED: "已签收", EXCEPTION: "异常", CANCELLED: "已取消" })[s.dim] || s.dim, value: s.n })), { dark: true, size: 168, legendW: 150 })}
      </div>
      <div class="reports-bs-panel">
        ${d.alerts.length ? `<h4>🔔 未处理告警</h4><div class="reports-bs-feed" style="max-height:110px;margin-bottom:10px">
          ${d.alerts.map((a) => `<div class="it"><span class="dot alert"></span><span class="tm">${esc(a.time)}</span>
            <span style="color:#FFB4B7">[${esc(a.level)}] ${esc(a.title)}</span></div>`).join("")}</div>` : ""}
        <h4>⚡ 实时事件流</h4>
        <div class="reports-bs-feed">${d.events.map((e) =>
          `<div class="it"><span class="dot ${esc(e.kind)}"></span><span class="tm">${esc(e.time)}</span><span>${esc(e.message)}</span></div>`).join("")}</div>
        <h4 style="margin-top:14px">🚨 运行状态</h4>
        <div style="display:grid;grid-template-columns:1fr 1fr;gap:10px">
          <div class="reports-bs-kpi" style="padding:12px 14px"><div class="reports-bs-num" style="font-size:22px" data-key="delivered" data-val="${k.delivered_today}">0</div><div class="t">今日签收</div></div>
          <div class="reports-bs-kpi${k.exceptions ? " warn" : ""}" style="padding:12px 14px"><div class="reports-bs-num ${k.exceptions ? "red" : ""}" style="font-size:22px" data-key="exceptions" data-val="${k.exceptions}">0</div><div class="t">例外池待办</div></div>
        </div>
        <div style="margin-top:12px">${reports_chartGauge(k.auto_rate, { dark: true, label: "订单自动化率", w: 220, h: 130 })}</div>
      </div>
    </div>
    <div style="margin-top:16px;display:flex;gap:12px;align-items:center;background:#0F1733;border:1px solid #1D2A4A;border-radius:12px;padding:10px 16px;overflow:hidden">
      <span style="color:#F5A623;font-weight:700;font-size:15px;white-space:nowrap">🔥 今日热销</span>
      ${d.top_skus.map((r, i) => `<span style="white-space:nowrap;font-size:15px;color:#C6D2F0">
        <b style="color:${["#02E3B2", "#7B9DFF", "#F5A623", "#B78CFF", "#FF6B70"][i % 5]}">TOP${i + 1}</b>
        ${esc(r.sku)} · ${r.units}件 · ¥${reports_fmtShort(r.gmv)}</span>`).join('<span style="color:#93A7CC">|</span>')}
      ${d.top_skus.length ? "" : '<span style="color:#A9BCD9;font-size:15px">今日暂无成交</span>'}
    </div>
    <div class="reports-bs-foot">跃航 ERP · 数据每 5 秒自动刷新 · KPI 快照每 20 秒采样 · 适合投屏展示</div>
  </div>`;
}, { order: 17 });
