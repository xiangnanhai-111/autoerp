"""售后中心：售后工单全流程（申请→审核→买家寄回→质检入库→退款/换发→关闭）
+ 平台推送模拟（小概率自动生成）+ 小额秒退规则 + 退货物流跟踪自动收货
+ 协商留言 + SLA 超时告警 + 次品账 + 售后率看板 + CSV 导出。
"""
import json, time, random, csv, io
from flask import Blueprint, request, jsonify, session, Response
from ..db import q, x, now, log_event, get_setting, set_setting

MODULE = {"key": "aftersale", "label": "售后中心", "icon": "🔄", "order": 11}

TYPES = {"REFUND_ONLY": "仅退款", "RETURN_REFUND": "退货退款", "EXCHANGE": "换货", "RESEND": "补发"}
STATUSES = {
    "PENDING": "待审核",
    "APPROVED": "已同意·待买家寄回",
    "RECEIVED": "已收货·待质检",
    "INSPECTED": "质检完成",
    "REFUNDED": "已退款",
    "RESENT": "已换发",
    "REJECTED": "已拒绝",
    "CLOSED": "已关闭",
}
REASONS = ["质量问题", "不想要", "尺寸不合", "破损"]
NEED_RETURN = ("RETURN_REFUND", "EXCHANGE")    # 需要买家寄回实物的类型
REFUNDABLE = ("REFUND_ONLY", "RETURN_REFUND")  # 涉及退款的类型
ACTIVE = ("PENDING", "APPROVED", "RECEIVED", "INSPECTED")  # 进行中的状态

SCHEMA = """
CREATE TABLE IF NOT EXISTS aftersale_tickets(
  id INTEGER PRIMARY KEY, rma_no TEXT UNIQUE, order_id INTEGER, shop_id INTEGER,
  atype TEXT, reason TEXT, status TEXT DEFAULT 'PENDING',
  amount REAL DEFAULT 0, refund_amount REAL DEFAULT 0,
  auto INTEGER DEFAULT 0, buyer TEXT, reject_reason TEXT,
  created_at REAL, audited_at REAL, received_at REAL, inspected_at REAL,
  refunded_at REAL, resent_at REAL, closed_at REAL, updated_at REAL);
CREATE INDEX IF NOT EXISTS idx_aftersale_tickets_status ON aftersale_tickets(status);
CREATE INDEX IF NOT EXISTS idx_aftersale_tickets_order ON aftersale_tickets(order_id);
CREATE TABLE IF NOT EXISTS aftersale_items(
  id INTEGER PRIMARY KEY, ticket_id INTEGER, product_id INTEGER, qty INTEGER, price REAL);
CREATE INDEX IF NOT EXISTS idx_aftersale_items_ticket ON aftersale_items(ticket_id);
CREATE TABLE IF NOT EXISTS aftersale_ops(
  id INTEGER PRIMARY KEY, ticket_id INTEGER, ts REAL, action TEXT, operator TEXT, note TEXT);
CREATE INDEX IF NOT EXISTS idx_aftersale_ops_ticket ON aftersale_ops(ticket_id);
CREATE TABLE IF NOT EXISTS aftersale_inspections(
  id INTEGER PRIMARY KEY, ticket_id INTEGER, ts REAL, product_id INTEGER,
  qty_good INTEGER, qty_bad INTEGER, warehouse_id INTEGER, note TEXT);
CREATE TABLE IF NOT EXISTS aftersale_defects(
  id INTEGER PRIMARY KEY, ts REAL, ticket_id INTEGER, product_id INTEGER,
  warehouse_id INTEGER, qty INTEGER, status TEXT DEFAULT 'IN_STOCK', note TEXT, handled_at REAL);
CREATE TABLE IF NOT EXISTS aftersale_refunds(
  id INTEGER PRIMARY KEY, ticket_id INTEGER, ts REAL, amount REAL, method TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS aftersale_resends(
  id INTEGER PRIMARY KEY, ticket_id INTEGER, ts REAL, warehouse_id INTEGER,
  waybill TEXT, status TEXT DEFAULT 'CREATED', items_json TEXT, shipped_at REAL, note TEXT);
CREATE TABLE IF NOT EXISTS aftersale_returns(
  id INTEGER PRIMARY KEY, ticket_id INTEGER, ts REAL, waybill TEXT, carrier TEXT,
  status TEXT DEFAULT 'IN_TRANSIT', arrived_at REAL);
CREATE INDEX IF NOT EXISTS idx_aftersale_returns_ticket ON aftersale_returns(ticket_id);
CREATE TABLE IF NOT EXISTS aftersale_messages(
  id INTEGER PRIMARY KEY, ticket_id INTEGER, ts REAL, sender TEXT, content TEXT);
CREATE INDEX IF NOT EXISTS idx_aftersale_messages_ticket ON aftersale_messages(ticket_id);
"""

CARRIERS = ["顺丰", "中通", "圆通", "韵达"]
BUYER_PHRASES = ["请尽快处理，谢谢", "什么时候能退款呀？", "包裹我已经寄出了", "麻烦帮忙加急一下",
                 "商品确实有问题，你们看下质检结果", "收到补发的货再联系"]

bp = Blueprint("m_aftersale", __name__, url_prefix="/api/aftersale")


# ---------------------------------------------------------------- 基础工具

def _fmt(ts):
    return time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else ""


def _operator():
    return session.get("user") or "admin"


def _ticket(tid):
    return q("SELECT * FROM aftersale_tickets WHERE id=?", (tid,), one=True)


def _op(tid, action, operator, note=""):
    x("INSERT INTO aftersale_ops(ticket_id,ts,action,operator,note) VALUES(?,?,?,?,?)",
      (tid, now(), action, operator, note or ""))


def _msg(tid, sender, content):
    content = (content or "").strip()
    if not content:
        return False
    x("INSERT INTO aftersale_messages(ticket_id,ts,sender,content) VALUES(?,?,?,?)",
      (tid, now(), sender, content[:500]))
    return True


def _auto_refund_limit():
    return float(get_setting("aftersale_auto_refund_limit", 50))


# ---------------------------------------------------------------- 核心业务动作
# 所有动作均带状态守卫（WHERE status=?），保证幂等：重复调用直接失败返回，不产生副作用。

