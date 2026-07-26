"""报表中心：销售/库存/履约/财务四大报表 + 环比分析 + CSV 导出 + 数据大屏聚合接口。

全部为只读分析（不改核心表数据），唯一写入是本模块自己的 KPI 快照表与导出日志。

接口一览（均挂在 /api/reports 下，登录鉴权由框架统一处理）：
- GET  /sales?granularity=hour|day&limit=N
       按小时/按天聚合 + 店铺/类目/地区三张透视 + Top SKU + 店铺×时段矩阵
       + 取消原因分布 + 24 小时时段画像 + 窗口环比
- GET  /inventory?window_min=&stale_min=&stale_qty=
       周转估算 + ABC 分级 + 呆滞预警 + 库存价值（成本/售价口径）
       + 仓库维度价值 + 补货风险（结合在途采购）
- GET  /fulfillment
       审单/发货/签收时长（均值/极值/P50/P90）+ 超时占比 + 各仓发货量
       + 例外原因分布 + 时长直方图 + 地区履约 + 自动 vs 人工对比
- GET  /finance
       损益表（收入−商品成本−平台费=毛利/毛利率）+ 按店铺损益
       + 差异单统计与归类 + 损益走势
- GET  /kpis?limit=N            KPI 快照回看（大屏采样序列）
- GET  /bigscreen               数据大屏聚合（KPI/双序列/分布/告警/事件流）
- GET  /export/<kind>.csv       kind ∈ sales|inventory|fulfillment|finance|kpis|risk
                                Content-Disposition 附件下载，带 BOM 兼容 Excel
- GET/POST /config              报表参数（呆滞/周转窗口/超时阈值/ABC 阈值）

口径说明：
- GMV = 非取消订单金额合计（含未签收在途单，与总览页一致）
- 客单价 AOV = GMV / 有效订单数（非取消）
- 取消率 = 取消单数 / 全部订单数
- 损益口径 = 已完成财务勾对（orders.profit IS NOT NULL）的订单
- 环比 = 本窗口 vs 上一同长窗口，上期为 0 时返回 None（前端显示 —）
"""
import csv
import io
import time

from flask import Blueprint, Response, jsonify, request

from ..db import get_setting, log_event, now, q, set_setting, x

MODULE = {"key": "reports", "label": "报表中心", "icon": "📈", "order": 16}

SCHEMA = """
CREATE TABLE IF NOT EXISTS reports_kpi_snapshots(
  id INTEGER PRIMARY KEY, ts REAL,
  orders_total INTEGER, orders_today INTEGER, gmv_today REAL,
  profit_total REAL, auto_rate REAL, alerts_open INTEGER, exceptions INTEGER);
CREATE INDEX IF NOT EXISTS idx_reports_snap_ts ON reports_kpi_snapshots(ts);
"""

bp = Blueprint("m_reports", __name__, url_prefix="/api/reports")

# ---------------------------------------------------------------- 配置

DEFAULTS = {
    "stale_min": 30,          # 呆滞：近 N 分钟无销量
    "stale_qty": 40,          # 呆滞：且库存高于该阈值
    "turnover_window_min": 60,  # 周转估算取样窗口（分钟）
    "timeout_audit_s": 30,    # 审单超时阈值（秒）
    "timeout_ship_s": 60,     # 发货超时阈值（秒）
    "timeout_deliver_s": 120,  # 签收超时阈值（秒）
    "abc_a_pct": 70.0,        # ABC：累计 GMV 占比 ≤A 为 A 级
    "abc_b_pct": 90.0,        # ABC：累计 GMV 占比 ≤B 为 B 级（其余 C）
}


def _cfg():
    c = dict(DEFAULTS)
    saved = get_setting("reports.config", {}) or {}
    for k in DEFAULTS:
        if k in saved:
            try:
                c[k] = float(saved[k]) if "pct" in k else int(saved[k])
            except (TypeError, ValueError):
                pass
    return c


# ---------------------------------------------------------------- 通用小工具

def _pct_change(cur, prev):
    """环比变化百分比；上期为 0 时无法计算，返回 None（前端展示 —）。"""
    if not prev:
        return None
    return round((cur - prev) / abs(prev) * 100, 1)


def _fmt(ts):
    return time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else None


def _day_start(t=None):
    lt = time.localtime(t if t is not None else now())
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))


def _round2(v):
    return round(v or 0, 2)


# ================================================================ 1. 销售报表

GRANS = {"hour": ("%Y-%m-%d %H时", 3600), "day": ("%Y-%m-%d", 86400)}


def sales_buckets(gran="hour", limit=24):
    """按小时/按天聚合：订单数 / GMV / 客单价 / 取消率，并附每桶环比。"""
    sql_fmt = "%Y-%m-%d %H时" if gran == "hour" else "%Y-%m-%d"
    rows = q(
        f"""SELECT strftime('{sql_fmt}', created_at, 'unixepoch', 'localtime') bucket,
            COUNT(*) n,
            COALESCE(SUM(CASE WHEN status!='CANCELLED' THEN amount END),0) gmv,
            SUM(CASE WHEN status!='CANCELLED' THEN 1 ELSE 0 END) valid,
            SUM(CASE WHEN status='CANCELLED' THEN 1 ELSE 0 END) cancelled
            FROM orders WHERE created_at IS NOT NULL
            GROUP BY bucket ORDER BY bucket DESC LIMIT ?""",
        (limit,))
    rows.reverse()
    prev = None
    for r in rows:
        r["gmv"] = _round2(r["gmv"])
        r["aov"] = round(r["gmv"] / r["valid"], 2) if r["valid"] else 0.0
        r["cancel_rate"] = round(r["cancelled"] / r["n"] * 100, 1) if r["n"] else 0.0
        r["gmv_mom"] = _pct_change(r["gmv"], prev["gmv"]) if prev else None
        r["n_mom"] = _pct_change(r["n"], prev["n"]) if prev else None
        prev = r
    return rows


