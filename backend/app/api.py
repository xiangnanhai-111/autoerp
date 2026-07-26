"""REST API：前端工作台与外部系统的统一入口。"""
import json, time
from flask import Blueprint, request, jsonify, session
from .db import q, x, now, get_setting, set_setting, log_event
from .services import orders as ordersvc, inventory as invsvc, purchasing as posvc
from .services import finance as finsvc, ai as aisvc, scheduler

bp = Blueprint("api", __name__, url_prefix="/api")

@bp.post("/login")
def login():
    """登录统一走 rbac 用户表（rbac_login_gate 在路由前接管本路径）。
    走到这里说明 rbac 模块未加载——不提供任何内置账号兜底（P1：无后门）。"""
    return jsonify(ok=False, msg="用户体系（rbac 模块）未加载，无法登录"), 503


@bp.post("/logout")
def logout():
    session.clear()
    return jsonify(ok=True)


def fmt_ts(t):
    return time.strftime("%m-%d %H:%M:%S", time.localtime(t)) if t else None


# ---------- 总览 ----------
@bp.get("/dashboard")
def dashboard():
    s = q("""SELECT COUNT(*) n, COALESCE(SUM(amount),0) gmv,
             SUM(CASE WHEN status='EXCEPTION' THEN 1 ELSE 0 END) ex,
             SUM(CASE WHEN status='CANCELLED' THEN 1 ELSE 0 END) cancelled,
             SUM(CASE WHEN status IN ('SHIPPED','DELIVERED') THEN 1 ELSE 0 END) shipped,
             SUM(CASE WHEN status='DELIVERED' THEN 1 ELSE 0 END) delivered
             FROM orders""", one=True)
    handled = s["n"] - (s["cancelled"] or 0)
    auto_rate = round((1 - (s["ex"] or 0) / handled) * 100, 1) if handled else 100.0
    profit = q("SELECT COALESCE(ROUND(SUM(profit),2),0) v FROM orders WHERE profit IS NOT NULL", one=True)["v"]
    alerts_open = q("SELECT COUNT(*) n FROM alerts WHERE status='OPEN'", one=True)["n"]
    # 近30分钟每分钟订单数
    since = now() - 1800
    rows = q("SELECT CAST((created_at-?)/60 AS INT) m, COUNT(*) n FROM orders WHERE created_at>=? GROUP BY m",
             (since, since))
    series = [0] * 30
    for r in rows:
        if 0 <= r["m"] < 30:
            series[r["m"]] = r["n"]
    events = q("SELECT * FROM events ORDER BY id DESC LIMIT 12")
    for e in events:
        e["time"] = fmt_ts(e["ts"])
    return jsonify(stats=s, auto_rate=auto_rate, profit=profit, alerts_open=alerts_open,
                   series=series, events=events, paused=get_setting("automation_paused", False),
                   summary=aisvc.daily_summary())


# ---------- 订单 ----------
@bp.get("/orders")
def list_orders():
    status = request.args.get("status")
    page = int(request.args.get("page", 1))
    size = 20
    where, args = "1=1", []
    if status:
        where, args = "status=?", [status]
    total = q(f"SELECT COUNT(*) n FROM orders WHERE {where}", args, one=True)["n"]
    rows = q(f"""SELECT o.*, s.name shop_name, w.name wh_name FROM orders o
                 LEFT JOIN shops s ON s.id=o.shop_id LEFT JOIN warehouses w ON w.id=o.warehouse_id
                 WHERE {where} ORDER BY o.id DESC LIMIT ? OFFSET ?""", args + [size, (page - 1) * size])
    for r in rows:
        r["created"] = fmt_ts(r["created_at"])
        r["items"] = q("""SELECT p.sku, p.name, oi.qty, oi.price FROM order_items oi
                          JOIN products p ON p.id=oi.product_id WHERE oi.order_id=?""", (r["id"],))
    return jsonify(rows=rows, total=total, page=page, size=size)


@bp.post("/orders/<int:oid>/resolve")
def resolve_order(oid):
    d = request.json or {}
    ok = ordersvc.resolve_exception(oid, d.get("action", "approve"), d.get("note", ""))
    return jsonify(ok=ok)


# ---------- 库存 ----------
@bp.get("/inventory")
def inventory():
    rows = invsvc.overview()
    whs = q("""SELECT s.product_id, w.code, s.qty, s.locked FROM stocks s
               JOIN warehouses w ON w.id=s.warehouse_id""")
    m = {}
    for r in whs:
        m.setdefault(r["product_id"], []).append(r)
    for r in rows:
        r["by_wh"] = m.get(r["id"], [])
    return jsonify(rows=rows)


@bp.post("/inventory/adjust")
def inv_adjust():
    d = request.json or {}
    invsvc.adjust(int(d["product_id"]), int(d["warehouse_id"]), int(d["delta"]), d.get("ref", "手工调整"))
    return jsonify(ok=True)