def _create_ticket(order, atype, reason, auto=0, operator="系统", amount=None, note=""):
    """从已签收订单创建售后工单；小额仅退款自动秒退。返回 (ticket, err)。"""
    if not order:
        return None, "订单不存在"
    if order["status"] != "DELIVERED":
        return None, "仅已签收(DELIVERED)订单可发起售后"
    if atype not in TYPES:
        return None, "未知售后类型"
    if q("SELECT id FROM aftersale_tickets WHERE order_id=? AND status IN "
         "('PENDING','APPROVED','RECEIVED','INSPECTED')", (order["id"],), one=True):
        return None, "该订单已有进行中的售后工单"
    try:
        amt = round(float(amount) if amount is not None else float(order["amount"]), 2)
    except (TypeError, ValueError):
        return None, "售后金额非法"
    amt = min(amt, round(float(order["amount"]), 2))
    if amt <= 0:
        return None, "售后金额必须大于 0"
    ts = now()
    tid = x("""INSERT INTO aftersale_tickets(order_id,shop_id,atype,reason,status,amount,auto,
               buyer,created_at,updated_at) VALUES(?,?,?,?,'PENDING',?,?,?,?,?)""",
            (order["id"], order["shop_id"], atype, reason, amt, 1 if auto else 0,
             order["buyer"], ts, ts))
    rma = f"RMA-{tid:05d}"
    x("UPDATE aftersale_tickets SET rma_no=? WHERE id=?", (rma, tid))
    for it in q("SELECT * FROM order_items WHERE order_id=?", (order["id"],)):
        x("INSERT INTO aftersale_items(ticket_id,product_id,qty,price) VALUES(?,?,?,?)",
          (tid, it["product_id"], it["qty"], it["price"]))
    memo = f"{TYPES[atype]} · 理由：{reason} · 金额 ¥{amt}"
    if note:
        memo += f" · {note}"
    _op(tid, "创建工单", operator, memo)
    log_event("aftersale", f"售后工单 {rma}（{TYPES[atype]}）创建：订单 {order['platform_no']}，理由「{reason}」")
    _try_auto_refund(_ticket(tid))
    return _ticket(tid), None


def _try_auto_refund(t):
    """自动审核规则：金额 < 阈值 的仅退款工单自动同意并秒退。"""
    limit = _auto_refund_limit()
    if not (t and t["atype"] == "REFUND_ONLY" and t["status"] == "PENDING" and t["amount"] < limit):
        return False
    ok, _err = _approve(t, "系统", note=f"金额 ¥{t['amount']:g} < ¥{limit:g}，命中小额自动秒退规则")
    if ok:
        t2 = _ticket(t["id"])
        _refund(t2, round(t2["amount"] - t2["refund_amount"], 2), "原路退回", "系统", "小额自动秒退")
        log_event("aftersale", f"{t2['rma_no']} 小额仅退款 ¥{t2['amount']:g} 已自动秒退")
    return ok


def _approve(t, operator, note=""):
    if t["status"] != "PENDING":
        return False, "仅待审核工单可同意"
    ts = now()
    x("UPDATE aftersale_tickets SET status='APPROVED', audited_at=?, updated_at=? "
      "WHERE id=? AND status='PENDING'", (ts, ts, t["id"]))
    if not q("SELECT id FROM aftersale_tickets WHERE id=? AND status='APPROVED'", (t["id"],), one=True):
        return False, "状态已变更，请刷新"
    _op(t["id"], "审核同意", operator,
        note or ("等待买家寄回退货" if t["atype"] in NEED_RETURN else ""))
    if t["atype"] in ("EXCHANGE", "RESEND"):
        _create_resend(_ticket(t["id"]), operator)
        if t["atype"] == "RESEND":
            ts2 = now()
            x("UPDATE aftersale_tickets SET status='RESENT', resent_at=?, updated_at=? WHERE id=?",
              (ts2, ts2, t["id"]))
            _op(t["id"], "补发出库", operator, "补发出库需求已创建并扣减库存")
    log_event("aftersale", f"{t['rma_no']} 审核同意（{TYPES.get(t['atype'], t['atype'])}）")
    return True, None


def _reject(t, operator, note=""):
    if t["status"] != "PENDING":
        return False, "仅待审核工单可拒绝"
    ts = now()
    x("UPDATE aftersale_tickets SET status='REJECTED', reject_reason=?, closed_at=?, updated_at=? "
      "WHERE id=? AND status='PENDING'", (note or "不符合售后政策", ts, ts, t["id"]))
    _op(t["id"], "审核拒绝", operator, note or "不符合售后政策")
    log_event("aftersale", f"{t['rma_no']} 已拒绝：{note or '不符合售后政策'}")
    return True, None


def _receive(t, operator, note=""):
    if t["atype"] not in NEED_RETURN:
        return False, "该售后类型无需买家寄回"
    if t["status"] != "APPROVED":
        return False, "仅『已同意·待买家寄回』状态可收货登记"
    ts = now()
    x("UPDATE aftersale_tickets SET status='RECEIVED', received_at=?, updated_at=? "
      "WHERE id=? AND status='APPROVED'", (ts, ts, t["id"]))
    _op(t["id"], "收货登记", operator, note or "退货包裹已签收，转入质检")
    log_event("aftersale", f"{t['rma_no']} 退货已收货，待质检")
    return True, None


def _inspect(t, results, operator, note=""):
    """质检：良品回补库存（stocks + stock_logs IN, ref=RMA 单号），次品记入次品账。"""
    if t["status"] != "RECEIVED":
        return False, "仅『已收货·待质检』状态可质检"
    items = {it["product_id"]: it for it in
             q("SELECT * FROM aftersale_items WHERE ticket_id=?", (t["id"],))}
    o = q("SELECT warehouse_id FROM orders WHERE id=?", (t["order_id"],), one=True)
    wid = (o and o["warehouse_id"]) or 1
    parsed = []
    for r in results or []:
        try:
            pid, good, bad = int(r.get("product_id", 0)), int(r.get("good", 0)), int(r.get("bad", 0))
        except (TypeError, ValueError):
            return False, "质检数量非法"
        it = items.get(pid)
        if not it:
            return False, f"商品 {pid} 不在本工单退货明细中"
        if good < 0 or bad < 0 or good + bad > it["qty"]:
            return False, f"商品 {pid} 质检数量非法（良品+次品 需 ≤ {it['qty']}）"
        parsed.append((pid, good, bad))
    if not parsed:
        return False, "质检结果不能为空"
    ts = now()
    n_good = n_bad = 0
    for pid, good, bad in parsed:
        x("INSERT INTO aftersale_inspections(ticket_id,ts,product_id,qty_good,qty_bad,warehouse_id,note) "
          "VALUES(?,?,?,?,?,?,?)", (t["id"], ts, pid, good, bad, wid, note or ""))
        if good > 0:  # 良品自动回补库存
            x("""INSERT INTO stocks(product_id,warehouse_id,qty,locked) VALUES(?,?,?,0)
                 ON CONFLICT(product_id,warehouse_id) DO UPDATE SET qty=qty+excluded.qty""",
              (pid, wid, good))
            x("INSERT INTO stock_logs(ts,product_id,warehouse_id,delta,type,ref) VALUES(?,?,?,?,'IN',?)",
              (ts, pid, wid, good, t["rma_no"]))
            n_good += good
        if bad > 0:   # 次品不回补，转入次品账
            x("INSERT INTO aftersale_defects(ts,ticket_id,product_id,warehouse_id,qty,status,note) "
              "VALUES(?,?,?,?,?,'IN_STOCK',?)", (ts, t["id"], pid, wid, bad, note or "质检判定次品"))
            n_bad += bad
    if t["atype"] == "EXCHANGE":   # 换货：质检完成即视为换发闭环（换发单已在同意时创建）
        x("UPDATE aftersale_tickets SET status='RESENT', inspected_at=?, resent_at=?, updated_at=? "
          "WHERE id=? AND status='RECEIVED'", (ts, ts, ts, t["id"]))
    else:
        x("UPDATE aftersale_tickets SET status='INSPECTED', inspected_at=?, updated_at=? "
          "WHERE id=? AND status='RECEIVED'", (ts, ts, t["id"]))
    _op(t["id"], "质检完成", operator, f"良品 {n_good} 件已回补库存，次品 {n_bad} 件转入次品账")
    log_event("aftersale", f"{t['rma_no']} 质检完成：良品回补 {n_good} 件 / 次品 {n_bad} 件")
    return True, None