def _range_stats(t0, t1):
    r = q(
        """SELECT COUNT(*) n,
           COALESCE(SUM(CASE WHEN status!='CANCELLED' THEN amount END),0) gmv,
           SUM(CASE WHEN status!='CANCELLED' THEN 1 ELSE 0 END) valid,
           SUM(CASE WHEN status='CANCELLED' THEN 1 ELSE 0 END) cancelled
           FROM orders WHERE created_at>=? AND created_at<?""",
        (t0, t1), one=True)
    gmv, valid = _round2(r["gmv"]), r["valid"] or 0
    return {
        "n": r["n"], "gmv": gmv, "valid": valid,
        "cancelled": r["cancelled"] or 0,
        "aov": round(gmv / valid, 2) if valid else 0.0,
        "cancel_rate": round((r["cancelled"] or 0) / r["n"] * 100, 1) if r["n"] else 0.0,
    }


def sales_summary(window_s=3600):
    """当前窗口 vs 上一同长窗口的核心指标环比。"""
    t = now()
    cur = _range_stats(t - window_s, t)
    prev = _range_stats(t - 2 * window_s, t - window_s)
    mom = {k: _pct_change(cur[k], prev[k]) for k in ("n", "gmv", "aov", "cancel_rate")}
    return {"cur": cur, "prev": prev, "mom": mom, "window_s": window_s}


def _attach_window_mom(rows, gmv_by_dim_sql, window_s):
    """给透视行补充「窗口 GMV 环比」：本窗口 vs 上一窗口按维度分组的 GMV。"""
    t = now()
    cur = {r["dim"]: _round2(r["gmv"]) for r in q(gmv_by_dim_sql, (t - window_s, t))}
    prv = {r["dim"]: _round2(r["gmv"]) for r in q(gmv_by_dim_sql, (t - 2 * window_s, t - window_s))}
    for r in rows:
        r["win_gmv"] = cur.get(r["dim"], 0.0)
        r["win_gmv_mom"] = _pct_change(cur.get(r["dim"], 0.0), prv.get(r["dim"], 0.0))
    return rows


def pivot_shop(window_s=3600):
    rows = q(
        """SELECT s.name dim, COUNT(*) n,
           ROUND(COALESCE(SUM(CASE WHEN o.status!='CANCELLED' THEN o.amount END),0),2) gmv,
           SUM(CASE WHEN o.status!='CANCELLED' THEN 1 ELSE 0 END) valid,
           SUM(CASE WHEN o.status='CANCELLED' THEN 1 ELSE 0 END) cancelled
           FROM orders o JOIN shops s ON s.id=o.shop_id
           GROUP BY o.shop_id ORDER BY gmv DESC""")
    for r in rows:
        r["aov"] = round(r["gmv"] / r["valid"], 2) if r["valid"] else 0.0
        r["cancel_rate"] = round(r["cancelled"] / r["n"] * 100, 1) if r["n"] else 0.0
    return _attach_window_mom(
        rows,
        """SELECT s.name dim, COALESCE(SUM(CASE WHEN o.status!='CANCELLED' THEN o.amount END),0) gmv
           FROM orders o JOIN shops s ON s.id=o.shop_id
           WHERE o.created_at>=? AND o.created_at<? GROUP BY o.shop_id""",
        window_s)


def pivot_region(window_s=3600):
    rows = q(
        """SELECT COALESCE(region,'未知') dim, COUNT(*) n,
           ROUND(COALESCE(SUM(CASE WHEN status!='CANCELLED' THEN amount END),0),2) gmv,
           SUM(CASE WHEN status!='CANCELLED' THEN 1 ELSE 0 END) valid,
           SUM(CASE WHEN status='CANCELLED' THEN 1 ELSE 0 END) cancelled
           FROM orders GROUP BY COALESCE(region,'未知') ORDER BY gmv DESC""")
    for r in rows:
        r["aov"] = round(r["gmv"] / r["valid"], 2) if r["valid"] else 0.0
        r["cancel_rate"] = round(r["cancelled"] / r["n"] * 100, 1) if r["n"] else 0.0
    return _attach_window_mom(
        rows,
        """SELECT COALESCE(region,'未知') dim,
           COALESCE(SUM(CASE WHEN status!='CANCELLED' THEN amount END),0) gmv
           FROM orders WHERE created_at>=? AND created_at<? GROUP BY COALESCE(region,'未知')""",
        window_s)


def pivot_category(window_s=3600):
    """类目透视走订单明细口径：GMV=Σ(数量×成交价)，另给出销量件数。"""
    rows = q(
        """SELECT p.category dim, COUNT(DISTINCT o.id) n, COALESCE(SUM(oi.qty),0) units,
           ROUND(COALESCE(SUM(CASE WHEN o.status!='CANCELLED' THEN oi.qty*oi.price END),0),2) gmv,
           SUM(CASE WHEN o.status='CANCELLED' THEN 1 ELSE 0 END) cancelled
           FROM order_items oi
           JOIN orders o ON o.id=oi.order_id JOIN products p ON p.id=oi.product_id
           GROUP BY p.category ORDER BY gmv DESC""")
    for r in rows:
        r["aov"] = round(r["gmv"] / r["n"], 2) if r["n"] else 0.0
        r["cancel_rate"] = round(r["cancelled"] / r["n"] * 100, 1) if r["n"] else 0.0
    return _attach_window_mom(
        rows,
        """SELECT p.category dim,
           COALESCE(SUM(CASE WHEN o.status!='CANCELLED' THEN oi.qty*oi.price END),0) gmv
           FROM order_items oi
           JOIN orders o ON o.id=oi.order_id JOIN products p ON p.id=oi.product_id
           WHERE o.created_at>=? AND o.created_at<? GROUP BY p.category""",
        window_s)


def hour_profile():
    """时段画像：按一天 24 小时聚合历史订单量与 GMV，找出高峰时段。"""
    rows = q("""SELECT CAST(strftime('%H', created_at, 'unixepoch', 'localtime') AS INT) h,
                COUNT(*) n,
                ROUND(COALESCE(SUM(CASE WHEN status!='CANCELLED' THEN amount END),0),2) gmv
                FROM orders WHERE created_at IS NOT NULL GROUP BY h""")
    out = [{"hour": h, "n": 0, "gmv": 0.0} for h in range(24)]
    for r in rows:
        if 0 <= r["h"] < 24:
            out[r["h"]] = {"hour": r["h"], "n": r["n"], "gmv": r["gmv"]}
    peak = max(out, key=lambda r: r["n"]) if any(r["n"] for r in out) else None
    return {"hours": out, "peak_hour": peak["hour"] if peak else None}