@bp.get("/inventory/logs")
def inv_logs():
    rows = q("""SELECT l.*, p.sku, w.code wh FROM stock_logs l
                JOIN products p ON p.id=l.product_id JOIN warehouses w ON w.id=l.warehouse_id
                ORDER BY l.id DESC LIMIT 50""")
    for r in rows:
        r["time"] = fmt_ts(r["ts"])
    return jsonify(rows=rows)


# ---------- 采购 ----------
@bp.get("/purchases")
def purchases():
    rows = q("""SELECT po.*, s.name supplier FROM purchase_orders po
                JOIN suppliers s ON s.id=po.supplier_id ORDER BY po.id DESC LIMIT 50""")
    for r in rows:
        r["created"] = fmt_ts(r["created_at"])
        r["expected"] = fmt_ts(r["expected_at"])
        r["items"] = q("""SELECT p.sku, p.name, pi.qty, pi.cost FROM purchase_items pi
                          JOIN products p ON p.id=pi.product_id WHERE pi.po_id=?""", (r["id"],))
    return jsonify(rows=rows)


@bp.post("/purchases/<int:pid>/place")
def place_po(pid):
    return jsonify(ok=posvc.place(pid))


# ---------- 财务 ----------
@bp.get("/finance")
def finance():
    bills = q("SELECT b.*, s.name shop FROM bills b JOIN shops s ON s.id=b.shop_id ORDER BY b.id DESC LIMIT 20")
    for b in bills:
        b["created"] = fmt_ts(b["created_at"])
    diffs = q("""SELECT r.*, o.platform_no FROM recons r JOIN orders o ON o.id=r.order_id
                 WHERE r.status='DIFF' ORDER BY r.id DESC LIMIT 30""")
    for d in diffs:
        d["time"] = fmt_ts(d["created_at"])
    return jsonify(bills=bills, diffs=diffs, summary=finsvc.profit_summary())


# ---------- AI ----------
@bp.get("/ai/alerts")
def alerts():
    rows = q("SELECT * FROM alerts ORDER BY id DESC LIMIT 50")
    for r in rows:
        r["time"] = fmt_ts(r["ts"])
    return jsonify(rows=rows)


@bp.post("/ai/alerts/<int:aid>/ack")
def ack_alert(aid):
    x("UPDATE alerts SET status='ACKED' WHERE id=?", (aid,))
    return jsonify(ok=True)


@bp.get("/ai/forecast")
def ai_forecast():
    return jsonify(rows=aisvc.forecast())


@bp.get("/ai/pricing")
def ai_pricing():
    rows = q("""SELECT ps.*, p.sku, p.name FROM price_suggestions ps
                JOIN products p ON p.id=ps.product_id ORDER BY ps.id DESC LIMIT 30""")
    for r in rows:
        r["time"] = fmt_ts(r["ts"])
    return jsonify(rows=rows)


@bp.post("/ai/pricing/<int:sid>/apply")
def apply_pricing(sid):
    return jsonify(ok=aisvc.apply_price(sid))


@bp.get("/ai/summary")
def ai_summary():
    return jsonify(text=aisvc.daily_summary())


# ---------- 设置 ----------
@bp.get("/settings")
def settings():
    from .vault import dec_config, mask_config
    shops = q("SELECT * FROM shops ORDER BY id")
    for s in shops:  # 密钥不进前端：解密后掩码展示（编辑走渠道接入向导逐字段合并）
        try:
            s["config_json"] = json.dumps(mask_config(dec_config(s["config_json"])), ensure_ascii=False)
        except ValueError:
            s["config_json"] = "{}"
    rules = q("SELECT * FROM rules ORDER BY rtype, priority")
    return jsonify(shops=shops, rules=rules, paused=get_setting("automation_paused", False))


@bp.post("/shops/<int:sid>/toggle")
def toggle_shop(sid):
    x("UPDATE shops SET enabled=1-enabled WHERE id=?", (sid,))
    return jsonify(ok=True)


@bp.post("/rules/<int:rid>")
def update_rule(rid):
    d = request.json or {}
    try:
        params = json.dumps(json.loads(d["params_json"]), ensure_ascii=False)
    except Exception:
        return jsonify(ok=False, msg="参数不是合法 JSON"), 400
    x("UPDATE rules SET params_json=?, enabled=? WHERE id=?", (params, int(d.get("enabled", 1)), rid))
    log_event("system", f"规则 #{rid} 已更新")
    return jsonify(ok=True)


@bp.post("/control/pause")
def pause():
    scheduler.pause(True)
    return jsonify(ok=True)


@bp.post("/control/resume")
def resume():
    scheduler.pause(False)
    return jsonify(ok=True)