def _refund(t, amount, method, operator, note=""):
    """退款登记：支持多次部分退款，累计不得超过工单金额。"""
    if t["atype"] not in REFUNDABLE:
        return False, "换货/补发类型不涉及退款"
    allow = {"REFUND_ONLY": ("APPROVED", "REFUNDED"),
             "RETURN_REFUND": ("INSPECTED", "REFUNDED")}[t["atype"]]
    if t["status"] not in allow:
        return False, f"当前状态（{STATUSES.get(t['status'], t['status'])}）不可退款"
    try:
        amount = round(float(amount), 2)
    except (TypeError, ValueError):
        return False, "退款金额非法"
    if amount <= 0:
        return False, "退款金额必须大于 0"
    if round(t["refund_amount"] + amount, 2) > round(t["amount"], 2) + 1e-9:
        return False, f"退款总额不能超过工单金额 ¥{t['amount']:g}（已退 ¥{t['refund_amount']:g}）"
    ts = now()
    x("INSERT INTO aftersale_refunds(ticket_id,ts,amount,method,note) VALUES(?,?,?,?,?)",
      (t["id"], ts, amount, method or "原路退回", note or ""))
    x("""UPDATE aftersale_tickets SET refund_amount=ROUND(refund_amount+?,2), status='REFUNDED',
         refunded_at=COALESCE(refunded_at,?), updated_at=? WHERE id=?""",
      (amount, ts, ts, t["id"]))
    t2 = _ticket(t["id"])
    left = round(t2["amount"] - t2["refund_amount"], 2)
    _op(t["id"], "退款登记", operator,
        f"{method or '原路退回'} ¥{amount:g}，累计已退 ¥{t2['refund_amount']:g}"
        + (f"，剩余可退 ¥{left:g}" if left > 0 else "，已全额退款") + (f" · {note}" if note else ""))
    log_event("aftersale", f"{t['rma_no']} 退款 ¥{amount:g}（累计 ¥{t2['refund_amount']:g}）")
    return True, None


def _close(t, operator, note=""):
    if t["status"] not in ("REFUNDED", "RESENT", "INSPECTED"):
        return False, "仅已退款/已换发/质检完成的工单可关闭"
    ts = now()
    x("UPDATE aftersale_tickets SET status='CLOSED', closed_at=?, updated_at=? "
      "WHERE id=? AND status=?", (ts, ts, t["id"], t["status"]))
    _op(t["id"], "关闭工单", operator, note or "售后流程完结")
    log_event("aftersale", f"{t['rma_no']} 已关闭")
    return True, None


def _create_resend(t, operator):
    """换货/补发：创建新的发货需求记录并从最优仓扣减库存（stock_logs OUT, ref=RMA 单号）。"""
    items, shortages = [], []
    for it in q("""SELECT ai.*, p.sku FROM aftersale_items ai
                   JOIN products p ON p.id=ai.product_id WHERE ai.ticket_id=?""", (t["id"],)):
        wh = q("""SELECT warehouse_id, qty-locked avail FROM stocks WHERE product_id=?
                  ORDER BY (qty-locked) DESC LIMIT 1""", (it["product_id"],), one=True)
        wid = wh["warehouse_id"] if wh else 1
        take = it["qty"] if (wh and wh["avail"] >= it["qty"]) else max(0, (wh["avail"] if wh else 0))
        if take > 0:
            x("UPDATE stocks SET qty=qty-? WHERE product_id=? AND warehouse_id=?",
              (take, it["product_id"], wid))
            x("INSERT INTO stock_logs(ts,product_id,warehouse_id,delta,type,ref) VALUES(?,?,?,?,'OUT',?)",
              (now(), it["product_id"], wid, -take, t["rma_no"]))
        if take < it["qty"]:
            shortages.append(f"{it['sku']} 缺 {it['qty'] - take} 件")
        items.append({"product_id": it["product_id"], "sku": it["sku"],
                      "qty": it["qty"], "warehouse_id": wid})
    waybill = f"RS{random.randint(10**9, 10**10 - 1)}"
    x("""INSERT INTO aftersale_resends(ticket_id,ts,warehouse_id,waybill,status,items_json,note)
         VALUES(?,?,?,?,'CREATED',?,?)""",
      (t["id"], now(), items[0]["warehouse_id"] if items else 1, waybill,
       json.dumps(items, ensure_ascii=False), "；".join(shortages) or None))
    _op(t["id"], "创建换发需求", operator,
        f"运单 {waybill}，库存已扣减" + (f"（{'；'.join(shortages)}）" if shortages else ""))
    return waybill


def _register_return(t, waybill, carrier, operator):
    """买家寄回登记：记录退货运单，物流跟踪任务送达后自动触发收货。"""
    if t["atype"] not in NEED_RETURN:
        return False, "该售后类型无需买家寄回"
    if t["status"] != "APPROVED":
        return False, "仅『已同意·待买家寄回』状态可登记退货运单"
    waybill = (waybill or "").strip()
    if not waybill:
        return False, "退货运单号不能为空"
    if q("SELECT id FROM aftersale_returns WHERE ticket_id=? AND status='IN_TRANSIT'",
         (t["id"],), one=True):
        return False, "该工单已有在途退货运单"
    x("INSERT INTO aftersale_returns(ticket_id,ts,waybill,carrier,status) VALUES(?,?,?,?,'IN_TRANSIT')",
      (t["id"], now(), waybill, carrier if carrier in CARRIERS else CARRIERS[0]))
    _op(t["id"], "买家寄回登记", operator, f"{carrier or CARRIERS[0]} {waybill}，物流在途")
    _msg(t["id"], "买家", f"退货包裹已寄出，运单号 {waybill}")
    log_event("aftersale", f"{t['rma_no']} 买家已寄回，运单 {waybill}")
    return True, None


# ---------------------------------------------------------------- 定时任务