def cancel_reasons():
    """取消原因分布：运营复盘「单子是怎么丢的」。"""
    return q("""SELECT COALESCE(cancel_reason,'未记录') reason, COUNT(*) n,
                ROUND(COALESCE(SUM(amount),0),2) gmv_lost
                FROM orders WHERE status='CANCELLED'
                GROUP BY COALESCE(cancel_reason,'未记录') ORDER BY n DESC""")


def top_skus(window_s=3600, limit=10):
    """窗口内 Top SKU 排行：销量件数 / GMV / 占比，附全期 GMV 供对照。"""
    t = now()
    rows = q(
        """SELECT p.sku, p.name, p.category, COALESCE(SUM(oi.qty),0) units,
           ROUND(COALESCE(SUM(oi.qty*oi.price),0),2) gmv
           FROM order_items oi
           JOIN orders o ON o.id=oi.order_id JOIN products p ON p.id=oi.product_id
           WHERE o.status!='CANCELLED' AND o.created_at>=?
           GROUP BY p.id ORDER BY gmv DESC LIMIT ?""", (t - window_s, limit))
    total = sum(r["gmv"] for r in rows)
    alltime = {r["sku"]: r["gmv"] for r in q(
        """SELECT p.sku, ROUND(COALESCE(SUM(oi.qty*oi.price),0),2) gmv
           FROM order_items oi
           JOIN orders o ON o.id=oi.order_id JOIN products p ON p.id=oi.product_id
           WHERE o.status!='CANCELLED' GROUP BY p.id""")}
    for r in rows:
        r["share_pct"] = round(r["gmv"] / total * 100, 1) if total else 0.0
        r["gmv_alltime"] = alltime.get(r["sku"], 0.0)
    return rows


def sales_matrix(gran="hour", limit=12):
    """时段 × 店铺 GMV 矩阵（堆叠柱状图数据源）：
    返回 buckets（时间轴）与 series（每店铺一条序列，长度与 buckets 对齐）。"""
    sql_fmt = "%Y-%m-%d %H时" if gran == "hour" else "%Y-%m-%d"
    rows = q(
        f"""SELECT strftime('{sql_fmt}', o.created_at, 'unixepoch', 'localtime') bucket,
            s.name shop, ROUND(COALESCE(SUM(o.amount),0),2) gmv
            FROM orders o JOIN shops s ON s.id=o.shop_id
            WHERE o.status!='CANCELLED' AND o.created_at IS NOT NULL
            GROUP BY bucket, o.shop_id ORDER BY bucket""")
    buckets = sorted({r["bucket"] for r in rows})[-limit:]
    idx = {b: i for i, b in enumerate(buckets)}
    series = {}
    for r in rows:
        if r["bucket"] not in idx:
            continue
        series.setdefault(r["shop"], [0.0] * len(buckets))[idx[r["bucket"]]] = r["gmv"]
    return {"buckets": buckets,
            "series": [{"name": k, "data": v} for k, v in
                       sorted(series.items(), key=lambda kv: -sum(kv[1]))]}


@bp.get("/sales")
def api_sales():
    gran = request.args.get("granularity", "hour")
    if gran not in GRANS:
        gran = "hour"
    window_s = GRANS[gran][1]
    return jsonify(
        granularity=gran,
        summary=sales_summary(window_s),
        buckets=sales_buckets(gran, int(request.args.get("limit", 24))),
        by_shop=pivot_shop(window_s),
        by_category=pivot_category(window_s),
        by_region=pivot_region(window_s),
        top_skus=top_skus(window_s),
        matrix=sales_matrix(gran),
        cancel_reasons=cancel_reasons(),
        hour_profile=hour_profile(),
    )


# ================================================================ 2. 库存报表

def _abc_classify(rows, a_pct=70.0, b_pct=90.0, key="gmv"):
    """按 GMV 降序累计占比分级（帕累托 70/20/10）。

    规则：按此前累计占比判级——前项累计 < a_pct 归 A，< b_pct 归 B，其余 C；
    即跨过阈值的那一款归入更高等级（单款独占 100% GMV 时应为 A 而非 C）。
    边界：前项累计恰好等于阈值时归入下一级；GMV 为 0 的款一律 C；总 GMV 为 0 时全部 C。
    传入 rows 会被原地排序并补充 share_pct / cum_pct / grade 字段。
    """
    rows.sort(key=lambda r: (-(r.get(key) or 0), r.get("sku", "")))
    total = sum(r.get(key) or 0 for r in rows)
    cum = 0.0
    for r in rows:
        v = r.get(key) or 0
        if total > 0:
            before_pct = cum / total * 100
            cum += v
            r["share_pct"] = round(v / total * 100, 2)
            r["cum_pct"] = round(cum / total * 100, 2)
            if v <= 0:
                r["grade"] = "C"
            elif before_pct < a_pct - 1e-9:
                r["grade"] = "A"
            elif before_pct < b_pct - 1e-9:
                r["grade"] = "B"
            else:
                r["grade"] = "C"
        else:
            r["share_pct"], r["cum_pct"], r["grade"] = 0.0, 0.0, "C"
    return rows


