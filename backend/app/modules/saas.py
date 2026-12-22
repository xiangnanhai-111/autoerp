"""SaaS 客户开通与套餐骨架（商业化第二阶段，先行可演示版）。

跃航当前是单实例 SQLite 设计：本模块先做「一个企业工作空间」的开通、
试用、套餐订阅、配额与订单量计量、续费/到期处理，不改动现有业务表、
不做多租户数据隔离（真多租户需评估隔离方案后再做，避免破坏单租户数据）。
计量口径：月订单量按 orders.platform_no 去重计数（防重复同步重复计费）；
店铺数=启用店铺，用户数=启用 rbac 用户。超额只提示不拦截业务（试点期）。
价格为建议占位，需结合试点数据再定，不要当作正式售价宣传。

第五阶段续费流程：到期前 7 天站内待办+告警提醒、续费账单生成、登记支付
续期恢复；到期后非管理员只读（写操作拦截，可导出数据、可提工单、可续费），
平台管理员豁免并可手动延期，避免把自己锁死。无真实支付渠道，登记支付
为线下收款记录。
"""
import json

from flask import Blueprint, Response, jsonify, request, session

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
    days_left = round((sub["end_at"] - now()) / 86400, 1) if sub and sub["end_at"] else None
    return jsonify(workspace=ws, subscription=sub, plan=plan, usage=usage, expired=expired,
                   readonly=expired, renewal_due=bool(days_left is not None and days_left <= 7),
                   days_left=days_left,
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
    """到期处理：过期订阅置 EXPIRED 并提醒（到期只读由 _readonly_guard 执行）。"""
    ws = _ensure()
    sub = _sub(ws["id"])
    if sub and sub["end_at"] and sub["end_at"] < now() and sub["status"] != "EXPIRED":
        x("UPDATE saas_subscription SET status='EXPIRED' WHERE id=?", (sub["id"],))
        x("UPDATE saas_workspace SET status='EXPIRED' WHERE id=?", (ws["id"],))
        x("INSERT INTO alerts(ts,level,atype,title,detail) VALUES(?,?,?,?,?)",
          (now(), "HIGH", "saas_expired", "订阅已到期", "非管理员进入只读模式，可导出数据，续费后恢复"))
        return jsonify(ok=True, expired=True)
    return jsonify(ok=True, expired=False)


# ---------------- 第五阶段：续费 / 到期只读 / 导出 / 管理员延期 ----------------
RENEW_REMIND_DAYS = 7
# 到期只读时仍放行的写路径：续费链路 + 工单 + 登录登出
_READONLY_ALLOW = ("/api/login", "/api/logout", "/api/rbac/login", "/api/rbac/logout",
                   "/api/saas/renew", "/api/saas/subscribe", "/api/saas/extend",
                   "/api/support/tickets")


def _is_admin(sess):
    return sess.get("user") == "admin" or sess.get("role") == "admin"


def is_expired():
    try:
        ws = q("SELECT id FROM saas_workspace ORDER BY id LIMIT 1", one=True)
        if not ws:
            return False
        sub = _sub(ws["id"])
        return bool(sub and sub["end_at"] and sub["end_at"] < now())
    except Exception:
        return False


def _readonly_guard(req, sess):
    """到期只读：非管理员写操作拦截；读/导出/续费/工单放行，管理员豁免。"""
    if req.method in ("GET", "HEAD", "OPTIONS") or not req.path.startswith("/api/"):
        return None
    if _is_admin(sess) or req.path.startswith(_READONLY_ALLOW) \
            or "/bills/" in req.path and req.path.endswith("/pay"):
        return None
    if is_expired():
        return jsonify(ok=False, expired=True,
                       msg="订阅已到期，当前为只读模式：可查看和导出数据，续费后恢复全部功能"), 403
    return None


HOOKS = {"before_request": _readonly_guard}


def check_renewals():
    """到期前提醒 + 到期处理（定时任务，待办幂等不重复刷）。"""
    from . import workflow
    ws = _ensure()
    sub = _sub(ws["id"])
    if not sub or not sub["end_at"]:
        return {"reminded": 0, "expired": False}
    days_left = (sub["end_at"] - now()) / 86400
    reminded = 0
    if 0 < days_left <= RENEW_REMIND_DAYS:
        before = q("SELECT id FROM wf_todos WHERE source='saas_renewal' AND source_id=? AND status='OPEN'",
                   (sub["id"],), one=True)
        workflow.create_todo(f"订阅 {days_left:.0f} 天后到期，请续费",
                             "在「客户与套餐」生成续费账单，登记支付后自动续期",
                             kind="saas", source="saas_renewal", source_id=sub["id"],
                             role="admin", priority="high",
                             due_hours=max(1, int(days_left * 24)))
        if not before:
            x("INSERT INTO alerts(ts,level,atype,title,detail) VALUES(?,?,?,?,?)",
              (now(), "HIGH", "saas_renewal", "订阅即将到期",
               f"剩余 {days_left:.1f} 天，请提前续费"))
            reminded = 1
    expired = days_left <= 0
    if expired and sub["status"] != "EXPIRED":
        x("UPDATE saas_subscription SET status='EXPIRED' WHERE id=?", (sub["id"],))
        x("UPDATE saas_workspace SET status='EXPIRED' WHERE id=?", (ws["id"],))
        x("INSERT INTO alerts(ts,level,atype,title,detail) VALUES(?,?,?,?,?)",
          (now(), "HIGH", "saas_expired", "订阅已到期",
           "非管理员进入只读模式，可导出数据，续费后恢复"))
        workflow.create_todo("订阅已到期，请续费恢复",
                             "到期只读中：可导出数据，续费登记支付后自动恢复",
                             kind="saas", source="saas_expired", source_id=sub["id"],
                             role="admin", priority="high", due_hours=24)
    return {"reminded": reminded, "expired": expired, "days_left": round(days_left, 1)}


JOBS = [("saas_renewal_check", 3600, check_renewals)]


@bp.post("/renew")
def renew():
    """续费：按当前套餐（或指定套餐）生成续费账单，登记支付后续期恢复。"""
    ws = _ensure()
    sub = _sub(ws["id"])
    d = request.get_json(silent=True) or {}
    plan_code = d.get("plan_code") or (sub["plan_code"] if sub else "growth")
    plan = q("SELECT * FROM saas_plans WHERE code=?", (plan_code,), one=True)
    if not plan:
        return jsonify(ok=False, msg="套餐不存在"), 400
    months = max(1, int(d.get("months") or 1))
    import time
    bid = x("""INSERT INTO saas_bills(workspace_id,plan_code,amount,period,created_at)
               VALUES(?,?,?,?,?)""",
            (ws["id"], plan_code, plan["price_month"] * months,
             time.strftime("%Y-%m", time.localtime()), now()))
    log_event("saas", f"续费账单 #{bid} 已生成：{plan_code} {months} 个月")
    return jsonify(ok=True, bill_id=bid, amount=plan["price_month"] * months, months=months)


@bp.post("/extend")
def extend():
    """平台管理员手动延期（试点期线下收款/赠送天数），管理员专属。"""
    if not _is_admin(session):
        return jsonify(ok=False, msg="仅平台管理员可手动延期"), 403
    ws = _ensure()
    sub = _sub(ws["id"])
    d = request.get_json(silent=True) or {}
    days = max(1, int(d.get("days") or 30))
    base = max(now(), sub["end_at"] or now()) if sub else now()
    plan_code = sub["plan_code"] if sub else "growth"
    x("""INSERT INTO saas_subscription(workspace_id,plan_code,status,start_at,end_at,created_at)
         VALUES(?,?,'ACTIVE',?,?,?)""",
      (ws["id"], plan_code, now(), base + days * 86400, now()))
    x("UPDATE saas_workspace SET status='ACTIVE' WHERE id=?", (ws["id"],))
    log_event("saas", f"管理员手动延期 {days} 天")
    return jsonify(ok=True, days=days)


@bp.get("/export.csv")
def export_csv():
    """数据导出（到期只读期也可用）：店铺/商品/订单汇总 CSV。"""
    lines = ["类型,编号,名称,状态,金额,时间"]
    for s in q("SELECT * FROM shops ORDER BY id"):
        lines.append(f"店铺,{s['code']},{s['name']},{'启用' if s['enabled'] else '停用'},,")
    for p in q("SELECT * FROM products ORDER BY id LIMIT 500"):
        lines.append(f"商品,{p['sku']},{p['name']},,{p['price']},")
    for o in q("SELECT * FROM orders ORDER BY id DESC LIMIT 1000"):
        lines.append(f"订单,{o['platform_no']},,{o['status']},{o['amount']},{o['created_at']}")
    return Response("\n".join(lines), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=yuehang-export.csv"})


@bp.post("/renewal_check")
def renewal_check():
    return jsonify(ok=True, **check_renewals())



def seed_demo():
    _ensure()