def _job_auto_gen():
    """模拟平台推送：按小概率（默认 3%）从已签收订单自动产生售后申请。"""
    prob = float(get_setting("aftersale_auto_gen_prob", 0.03))
    cand = q("""SELECT * FROM orders WHERE status='DELIVERED'
                AND id NOT IN (SELECT order_id FROM aftersale_tickets)
                ORDER BY RANDOM() LIMIT 40""")
    n = 0
    for o in cand:
        if n >= 2 or random.random() >= prob:
            continue
        atype = random.choices(list(TYPES), weights=[45, 30, 15, 10])[0]
        amount = o["amount"]
        if atype == "REFUND_ONLY" and random.random() < 0.35:  # 部分金额退款申请
            amount = round(o["amount"] * random.uniform(0.2, 0.6), 2)
        tk, _err = _create_ticket(o, atype, random.choice(REASONS),
                                  auto=1, operator="平台推送", amount=amount)
        if tk:
            n += 1
    return n


def _job_auto_audit():
    """兜底扫描：待审核的小额仅退款统一秒退（阈值可在设置中调整后立即生效）。"""
    n = 0
    for t in q("SELECT * FROM aftersale_tickets WHERE status='PENDING' AND atype='REFUND_ONLY' "
               "AND amount<?", (_auto_refund_limit(),)):
        if _try_auto_refund(t):
            n += 1
    return n


def _job_ship_resends():
    """换发需求出库 30 秒后模拟交接快递。"""
    n = 0
    for r in q("SELECT * FROM aftersale_resends WHERE status='CREATED' AND ts<?", (now() - 30,)):
        x("UPDATE aftersale_resends SET status='SHIPPED', shipped_at=? WHERE id=? AND status='CREATED'",
          (now(), r["id"]))
        _op(r["ticket_id"], "换发已发货", "系统", f"运单 {r['waybill']} 已交接快递")
        n += 1
    return n


def _job_track_returns():
    """退货物流跟踪：在途 20 秒后模拟送达质检仓，自动完成收货登记。"""
    n = 0
    for r in q("SELECT * FROM aftersale_returns WHERE status='IN_TRANSIT' AND ts<?", (now() - 20,)):
        ts = now()
        x("UPDATE aftersale_returns SET status='ARRIVED', arrived_at=? WHERE id=? AND status='IN_TRANSIT'",
          (ts, r["id"]))
        t = _ticket(r["ticket_id"])
        if t and t["status"] == "APPROVED":
            _receive(t, "物流系统", note=f"退货运单 {r['waybill']} 已送达质检仓，自动收货")
            n += 1
    return n


def _job_buyer_msgs():
    """模拟买家在进行中的工单里催单/留言（小概率）。"""
    n = 0
    for t in q("SELECT * FROM aftersale_tickets WHERE status IN "
               "('PENDING','APPROVED','RECEIVED','INSPECTED') ORDER BY RANDOM() LIMIT 5"):
        if random.random() < 0.06:
            _msg(t["id"], "买家", random.choice(BUYER_PHRASES))
            n += 1
    return n


def _job_sla_alerts():
    """SLA 哨兵：待审核超时的工单写入告警中心（每单只告警一次）。"""
    mins = float(get_setting("aftersale_sla_minutes", 30))
    n = 0
    for t in q("SELECT * FROM aftersale_tickets WHERE status='PENDING' AND created_at<?",
               (now() - mins * 60,)):
        title = f"售后工单 {t['rma_no']} 待审核超时"
        if q("SELECT id FROM alerts WHERE title=?", (title,), one=True):
            continue
        x("INSERT INTO alerts(ts,level,atype,title,detail,status) VALUES(?,?,?,?,?,'OPEN')",
          (now(), "MED", "aftersale", title,
           f"{TYPES.get(t['atype'], t['atype'])} ¥{t['amount']:g}，等待人工审核已超 {mins:g} 分钟"))
        n += 1
    if n:
        log_event("aftersale", f"SLA 哨兵：{n} 笔售后工单审核超时，已生成告警")
    return n


JOBS = [
    ("售后自动生成", 12, _job_auto_gen),
    ("售后自动审核", 10, _job_auto_audit),
    ("售后换发发货", 15, _job_ship_resends),
    ("售后退货跟踪", 10, _job_track_returns),
    ("售后买家留言", 18, _job_buyer_msgs),
    ("售后SLA哨兵", 20, _job_sla_alerts),
]


# ---------------------------------------------------------------- API：工单

@bp.get("/list")
def list_():
    status = request.args.get("status", "")
    try:
        page = max(1, int(request.args.get("page", 1) or 1))
    except ValueError:
        page = 1
    size = 12
    where, args = "1=1", []
    if status:
        where += " AND t.status=?"
        args.append(status)
    atype = request.args.get("atype", "")
    if atype in TYPES:  # 按售后类型过滤
        where += " AND t.atype=?"
        args.append(atype)
    kw = (request.args.get("kw") or "").strip()
    if kw:  # 关键字检索：RMA 单号 / 平台单号 / 买家 / 理由
        where += " AND (t.rma_no LIKE ? OR o.platform_no LIKE ? OR t.buyer LIKE ? OR t.reason LIKE ?)"
        args += [f"%{kw}%"] * 4
    total = q(f"""SELECT COUNT(*) n FROM aftersale_tickets t
                  LEFT JOIN orders o ON o.id=t.order_id WHERE {where}""", tuple(args), one=True)["n"]
    rows = q(f"""SELECT t.*, s.name shop_name, o.platform_no, o.amount order_amount
                 FROM aftersale_tickets t
                 LEFT JOIN shops s ON s.id=t.shop_id
                 LEFT JOIN orders o ON o.id=t.order_id
                 WHERE {where} ORDER BY t.id DESC LIMIT ? OFFSET ?""",
             tuple(args + [size, (page - 1) * size]))
    imap = {}
    if rows:
        ph = ",".join("?" * len(rows))
        for it in q(f"""SELECT ai.ticket_id, ai.product_id, ai.qty, p.sku, p.name
                        FROM aftersale_items ai JOIN products p ON p.id=ai.product_id
                        WHERE ai.ticket_id IN ({ph})""", tuple(r["id"] for r in rows)):
            imap.setdefault(it["ticket_id"], []).append(it)
    for r in rows:
        r["items"] = imap.get(r["id"], [])
        r["type_label"] = TYPES.get(r["atype"], r["atype"])
        r["status_label"] = STATUSES.get(r["status"], r["status"])
        r["created"] = _fmt(r["created_at"])
        r["updated"] = _fmt(r["updated_at"])
    counts = {c["status"]: c["n"] for c in
              q("SELECT status, COUNT(*) n FROM aftersale_tickets GROUP BY status")}
    counts["_all"] = sum(counts.values())
    return jsonify(rows=rows, total=total, size=size, page=page, counts=counts)


@bp.get("/ops")
def ops_feed():
    """售后最新动态：跨工单的操作审计流水（最近 40 条）。"""
    rows = q("""SELECT o.*, t.rma_no FROM aftersale_ops o
                JOIN aftersale_tickets t ON t.id=o.ticket_id
                ORDER BY o.id DESC LIMIT 40""")
    for r in rows:
        r["time"] = _fmt(r["ts"])
    return jsonify(rows=rows)