def inv_turnover(window_min=60):
    """周转估算：窗口销量 / 平均库存。

    平均库存 =（期初 + 期末）/ 2；期初 = 期末 − 窗口内净变动（IN/OUT/ADJ 流水回溯，
    LOCK/UNLOCK 不改变在库量故不计）。
    """
    since = now() - window_min * 60
    prods = q("""SELECT p.id, p.sku, p.name, p.category, p.cost, p.price, p.safety_stock,
                 COALESCE(SUM(st.qty),0) qty
                 FROM products p LEFT JOIN stocks st ON st.product_id=p.id
                 GROUP BY p.id ORDER BY p.sku""")
    sold = {r["pid"]: r for r in q(
        """SELECT oi.product_id pid, COALESCE(SUM(oi.qty),0) units,
           ROUND(COALESCE(SUM(oi.qty*oi.price),0),2) gmv
           FROM order_items oi JOIN orders o ON o.id=oi.order_id
           WHERE o.status!='CANCELLED' AND o.created_at>=? GROUP BY oi.product_id""",
        (since,))}
    net = {r["pid"]: r["net"] for r in q(
        """SELECT product_id pid, COALESCE(SUM(delta),0) net FROM stock_logs
           WHERE ts>=? AND type IN ('IN','OUT','ADJ') GROUP BY product_id""",
        (since,))}
    out = []
    for p in prods:
        end_qty = p["qty"]
        begin_qty = max(end_qty - net.get(p["id"], 0), 0)
        avg_stock = (begin_qty + end_qty) / 2.0
        s = sold.get(p["id"], {})
        units = s.get("units", 0)
        turnover = round(units / avg_stock, 3) if avg_stock > 0 else None
        out.append({
            "id": p["id"], "sku": p["sku"], "name": p["name"], "category": p["category"],
            "cost": p["cost"], "price": p["price"], "safety_stock": p["safety_stock"],
            "qty": end_qty, "begin_qty": begin_qty, "avg_stock": round(avg_stock, 1),
            "sold_units": units, "gmv": s.get("gmv", 0.0), "turnover": turnover,
        })
    return out


def inv_stale(stale_min, stale_qty):
    """呆滞预警：近 stale_min 分钟无（非取消）销量，且在库量 > stale_qty。"""
    since = now() - stale_min * 60
    rows = q(
        """SELECT p.id, p.sku, p.name, p.category, COALESCE(SUM(st.qty),0) qty,
           (SELECT MAX(o.created_at) FROM order_items oi JOIN orders o ON o.id=oi.order_id
            WHERE oi.product_id=p.id AND o.status!='CANCELLED') last_sale
           FROM products p LEFT JOIN stocks st ON st.product_id=p.id
           GROUP BY p.id ORDER BY qty DESC""")
    out = []
    for r in rows:
        if r["qty"] > stale_qty and (r["last_sale"] is None or r["last_sale"] < since):
            r["idle_min"] = round((now() - r["last_sale"]) / 60, 1) if r["last_sale"] else None
            r["last_sale_at"] = _fmt(r["last_sale"])
            out.append(r)
    return out


def inv_value():
    """库存价值：成本口径（qty×cost）与售价口径（qty×price），含锁定占用。"""
    rows = q(
        """SELECT p.id, p.sku, p.name, p.category, COALESCE(SUM(st.qty),0) qty,
           COALESCE(SUM(st.locked),0) locked,
           ROUND(COALESCE(SUM(st.qty),0)*p.cost,2) cost_value,
           ROUND(COALESCE(SUM(st.qty),0)*p.price,2) retail_value
           FROM products p LEFT JOIN stocks st ON st.product_id=p.id
           GROUP BY p.id ORDER BY cost_value DESC""")
    total_cost = _round2(sum(r["cost_value"] for r in rows))
    total_retail = _round2(sum(r["retail_value"] for r in rows))
    return {
        "rows": rows, "total_cost": total_cost, "total_retail": total_retail,
        "markup_pct": round((total_retail - total_cost) / total_cost * 100, 1) if total_cost else 0.0,
    }


def inv_replenish_risk():
    """补货风险清单：可售（qty−locked）低于安全库存的 SKU，
    附缺口、在途采购量（SUGGESTED/PLACED 状态采购单）与风险等级。"""
    rows = q(
        """SELECT p.id, p.sku, p.name, p.safety_stock,
           COALESCE(SUM(st.qty),0) qty, COALESCE(SUM(st.locked),0) locked,
           COALESCE(SUM(st.qty-st.locked),0) available
           FROM products p LEFT JOIN stocks st ON st.product_id=p.id
           GROUP BY p.id HAVING available < p.safety_stock ORDER BY available""")
    inbound = {r["pid"]: r["qty"] for r in q(
        """SELECT pi.product_id pid, COALESCE(SUM(pi.qty),0) qty
           FROM purchase_items pi JOIN purchase_orders po ON po.id=pi.po_id
           WHERE po.status IN ('SUGGESTED','PLACED') GROUP BY pi.product_id""")}
    for r in rows:
        r["gap"] = r["safety_stock"] - r["available"]
        r["inbound"] = inbound.get(r["id"], 0)
        # 风险等级：在途能补上缺口=低；可售尚为正=中；已经卖超=高
        r["risk"] = "LOW" if r["inbound"] >= r["gap"] else ("MED" if r["available"] > 0 else "HIGH")
    return rows


def inv_by_warehouse():
    """仓库维度库存价值：各仓在库件数、锁定件数与成本/售价两口径价值。"""
    rows = q(
        """SELECT w.name dim, w.code, w.region,
           COALESCE(SUM(st.qty),0) qty, COALESCE(SUM(st.locked),0) locked,
           ROUND(COALESCE(SUM(st.qty*p.cost),0),2) cost_value,
           ROUND(COALESCE(SUM(st.qty*p.price),0),2) retail_value
           FROM warehouses w
           LEFT JOIN stocks st ON st.warehouse_id=w.id
           LEFT JOIN products p ON p.id=st.product_id
           GROUP BY w.id ORDER BY cost_value DESC""")
    total = sum(r["cost_value"] for r in rows)
    for r in rows:
        r["share_pct"] = round(r["cost_value"] / total * 100, 1) if total else 0.0
    return rows


@bp.get("/inventory")
def api_inventory():
    cfg = _cfg()
    stale_min = int(request.args.get("stale_min", cfg["stale_min"]))
    stale_qty = int(request.args.get("stale_qty", cfg["stale_qty"]))
    window_min = int(request.args.get("window_min", cfg["turnover_window_min"]))
    turnover = inv_turnover(window_min)
    abc = _abc_classify([dict(r) for r in turnover], cfg["abc_a_pct"], cfg["abc_b_pct"])
    grades = {"A": 0, "B": 0, "C": 0}
    for r in abc:
        grades[r["grade"]] += 1
    return jsonify(
        window_min=window_min, stale_min=stale_min, stale_qty=stale_qty,
        turnover=turnover, abc=abc, grade_count=grades,
        stale=inv_stale(stale_min, stale_qty), value=inv_value(),
        by_warehouse=inv_by_warehouse(), replenish_risk=inv_replenish_risk(),
    )


