"""统一待办与审批 + 单据关联 + 采购三单匹配（SaaS 商业化第一阶段）。

补齐原系统缺口（复用现有模块，不推倒）：
- 原待办只有 AI 员工 agent_tasks、告警 alerts：无分派/期限/历史。
  本模块 wf_todos 统一承接：手工待办、采购审批、匹配异常、存量异常同步。
- 原采购确认是 SUGGESTED→place 单步：本模块加多级审批（金额分级）、
  代理人、超时提醒、完整处理历史，终审通过才调用 purchasing.place 下单。
- 原收货是 receive_due 到期整单自动入库：本模块加分批收货登记（wf_receipts），
  入库走 inventory.inbound 原流程；供应商账单登记 + 三单匹配
  （采购单 / 收货单 / 供应商账单），数量或价格差异进待办，
  匹配通过生成应付记录（wf_payables，付款登记为记录，不执行真实打款）。
- 采购计划（wf_plans）：近 30 天销量 + 库存 + 在途试算，确认后生成采购单并走审批。
- 单据追踪：计划→采购单→收货→账单→匹配→应付 全链路一页可查（wf_doc_links 关联）。

真实平台/银行未联调：这里只做系统内单据与记录，不宣称真实业务已上线。
"""
import json

from flask import Blueprint, jsonify, request, session

from ..db import log_event, now, q, x
from ..services import inventory as invsvc
from ..services import purchasing

MODULE = {"key": "workflow", "label": "待办审批", "icon": "✅", "order": 4}

SCHEMA = """
CREATE TABLE IF NOT EXISTS wf_todos(
  id INTEGER PRIMARY KEY, title TEXT, detail TEXT DEFAULT '', kind TEXT DEFAULT 'manual',
  source TEXT DEFAULT '', source_id INTEGER DEFAULT 0, assignee TEXT DEFAULT '',
  role TEXT DEFAULT '', status TEXT DEFAULT 'OPEN', priority TEXT DEFAULT 'normal',
  due_at REAL, created_at REAL, done_at REAL, done_by TEXT DEFAULT '',
  remind_count INTEGER DEFAULT 0, last_remind_at REAL);
CREATE UNIQUE INDEX IF NOT EXISTS idx_wf_todos_src ON wf_todos(source, source_id)
  WHERE source<>'' AND status='OPEN';
CREATE INDEX IF NOT EXISTS idx_wf_todos_status ON wf_todos(status, assignee);
CREATE TABLE IF NOT EXISTS wf_todo_history(
  id INTEGER PRIMARY KEY, todo_id INTEGER, ts REAL, actor TEXT, action TEXT, note TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS wf_approvals(
  id INTEGER PRIMARY KEY, biz_type TEXT, biz_id INTEGER, title TEXT, amount REAL DEFAULT 0,
  status TEXT DEFAULT 'PENDING', current_step INTEGER DEFAULT 1, steps_json TEXT DEFAULT '[]',
  created_by TEXT DEFAULT '', created_at REAL, decided_at REAL);
CREATE TABLE IF NOT EXISTS wf_approval_history(
  id INTEGER PRIMARY KEY, approval_id INTEGER, ts REAL, actor TEXT, step INTEGER,
  action TEXT, note TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS wf_delegates(
  id INTEGER PRIMARY KEY, user TEXT, delegate TEXT, start_at REAL, end_at REAL,
  reason TEXT DEFAULT '', created_at REAL);
CREATE TABLE IF NOT EXISTS wf_plans(
  id INTEGER PRIMARY KEY, status TEXT DEFAULT 'DRAFT', supplier_id INTEGER,
  total_cost REAL DEFAULT 0, created_by TEXT DEFAULT '', created_at REAL, po_id INTEGER);
CREATE TABLE IF NOT EXISTS wf_plan_items(
  id INTEGER PRIMARY KEY, plan_id INTEGER, product_id INTEGER, qty INTEGER,
  cost REAL, sold30 INTEGER DEFAULT 0, avail INTEGER DEFAULT 0, inbound INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS wf_receipts(
  id INTEGER PRIMARY KEY, po_id INTEGER, status TEXT DEFAULT 'DONE',
  received_by TEXT DEFAULT '', created_at REAL, note TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS wf_receipt_items(
  id INTEGER PRIMARY KEY, receipt_id INTEGER, product_id INTEGER, qty INTEGER);
CREATE TABLE IF NOT EXISTS wf_supplier_bills(
  id INTEGER PRIMARY KEY, po_id INTEGER, supplier_id INTEGER, bill_no TEXT DEFAULT '',
  total REAL DEFAULT 0, status TEXT DEFAULT 'OPEN', created_by TEXT DEFAULT '', created_at REAL);
CREATE TABLE IF NOT EXISTS wf_supplier_bill_items(
  id INTEGER PRIMARY KEY, bill_id INTEGER, product_id INTEGER, qty INTEGER, price REAL);
CREATE TABLE IF NOT EXISTS wf_matches(
  id INTEGER PRIMARY KEY, po_id INTEGER, bill_id INTEGER, status TEXT DEFAULT 'OK',
  detail_json TEXT DEFAULT '[]', created_at REAL, resolved_at REAL, resolved_by TEXT DEFAULT '');
CREATE TABLE IF NOT EXISTS wf_payables(
  id INTEGER PRIMARY KEY, po_id INTEGER, bill_id INTEGER, supplier_id INTEGER,
  amount REAL, status TEXT DEFAULT 'OPEN', due_at REAL, paid_at REAL,
  paid_by TEXT DEFAULT '', created_at REAL);
CREATE TABLE IF NOT EXISTS wf_doc_links(
  id INTEGER PRIMARY KEY, from_type TEXT, from_id INTEGER, to_type TEXT, to_id INTEGER,
  rel TEXT DEFAULT '', created_at REAL);
CREATE UNIQUE INDEX IF NOT EXISTS idx_wf_doc_links ON wf_doc_links(from_type,from_id,to_type,to_id,rel);
"""