@bp.get("/orders")
def candidate_orders():
    """可发起售后的已签收订单（无进行中工单）。"""
    rows = q("""SELECT o.id, o.platform_no, o.buyer, o.amount, o.delivered_at, s.name shop_name
                FROM orders o LEFT JOIN shops s ON s.id=o.shop_id
                WHERE o.status='DELIVERED' AND NOT EXISTS(
                  SELECT 1 FROM aftersale_tickets t WHERE t.order_id=o.id
                  AND t.status IN ('PENDING','APPROVED','RECEIVED','INSPECTED'))
                ORDER BY o.delivered_at DESC LIMIT 60""")
    for r in rows:
        r["delivered"] = _fmt(r["delivered_at"])
    return jsonify(rows=rows)


@bp.get("/ticket/<int:tid>")
def ticket_detail(tid):
    t = _ticket(tid)
    if not t:
        return jsonify(ok=False, msg="工单不存在"), 404
    t["type_label"] = TYPES.get(t["atype"], t["atype"])
    t["status_label"] = STATUSES.get(t["status"], t["status"])
    for f in ("created", "audited", "received", "inspected", "refunded", "resent", "closed"):
        t[f] = _fmt(t.get(f + "_at"))
    items = q("""SELECT ai.*, p.sku, p.name FROM aftersale_items ai
                 JOIN products p ON p.id=ai.product_id WHERE ai.ticket_id=?""", (tid,))
    ops = q("SELECT * FROM aftersale_ops WHERE ticket_id=? ORDER BY id", (tid,))
    for o in ops:
        o["time"] = _fmt(o["ts"])
    refunds = q("SELECT * FROM aftersale_refunds WHERE ticket_id=? ORDER BY id", (tid,))
    for r in refunds:
        r["time"] = _fmt(r["ts"])
    inspections = q("""SELECT i.*, p.sku FROM aftersale_inspections i
                       JOIN products p ON p.id=i.product_id WHERE i.ticket_id=? ORDER BY i.id""", (tid,))
    for i in inspections:
        i["time"] = _fmt(i["ts"])
    defects = q("""SELECT d.*, p.sku FROM aftersale_defects d
                   JOIN products p ON p.id=d.product_id WHERE d.ticket_id=? ORDER BY d.id""", (tid,))
    resends = q("SELECT * FROM aftersale_resends WHERE ticket_id=? ORDER BY id", (tid,))
    for r in resends:
        r["time"] = _fmt(r["ts"])
        r["items"] = json.loads(r["items_json"] or "[]")
    returns = q("SELECT * FROM aftersale_returns WHERE ticket_id=? ORDER BY id", (tid,))
    for r in returns:
        r["time"] = _fmt(r["ts"])
        r["arrived"] = _fmt(r["arrived_at"])
    messages = q("SELECT * FROM aftersale_messages WHERE ticket_id=? ORDER BY id", (tid,))
    for r in messages:
        r["time"] = _fmt(r["ts"])
    order = q("""SELECT o.platform_no, o.buyer, o.receiver, o.address, o.region, o.amount,
                 o.delivered_at, o.warehouse_id, w.name wh_name
                 FROM orders o LEFT JOIN warehouses w ON w.id=o.warehouse_id
                 WHERE o.id=?""", (t["order_id"],), one=True)
    if order:
        order["delivered"] = _fmt(order["delivered_at"])
    return jsonify(ok=True, ticket=t, items=items, ops=ops, refunds=refunds,
                   inspections=inspections, defects=defects, resends=resends,
                   returns=returns, messages=messages, order=order,
                   remaining=round(t["amount"] - t["refund_amount"], 2))


@bp.post("/create")
def create():
    b = request.get_json(force=True, silent=True) or {}
    order = q("SELECT * FROM orders WHERE id=?", (b.get("order_id"),), one=True)
    tk, err = _create_ticket(order, b.get("atype"), b.get("reason") or "其他",
                             auto=0, operator=_operator(),
                             amount=b.get("amount"), note=b.get("note") or "")
    if err:
        return jsonify(ok=False, msg=err)
    return jsonify(ok=True, id=tk["id"], rma_no=tk["rma_no"], status=tk["status"])


@bp.post("/<int:tid>/audit")
def audit(tid):
    b = request.get_json(force=True, silent=True) or {}
    t = _ticket(tid)
    if not t:
        return jsonify(ok=False, msg="工单不存在"), 404
    action = b.get("action")
    if action == "approve":
        ok, err = _approve(t, _operator(), note=b.get("note") or "")
    elif action == "reject":
        ok, err = _reject(t, _operator(), note=b.get("note") or "")
    else:
        return jsonify(ok=False, msg="action 仅支持 approve/reject")
    return jsonify(ok=ok, msg=err, status=_ticket(tid)["status"])


@bp.post("/<int:tid>/receive")
def receive(tid):
    b = request.get_json(force=True, silent=True) or {}
    t = _ticket(tid)
    if not t:
        return jsonify(ok=False, msg="工单不存在"), 404
    ok, err = _receive(t, _operator(), note=b.get("note") or "")
    return jsonify(ok=ok, msg=err, status=_ticket(tid)["status"])


@bp.post("/<int:tid>/return_waybill")
def return_waybill(tid):
    b = request.get_json(force=True, silent=True) or {}
    t = _ticket(tid)
    if not t:
        return jsonify(ok=False, msg="工单不存在"), 404
    ok, err = _register_return(t, b.get("waybill"), b.get("carrier"), _operator())
    return jsonify(ok=ok, msg=err)


@bp.post("/<int:tid>/inspect")
def inspect(tid):
    b = request.get_json(force=True, silent=True) or {}
    t = _ticket(tid)
    if not t:
        return jsonify(ok=False, msg="工单不存在"), 404
    ok, err = _inspect(t, b.get("results") or [], _operator(), note=b.get("note") or "")
    return jsonify(ok=ok, msg=err, status=_ticket(tid)["status"])


@bp.post("/<int:tid>/refund")
def refund(tid):
    b = request.get_json(force=True, silent=True) or {}
    t = _ticket(tid)
    if not t:
        return jsonify(ok=False, msg="工单不存在"), 404
    ok, err = _refund(t, b.get("amount"), b.get("method") or "原路退回",
                      _operator(), note=b.get("note") or "")
    t2 = _ticket(tid)
    return jsonify(ok=ok, msg=err, status=t2["status"], refund_amount=t2["refund_amount"],
                   remaining=round(t2["amount"] - t2["refund_amount"], 2))


@bp.post("/<int:tid>/close")
def close(tid):
    b = request.get_json(force=True, silent=True) or {}
    t = _ticket(tid)
    if not t:
        return jsonify(ok=False, msg="工单不存在"), 404
    ok, err = _close(t, _operator(), note=b.get("note") or "")
    return jsonify(ok=ok, msg=err, status=_ticket(tid)["status"])