# ================================================================ 3. 履约效率报表

def _percentile(sorted_vals, p):
    """最近秩法百分位：p∈(0,100]，取第 ceil(p/100*n) 个（1-based）。"""
    if not sorted_vals:
        return None
    import math
    k = max(math.ceil(p / 100 * len(sorted_vals)), 1) - 1
    return round(sorted_vals[min(k, len(sorted_vals) - 1)], 1)


def _stage_stats(expr, where):
    r = q(f"""SELECT COUNT(*) n, AVG({expr}) avg_s, MAX({expr}) max_s, MIN({expr}) min_s
              FROM orders WHERE {where}""", one=True)
    vals = sorted(v["d"] for v in q(f"SELECT ({expr}) d FROM orders WHERE {where}"))
    return {
        "n": r["n"],
        "avg_s": round(r["avg_s"], 1) if r["avg_s"] is not None else None,
        "max_s": round(r["max_s"], 1) if r["max_s"] is not None else None,
        "min_s": round(r["min_s"], 1) if r["min_s"] is not None else None,
        "p50_s": _percentile(vals, 50),
        "p90_s": _percentile(vals, 90),
    }


def fulfillment_report():
    cfg = _cfg()
    stages = {
        "audit": ("audited_at-created_at", "audited_at IS NOT NULL AND created_at IS NOT NULL",
                  cfg["timeout_audit_s"], "审单时长"),
        "ship": ("shipped_at-audited_at", "shipped_at IS NOT NULL AND audited_at IS NOT NULL",
                 cfg["timeout_ship_s"], "发货时长"),
        "deliver": ("delivered_at-shipped_at", "delivered_at IS NOT NULL AND shipped_at IS NOT NULL",
                    cfg["timeout_deliver_s"], "签收时长"),
    }
    durations, timeout = {}, {}
    for key, (expr, where, limit_s, label) in stages.items():
        st = _stage_stats(expr, where)
        st["label"], st["limit_s"] = label, limit_s
        n_over = q(f"SELECT COUNT(*) n FROM orders WHERE {where} AND ({expr})>?",
                   (limit_s,), one=True)["n"]
        st["over_n"] = n_over
        st["over_pct"] = round(n_over / st["n"] * 100, 1) if st["n"] else 0.0
        durations[key] = st
        timeout[key] = {"limit_s": limit_s, "over_n": n_over, "over_pct": st["over_pct"]}
    total_done = q("SELECT COUNT(*) n FROM orders WHERE delivered_at IS NOT NULL", one=True)["n"]
    e2e = _stage_stats("delivered_at-created_at",
                       "delivered_at IS NOT NULL AND created_at IS NOT NULL")
    by_warehouse = q(
        """SELECT w.name dim, w.code, COUNT(*) shipped,
           SUM(CASE WHEN o.status='DELIVERED' THEN 1 ELSE 0 END) delivered,
           ROUND(AVG(CASE WHEN o.shipped_at IS NOT NULL AND o.audited_at IS NOT NULL
                     THEN o.shipped_at-o.audited_at END),1) avg_ship_s,
           ROUND(COALESCE(SUM(CASE WHEN o.status!='CANCELLED' THEN o.amount END),0),2) gmv
           FROM orders o JOIN warehouses w ON w.id=o.warehouse_id
           WHERE o.shipped_at IS NOT NULL GROUP BY o.warehouse_id ORDER BY shipped DESC""")
    exceptions = q(
        """SELECT exception_reason reason, COUNT(*) n FROM orders
           WHERE exception_reason IS NOT NULL AND exception_reason!=''
           GROUP BY exception_reason ORDER BY n DESC""")
    # 自动直通 vs 人工介入：验证「自动化更快」的核心卖点
    auto_vs_manual = q(
        """SELECT CASE WHEN auto=1 THEN 'auto' ELSE 'manual' END dim, COUNT(*) n,
           ROUND(AVG(CASE WHEN delivered_at IS NOT NULL AND created_at IS NOT NULL
                     THEN delivered_at-created_at END),1) avg_e2e_s,
           ROUND(AVG(CASE WHEN shipped_at IS NOT NULL AND created_at IS NOT NULL
                     THEN shipped_at-created_at END),1) avg_to_ship_s
           FROM orders WHERE status!='CANCELLED' GROUP BY auto=1""")
    by_region = q(
        """SELECT COALESCE(region,'未知') dim, COUNT(*) n,
           ROUND(AVG(CASE WHEN delivered_at IS NOT NULL AND created_at IS NOT NULL
                     THEN delivered_at-created_at END),1) avg_e2e_s,
           SUM(CASE WHEN status='DELIVERED' THEN 1 ELSE 0 END) delivered
           FROM orders WHERE status!='CANCELLED'
           GROUP BY COALESCE(region,'未知') ORDER BY n DESC""")
    ex_open = q("SELECT COUNT(*) n FROM orders WHERE status='EXCEPTION'", one=True)["n"]
    manual = q("SELECT COUNT(*) n FROM orders WHERE auto=0", one=True)["n"]
    return {
        "durations": durations, "timeout": timeout, "e2e": e2e, "total_done": total_done,
        "by_warehouse": by_warehouse, "by_region": by_region, "exceptions": exceptions,
        "exception_open": ex_open, "manual_touched": manual,
        "auto_vs_manual": {r["dim"]: r for r in auto_vs_manual},
    }


HIST_BINS = [(0, 30, "0-30秒"), (30, 60, "30-60秒"), (60, 120, "1-2分"),
             (120, 300, "2-5分"), (300, None, ">5分")]


