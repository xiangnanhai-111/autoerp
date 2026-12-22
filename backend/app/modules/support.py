"""支持工单（SaaS 商业化第五阶段：试点服务交付）。

客户提交工单（分类/优先级/关联订单店铺）→ 自动进统一待办（workflow，
运营角色受理）→ 分派/回复/处理历史 → 超时提醒进告警 → 解决后满意度评分关闭。
单实例试点期：工单由登录用户提交，运营在同一系统处理；真多租户后按
workspace 隔离（见 docs/MULTI_TENANT.md）。
"""
from flask import Blueprint, jsonify, request, session

from ..db import log_event, now, q, x
from . import workflow

MODULE = {"key": "support", "label": "支持工单", "icon": "🎧", "order": 5}

SCHEMA = """
CREATE TABLE IF NOT EXISTS support_tickets(
  id INTEGER PRIMARY KEY, title TEXT, detail TEXT DEFAULT '',
  category TEXT DEFAULT '其他', priority TEXT DEFAULT 'normal',
  status TEXT DEFAULT 'OPEN', requester TEXT DEFAULT '', contact TEXT DEFAULT '',
  shop_id INTEGER, order_no TEXT DEFAULT '', order_id INTEGER,
  assignee TEXT DEFAULT '', todo_id INTEGER,
  sla_due_at REAL, first_reply_at REAL, resolved_at REAL, closed_at REAL,
  satisfaction INTEGER, satisfaction_note TEXT DEFAULT '',
  remind_count INTEGER DEFAULT 0, last_remind_at REAL,
  created_at REAL, updated_at REAL);
CREATE INDEX IF NOT EXISTS idx_support_status ON support_tickets(status, priority);
CREATE TABLE IF NOT EXISTS support_ticket_history(
  id INTEGER PRIMARY KEY, ticket_id INTEGER, ts REAL, actor TEXT,
  action TEXT, note TEXT DEFAULT '');
"""

bp = Blueprint("m_support", __name__, url_prefix="/api/support")

CATEGORIES = ["订单履约", "商品铺货", "财务结算", "账号与套餐", "平台接入", "其他"]
# 优先级 → SLA 处理时限（小时）
SLA_HOURS = {"urgent": 4, "high": 24, "normal": 48, "low": 72}
PRIORITY_LABEL = {"urgent": "紧急", "high": "高", "normal": "普通", "low": "低"}
OPEN_STATUSES = ("OPEN", "PROCESSING", "WAITING")


def _user():
    try:
        return session.get("user") or "admin"
    except RuntimeError:
        return "system"


def _hist(tid, action, note="", actor=None):
    x("INSERT INTO support_ticket_history(ticket_id,ts,actor,action,note) VALUES(?,?,?,?,?)",
      (tid, now(), actor or _user(), action, note))
    x("UPDATE support_tickets SET updated_at=? WHERE id=?", (now(), tid))


def _get(tid):
    return q("SELECT * FROM support_tickets WHERE id=?", (tid,), one=True)


def _decorate(t):
    t = dict(t)
    t["priority_label"] = PRIORITY_LABEL.get(t["priority"], t["priority"])
    t["overdue"] = bool(t["status"] in OPEN_STATUSES and t["sla_due_at"]
                        and t["sla_due_at"] < now())
    if t.get("shop_id"):
        s = q("SELECT name,platform FROM shops WHERE id=?", (t["shop_id"],), one=True)
        t["shop_name"] = s["name"] if s else ""
        t["shop_platform"] = s["platform"] if s else ""
    return t


@bp.get("/overview")
def overview():
    rows = q("SELECT status, COUNT(*) n FROM support_tickets GROUP BY status")
    by = {r["status"]: r["n"] for r in rows}
    overdue = q("""SELECT COUNT(*) n FROM support_tickets
                   WHERE status IN ('OPEN','PROCESSING','WAITING') AND sla_due_at<?""",
                (now(),), one=True)["n"]
    sat = q("""SELECT AVG(satisfaction) a, COUNT(satisfaction) n FROM support_tickets
               WHERE satisfaction IS NOT NULL""", one=True)
    return jsonify(open=by.get("OPEN", 0), processing=by.get("PROCESSING", 0),
                   waiting=by.get("WAITING", 0), resolved=by.get("RESOLVED", 0),
                   closed=by.get("CLOSED", 0), overdue=overdue,
                   satisfaction_avg=round(sat["a"], 1) if sat["a"] else None,
                   satisfaction_n=sat["n"], categories=CATEGORIES)