@bp.post("/batch_audit")
def batch_audit():
    """批量一键同意/拒绝：仅处理待审核工单，其余跳过并回报。"""
    b = request.get_json(force=True, silent=True) or {}
    ids, action = b.get("ids") or [], b.get("action")
    if action not in ("approve", "reject") or not isinstance(ids, list) or not ids:
        return jsonify(ok=False, msg="参数非法：需要 ids 列表与 action(approve/reject)")
    done, skipped = [], []
    for tid in ids[:50]:
        t = _ticket(tid)
        if not t or t["status"] != "PENDING":
            skipped.append(tid)
            continue
        fn = _approve if action == "approve" else _reject
        ok, _err = fn(t, _operator(), note=b.get("note") or "批量操作")
        (done if ok else skipped).append(tid)
    if done:
        log_event("aftersale", f"批量{'同意' if action == 'approve' else '拒绝'}售后工单 {len(done)} 笔")
    return jsonify(ok=True, done=done, skipped=skipped)


@bp.post("/<int:tid>/message")
def post_message(tid):
    b = request.get_json(force=True, silent=True) or {}
    t = _ticket(tid)
    if not t:
        return jsonify(ok=False, msg="工单不存在"), 404
    if not _msg(tid, f"客服·{_operator()}", b.get("content")):
        return jsonify(ok=False, msg="留言内容不能为空")
    return jsonify(ok=True)


# ---------------------------------------------------------------- API：质检 / 次品 / 退款 / 换发

@bp.get("/defects")
def defects():
    rows = q("""SELECT d.*, p.sku, p.name, p.cost, t.rma_no, w.name wh_name
                FROM aftersale_defects d
                JOIN products p ON p.id=d.product_id
                LEFT JOIN aftersale_tickets t ON t.id=d.ticket_id
                LEFT JOIN warehouses w ON w.id=d.warehouse_id
                ORDER BY d.id DESC LIMIT 100""")
    for r in rows:
        r["time"] = _fmt(r["ts"])
    s = q("""SELECT COALESCE(SUM(CASE WHEN status='IN_STOCK' THEN qty ELSE 0 END),0) in_stock,
             COALESCE(SUM(CASE WHEN status='SCRAPPED' THEN qty ELSE 0 END),0) scrapped,
             COALESCE(SUM(CASE WHEN status='REPAIRED' THEN qty ELSE 0 END),0) repaired
             FROM aftersale_defects""", one=True)
    return jsonify(rows=rows, summary=s)


@bp.post("/defects/<int:did>/handle")
def defect_handle(did):
    b = request.get_json(force=True, silent=True) or {}
    d = q("SELECT d.*, t.rma_no FROM aftersale_defects d "
          "LEFT JOIN aftersale_tickets t ON t.id=d.ticket_id WHERE d.id=?", (did,), one=True)
    if not d:
        return jsonify(ok=False, msg="次品记录不存在"), 404
    if d["status"] != "IN_STOCK":
        return jsonify(ok=False, msg="该次品已处理")
    action = b.get("action")
    ts = now()
    if action == "repair":   # 翻新合格：回补库存
        x("UPDATE aftersale_defects SET status='REPAIRED', handled_at=? WHERE id=? AND status='IN_STOCK'",
          (ts, did))
        x("""INSERT INTO stocks(product_id,warehouse_id,qty,locked) VALUES(?,?,?,0)
             ON CONFLICT(product_id,warehouse_id) DO UPDATE SET qty=qty+excluded.qty""",
          (d["product_id"], d["warehouse_id"], d["qty"]))
        x("INSERT INTO stock_logs(ts,product_id,warehouse_id,delta,type,ref) VALUES(?,?,?,?,'IN',?)",
          (ts, d["product_id"], d["warehouse_id"], d["qty"], f"{d['rma_no']}-REP"))
        _op(d["ticket_id"], "次品翻新回补", _operator(), f"翻新合格 {d['qty']} 件回补库存")
        log_event("aftersale", f"{d['rma_no']} 次品翻新 {d['qty']} 件回补库存")
    elif action == "scrap":  # 报废：不回补
        x("UPDATE aftersale_defects SET status='SCRAPPED', handled_at=? WHERE id=? AND status='IN_STOCK'",
          (ts, did))
        _op(d["ticket_id"], "次品报废", _operator(), f"报废 {d['qty']} 件")
        log_event("aftersale", f"{d['rma_no']} 次品报废 {d['qty']} 件")
    else:
        return jsonify(ok=False, msg="action 仅支持 repair/scrap")
    return jsonify(ok=True)


@bp.get("/refunds")
def refunds_list():
    rows = q("""SELECT r.*, t.rma_no, t.atype, t.buyer, s.name shop_name
                FROM aftersale_refunds r
                JOIN aftersale_tickets t ON t.id=r.ticket_id
                LEFT JOIN shops s ON s.id=t.shop_id
                ORDER BY r.id DESC LIMIT 100""")
    for r in rows:
        r["time"] = _fmt(r["ts"])
        r["type_label"] = TYPES.get(r["atype"], r["atype"])
    s = q("SELECT COUNT(*) n, COALESCE(SUM(amount),0) total FROM aftersale_refunds", one=True)
    lt = time.localtime(now())
    day0 = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
    by_day = []
    for i in range(6, -1, -1):
        d0 = day0 - i * 86400
        d = q("SELECT COUNT(*) n, COALESCE(SUM(amount),0) v FROM aftersale_refunds "
              "WHERE ts>=? AND ts<?", (d0, d0 + 86400), one=True)
        by_day.append({"day": time.strftime("%m-%d", time.localtime(d0)),
                       "n": d["n"], "amount": round(d["v"], 2)})
    return jsonify(rows=rows, summary={"n": s["n"], "total": round(s["total"], 2)}, by_day=by_day)


@bp.get("/resends")
def resends_list():
    rows = q("""SELECT r.*, t.rma_no, t.atype, t.buyer FROM aftersale_resends r
                JOIN aftersale_tickets t ON t.id=r.ticket_id ORDER BY r.id DESC LIMIT 100""")
    for r in rows:
        r["time"] = _fmt(r["ts"])
        r["items"] = json.loads(r["items_json"] or "[]")
        r["type_label"] = TYPES.get(r["atype"], r["atype"])
    return jsonify(rows=rows)


# ---------------------------------------------------------------- API：CSV 导出

def _csv_response(header, rows, filename):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows(rows)
    return Response("﻿" + buf.getvalue(), mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f"attachment; filename={filename}"})


@bp.get("/export/refunds.csv")
def export_refunds():
    rows = [[r["id"], _fmt(r["ts"]), r["rma_no"], TYPES.get(r["atype"], r["atype"]),
             r["shop_name"] or "", r["buyer"] or "", f'{r["amount"]:.2f}', r["method"], r["note"] or ""]
            for r in q("""SELECT r.*, t.rma_no, t.atype, t.buyer, s.name shop_name
                          FROM aftersale_refunds r
                          JOIN aftersale_tickets t ON t.id=r.ticket_id
                          LEFT JOIN shops s ON s.id=t.shop_id ORDER BY r.id""")]
    return _csv_response(["退款ID", "时间", "RMA单号", "类型", "店铺", "买家", "金额", "方式", "备注"],
                         rows, "aftersale_refunds.csv")