def duration_histogram():
    """三个环节的时长分布直方图：把每单耗时落入固定区间，返回每区间单数。

    区间为左闭右开 [lo, hi)；最后一档无上限。负时长（数据被人工回拨）计入首档。
    """
    exprs = {
        "audit": ("audited_at-created_at", "audited_at IS NOT NULL AND created_at IS NOT NULL"),
        "ship": ("shipped_at-audited_at", "shipped_at IS NOT NULL AND audited_at IS NOT NULL"),
        "deliver": ("delivered_at-shipped_at", "delivered_at IS NOT NULL AND shipped_at IS NOT NULL"),
    }
    out = {}
    for key, (expr, where) in exprs.items():
        bins = []
        for lo, hi, label in HIST_BINS:
            if lo == 0:  # 首档兜底负值
                cond = f"({expr})<?" if hi is not None else "1=1"
                n = q(f"SELECT COUNT(*) n FROM orders WHERE {where} AND {cond}",
                      (hi,) if hi is not None else (), one=True)["n"]
            elif hi is None:
                n = q(f"SELECT COUNT(*) n FROM orders WHERE {where} AND ({expr})>=?",
                      (lo,), one=True)["n"]
            else:
                n = q(f"SELECT COUNT(*) n FROM orders WHERE {where} AND ({expr})>=? AND ({expr})<?",
                      (lo, hi), one=True)["n"]
            bins.append({"label": label, "n": n})
        out[key] = bins
    return out


@bp.get("/fulfillment")
def api_fulfillment():
    rep = fulfillment_report()
    rep["histogram"] = duration_histogram()
    return jsonify(**rep)


# ================================================================ 4. 财务报表（损益）

def pnl_report():
    """损益表：收入 − 商品成本 − 平台费 = 毛利；口径 = 已勾对订单。"""
    t = q("""SELECT COUNT(*) n, COALESCE(SUM(amount),0) revenue, COALESCE(SUM(cost),0) cogs,
             COALESCE(SUM(fee),0) fees, COALESCE(SUM(profit),0) profit
             FROM orders WHERE profit IS NOT NULL""", one=True)
    revenue, cogs, fees = _round2(t["revenue"]), _round2(t["cogs"]), _round2(t["fees"])
    gross = round(revenue - cogs - fees, 2)
    total = {
        "n": t["n"], "revenue": revenue, "cogs": cogs, "fees": fees,
        "gross": gross, "profit": _round2(t["profit"]),
        "margin_pct": round(gross / revenue * 100, 2) if revenue else 0.0,
        "cogs_pct": round(cogs / revenue * 100, 1) if revenue else 0.0,
        "fees_pct": round(fees / revenue * 100, 1) if revenue else 0.0,
    }
    by_shop = q(
        """SELECT s.name dim, COUNT(*) n,
           ROUND(COALESCE(SUM(o.amount),0),2) revenue,
           ROUND(COALESCE(SUM(o.cost),0),2) cogs,
           ROUND(COALESCE(SUM(o.fee),0),2) fees,
           ROUND(COALESCE(SUM(o.profit),0),2) profit
           FROM orders o JOIN shops s ON s.id=o.shop_id
           WHERE o.profit IS NOT NULL GROUP BY o.shop_id ORDER BY profit DESC""")
    for r in by_shop:
        r["gross"] = round(r["revenue"] - r["cogs"] - r["fees"], 2)
        r["margin_pct"] = round(r["gross"] / r["revenue"] * 100, 2) if r["revenue"] else 0.0
    recon = q("""SELECT
                 SUM(CASE WHEN status='MATCHED' THEN 1 ELSE 0 END) matched,
                 SUM(CASE WHEN status='DIFF' THEN 1 ELSE 0 END) diff_n,
                 ROUND(COALESCE(SUM(CASE WHEN status='DIFF' THEN diff END),0),2) diff_amount
                 FROM recons""", one=True)
    recon = {k: recon[k] or 0 for k in ("matched", "diff_n", "diff_amount")}
    recon["match_rate"] = (round(recon["matched"] / (recon["matched"] + recon["diff_n"]) * 100, 1)
                           if recon["matched"] + recon["diff_n"] else 100.0)
    diff_cats = q("""SELECT COALESCE(category,'未归类') reason, COUNT(*) n,
                     ROUND(COALESCE(SUM(diff),0),2) amount
                     FROM recons WHERE status='DIFF' GROUP BY category ORDER BY n DESC""")
    pending = q("""SELECT COUNT(*) n, ROUND(COALESCE(SUM(amount),0),2) gmv FROM orders
                   WHERE status='DELIVERED' AND profit IS NULL""", one=True)
    return {"total": total, "by_shop": by_shop, "recon": recon,
            "diff_categories": diff_cats, "pending": pending}


def profit_trend(gran="hour", limit=24):
    """损益走势：按下单时段聚合已勾对订单的收入 / 毛利 / 毛利率。"""
    sql_fmt = "%Y-%m-%d %H时" if gran == "hour" else "%Y-%m-%d"
    rows = q(
        f"""SELECT strftime('{sql_fmt}', created_at, 'unixepoch', 'localtime') bucket,
            COUNT(*) n, ROUND(COALESCE(SUM(amount),0),2) revenue,
            ROUND(COALESCE(SUM(amount-cost-fee),0),2) gross
            FROM orders WHERE profit IS NOT NULL AND created_at IS NOT NULL
            GROUP BY bucket ORDER BY bucket DESC LIMIT ?""", (limit,))
    rows.reverse()
    for r in rows:
        r["margin_pct"] = round(r["gross"] / r["revenue"] * 100, 2) if r["revenue"] else 0.0
    return rows


@bp.get("/finance")
def api_finance():
    rep = pnl_report()
    rep["trend"] = profit_trend(request.args.get("granularity", "hour"))
    return jsonify(**rep)


# ================================================================ 5. CSV 导出

def _csv_sales(args):
    gran = args.get("granularity", "hour")
    if gran not in GRANS:
        gran = "hour"
    header = ["时间段", "订单数", "有效订单", "取消单", "GMV", "客单价", "取消率%", "GMV环比%"]
    rows = [[b["bucket"], b["n"], b["valid"], b["cancelled"], b["gmv"], b["aov"],
             b["cancel_rate"], b["gmv_mom"] if b["gmv_mom"] is not None else ""]
            for b in sales_buckets(gran, int(args.get("limit", 48)))]
    return header, rows