@bp.get("/tickets")
def tickets():
    status = request.args.get("status", "")
    sql = "SELECT * FROM support_tickets"
    args = []
    if status:
        sql += " WHERE status=?"
        args.append(status)
    rows = q(sql + " ORDER BY CASE priority WHEN 'urgent' THEN 0 WHEN 'high' THEN 1 "
                   "WHEN 'normal' THEN 2 ELSE 3 END, id DESC LIMIT 200", args)
    shops = q("SELECT id,name,platform,adapter FROM shops WHERE enabled=1 ORDER BY id")
    return jsonify(rows=[_decorate(t) for t in rows], shops=shops, categories=CATEGORIES)


@bp.post("/tickets")
def ticket_create():
    d = request.get_json(force=True) or {}
    title = (d.get("title") or "").strip()
    if not title:
        return jsonify(ok=False, msg="请填写工单标题"), 400
    category = d.get("category") if d.get("category") in CATEGORIES else "其他"
    priority = d.get("priority") if d.get("priority") in SLA_HOURS else "normal"
    order_no = (d.get("order_no") or "").strip()
    order_id, shop_id = None, d.get("shop_id") or None
    if order_no:
        o = q("SELECT id,shop_id FROM orders WHERE platform_no=?", (order_no,), one=True)
        if o:
            order_id, shop_id = o["id"], shop_id or o["shop_id"]
    tid = x("""INSERT INTO support_tickets(title,detail,category,priority,requester,contact,
               shop_id,order_no,order_id,sla_due_at,created_at,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
            (title, d.get("detail", ""), category, priority, _user(),
             d.get("contact", ""), shop_id, order_no, order_id,
             now() + SLA_HOURS[priority] * 3600, now(), now()))
    # 复用统一待办：运营角色受理，SLA 即待办期限
    todo_id = workflow.create_todo(
        f"工单 #{tid}：{title}",
        f"[{category}/{PRIORITY_LABEL[priority]}] {d.get('detail','')}"
        + (f"（关联订单 {order_no}）" if order_no else ""),
        kind="support", source="support_ticket", source_id=tid,
        role="ops", priority="high" if priority in ("urgent", "high") else "normal",
        due_hours=SLA_HOURS[priority])
    x("UPDATE support_tickets SET todo_id=? WHERE id=?", (todo_id, tid))
    _hist(tid, "提交", f"分类 {category}，优先级 {PRIORITY_LABEL[priority]}，已进运营待办")
    log_event("support", f"新工单 #{tid}：{title}")
    return jsonify(ok=True, id=tid, todo_id=todo_id)


@bp.get("/tickets/<int:tid>")
def ticket_detail(tid):
    t = _get(tid)
    if not t:
        return jsonify(ok=False, msg="工单不存在"), 404
    return jsonify(row=_decorate(t),
                   history=q("SELECT * FROM support_ticket_history WHERE ticket_id=? ORDER BY id",
                             (tid,)))


@bp.post("/tickets/<int:tid>/assign")
def ticket_assign(tid):
    t = _get(tid)
    if not t:
        return jsonify(ok=False, msg="工单不存在"), 404
    d = request.get_json(force=True) or {}
    assignee = (d.get("assignee") or "").strip()
    if not assignee:
        return jsonify(ok=False, msg="请填写受理人"), 400
    x("UPDATE support_tickets SET assignee=?, status=CASE WHEN status='OPEN' THEN 'PROCESSING' ELSE status END WHERE id=?",
      (assignee, tid))
    if t["todo_id"]:
        x("UPDATE wf_todos SET assignee=? WHERE id=? AND status='OPEN'", (assignee, t["todo_id"]))
    _hist(tid, "分派", f"受理人：{assignee}")
    return jsonify(ok=True)


@bp.post("/tickets/<int:tid>/reply")
def ticket_reply(tid):
    t = _get(tid)
    if not t:
        return jsonify(ok=False, msg="工单不存在"), 404
    d = request.get_json(force=True) or {}
    note = (d.get("note") or "").strip()
    if not note:
        return jsonify(ok=False, msg="请填写回复内容"), 400
    status = d.get("status") if d.get("status") in ("PROCESSING", "WAITING") else "PROCESSING"
    x("""UPDATE support_tickets SET status=?,
         first_reply_at=COALESCE(first_reply_at,?) WHERE id=?""", (status, now(), tid))
    _hist(tid, "回复", note)
    return jsonify(ok=True)


@bp.post("/tickets/<int:tid>/resolve")
def ticket_resolve(tid):
    t = _get(tid)
    if not t:
        return jsonify(ok=False, msg="工单不存在"), 404
    d = request.get_json(silent=True) or {}
    x("UPDATE support_tickets SET status='RESOLVED', resolved_at=? WHERE id=?", (now(), tid))
    if t["todo_id"]:
        x("""UPDATE wf_todos SET status='DONE', done_at=?, done_by=? WHERE id=? AND status='OPEN'""",
          (now(), _user(), t["todo_id"]))
    _hist(tid, "已解决", d.get("note", ""))
    return jsonify(ok=True)


@bp.post("/tickets/<int:tid>/close")
def ticket_close(tid):
    """关闭 + 满意度（1-5，可选）。未解决也可由提交人/运营直接关闭。"""
    t = _get(tid)
    if not t:
        return jsonify(ok=False, msg="工单不存在"), 404
    d = request.get_json(silent=True) or {}
    sat = d.get("satisfaction")
    sat = max(1, min(5, int(sat))) if sat else None
    x("""UPDATE support_tickets SET status='CLOSED', closed_at=?,
         satisfaction=COALESCE(?,satisfaction), satisfaction_note=? WHERE id=?""",
      (now(), sat, d.get("note", ""), tid))
    if t["todo_id"]:
        x("""UPDATE wf_todos SET status='DONE', done_at=?, done_by=? WHERE id=? AND status='OPEN'""",
          (now(), _user(), t["todo_id"]))
    _hist(tid, "关闭", f"满意度 {sat} 星" if sat else (d.get("note") or ""))
    return jsonify(ok=True)


def remind_overdue_tickets():
    """超时工单提醒：进告警 + 历史记录，每张工单每天最多提醒一次（幂等节流）。"""
    reminded = 0
    for t in q("""SELECT * FROM support_tickets
                  WHERE status IN ('OPEN','PROCESSING','WAITING') AND sla_due_at<?
                    AND (last_remind_at IS NULL OR last_remind_at<?)""",
               (now(), now() - 86400)):
        x("""UPDATE support_tickets SET remind_count=remind_count+1, last_remind_at=?
             WHERE id=?""", (now(), t["id"]))
        x("INSERT INTO alerts(ts,level,atype,title,detail) VALUES(?,?,?,?,?)",
          (now(), "HIGH" if t["priority"] in ("urgent", "high") else "MEDIUM",
           "support_overdue", f"工单 #{t['id']} 已超时", t["title"]))
        _hist(t["id"], "超时提醒", "已超过 SLA 处理时限", actor="system")
        reminded += 1
    return reminded


@bp.post("/remind_overdue")
def remind_overdue():
    return jsonify(ok=True, reminded=remind_overdue_tickets())


JOBS = [("support_overdue_remind", 3600, remind_overdue_tickets)]


def seed_demo():
    if q("SELECT COUNT(*) n FROM support_tickets", one=True)["n"]:
        return
    tid = x("""INSERT INTO support_tickets(title,detail,category,priority,requester,
               sla_due_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)""",
            ("演示工单：Ozon 订单同步延迟", "演示数据，可分派/回复/解决/关闭走通全流程",
             "平台接入", "normal", "demo", now() + 48 * 3600, now(), now()))
    todo_id = workflow.create_todo(f"工单 #{tid}：演示工单：Ozon 订单同步延迟",
                                   "演示数据", kind="support", source="support_ticket",
                                   source_id=tid, role="ops", due_hours=48)
    x("UPDATE support_tickets SET todo_id=? WHERE id=?", (todo_id, tid))
    _hist(tid, "提交", "演示工单", actor="demo")