@bp.get("/export/tickets.csv")
def export_tickets():
    rows = [[r["rma_no"], TYPES.get(r["atype"], r["atype"]), STATUSES.get(r["status"], r["status"]),
             r["platform_no"] or "", r["shop_name"] or "", r["buyer"] or "", r["reason"],
             f'{r["amount"]:.2f}', f'{r["refund_amount"]:.2f}',
             _fmt(r["created_at"]), _fmt(r["closed_at"])]
            for r in q("""SELECT t.*, s.name shop_name, o.platform_no
                          FROM aftersale_tickets t
                          LEFT JOIN shops s ON s.id=t.shop_id
                          LEFT JOIN orders o ON o.id=t.order_id ORDER BY t.id""")]
    return _csv_response(["RMA单号", "类型", "状态", "关联订单", "店铺", "买家", "理由",
                          "工单金额", "已退金额", "创建时间", "关闭时间"],
                         rows, "aftersale_tickets.csv")


# ---------------------------------------------------------------- API：统计看板 / 配置

@bp.get("/stats")
def stats():
    lt = time.localtime(now())
    day0 = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
    delivered = q("SELECT COUNT(*) n FROM orders WHERE status='DELIVERED'", one=True)["n"]
    total = q("SELECT COUNT(*) n FROM aftersale_tickets", one=True)["n"]
    pending = q("SELECT COUNT(*) n FROM aftersale_tickets WHERE status='PENDING'", one=True)["n"]
    processing = q("SELECT COUNT(*) n FROM aftersale_tickets WHERE status IN "
                   "('APPROVED','RECEIVED','INSPECTED')", one=True)["n"]
    today_new = q("SELECT COUNT(*) n FROM aftersale_tickets WHERE created_at>=?", (day0,), one=True)["n"]
    refund_total = round(q("SELECT COALESCE(SUM(amount),0) v FROM aftersale_refunds", one=True)["v"], 2)
    refund_today = round(q("SELECT COALESCE(SUM(amount),0) v FROM aftersale_refunds WHERE ts>=?",
                           (day0,), one=True)["v"], 2)
    rate = round(total / delivered * 100, 2) if delivered else 0.0
    avg = q("""SELECT AVG(COALESCE(closed_at, refunded_at, resent_at) - created_at) v
               FROM aftersale_tickets
               WHERE COALESCE(closed_at, refunded_at, resent_at) IS NOT NULL""", one=True)["v"]
    avg_hours = round((avg or 0) / 3600, 1)
    auto_n = q("SELECT COUNT(*) n FROM aftersale_tickets WHERE auto=1", one=True)["n"]

    by_shop = []
    for r in q("""SELECT s.id, s.name shop,
                  (SELECT COUNT(*) FROM orders o WHERE o.shop_id=s.id AND o.status='DELIVERED') delivered,
                  (SELECT COUNT(*) FROM aftersale_tickets t WHERE t.shop_id=s.id) tickets
                  FROM shops s"""):
        if r["delivered"] or r["tickets"]:
            r["rate"] = round(r["tickets"] / r["delivered"] * 100, 2) if r["delivered"] else 0.0
            by_shop.append(r)
    by_shop.sort(key=lambda r: -r["rate"])

    by_sku = []
    for r in q("""SELECT p.id, p.sku, p.name,
                  COALESCE((SELECT SUM(oi.qty) FROM order_items oi JOIN orders o ON o.id=oi.order_id
                            WHERE oi.product_id=p.id AND o.status='DELIVERED'),0) sold,
                  COALESCE((SELECT SUM(ai.qty) FROM aftersale_items ai
                            WHERE ai.product_id=p.id),0) ret
                  FROM products p"""):
        if r["sold"] or r["ret"]:
            r["rate"] = round(r["ret"] / r["sold"] * 100, 2) if r["sold"] else 0.0
            by_sku.append(r)
    by_sku.sort(key=lambda r: -r["rate"])

    reasons = q("SELECT reason, COUNT(*) n FROM aftersale_tickets GROUP BY reason ORDER BY n DESC")
    types = [{"atype": r["atype"], "label": TYPES.get(r["atype"], r["atype"]), "n": r["n"]}
             for r in q("SELECT atype, COUNT(*) n FROM aftersale_tickets GROUP BY atype ORDER BY n DESC")]
    trend, trend_labels = [], []
    for i in range(6, -1, -1):
        d0 = day0 - i * 86400
        trend.append(q("SELECT COUNT(*) n FROM aftersale_tickets WHERE created_at>=? AND created_at<?",
                       (d0, d0 + 86400), one=True)["n"])
        trend_labels.append(time.strftime("%m-%d", time.localtime(d0)))
    return jsonify(
        cards={"pending": pending, "processing": processing, "today_new": today_new,
               "refund_total": refund_total, "refund_today": refund_today,
               "rate": rate, "total": total, "delivered": delivered,
               "avg_hours": avg_hours, "auto_n": auto_n},
        by_shop=by_shop[:10], by_sku=by_sku[:10], reasons=reasons, types=types,
        trend=trend, trend_labels=trend_labels)


@bp.get("/summary")
def summary_text():
    """售后经营简报：一段可直接读的中文摘要 + 高风险买家排行（≥2 单售后）。"""
    lt = time.localtime(now())
    day0 = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
    pending = q("SELECT COUNT(*) n FROM aftersale_tickets WHERE status='PENDING'", one=True)["n"]
    today = q("SELECT COUNT(*) n FROM aftersale_tickets WHERE created_at>=?", (day0,), one=True)["n"]
    refund_today = round(q("SELECT COALESCE(SUM(amount),0) v FROM aftersale_refunds WHERE ts>=?",
                           (day0,), one=True)["v"], 2)
    auto_today = q("SELECT COUNT(*) n FROM aftersale_tickets WHERE auto=1 AND created_at>=? "
                   "AND refunded_at IS NOT NULL", (day0,), one=True)["n"]
    top_reason = q("SELECT reason, COUNT(*) n FROM aftersale_tickets "
                   "GROUP BY reason ORDER BY n DESC LIMIT 1", one=True)
    delivered = q("SELECT COUNT(*) n FROM orders WHERE status='DELIVERED'", one=True)["n"]
    total = q("SELECT COUNT(*) n FROM aftersale_tickets", one=True)["n"]
    rate = round(total / delivered * 100, 2) if delivered else 0.0
    text = (f"【售后简报】今日新增 {today} 单，退款 ¥{refund_today:g}；当前待审核 {pending} 单；"
            f"整体售后率 {rate}%。")
    if top_reason:
        text += f"主要理由为「{top_reason['reason']}」（{top_reason['n']} 单）。"
    if auto_today:
        text += f"小额秒退规则今日自动处理 {auto_today} 单，无需人工介入。"
    if pending == 0:
        text += "售后池已清空，运转良好 ✓"
    risk_buyers = q("""SELECT buyer, COUNT(*) n, ROUND(SUM(refund_amount),2) refunded
                       FROM aftersale_tickets WHERE status<>'REJECTED'
                       GROUP BY buyer HAVING COUNT(*)>=2 ORDER BY n DESC, refunded DESC LIMIT 8""")
    return jsonify(text=text, risk_buyers=risk_buyers)