def _csv_inventory(args):
    cfg = _cfg()
    abc = _abc_classify(inv_turnover(int(args.get("window_min", cfg["turnover_window_min"]))),
                        cfg["abc_a_pct"], cfg["abc_b_pct"])
    header = ["SKU", "商品", "类目", "在库", "平均库存", "窗口销量", "窗口GMV",
              "周转率(销量/均库存)", "GMV占比%", "累计占比%", "ABC分级", "成本价值", "售价价值"]
    rows = [[r["sku"], r["name"], r["category"], r["qty"], r["avg_stock"], r["sold_units"],
             r["gmv"], r["turnover"] if r["turnover"] is not None else "",
             r["share_pct"], r["cum_pct"], r["grade"],
             round(r["qty"] * r["cost"], 2), round(r["qty"] * r["price"], 2)] for r in abc]
    return header, rows


def _csv_fulfillment(args):
    rep = fulfillment_report()
    header = ["指标", "样本数", "平均(秒)", "P50(秒)", "P90(秒)", "最大(秒)",
              "超时阈值(秒)", "超时单数", "超时占比%"]
    blank = lambda v: v if v is not None else ""  # noqa: E731
    rows = [[st["label"], st["n"], blank(st["avg_s"]), blank(st["p50_s"]), blank(st["p90_s"]),
             blank(st["max_s"]), st["limit_s"], st["over_n"], st["over_pct"]]
            for st in rep["durations"].values()]
    rows.append(["全链路(下单→签收)", rep["e2e"]["n"], blank(rep["e2e"]["avg_s"]),
                 blank(rep["e2e"]["p50_s"]), blank(rep["e2e"]["p90_s"]),
                 blank(rep["e2e"]["max_s"]), "", "", ""])
    for w in rep["by_warehouse"]:
        rows.append([f"仓库发货量·{w['dim']}", w["shipped"], blank(w["avg_ship_s"]),
                     "", "", "", "", "", ""])
    for r in rep["by_region"]:
        rows.append([f"地区全链路·{r['dim']}", r["n"], blank(r["avg_e2e_s"]),
                     "", "", "", "", "", ""])
    for k, r in rep["auto_vs_manual"].items():
        rows.append([f"{'自动直通' if k == 'auto' else '人工介入'}单全链路", r["n"],
                     blank(r["avg_e2e_s"]), "", "", "", "", "", ""])
    for e in rep["exceptions"]:
        rows.append([f"例外原因·{e['reason']}", e["n"], "", "", "", "", "", "", ""])
    return header, rows


def _csv_finance(args):
    rep = pnl_report()
    header = ["科目", "订单数", "收入", "商品成本", "平台费", "毛利", "毛利率%"]
    t = rep["total"]
    rows = [["合计（已勾对口径）", t["n"], t["revenue"], t["cogs"], t["fees"],
             t["gross"], t["margin_pct"]]]
    rows += [[f"店铺·{r['dim']}", r["n"], r["revenue"], r["cogs"], r["fees"],
              r["gross"], r["margin_pct"]] for r in rep["by_shop"]]
    for c in rep["diff_categories"]:
        rows.append([f"差异·{c['reason']}", c["n"], "", "", "", c["amount"], ""])
    return header, rows


def _csv_risk(args):
    """补货风险清单导出：采购跟单的工作底稿。"""
    header = ["SKU", "商品", "可售", "安全库存", "缺口", "在途采购", "风险等级"]
    label = {"LOW": "低", "MED": "中", "HIGH": "高"}
    rows = [[r["sku"], r["name"], r["available"], r["safety_stock"], r["gap"],
             r["inbound"], label.get(r["risk"], r["risk"])] for r in inv_replenish_risk()]
    return header, rows


def _csv_kpis(args):
    """KPI 快照留档导出：大屏采样序列可回溯复盘。"""
    limit = min(int(args.get("limit", 600)), 600)
    header = ["采样时间", "累计订单", "今日订单", "今日GMV", "累计利润",
              "自动化率%", "未处理告警", "例外单"]
    snaps = q("""SELECT * FROM reports_kpi_snapshots ORDER BY id DESC LIMIT ?""", (limit,))
    snaps.reverse()
    rows = [[time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(s["ts"])),
             s["orders_total"], s["orders_today"], s["gmv_today"], s["profit_total"],
             s["auto_rate"], s["alerts_open"], s["exceptions"]] for s in snaps]
    return header, rows


CSV_BUILDERS = {"sales": _csv_sales, "inventory": _csv_inventory,
                "fulfillment": _csv_fulfillment, "finance": _csv_finance,
                "kpis": _csv_kpis, "risk": _csv_risk}