bp = Blueprint("m_workflow", __name__, url_prefix="/api/workflow")

# 金额分级：<=AUTO 直接下单沿用原阈值逻辑；审批步：运营确认，超 FINANCE_LIMIT 加财务复核
FINANCE_LIMIT = 10000
TODO_DUE_HOURS = 48


def _user():
    try:
        return session.get("user") or "admin"
    except RuntimeError:  # seed/定时任务无请求上下文
        return "system"


def _role():
    try:
        return session.get("role") or ("admin" if _user() == "admin" else "viewer")
    except RuntimeError:
        return "admin"


def link(ft, fid, tt, tid, rel=""):
    x("INSERT OR IGNORE INTO wf_doc_links(from_type,from_id,to_type,to_id,rel,created_at) VALUES(?,?,?,?,?,?)",
      (ft, fid, tt, tid, rel, now()))


def _hist(todo_id, actor, action, note=""):
    x("INSERT INTO wf_todo_history(todo_id,ts,actor,action,note) VALUES(?,?,?,?,?)",
      (todo_id, now(), actor, action, note))


def create_todo(title, detail="", kind="manual", source="", source_id=0, assignee="",
                role="", priority="normal", due_hours=TODO_DUE_HOURS):
    """建待办（同 source+source_id 的 OPEN 待办幂等，不重复建）。返回 todo id。"""
    if source:
        old = q("SELECT id FROM wf_todos WHERE source=? AND source_id=? AND status='OPEN'",
                (source, source_id), one=True)
        if old:
            return old["id"]
    tid = x("""INSERT INTO wf_todos(title,detail,kind,source,source_id,assignee,role,priority,due_at,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (title, detail, kind, source, source_id, assignee, role, priority,
             now() + due_hours * 3600, now()))
    _hist(tid, _user(), "创建", f"分派给 {assignee or role or '未分派'}")
    return tid


def _effective_assignees(user):
    """本人 + 当前生效代理关系里被代理的人（代理人能处理被代理人的待办）。"""
    names = {user}
    for r in q("SELECT user FROM wf_delegates WHERE delegate=? AND start_at<=? AND end_at>=?",
               (user, now(), now())):
        names.add(r["user"])
    return names


def _can_handle(todo, user):
    if _role() == "admin":
        return True
    if todo["assignee"] and todo["assignee"] in _effective_assignees(user):
        return True
    return bool(todo["role"] and todo["role"] == _role())


# ---------------------------------------------------------------- 待办
@bp.get("/overview")
def overview():
    me = _user()
    names = list(_effective_assignees(me))
    ph = ",".join("?" * len(names))
    mine = q(f"SELECT COUNT(*) n FROM wf_todos WHERE status='OPEN' AND assignee IN ({ph})",
             names, one=True)["n"]
    overdue = q("SELECT COUNT(*) n FROM wf_todos WHERE status='OPEN' AND due_at<?",
                (now(),), one=True)["n"]
    return jsonify(
        open=q("SELECT COUNT(*) n FROM wf_todos WHERE status='OPEN'", one=True)["n"],
        mine=mine, overdue=overdue,
        approvals=q("SELECT COUNT(*) n FROM wf_approvals WHERE status='PENDING'", one=True)["n"],
        match_exceptions=q("SELECT COUNT(*) n FROM wf_matches WHERE status='EXCEPTION'", one=True)["n"],
        payables_open=round(q("SELECT COALESCE(SUM(amount),0) v FROM wf_payables WHERE status='OPEN'",
                              one=True)["v"], 2))


@bp.get("/todos")
def todos():
    scope = request.args.get("scope", "all")
    status = request.args.get("status", "OPEN")
    rows = q("SELECT * FROM wf_todos WHERE status=? ORDER BY due_at ASC, id DESC LIMIT 200", (status,))
    if scope == "mine":
        names = _effective_assignees(_user())
        rows = [r for r in rows if r["assignee"] in names or (r["role"] and r["role"] == _role())
                or _role() == "admin"]
    for r in rows:
        r["overdue"] = bool(r["status"] == "OPEN" and r["due_at"] and r["due_at"] < now())
    return jsonify(rows=rows, me=_user(), role=_role())


@bp.post("/todos")
def todo_create():
    d = request.get_json(force=True) or {}
    if not (d.get("title") or "").strip():
        return jsonify(ok=False, msg="标题必填"), 400
    tid = create_todo(d["title"].strip(), d.get("detail", ""), assignee=d.get("assignee", ""),
                      role=d.get("role", ""), priority=d.get("priority", "normal"),
                      due_hours=float(d.get("due_hours") or TODO_DUE_HOURS))
    return jsonify(ok=True, id=tid)


@bp.post("/todos/<int:tid>/assign")
def todo_assign(tid):
    d = request.get_json(force=True) or {}
    t = q("SELECT * FROM wf_todos WHERE id=?", (tid,), one=True)
    if not t:
        return jsonify(ok=False, msg="待办不存在"), 404
    x("UPDATE wf_todos SET assignee=?, role=? WHERE id=?",
      (d.get("assignee", ""), d.get("role", t["role"]), tid))
    _hist(tid, _user(), "转派", f"{t['assignee'] or t['role'] or '未分派'} → {d.get('assignee') or d.get('role')}")
    return jsonify(ok=True)


@bp.post("/todos/<int:tid>/done")
def todo_done(tid):
    d = request.get_json(silent=True) or {}
    t = q("SELECT * FROM wf_todos WHERE id=? AND status='OPEN'", (tid,), one=True)
    if not t:
        return jsonify(ok=False, msg="待办不存在或已处理"), 404
    if not _can_handle(t, _user()):
        return jsonify(ok=False, msg="不是你的待办"), 403
    x("UPDATE wf_todos SET status='DONE', done_at=?, done_by=? WHERE id=?", (now(), _user(), tid))
    _hist(tid, _user(), "完成", d.get("note", ""))
    return jsonify(ok=True)


@bp.get("/todos/<int:tid>/history")
def todo_history(tid):
    return jsonify(rows=q("SELECT * FROM wf_todo_history WHERE todo_id=? ORDER BY id", (tid,)))


@bp.post("/sync")
def sync_exceptions():
    """把存量异常汇入统一待办（幂等）：待确认采购单、AI 待确认、已超期待办提醒。
    同时把 workbench 历史收货/发票登记并入 workflow 单据链（双轨统一，幂等）。"""
    synced_docs = sync_workbench_docs()
    n = 0
    for po in q("SELECT * FROM purchase_orders WHERE status='SUGGESTED'"):
        before = q("SELECT COUNT(*) n FROM wf_todos WHERE source='po_confirm' AND source_id=? AND status='OPEN'",
                   (po["id"],), one=True)["n"]
        create_todo(f"采购单 PO-{po['id']} 待确认", f"金额 ¥{po['total_cost']:.0f}，确认后下单",
                    kind="purchase", source="po_confirm", source_id=po["id"], role="ops")
        n += 0 if before else 1
    try:
        for t in q("SELECT * FROM agent_tasks WHERE status='PENDING'"):
            before = q("SELECT COUNT(*) n FROM wf_todos WHERE source='agent_task' AND source_id=? AND status='OPEN'",
                       (t["id"],), one=True)["n"]
            create_todo(f"AI 待确认：{t['title']}", t["detail"], kind="ai",
                        source="agent_task", source_id=t["id"], role="ops", priority="high")
            n += 0 if before else 1
    except Exception:
        pass  # aiagent 模块未加载时跳过
    reminded = remind_overdue()
    return jsonify(ok=True, created=n, reminded=reminded, synced_docs=synced_docs)


def remind_overdue():
    """超时提醒：超期待办生成告警（每条每天最多提醒一次），返回提醒条数。"""
    n = 0
    for t in q("SELECT * FROM wf_todos WHERE status='OPEN' AND due_at<?", (now(),)):
        if t["last_remind_at"] and now() - t["last_remind_at"] < 86400:
            continue
        x("UPDATE wf_todos SET remind_count=remind_count+1, last_remind_at=? WHERE id=?", (now(), t["id"]))
        _hist(t["id"], "system", "超时提醒", f"负责人 {t['assignee'] or t['role'] or '未分派'}")
        x("INSERT INTO alerts(ts,level,atype,title,detail) VALUES(?,?,?,?,?)",
          (now(), "HIGH", "wf_overdue", f"待办超时：{t['title']}",
           f"负责人 {t['assignee'] or t['role'] or '未分派'}，已超时"))
        n += 1
    return n


JOBS = [("wf_overdue_remind", 3600, remind_overdue)]


# ---------------------------------------------------------------- 代理
@bp.get("/delegates")
def delegates():
    return jsonify(rows=q("SELECT * FROM wf_delegates ORDER BY id DESC LIMIT 50"))


@bp.post("/delegates")
def delegate_create():
    d = request.get_json(force=True) or {}
    if not d.get("delegate"):
        return jsonify(ok=False, msg="代理人必填"), 400
    days = float(d.get("days") or 7)
    did = x("INSERT INTO wf_delegates(user,delegate,start_at,end_at,reason,created_at) VALUES(?,?,?,?,?,?)",
            (d.get("user") or _user(), d["delegate"], now(), now() + days * 86400,
             d.get("reason", ""), now()))
    return jsonify(ok=True, id=did)


# ---------------------------------------------------------------- 审批
def start_po_approval(po_id, created_by=""):
    """采购单多级审批：运营确认；金额超 FINANCE_LIMIT 加财务复核。"""
    po = q("SELECT * FROM purchase_orders WHERE id=?", (po_id,), one=True)
    if not po:
        return None
    steps = [{"role": "ops", "label": "运营确认"}]
    if (po["total_cost"] or 0) > FINANCE_LIMIT:
        steps.append({"role": "finance", "label": "财务复核"})
    aid = x("""INSERT INTO wf_approvals(biz_type,biz_id,title,amount,steps_json,created_by,created_at)
               VALUES('purchase',?,?,?,?,?,?)""",
            (po_id, f"采购单 PO-{po_id} 审批", po["total_cost"], json.dumps(steps, ensure_ascii=False),
             created_by or _user(), now()))
    link("approval", aid, "po", po_id, "approves")
    create_todo(f"审批：采购单 PO-{po_id}（{steps[0]['label']}）",
                f"金额 ¥{po['total_cost']:.0f}", kind="approval",
                source="approval", source_id=aid, role=steps[0]["role"], priority="high")
    return aid


@bp.get("/approvals")
def approvals():
    rows = q("SELECT * FROM wf_approvals ORDER BY id DESC LIMIT 100")
    for r in rows:
        r["steps"] = json.loads(r.pop("steps_json") or "[]")
        r["history"] = q("SELECT * FROM wf_approval_history WHERE approval_id=? ORDER BY id", (r["id"],))
    return jsonify(rows=rows, me=_user(), role=_role())


@bp.post("/approvals/<int:aid>/decide")
def approval_decide(aid):
    d = request.get_json(force=True) or {}
    action = d.get("action")  # approve / reject
    a = q("SELECT * FROM wf_approvals WHERE id=? AND status='PENDING'", (aid,), one=True)
    if not a:
        return jsonify(ok=False, msg="审批不存在或已结束"), 404
    steps = json.loads(a["steps_json"] or "[]")
    step = steps[a["current_step"] - 1] if a["current_step"] <= len(steps) else {}
    if _role() != "admin" and step.get("role") != _role():
        return jsonify(ok=False, msg=f"当前步需 {step.get('label')}（{step.get('role')}）处理"), 403
    x("INSERT INTO wf_approval_history(approval_id,ts,actor,step,action,note) VALUES(?,?,?,?,?,?)",
      (aid, now(), _user(), a["current_step"], action, d.get("note", "")))
    # 关掉本步待办
    x("UPDATE wf_todos SET status='DONE',done_at=?,done_by=? WHERE source='approval' AND source_id=? AND status='OPEN'",
      (now(), _user(), aid))
    if action == "reject":
        x("UPDATE wf_approvals SET status='REJECTED',decided_at=? WHERE id=?", (now(), aid))
        if a["biz_type"] == "purchase":
            x("UPDATE purchase_orders SET status='CANCELLED' WHERE id=? AND status='SUGGESTED'", (a["biz_id"],))
        log_event("approval", f"审批驳回：{a['title']}（{_user()}）")
        return jsonify(ok=True, status="REJECTED")
    if a["current_step"] < len(steps):
        nxt = a["current_step"] + 1
        x("UPDATE wf_approvals SET current_step=? WHERE id=?", (nxt, aid))
        create_todo(f"审批：{a['title']}（{steps[nxt-1]['label']}）", f"金额 ¥{a['amount']:.0f}",
                    kind="approval", source="approval", source_id=aid,
                    role=steps[nxt - 1]["role"], priority="high")
        return jsonify(ok=True, status="PENDING", current_step=nxt)
    x("UPDATE wf_approvals SET status='APPROVED',decided_at=? WHERE id=?", (now(), aid))
    if a["biz_type"] == "purchase":
        purchasing.place(a["biz_id"])  # 终审通过才真正下单（复用原流程）
        x("UPDATE wf_todos SET status='DONE',done_at=?,done_by=? WHERE source='po_confirm' AND source_id=? AND status='OPEN'",
          (now(), _user(), a["biz_id"]))
    log_event("approval", f"审批通过：{a['title']}（{_user()}）")
    return jsonify(ok=True, status="APPROVED")


# ---------------------------------------------------------------- 采购计划
@bp.post("/plans/suggest")
def plan_suggest():
    """采购计划试算：近30天销量 + 可用库存 + 在途，生成待确认计划（不直接下单）。"""
    sup = q("SELECT * FROM suppliers ORDER BY id LIMIT 1", one=True)
    if not sup:
        return jsonify(ok=False, msg="无供应商"), 400
    since = now() - 30 * 86400
    # 第四阶段补强：供应商交期/MOQ 参与试算（档案在 finclose 模块，表不存在时回落默认）
    lead_days, moq_default = 7, 1
    try:
        prof = q("SELECT * FROM supplier_profiles WHERE supplier_id=?", (sup["id"],), one=True)
        if prof:
            lead_days = prof["lead_days"] or lead_days
            moq_default = prof["moq"] or 1
    except Exception:
        pass
    lines = []
    for p in q("SELECT * FROM products ORDER BY id"):
        sold = q("""SELECT COALESCE(SUM(oi.qty),0) v FROM order_items oi JOIN orders o ON o.id=oi.order_id
                    WHERE oi.product_id=? AND o.created_at>=? AND o.status NOT IN ('CANCELLED','EXCEPTION')""",
                 (p["id"], since), one=True)["v"]
        avail = invsvc.available_total(p["id"])
        inbound = purchasing.inbound_qty(p["id"])
        import math as _math
        target = max(p["safety_stock"], _math.ceil(sold / 30 * (30 + lead_days)))  # 覆盖30天+交期
        need = int(target - avail - inbound)
        if need > 0:
            moq = moq_default
            try:
                qt = q("""SELECT moq FROM supplier_quotes WHERE supplier_id=? AND product_id=?
                          ORDER BY id DESC LIMIT 1""", (sup["id"], p["id"]), one=True)
                if qt and qt["moq"]:
                    moq = qt["moq"]
            except Exception:
                pass
            if moq and moq > 1:
                need = int(_math.ceil(need / moq) * moq)  # 按最小起订量向上取整
            lines.append((p, need, sold, avail, inbound))
    if not lines:
        return jsonify(ok=True, id=None, msg="库存充足，无需采购")
    total = round(sum(p["cost"] * need for p, need, *_ in lines), 2)
    pid = x("INSERT INTO wf_plans(supplier_id,total_cost,created_by,created_at) VALUES(?,?,?,?)",
            (sup["id"], total, _user(), now()))
    for p, need, sold, avail, inbound in lines:
        x("INSERT INTO wf_plan_items(plan_id,product_id,qty,cost,sold30,avail,inbound) VALUES(?,?,?,?,?,?,?)",
          (pid, p["id"], need, p["cost"], sold, avail, inbound))
    create_todo(f"采购计划 #{pid} 待确认", f"{len(lines)} 个 SKU，约 ¥{total:.0f}",
                kind="plan", source="plan", source_id=pid, role="ops")
    return jsonify(ok=True, id=pid, total=total, lines=len(lines),
                   lead_days=lead_days, moq=moq_default)


@bp.get("/plans")
def plans():
    rows = q("SELECT * FROM wf_plans ORDER BY id DESC LIMIT 50")
    for r in rows:
        r["items"] = q("""SELECT i.*, p.sku, p.name FROM wf_plan_items i JOIN products p ON p.id=i.product_id
                          WHERE i.plan_id=?""", (r["id"],))
    return jsonify(rows=rows)


@bp.post("/plans/<int:pid>/confirm")
def plan_confirm(pid):
    """计划确认 → 生成采购单（SUGGESTED）→ 进入多级审批，不直接下单。"""
    plan = q("SELECT * FROM wf_plans WHERE id=? AND status='DRAFT'", (pid,), one=True)
    if not plan:
        return jsonify(ok=False, msg="计划不存在或已确认"), 404
    items = q("SELECT * FROM wf_plan_items WHERE plan_id=?", (pid,))
    sup = q("SELECT * FROM suppliers WHERE id=?", (plan["supplier_id"],), one=True)
    po = x("""INSERT INTO purchase_orders(supplier_id,status,auto,created_at,expected_at,total_cost)
              VALUES(?,'SUGGESTED',0,?,?,?)""",
           (plan["supplier_id"], now(), now() + (sup["lead_time_min"] if sup else 3) * 60,
            plan["total_cost"]))
    for it in items:
        x("INSERT INTO purchase_items(po_id,product_id,qty,cost) VALUES(?,?,?,?)",
          (po, it["product_id"], it["qty"], it["cost"]))
    x("UPDATE wf_plans SET status='CONFIRMED', po_id=? WHERE id=?", (po, pid))
    link("plan", pid, "po", po, "generates")
    x("UPDATE wf_todos SET status='DONE',done_at=?,done_by=? WHERE source='plan' AND source_id=? AND status='OPEN'",
      (now(), _user(), pid))
    aid = start_po_approval(po)
    log_event("purchase", f"采购计划 #{pid} 确认生成 PO-{po}，进入审批")
    return jsonify(ok=True, po_id=po, approval_id=aid)


# ---------------------------------------------------------------- 收货 / 账单 / 三单匹配 / 应付
@bp.get("/pos")
def pos():
    rows = q("""SELECT po.*, s.name supplier FROM purchase_orders po JOIN suppliers s ON s.id=po.supplier_id
                ORDER BY po.id DESC LIMIT 50""")
    for r in rows:
        r["items"] = _po_items_with_received(r["id"])
    return jsonify(rows=rows)


def _po_items_with_received(po_id):
    rows = q("""SELECT pi.product_id, pi.qty, pi.cost, p.sku, p.name FROM purchase_items pi
                JOIN products p ON p.id=pi.product_id WHERE pi.po_id=?""", (po_id,))
    for r in rows:
        r["received"] = q("""SELECT COALESCE(SUM(ri.qty),0) v FROM wf_receipt_items ri
                             JOIN wf_receipts rc ON rc.id=ri.receipt_id
                             WHERE rc.po_id=? AND ri.product_id=?""",
                          (po_id, r["product_id"]), one=True)["v"]
    return rows



def receive_po_lines(po_id, lines, note="", do_inbound=True):
    """分批收货（统一入口）：lines=[(product_id, qty)]。
    do_inbound=True 时入库走 inventory.inbound；历史单据同步时 False（只补单据链，不重复入库）。
    返回 (ok, msg, receipt_id, status)。"""
    po = q("SELECT * FROM purchase_orders WHERE id=?", (po_id,), one=True)
    if not po or po["status"] not in ("PLACED", "PARTIAL", "RECEIVED"):
        return False, "采购单未下单或已收货完成", None, None
    if po["status"] == "RECEIVED" and do_inbound:
        return False, "采购单已收货完成", None, None
    wh = q("SELECT * FROM warehouses ORDER BY priority LIMIT 1", one=True)
    items = {r["product_id"]: r for r in _po_items_with_received(po_id)}
    clean = []
    for pid, qty in lines:
        pid, qty = int(pid), int(qty)
        if pid not in items or qty <= 0:
            return False, "收货明细不合法", None, None
        if items[pid]["received"] + qty > items[pid]["qty"]:
            return False, f"{items[pid]['sku']} 超收：已收 {items[pid]['received']}/{items[pid]['qty']}", None, None
        clean.append((pid, qty))
    if not clean:
        return False, "无收货明细", None, None
    rid = x("INSERT INTO wf_receipts(po_id,received_by,created_at,note) VALUES(?,?,?,?)",
            (po_id, _user(), now(), note))
    for pid, qty in clean:
        x("INSERT INTO wf_receipt_items(receipt_id,product_id,qty) VALUES(?,?,?)", (rid, pid, qty))
        if do_inbound and wh:
            invsvc.inbound(pid, wh["id"], qty, f"PO-{po_id}/RC-{rid}")
    link("po", po_id, "receipt", rid, "received_by")
    done = all(r["received"] + dict(clean).get(r["product_id"], 0) >= r["qty"]
               for r in items.values())
    status = "RECEIVED" if done else "PARTIAL"
    if po["status"] != "RECEIVED":
        x("UPDATE purchase_orders SET status=?, received_at=? WHERE id=?",
          (status, now() if done else po["received_at"], po_id))
    log_event("purchase", f"PO-{po_id} 收货登记 RC-{rid}（{'全部到货' if done else '部分到货'}）")
    return True, "", rid, status


def register_bill_lines(po_id, lines, bill_no=""):
    """登记供应商账单并三单匹配（统一入口）：lines=[(product_id, qty, price)]。
    返回 (ok, msg, bill_id, match_dict)。"""
    po = q("SELECT * FROM purchase_orders WHERE id=?", (po_id,), one=True)
    if not po:
        return False, "采购单不存在", None, None
    clean = [(int(a), int(b), float(c)) for a, b, c in lines if int(b) > 0]
    if not clean:
        return False, "账单明细为空", None, None
    total = round(sum(qty * price for _, qty, price in clean), 2)
    bid = x("""INSERT INTO wf_supplier_bills(po_id,supplier_id,bill_no,total,created_by,created_at)
               VALUES(?,?,?,?,?,?)""",
            (po_id, po["supplier_id"], bill_no, total, _user(), now()))
    for pid, qty, price in clean:
        x("INSERT INTO wf_supplier_bill_items(bill_id,product_id,qty,price) VALUES(?,?,?,?)",
          (bid, pid, qty, price))
    link("po", po_id, "supplier_bill", bid, "billed_by")
    return True, "", bid, _run_match(po_id, bid)


def sync_workbench_docs():
    """双轨统一：把 workbench 历史收货/发票登记并入 workflow 单据链（幂等，不重复入库）。
    历史收货只补单据（库存当年已由原流程处理）；历史发票补账单并跑三单匹配
    （异常进财务待办、通过生成应付）。返回同步条数。"""
    n = 0
    try:
        receipts = q("SELECT * FROM workbench_receipts ORDER BY id")
        invoices = q("SELECT * FROM workbench_invoices ORDER BY id")
    except Exception:
        return 0  # workbench 模块未加载
    for r in receipts:
        marker = f"WB:{r['reference']}"
        if q("SELECT id FROM wf_receipts WHERE po_id=? AND note=?", (r["po_id"], marker), one=True):
            continue
        lines = [(l["product_id"], l["qty"]) for l in q(
            """SELECT pi.product_id, l.qty FROM workbench_receipt_lines l
               JOIN purchase_items pi ON pi.id=l.item_id WHERE l.receipt_id=?""", (r["id"],))]
        if not lines:
            continue
        ok, *_ = receive_po_lines(r["po_id"], lines, note=marker, do_inbound=False)
        n += 1 if ok else 0
    for inv in invoices:
        marker = f"WB:{inv['reference']}"
        if q("SELECT id FROM wf_supplier_bills WHERE po_id=? AND bill_no=?",
             (inv["po_id"], marker), one=True):
            continue
        lines = [(l["product_id"], l["qty"], l["unit_cents"] / 100) for l in q(
            """SELECT pi.product_id, l.qty, l.unit_cents FROM workbench_invoice_lines l
               JOIN purchase_items pi ON pi.id=l.item_id WHERE l.invoice_id=?""", (inv["id"],))]
        if not lines:
            continue
        ok, *_ = register_bill_lines(inv["po_id"], lines, bill_no=marker)
        n += 1 if ok else 0
    if n:
        log_event("workflow", f"workbench 历史单据并入单据链：{n} 张")
    return n


@bp.post("/pos/<int:po_id>/receive")
def po_receive(po_id):
    """分批收货登记：入库走 inventory.inbound 原流程，超收拦截。"""
    d = request.get_json(force=True) or {}
    lines = [(ln["product_id"], ln["qty"]) for ln in (d.get("items") or [])]
    ok, msg, rid, status = receive_po_lines(po_id, lines, note=d.get("note", ""))
    if not ok:
        return jsonify(ok=False, msg=msg), 400
    return jsonify(ok=True, receipt_id=rid, status=status)


@bp.post("/pos/<int:po_id>/supplier_bill")
def supplier_bill(po_id):
    """登记供应商账单并立即三单匹配：采购单 vs 收货单 vs 账单。"""
    d = request.get_json(force=True) or {}
    lines = [(l["product_id"], l["qty"], l["price"]) for l in (d.get("items") or [])]
    ok, msg, bid, match = register_bill_lines(po_id, lines, bill_no=d.get("bill_no", ""))
    if not ok:
        return jsonify(ok=False, msg=msg), 400
    return jsonify(ok=True, bill_id=bid, match=match)


def _run_match(po_id, bill_id):
    """三单匹配：账单数量<=收货数量、账单价与采购价偏差<=1% 为通过；差异进财务待办。"""
    po_items = {r["product_id"]: r for r in _po_items_with_received(po_id)}
    diffs = []
    for bl in q("SELECT * FROM wf_supplier_bill_items WHERE bill_id=?", (bill_id,)):
        pi = po_items.get(bl["product_id"])
        if not pi:
            diffs.append({"sku": str(bl["product_id"]), "type": "not_in_po",
                          "detail": "账单商品不在采购单内"})
            continue
        if bl["qty"] > pi["received"]:
            diffs.append({"sku": pi["sku"], "type": "qty_over_received",
                          "detail": f"账单 {bl['qty']} 件 > 已收货 {pi['received']} 件"})
        if pi["cost"] and abs(bl["price"] - pi["cost"]) / pi["cost"] > 0.01:
            diffs.append({"sku": pi["sku"], "type": "price_diff",
                          "detail": f"账单价 ¥{bl['price']} vs 采购价 ¥{pi['cost']}"})
    status = "EXCEPTION" if diffs else "OK"
    mid = x("INSERT INTO wf_matches(po_id,bill_id,status,detail_json,created_at) VALUES(?,?,?,?,?)",
            (po_id, bill_id, status, json.dumps(diffs, ensure_ascii=False), now()))
    link("supplier_bill", bill_id, "match", mid, "matched")
    if diffs:
        create_todo(f"三单匹配异常 PO-{po_id} 账单#{bill_id}",
                    "；".join(f"{d['sku']} {d['detail']}" for d in diffs),
                    kind="match", source="match", source_id=mid, role="finance", priority="high")
    else:
        _make_payable(po_id, bill_id)
    return {"id": mid, "status": status, "diffs": diffs}


def _make_payable(po_id, bill_id):
    bill = q("SELECT * FROM wf_supplier_bills WHERE id=?", (bill_id,), one=True)
    if q("SELECT id FROM wf_payables WHERE bill_id=?", (bill_id,), one=True):
        return None
    pid = x("""INSERT INTO wf_payables(po_id,bill_id,supplier_id,amount,due_at,created_at)
               VALUES(?,?,?,?,?,?)""",
            (po_id, bill_id, bill["supplier_id"], bill["total"], now() + 30 * 86400, now()))
    link("match_bill", bill_id, "payable", pid, "payable")
    x("UPDATE wf_supplier_bills SET status='MATCHED' WHERE id=?", (bill_id,))
    return pid


@bp.post("/matches/<int:mid>/resolve")
def match_resolve(mid):
    """财务处理匹配异常：确认接受差异（生成应付）或退回账单。"""
    d = request.get_json(force=True) or {}
    m = q("SELECT * FROM wf_matches WHERE id=? AND status='EXCEPTION'", (mid,), one=True)
    if not m:
        return jsonify(ok=False, msg="匹配异常不存在或已处理"), 404
    if _role() not in ("admin", "finance"):
        return jsonify(ok=False, msg="需财务处理"), 403
    accept = d.get("action") == "accept"
    x("UPDATE wf_matches SET status=?, resolved_at=?, resolved_by=? WHERE id=?",
      ("ACCEPTED" if accept else "RETURNED", now(), _user(), mid))
    x("UPDATE wf_todos SET status='DONE',done_at=?,done_by=? WHERE source='match' AND source_id=? AND status='OPEN'",
      (now(), _user(), mid))
    payable_id = _make_payable(m["po_id"], m["bill_id"]) if accept else None
    if not accept:
        x("UPDATE wf_supplier_bills SET status='RETURNED' WHERE id=?", (m["bill_id"],))
    return jsonify(ok=True, payable_id=payable_id)


@bp.get("/payables")
def payables():
    return jsonify(rows=q("""SELECT p.*, s.name supplier FROM wf_payables p
                             LEFT JOIN suppliers s ON s.id=p.supplier_id ORDER BY p.id DESC LIMIT 100"""))


@bp.post("/payables/<int:pid>/pay")
def payable_pay(pid):
    """登记付款（只记录，不执行真实银行打款）。"""
    p = q("SELECT * FROM wf_payables WHERE id=? AND status='OPEN'", (pid,), one=True)
    if not p:
        return jsonify(ok=False, msg="应付不存在或已付"), 404
    x("UPDATE wf_payables SET status='PAID', paid_at=?, paid_by=? WHERE id=?", (now(), _user(), pid))
    log_event("finance", f"应付 #{pid} 登记付款 ¥{p['amount']:.0f}（{_user()}）")
    return jsonify(ok=True)


# ---------------------------------------------------------------- 单据追踪
@bp.get("/trace/po/<int:po_id>")
def trace_po(po_id):
    po = q("""SELECT po.*, s.name supplier FROM purchase_orders po JOIN suppliers s ON s.id=po.supplier_id
              WHERE po.id=?""", (po_id,), one=True)
    if not po:
        return jsonify(ok=False, msg="采购单不存在"), 404
    plan = q("SELECT * FROM wf_plans WHERE po_id=?", (po_id,), one=True)
    approvals = q("SELECT * FROM wf_approvals WHERE biz_type='purchase' AND biz_id=? ORDER BY id", (po_id,))
    for a in approvals:
        a["steps"] = json.loads(a.pop("steps_json") or "[]")
        a["history"] = q("SELECT * FROM wf_approval_history WHERE approval_id=? ORDER BY id", (a["id"],))
    receipts = q("SELECT * FROM wf_receipts WHERE po_id=? ORDER BY id", (po_id,))
    for r in receipts:
        r["items"] = q("""SELECT i.*, p.sku, p.name FROM wf_receipt_items i
                          JOIN products p ON p.id=i.product_id WHERE i.receipt_id=?""", (r["id"],))
    bills = q("SELECT * FROM wf_supplier_bills WHERE po_id=? ORDER BY id", (po_id,))
    for b in bills:
        b["items"] = q("""SELECT i.*, p.sku, p.name FROM wf_supplier_bill_items i
                          JOIN products p ON p.id=i.product_id WHERE i.bill_id=?""", (b["id"],))
    matches = q("SELECT * FROM wf_matches WHERE po_id=? ORDER BY id", (po_id,))
    for m in matches:
        m["diffs"] = json.loads(m.pop("detail_json") or "[]")
    return jsonify(po=po, items=_po_items_with_received(po_id), plan=plan,
                   approvals=approvals, receipts=receipts, bills=bills, matches=matches,
                   payables=q("SELECT * FROM wf_payables WHERE po_id=? ORDER BY id", (po_id,)),
                   todos=q("""SELECT * FROM wf_todos WHERE (source IN ('po_confirm') AND source_id=?)
                              OR title LIKE ? ORDER BY id""", (po_id, f"%PO-{po_id}%")))


def seed_demo():
    """演示数据（明确标注）：一条待办 + 一条代理关系，方便验收页面。"""
    if q("SELECT COUNT(*) n FROM wf_todos", one=True)["n"]:
        return
    create_todo("演示待办：核对本月采购单", "演示数据，可直接完成或转派", assignee="admin")