@bp.get("/config")
def config_get():
    return jsonify(auto_refund_limit=_auto_refund_limit(),
                   auto_gen_prob=float(get_setting("aftersale_auto_gen_prob", 0.03)),
                   sla_minutes=float(get_setting("aftersale_sla_minutes", 30)))


@bp.post("/config")
def config_set():
    b = request.get_json(force=True, silent=True) or {}
    try:
        if "auto_refund_limit" in b:
            set_setting("aftersale_auto_refund_limit", max(0.0, float(b["auto_refund_limit"])))
        if "auto_gen_prob" in b:
            set_setting("aftersale_auto_gen_prob", min(0.5, max(0.0, float(b["auto_gen_prob"]))))
        if "sla_minutes" in b:
            set_setting("aftersale_sla_minutes", max(1.0, float(b["sla_minutes"])))
    except (TypeError, ValueError):
        return jsonify(ok=False, msg="参数非法")
    log_event("aftersale", "售后自动化参数已更新")
    return jsonify(ok=True, auto_refund_limit=_auto_refund_limit(),
                   auto_gen_prob=float(get_setting("aftersale_auto_gen_prob", 0.03)),
                   sla_minutes=float(get_setting("aftersale_sla_minutes", 30)))


# ---------------------------------------------------------------- 演示数据

_DEMO_BUYERS = ["陈晓雯", "刘志强", "王雅静", "李国豪", "张丽华", "杨文杰", "赵思琪", "周建明", "吴梦洁"]


def seed_demo():
    """构造少量已签收演示订单并驱动真实业务函数，生成覆盖各状态的售后样例。幂等。"""
    if q("SELECT 1 FROM aftersale_tickets LIMIT 1", one=True):
        return
    prods = q("SELECT * FROM products ORDER BY id")
    shops = q("SELECT id FROM shops ORDER BY id")
    if not prods or not shops:
        return
    oids = []
    for i in range(9):
        p = prods[i % len(prods)]
        qty = 1 + (i % 2)
        amount = round(p["price"] * qty, 2)
        t0 = now() - (i + 2) * 5400
        oid = x("""INSERT INTO orders(shop_id,platform_no,buyer,receiver,address,region,amount,status,
                   warehouse_id,auto,created_at,paid_at,shipped_at,delivered_at,cost)
                   VALUES(?,?,?,?,?,?,?,'DELIVERED',1,0,?,?,?,?,?)""",
                (shops[i % len(shops)]["id"], f"ASDEMO-{i + 1:03d}", _DEMO_BUYERS[i], _DEMO_BUYERS[i],
                 f"上海市浦东新区售后演示路 {i + 1} 号", "华东", amount,
                 t0, t0, t0 + 600, t0 + 1800, round(p["cost"] * qty, 2)))
        x("INSERT INTO order_items(order_id,product_id,qty,price) VALUES(?,?,?,?)",
          (oid, p["id"], qty, p["price"]))
        oids.append(oid)

    def _o(i):
        return q("SELECT * FROM orders WHERE id=?", (oids[i],), one=True)

    # 1) 小额仅退款 → 命中规则自动秒退
    _create_ticket(_o(0), "REFUND_ONLY", "不想要", auto=1, operator="平台推送",
                   amount=min(29.9, _o(0)["amount"]))
    # 2) 退货退款 · 待审核（带买家催单留言）
    tk, _e = _create_ticket(_o(1), "RETURN_REFUND", "质量问题", auto=1, operator="平台推送")
    _msg(tk["id"], "买家", "商品有瑕疵，麻烦尽快审核")
    # 3) 退货退款 · 已同意待寄回（买家已登记退货运单）
    tk, _e = _create_ticket(_o(2), "RETURN_REFUND", "尺寸不合", operator="演示")
    _approve(_ticket(tk["id"]), "演示")
    _register_return(_ticket(tk["id"]), f"SF{random.randint(10**11, 10**12 - 1)}", "顺丰", "演示")
    # 4) 退货退款 · 已收货待质检
    tk, _e = _create_ticket(_o(3), "RETURN_REFUND", "破损", auto=1, operator="平台推送")
    _approve(_ticket(tk["id"]), "演示")
    _receive(_ticket(tk["id"]), "演示")
    # 5) 退货退款 · 质检（1 件次品）+ 部分退款
    tk, _e = _create_ticket(_o(4), "RETURN_REFUND", "质量问题", operator="演示")
    _approve(_ticket(tk["id"]), "演示")
    _receive(_ticket(tk["id"]), "演示")
    it = q("SELECT * FROM aftersale_items WHERE ticket_id=?", (tk["id"],), one=True)
    _inspect(_ticket(tk["id"]),
             [{"product_id": it["product_id"], "good": max(0, it["qty"] - 1), "bad": min(1, it["qty"])}],
             "演示", "外包装破损")
    _refund(_ticket(tk["id"]), round(tk["amount"] * 0.6, 2), "原路退回", "演示", "部分退款：按 6 折协商")
    # 6) 换货 · 已同意（换发单已创建，待买家寄回）
    tk, _e = _create_ticket(_o(5), "EXCHANGE", "尺寸不合", operator="演示")
    _approve(_ticket(tk["id"]), "演示")
    # 7) 补发 → 已换发
    tk, _e = _create_ticket(_o(6), "RESEND", "破损", auto=1, operator="平台推送")
    _approve(_ticket(tk["id"]), "演示")
    # 8) 退货退款 · 审核拒绝
    tk, _e = _create_ticket(_o(7), "RETURN_REFUND", "不想要", operator="演示")
    _reject(_ticket(tk["id"]), "演示", "超出 7 天无理由期限")
    # 9) 退货退款 · 全流程闭环（全额退款后关闭）
    tk, _e = _create_ticket(_o(8), "RETURN_REFUND", "质量问题", operator="演示")
    _approve(_ticket(tk["id"]), "演示")
    _receive(_ticket(tk["id"]), "演示")
    it = q("SELECT * FROM aftersale_items WHERE ticket_id=?", (tk["id"],), one=True)
    _inspect(_ticket(tk["id"]), [{"product_id": it["product_id"], "good": it["qty"], "bad": 0}], "演示")
    _refund(_ticket(tk["id"]), tk["amount"], "原路退回", "演示", "全额退款")
    _close(_ticket(tk["id"]), "演示")
    # 已完结工单时间前移，让平均处理时长指标更真实
    x("UPDATE aftersale_tickets SET created_at=created_at-21600 WHERE status IN ('REFUNDED','CLOSED','RESENT')")
    log_event("aftersale", "售后中心演示数据初始化完成：9 笔样例工单覆盖全部状态")