@bp.get("/export/<kind>.csv")
def api_export(kind):
    builder = CSV_BUILDERS.get(kind)
    if not builder:
        return jsonify(ok=False, msg=f"未知报表类型：{kind}"), 404
    header, rows = builder(request.args)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows(rows)
    fname = f"report_{kind}_{time.strftime('%Y%m%d_%H%M%S')}.csv"
    log_event("reports", f"导出{kind}报表 CSV（{len(rows)} 行）")
    return Response(
        "\ufeff" + buf.getvalue(),  # BOM 让 Excel 正确识别中文
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={fname}"})


# ================================================================ 6. 配置读写

@bp.get("/config")
def api_config_get():
    return jsonify(config=_cfg(), defaults=DEFAULTS)


@bp.post("/config")
def api_config_set():
    d = request.json or {}
    cfg = _cfg()
    changed = []
    for k in DEFAULTS:
        if k in d:
            try:
                cfg[k] = float(d[k]) if "pct" in k else int(d[k])
                changed.append(k)
            except (TypeError, ValueError):
                return jsonify(ok=False, msg=f"参数 {k} 不是合法数字"), 400
    if cfg["abc_a_pct"] >= cfg["abc_b_pct"]:
        return jsonify(ok=False, msg="ABC 阈值必须满足 A < B"), 400
    set_setting("reports.config", cfg)
    if changed:
        log_event("reports", f"报表参数已更新：{', '.join(changed)}")
    return jsonify(ok=True, config=cfg)


# ================================================================ 7. KPI 快照回看

@bp.get("/kpis")
def api_kpis():
    """KPI 快照序列：大屏采样数据的回看接口，供报表中心走势页与复盘使用。"""
    limit = min(int(request.args.get("limit", 120)), 600)
    rows = q("SELECT * FROM reports_kpi_snapshots ORDER BY id DESC LIMIT ?", (limit,))
    rows.reverse()
    for r in rows:
        r["time"] = time.strftime("%H:%M:%S", time.localtime(r["ts"]))
    stats = {}
    if rows:
        first, last = rows[0], rows[-1]
        stats = {
            "n": len(rows),
            "span_min": round((last["ts"] - first["ts"]) / 60, 1),
            "gmv_delta": round(last["gmv_today"] - first["gmv_today"], 2),
            "orders_delta": last["orders_today"] - first["orders_today"],
            "profit_delta": round(last["profit_total"] - first["profit_total"], 2),
            "auto_rate_min": min(r["auto_rate"] for r in rows),
            "auto_rate_max": max(r["auto_rate"] for r in rows),
            "auto_rate_last": last["auto_rate"],
        }
    return jsonify(rows=rows, stats=stats)


# ================================================================ 8. 数据大屏

def _kpi_now():
    t0 = _day_start()
    s = q("""SELECT COUNT(*) n,
             SUM(CASE WHEN status='EXCEPTION' THEN 1 ELSE 0 END) ex,
             SUM(CASE WHEN status='CANCELLED' THEN 1 ELSE 0 END) cancelled
             FROM orders""", one=True)
    handled = s["n"] - (s["cancelled"] or 0)
    auto_rate = round((1 - (s["ex"] or 0) / handled) * 100, 1) if handled else 100.0
    today = q("""SELECT COUNT(*) n,
                 COALESCE(SUM(CASE WHEN status!='CANCELLED' THEN amount END),0) gmv,
                 SUM(CASE WHEN status='DELIVERED' THEN 1 ELSE 0 END) delivered
                 FROM orders WHERE created_at>=?""", (t0,), one=True)
    profit = q("SELECT COALESCE(ROUND(SUM(profit),2),0) v FROM orders WHERE profit IS NOT NULL",
               one=True)["v"]
    alerts_open = q("SELECT COUNT(*) n FROM alerts WHERE status='OPEN'", one=True)["n"]
    return {
        "orders_total": s["n"], "orders_today": today["n"],
        "gmv_today": _round2(today["gmv"]), "delivered_today": today["delivered"] or 0,
        "profit_total": profit, "auto_rate": auto_rate,
        "alerts_open": alerts_open, "exceptions": s["ex"] or 0,
    }


@bp.get("/bigscreen")
def api_bigscreen():
    kpi = _kpi_now()
    # 近 30 分钟每分钟订单/GMV 双序列
    since = now() - 1800
    per_min = q("""SELECT CAST((created_at-?)/60 AS INT) m, COUNT(*) n,
                   COALESCE(SUM(CASE WHEN status!='CANCELLED' THEN amount END),0) gmv
                   FROM orders WHERE created_at>=? GROUP BY m""", (since, since))
    orders_series, gmv_series = [0] * 30, [0.0] * 30
    for r in per_min:
        if 0 <= r["m"] < 30:
            orders_series[r["m"]] = r["n"]
            gmv_series[r["m"]] = _round2(r["gmv"])
    shop_gmv = q("""SELECT s.name dim,
                    ROUND(COALESCE(SUM(CASE WHEN o.status!='CANCELLED' THEN o.amount END),0),2) gmv
                    FROM orders o JOIN shops s ON s.id=o.shop_id
                    WHERE o.created_at>=? GROUP BY o.shop_id ORDER BY gmv DESC""",
                 (_day_start(),))
    status_dist = q("""SELECT status dim, COUNT(*) n FROM orders GROUP BY status ORDER BY n DESC""")
    region_gmv = q("""SELECT COALESCE(region,'未知') dim,
                      ROUND(COALESCE(SUM(amount),0),2) gmv, COUNT(*) n
                      FROM orders WHERE status!='CANCELLED' AND created_at>=?
                      GROUP BY COALESCE(region,'未知') ORDER BY gmv DESC""",
                   (_day_start(),))
    top5 = top_skus(max(now() - _day_start(), 3600), 5)  # 今日口径，凌晨兜底近1小时
    alerts = q("""SELECT ts, level, title FROM alerts WHERE status='OPEN'
                  ORDER BY id DESC LIMIT 6""")
    for a in alerts:
        a["time"] = time.strftime("%H:%M", time.localtime(a["ts"]))
    trend = q("""SELECT ts, orders_today, gmv_today, profit_total, auto_rate
                 FROM reports_kpi_snapshots ORDER BY id DESC LIMIT 40""")
    trend.reverse()
    events = q("SELECT ts, kind, message FROM events ORDER BY id DESC LIMIT 16")
    for e in events:
        e["time"] = time.strftime("%H:%M:%S", time.localtime(e["ts"]))
    return jsonify(kpi=kpi, orders_series=orders_series, gmv_series=gmv_series,
                   shop_gmv=shop_gmv, region_gmv=region_gmv, top_skus=top5,
                   alerts=alerts, status_dist=status_dist, trend=trend, events=events,
                   clock=time.strftime("%Y-%m-%d %H:%M:%S"))


# ================================================================ 定时任务与演示数据

def _job_snapshot():
    """每 20 秒落一个 KPI 快照，供大屏趋势与历史回看；只保留最近 600 条。"""
    k = _kpi_now()
    x("""INSERT INTO reports_kpi_snapshots(ts,orders_total,orders_today,gmv_today,
         profit_total,auto_rate,alerts_open,exceptions) VALUES(?,?,?,?,?,?,?,?)""",
      (now(), k["orders_total"], k["orders_today"], k["gmv_today"],
       k["profit_total"], k["auto_rate"], k["alerts_open"], k["exceptions"]))
    x("""DELETE FROM reports_kpi_snapshots WHERE id NOT IN
         (SELECT id FROM reports_kpi_snapshots ORDER BY id DESC LIMIT 600)""")


JOBS = [("报表KPI快照", 20, _job_snapshot)]


def seed_demo():
    """幂等：初始化报表参数与首个 KPI 快照点（不写任何核心业务表）。"""
    if get_setting("reports.config") is None:
        set_setting("reports.config", DEFAULTS)
    if not q("SELECT 1 FROM reports_kpi_snapshots LIMIT 1", one=True):
        _job_snapshot()
        log_event("reports", "报表中心已就绪：4 类报表 + CSV 导出 + 数据大屏")
