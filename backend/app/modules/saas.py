"""SaaS 客户开通与套餐骨架（商业化第二阶段，先行可演示版）。

跃航当前是单实例 SQLite 设计：本模块先做「一个企业工作空间」的开通、
试用、套餐订阅、配额与订单量计量、续费/到期处理，不改动现有业务表、
不做多租户数据隔离（真多租户需评估隔离方案后再做，避免破坏单租户数据）。
计量口径：月订单量按 orders.platform_no 去重计数（防重复同步重复计费）；
店铺数=启用店铺，用户数=启用 rbac 用户。超额只提示不拦截业务（试点期）。
价格为建议占位，需结合试点数据再定，不要当作正式售价宣传。
"""
import json

from flask import Blueprint, jsonify, request, session

from ..db import log_event, now, q, x

MODULE = {"key": "saas", "label": "客户与套餐", "icon": "🏢", "order": 3}

SCHEMA = """
CREATE TABLE IF NOT EXISTS saas_workspace(
  id INTEGER PRIMARY KEY, name TEXT, contact TEXT DEFAULT '', status TEXT DEFAULT 'TRIAL',
  created_at REAL);
CREATE TABLE IF NOT EXISTS saas_plans(
  id INTEGER PRIMARY KEY, code TEXT UNIQUE, name TEXT, price_month REAL DEFAULT 0,
  max_shops INTEGER, max_users INTEGER, max_orders_month INTEGER, features TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS saas_subscription(
  id INTEGER PRIMARY KEY, workspace_id INTEGER, plan_code TEXT, status TEXT DEFAULT 'TRIAL',
  start_at REAL, end_at REAL, created_at REAL);
CREATE TABLE IF NOT EXISTS saas_bills(
  id INTEGER PRIMARY KEY, workspace_id INTEGER, plan_code TEXT, amount REAL,
  period TEXT, status TEXT DEFAULT 'UNPAID', created_at REAL, paid_at REAL);
"""

bp = Blueprint("m_saas", __name__, url_prefix="/api/saas")

PLANS = [
    ("starter", "入门版", 299, 3, 5, 1000, "商品/订单/库存/基础对账"),
    ("growth", "成长版", 899, 10, 20, 10000, "采购匹配/批量铺货/利润分析/自动化"),
    ("enterprise", "企业版", 0, 999, 999, 999999, "协商容量/复杂审批/专属支持"),
]
TRIAL_DAYS = 14


def _ensure():
    for code, name, price, shops, users, orders, feats in PLANS:
        x("""INSERT OR IGNORE INTO saas_plans(code,name,price_month,max_shops,max_users,max_orders_month,features)
             VALUES(?,?,?,?,?,?,?)""", (code, name, price, shops, users, orders, feats))
    ws = q("SELECT * FROM saas_workspace ORDER BY id LIMIT 1", one=True)
    if not ws:
        wid = x("INSERT INTO saas_workspace(name,status,created_at) VALUES('演示企业','TRIAL',?)", (now(),))
        x("""INSERT INTO saas_subscription(workspace_id,plan_code,status,start_at,end_at,created_at)
             VALUES(?,'growth','TRIAL',?,?,?)""", (wid, now(), now() + TRIAL_DAYS * 86400, now()))
        ws = q("SELECT * FROM saas_workspace WHERE id=?", (wid,), one=True)
    return ws


def _sub(ws_id):
    return q("SELECT * FROM saas_subscription WHERE workspace_id=? ORDER BY id DESC LIMIT 1",
             (ws_id,), one=True)


def _usage():
    import time
    lt = time.localtime()
    month_start = time.mktime((lt.tm_year, lt.tm_mon, 1, 0, 0, 0, 0, 0, -1))
    orders = q("""SELECT COUNT(DISTINCT platform_no) n FROM orders WHERE created_at>=?""",
               (month_start,), one=True)["n"]
    shops = q("SELECT COUNT(*) n FROM shops WHERE enabled=1", one=True)["n"]
    try:
        users = q("SELECT COUNT(*) n FROM rbac_users WHERE enabled=1", one=True)["n"]
    except Exception:
        users = 1
    return {"orders_month": orders, "shops": shops, "users": users}


@bp.get("/overview")
def overview():
    ws = _ensure()
    sub = _sub(ws["id"])
    plan = q("SELECT * FROM saas_plans WHERE code=?", (sub["plan_code"],), one=True) if sub else None
    usage = _usage()
    expired = bool(sub and sub["end_at"] and sub["end_at"] < now())
    return jsonify(workspace=ws, subscription=sub, plan=plan, usage=usage, expired=expired,
                   days_left=round((sub["end_at"] - now()) / 86400, 1) if sub and sub["end_at"] else None,
                   plans=q("SELECT * FROM saas_plans ORDER BY price_month"),
                   bills=q("SELECT * FROM saas_bills ORDER BY id DESC LIMIT 20"))


@bp.post("/workspace")
def workspace_update():
    ws = _ensure()
    d = request.get_json(force=True) or {}
    x("UPDATE saas_workspace SET name=?, contact=? WHERE id=?",
      (d.get("name") or ws["name"], d.get("contact", ws["contact"]), ws["id"]))
    return jsonify(ok=True)


@bp.post("/subscribe")
def subscribe():
    """转付费/换套餐：生成账单（记录），支付登记后生效延长。演示流程，无真实支付。"""
    ws = _ensure()
    d = request.get_json(force=True) or {}
    plan = q("SELECT * FROM saas_plans WHERE code=?", (d.get("plan_code"),), one=True)
    if not plan:
        return jsonify(ok=False, msg="套餐不存在"), 400
    months = max(1, int(d.get("months") or 1))
    import time
    period = time.strftime("%Y-%m", time.localtime())
    bid = x("""INSERT INTO saas_bills(workspace_id,plan_code,amount,period,created_at)
               VALUES(?,?,?,?,?)""",
            (ws["id"], plan["code"], plan["price_month"] * months, period, now()))
    return jsonify(ok=True, bill_id=bid, amount=plan["price_month"] * months, months=months)


@bp.post("/bills/<int:bid>/pay")
def bill_pay(bid):
    """登记支付（演示/线下收款登记，不接真实支付渠道）→ 订阅生效/续期。"""
    d = request.get_json(silent=True) or {}
    bill = q("SELECT * FROM saas_bills WHERE id=? AND status='UNPAID'", (bid,), one=True)
    if not bill:
        return jsonify(ok=False, msg="账单不存在或已付"), 404
    months = max(1, int(d.get("months") or 1))
    sub = _sub(bill["workspace_id"])
    base = max(now(), sub["end_at"] or now()) if sub and sub["status"] == "ACTIVE" else now()
    x("UPDATE saas_bills SET status='PAID', paid_at=? WHERE id=?", (now(), bid))
    x("""INSERT INTO saas_subscription(workspace_id,plan_code,status,start_at,end_at,created_at)
         VALUES(?,?,'ACTIVE',?,?,?)""",
      (bill["workspace_id"], bill["plan_code"], now(), base + months * 30 * 86400, now()))
    x("UPDATE saas_workspace SET status='ACTIVE' WHERE id=?", (bill["workspace_id"],))
    log_event("saas", f"订阅生效：{bill['plan_code']} {months} 个月（账单 #{bid} 登记支付）")
    return jsonify(ok=True)


@bp.post("/expire_check")
def expire_check():
    """到期处理：过期订阅置 EXPIRED 并提醒（只读/导出规则试点期不强制拦截）。"""
    ws = _ensure()
    sub = _sub(ws["id"])
    if sub and sub["end_at"] and sub["end_at"] < now() and sub["status"] != "EXPIRED":
        x("UPDATE saas_subscription SET status='EXPIRED' WHERE id=?", (sub["id"],))
        x("UPDATE saas_workspace SET status='EXPIRED' WHERE id=?", (ws["id"],))
        x("INSERT INTO alerts(ts,level,atype,title,detail) VALUES(?,?,?,?,?)",
          (now(), "HIGH", "saas_expired", "订阅已到期", "请续费恢复服务（试点期不拦截业务）"))
        return jsonify(ok=True, expired=True)
    return jsonify(ok=True, expired=False)


def seed_demo():
    _ensure()
