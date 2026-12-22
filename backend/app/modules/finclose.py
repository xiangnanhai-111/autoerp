"""财务闭环（SaaS 商业化第三阶段 + 第四阶段可落地部分）。

- 应收与结算：平台结算账单与订单核对（复用 bills/bill_lines/recons 对账结果），
  差异进财务待办（workflow wf_todos），应收记录、回款登记（只登记，不真实收款）、
  售后退款关联原订单与结算/应收记录。
- 到岸成本：按采购批次分摊运费/关税/其他（按数量/金额/重量），
  分摊结果写入 profit_freight 并重算利润，利润页成本依据可见批次。
- 供应商管理：档案（交期/最小起订量/联系人）、报价、交付表现
  （准时率/平均交期/价差率/匹配异常率/采购金额）。
- 第四阶段：商品资料完整度、批量维护（类目/安全库存/调价）、批量任务进度记录。

真实平台结算拉取走原 finance 服务（需店铺凭证）；本模块的登记均为系统内记录，
不宣称真实支付/回款已上线。
"""
import math

from flask import Blueprint, jsonify, request, session

from ..db import log_event, now, q, x
from . import workflow as wf

MODULE = {"key": "finclose", "label": "财务闭环", "icon": "🧮", "order": 7}

SCHEMA = """
CREATE TABLE IF NOT EXISTS fin_receivables(
  id INTEGER PRIMARY KEY, order_id INTEGER UNIQUE, platform_no TEXT, shop_id INTEGER,
  expected REAL DEFAULT 0, settled REAL, fee REAL DEFAULT 0, diff REAL,
  status TEXT DEFAULT 'OPEN', bill_id INTEGER, bill_line_id INTEGER,
  collected REAL DEFAULT 0, created_at REAL, updated_at REAL);
CREATE INDEX IF NOT EXISTS idx_fin_recv_status ON fin_receivables(status);
CREATE TABLE IF NOT EXISTS fin_collections(
  id INTEGER PRIMARY KEY, receivable_id INTEGER, amount REAL, method TEXT DEFAULT '',
  note TEXT DEFAULT '', operator TEXT DEFAULT '', created_at REAL);
CREATE TABLE IF NOT EXISTS fin_refund_links(
  id INTEGER PRIMARY KEY, ticket_id INTEGER, refund_id INTEGER UNIQUE, order_id INTEGER,
  receivable_id INTEGER, amount REAL, created_at REAL);
CREATE TABLE IF NOT EXISTS fin_landed_batches(
  id INTEGER PRIMARY KEY, batch_no TEXT UNIQUE, po_id INTEGER, freight REAL DEFAULT 0,
  duty REAL DEFAULT 0, other REAL DEFAULT 0, total REAL DEFAULT 0,
  method TEXT DEFAULT 'value', status TEXT DEFAULT 'ALLOCATED',
  operator TEXT DEFAULT '', created_at REAL);
CREATE TABLE IF NOT EXISTS fin_landed_items(
  id INTEGER PRIMARY KEY, batch_id INTEGER, product_id INTEGER, sku TEXT, qty INTEGER,
  base_amount REAL DEFAULT 0, allocated REAL DEFAULT 0, unit_extra REAL DEFAULT 0);
CREATE TABLE IF NOT EXISTS supplier_profiles(
  supplier_id INTEGER PRIMARY KEY, lead_days INTEGER DEFAULT 7, moq INTEGER DEFAULT 1,
  contact TEXT DEFAULT '', note TEXT DEFAULT '', updated_at REAL);
CREATE TABLE IF NOT EXISTS supplier_quotes(
  id INTEGER PRIMARY KEY, supplier_id INTEGER, product_id INTEGER, price REAL,
  moq INTEGER DEFAULT 1, lead_days INTEGER DEFAULT 7, valid_until REAL,
  operator TEXT DEFAULT '', created_at REAL);
CREATE TABLE IF NOT EXISTS fin_batch_tasks(
  id INTEGER PRIMARY KEY, kind TEXT, title TEXT, total INTEGER DEFAULT 0,
  done INTEGER DEFAULT 0, status TEXT DEFAULT 'DONE', detail TEXT DEFAULT '',
  operator TEXT DEFAULT '', created_at REAL, finished_at REAL);
"""

bp = Blueprint("m_finclose", __name__, url_prefix="/api/finclose")
DIFF_TOL = 0.01  # 结算差异容忍（元）


def _user():
    try:
        return session.get("user") or "admin"
    except RuntimeError:
        return "system"


def _role():
    try:
        return session.get("role") or ("admin" if _user() == "admin" else "viewer")
    except RuntimeError:
        return "admin"


# ---------------------------------------------------------------- 应收与结算
def _upsert_receivable(order, expected, settled, fee, bill_id=None, bill_line_id=None):
    """建/更新应收；有结算且差异超容忍 → DIFF + 财务待办（幂等）。返回 (id, status, diff)。"""
    diff = None if settled is None else round(settled - expected, 2)
    old = q("SELECT * FROM fin_receivables WHERE order_id=?", (order["id"],), one=True)
    collected = old["collected"] if old else 0
    if settled is None:
        status = "OPEN"
    elif abs(diff) > DIFF_TOL:
        status = "DIFF"
    elif collected >= settled - DIFF_TOL and settled > 0:
        status = "RECEIVED"
    elif collected > 0:
        status = "PARTIAL"
    else:
        status = "MATCHED"
    if old:
        # 已回款/已接受差异的不被同步打回
        if old["status"] in ("RECEIVED",) and status in ("MATCHED", "PARTIAL"):
            status = old["status"]
        x("""UPDATE fin_receivables SET expected=?, settled=?, fee=?, diff=?, status=?,
             bill_id=COALESCE(?,bill_id), bill_line_id=COALESCE(?,bill_line_id), updated_at=?
             WHERE id=?""",
          (expected, settled, fee, diff, status, bill_id, bill_line_id, now(), old["id"]))
        rid = old["id"]
    else:
        rid = x("""INSERT INTO fin_receivables(order_id,platform_no,shop_id,expected,settled,fee,
                   diff,status,bill_id,bill_line_id,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (order["id"], order["platform_no"], order["shop_id"], expected, settled,
                 fee, diff, status, bill_id, bill_line_id, now(), now()))
        wf.link("order", order["id"], "receivable", rid, "receivable")
    if status == "DIFF":
        wf.create_todo(f"结算差异 {order['platform_no']}",
                       f"应收 ¥{expected:.2f}，平台结算 ¥{settled:.2f}，差异 ¥{diff:.2f}",
                       kind="settlement", source="fin_diff", source_id=rid,
                       role="finance", priority="high")
    return rid, status, diff


def sync_settlements():
    """从对账结果（recons/bill_lines）+ 已签收订单生成应收；售后退款关联原订单/应收。幂等。"""
    n_recv = n_diff = n_refund = 0
    for r in q("""SELECT rc.*, o.platform_no, o.shop_id, o.amount FROM recons rc
                  JOIN orders o ON o.id=rc.order_id"""):
        line = q("SELECT * FROM bill_lines WHERE id=?", (r["bill_line_id"],), one=True) or {}
        order = {"id": r["order_id"], "platform_no": r["platform_no"], "shop_id": r["shop_id"]}
        _, status, _ = _upsert_receivable(order, r["expected"], r["actual"],
                                          (line.get("commission") or 0) + (line.get("fee") or 0),
                                          line.get("bill_id"), r["bill_line_id"])
        n_recv += 1
        n_diff += 1 if status == "DIFF" else 0
    for o in q("""SELECT o.* FROM orders o WHERE o.status='DELIVERED'
                  AND NOT EXISTS (SELECT 1 FROM fin_receivables f WHERE f.order_id=o.id)"""):
        _upsert_receivable(o, round((o["amount"] or 0) - (o["fee"] or 0), 2), None, o["fee"] or 0)
        n_recv += 1
    # 售后退款 → 原订单 → 应收/结算记录
    try:
        refunds = q("""SELECT rf.*, t.order_id FROM aftersale_refunds rf
                       JOIN aftersale_tickets t ON t.id=rf.ticket_id""")
    except Exception:
        refunds = []
    for rf in refunds:
        if q("SELECT id FROM fin_refund_links WHERE refund_id=?", (rf["id"],), one=True):
            continue
        recv = q("SELECT id FROM fin_receivables WHERE order_id=?", (rf["order_id"],), one=True)
        x("""INSERT INTO fin_refund_links(ticket_id,refund_id,order_id,receivable_id,amount,created_at)
             VALUES(?,?,?,?,?,?)""",
          (rf["ticket_id"], rf["id"], rf["order_id"], recv["id"] if recv else None,
           rf["amount"], now()))
        if recv:
            wf.link("receivable", recv["id"], "aftersale_refund", rf["id"], "refund_of")
        n_refund += 1
    return {"receivables": n_recv, "diffs": n_diff, "refund_links": n_refund}


@bp.post("/settlements/sync")
def settlements_sync():
    r = sync_settlements()
    log_event("finance", f"应收结算同步：应收 {r['receivables']} 笔，差异 {r['diffs']} 笔，"
                         f"退款关联 {r['refund_links']} 笔")
    return jsonify(ok=True, **r)


@bp.post("/settlements/register")
def settlement_register():
    """登记平台结算账单行（手工录入/导入）：与订单核对，差异进财务待办。"""
    d = request.get_json(force=True) or {}
    pno = str(d.get("platform_no") or "").strip()
    order = q("SELECT * FROM orders WHERE platform_no=?", (pno,), one=True)
    if not order:
        return jsonify(ok=False, msg="订单不存在，请核对平台单号"), 404
    try:
        settled = round(float(d["settled"]), 2)
        fee = round(float(d.get("fee") or 0), 2)
        expected = round(float(d["expected"]), 2) if d.get("expected") not in (None, "") \
            else round((order["amount"] or 0) - fee, 2)
    except (TypeError, ValueError, KeyError):
        return jsonify(ok=False, msg="结算金额必填且为数字"), 400
    bill_id = x("""INSERT INTO bills(shop_id,period,income,commission,ad_fee,other_fee,created_at,status)
                   VALUES(?,?,?,0,0,?,?,'REGISTERED')""",
                (order["shop_id"], str(d.get("period") or "手工登记"), settled, fee, now()))
    line_id = x("INSERT INTO bill_lines(bill_id,platform_no,amount,commission,fee) VALUES(?,?,?,?,?)",
                (bill_id, pno, settled + fee, 0, fee))
    rid, status, diff = _upsert_receivable(order, expected, settled, fee, bill_id, line_id)
    wf.link("bill", bill_id, "receivable", rid, "settles")
    log_event("finance", f"结算登记 {pno}：应收 ¥{expected} 结算 ¥{settled} 差异 ¥{diff}（{status}）")
    return jsonify(ok=True, receivable_id=rid, status=status, diff=diff,
                   todo_created=status == "DIFF")


@bp.get("/receivables")
def receivables():
    status = request.args.get("status", "")
    sql = """SELECT f.*, s.name shop_name,
             (SELECT COUNT(*) FROM fin_refund_links l WHERE l.receivable_id=f.id) refund_n,
             (SELECT COALESCE(SUM(amount),0) FROM fin_refund_links l WHERE l.receivable_id=f.id) refund_amt
             FROM fin_receivables f LEFT JOIN shops s ON s.id=f.shop_id"""
    rows = q(sql + (" WHERE f.status=? ORDER BY f.id DESC LIMIT 200" if status
                    else " ORDER BY f.id DESC LIMIT 200"), (status,) if status else ())
    return jsonify(rows=rows)


@bp.post("/receivables/<int:rid>/collect")
def receivable_collect(rid):
    """回款登记（只登记，不执行真实收款）。"""
    d = request.get_json(force=True) or {}
    r = q("SELECT * FROM fin_receivables WHERE id=?", (rid,), one=True)
    if not r:
        return jsonify(ok=False, msg="应收不存在"), 404
    try:
        amount = round(float(d["amount"]), 2)
    except (TypeError, ValueError, KeyError):
        return jsonify(ok=False, msg="回款金额必填"), 400
    if amount <= 0:
        return jsonify(ok=False, msg="回款金额须大于 0"), 400
    x("INSERT INTO fin_collections(receivable_id,amount,method,note,operator,created_at) "
      "VALUES(?,?,?,?,?,?)", (rid, amount, d.get("method", ""), d.get("note", ""), _user(), now()))
    collected = round((r["collected"] or 0) + amount, 2)
    target = r["settled"] if r["settled"] is not None else r["expected"]
    status = r["status"]
    if status != "DIFF":
        status = "RECEIVED" if collected >= target - DIFF_TOL else "PARTIAL"
    x("UPDATE fin_receivables SET collected=?, status=?, updated_at=? WHERE id=?",
      (collected, status, now(), rid))
    log_event("finance", f"应收 #{rid} 回款登记 ¥{amount}（累计 ¥{collected}）")
    return jsonify(ok=True, collected=collected, status=status)


@bp.post("/receivables/<int:rid>/resolve")
def receivable_resolve(rid):
    """财务处理结算差异：接受差异（按结算额确认）并关待办。"""
    r = q("SELECT * FROM fin_receivables WHERE id=? AND status='DIFF'", (rid,), one=True)
    if not r:
        return jsonify(ok=False, msg="结算差异不存在或已处理"), 404
    if _role() not in ("admin", "finance"):
        return jsonify(ok=False, msg="需财务处理"), 403
    status = "RECEIVED" if (r["collected"] or 0) >= (r["settled"] or 0) - DIFF_TOL \
        and (r["settled"] or 0) > 0 else "MATCHED"
    x("UPDATE fin_receivables SET status=?, updated_at=? WHERE id=?", (status, now(), rid))
    x("""UPDATE wf_todos SET status='DONE',done_at=?,done_by=?
         WHERE source='fin_diff' AND source_id=? AND status='OPEN'""", (now(), _user(), rid))
    log_event("finance", f"结算差异 {r['platform_no']} 已接受（差异 ¥{r['diff']}，{_user()}）")
    return jsonify(ok=True, status=status)


@bp.get("/refunds")
def refund_links():
    sync_settlements()
    return jsonify(rows=q("""SELECT l.*, t.rma_no, o.platform_no, f.status recv_status,
                             f.settled recv_settled
                             FROM fin_refund_links l
                             LEFT JOIN aftersale_tickets t ON t.id=l.ticket_id
                             LEFT JOIN orders o ON o.id=l.order_id
                             LEFT JOIN fin_receivables f ON f.id=l.receivable_id
                             ORDER BY l.id DESC LIMIT 100"""))


# ---------------------------------------------------------------- 到岸成本
@bp.get("/landed/pos")
def landed_pos():
    return jsonify(rows=q("""SELECT po.id, po.status, po.total_cost, s.name supplier
                             FROM purchase_orders po JOIN suppliers s ON s.id=po.supplier_id
                             WHERE po.status IN ('PLACED','PARTIAL','RECEIVED')
                             ORDER BY po.id DESC LIMIT 50"""))


@bp.post("/landed")
def landed_create():
    """到岸成本分摊：运费+关税+其他按采购批次分摊到 SKU，写入利润引擎并重算。
    method: value 按采购金额 / qty 按数量 / weight 按重量。"""
    d = request.get_json(force=True) or {}
    po = q("SELECT * FROM purchase_orders WHERE id=?", (d.get("po_id"),), one=True)
    if not po:
        return jsonify(ok=False, msg="采购单不存在"), 404
    try:
        freight = round(float(d.get("freight") or 0), 2)
        duty = round(float(d.get("duty") or 0), 2)
        other = round(float(d.get("other") or 0), 2)
    except (TypeError, ValueError):
        return jsonify(ok=False, msg="成本金额须为数字"), 400
    total = round(freight + duty + other, 2)
    if total <= 0:
        return jsonify(ok=False, msg="到岸成本合计须大于 0"), 400
    method = d.get("method") if d.get("method") in ("value", "qty", "weight") else "value"
    batch_no = str(d.get("batch_no") or f"LANDED-PO{po['id']}").strip()
    if q("SELECT id FROM fin_landed_batches WHERE batch_no=?", (batch_no,), one=True):
        return jsonify(ok=False, msg="批次号已存在，换一个批次号"), 409
    items = q("""SELECT pi.product_id, pi.qty, pi.cost, p.sku, p.name, p.weight
                 FROM purchase_items pi JOIN products p ON p.id=pi.product_id WHERE pi.po_id=?""",
              (po["id"],))
    if not items:
        return jsonify(ok=False, msg="采购单无明细"), 400
    bases = []
    for it in items:
        base = {"value": it["qty"] * it["cost"], "qty": it["qty"],
                "weight": it["qty"] * (it["weight"] or 0.3)}[method]
        bases.append(base)
    base_sum = sum(bases) or 1
    bid = x("""INSERT INTO fin_landed_batches(batch_no,po_id,freight,duty,other,total,method,operator,created_at)
               VALUES(?,?,?,?,?,?,?,?,?)""",
            (batch_no, po["id"], freight, duty, other, total, method, _user(), now()))
    allocated_rows, remain = [], total
    for i, (it, base) in enumerate(zip(items, bases)):
        alloc = round(total * base / base_sum, 2) if i < len(items) - 1 else round(remain, 2)
        remain = round(remain - alloc, 2)
        unit = round(alloc / it["qty"], 4) if it["qty"] else 0
        x("""INSERT INTO fin_landed_items(batch_id,product_id,sku,qty,base_amount,allocated,unit_extra)
             VALUES(?,?,?,?,?,?,?)""", (bid, it["product_id"], it["sku"], it["qty"],
                                        round(base, 2), alloc, unit))
        # 联动利润：分摊额作为该 SKU 头程/到岸成本进利润引擎（line_fee 已分摊，不再抛比）
        x("""INSERT INTO profit_freight(batch_no,sku,qty,weight_g,vol_cm3,chargeable_g,line_fee,batch_fee,day,created_at)
             VALUES(?,?,?,0,0,0,?,?,date('now','localtime'),?)""",
          (batch_no, it["sku"], it["qty"], alloc, total, now()))
        allocated_rows.append({"sku": it["sku"], "qty": it["qty"], "allocated": alloc,
                               "unit_extra": unit})
    wf.link("po", po["id"], "landed_batch", bid, "landed_cost")
    from . import profit as profit_mod
    rebuilt = profit_mod.rebuild()
    log_event("finance", f"到岸成本 {batch_no}：PO-{po['id']} 分摊 ¥{total}"
                         f"（运费 ¥{freight} 关税 ¥{duty} 其他 ¥{other}，按{method}），利润重算 {rebuilt} 行")
    return jsonify(ok=True, batch_id=bid, batch_no=batch_no, total=total,
                   items=allocated_rows, profit_rebuilt=rebuilt)


@bp.get("/landed")
def landed_list():
    rows = q("SELECT * FROM fin_landed_batches ORDER BY id DESC LIMIT 50")
    for r in rows:
        r["items"] = q("SELECT * FROM fin_landed_items WHERE batch_id=?", (r["id"],))
    return jsonify(rows=rows)


# ---------------------------------------------------------------- 供应商
def _supplier_perf(sid):
    pos = q("SELECT * FROM purchase_orders WHERE supplier_id=?", (sid,))
    received = [p for p in pos if p["received_at"]]
    ontime = [p for p in received if p["expected_at"] and p["received_at"] <= p["expected_at"]]
    leads = [(p["received_at"] - p["created_at"]) / 86400 for p in received if p["created_at"]]
    # 价差：账单价 vs 采购价（金额加权）
    diff_rows = q("""SELECT bi.qty, bi.price, pi.cost FROM wf_supplier_bill_items bi
                     JOIN wf_supplier_bills b ON b.id=bi.bill_id
                     JOIN purchase_items pi ON pi.po_id=b.po_id AND pi.product_id=bi.product_id
                     WHERE b.supplier_id=?""", (sid,))
    base = sum(r["qty"] * r["cost"] for r in diff_rows)
    price_diff_pct = round(sum(r["qty"] * (r["price"] - r["cost"]) for r in diff_rows)
                           / base * 100, 2) if base else None
    matches = q("""SELECT COUNT(*) n, SUM(CASE WHEN m.status='EXCEPTION' THEN 1 ELSE 0 END) ex
                   FROM wf_matches m JOIN wf_supplier_bills b ON b.id=m.bill_id
                   WHERE b.supplier_id=?""", (sid,), one=True)
    return {
        "po_n": len(pos), "received_n": len(received),
        "amount": round(sum(p["total_cost"] or 0 for p in pos), 2),
        "ontime_pct": round(len(ontime) / len(received) * 100, 1) if received else None,
        "avg_lead_days": round(sum(leads) / len(leads), 1) if leads else None,
        "price_diff_pct": price_diff_pct,
        "match_exception_pct": round((matches["ex"] or 0) / matches["n"] * 100, 1)
        if matches["n"] else None,
    }


@bp.get("/suppliers")
def suppliers():
    rows = q("""SELECT s.*, p.lead_days, p.moq, p.contact, p.note
                FROM suppliers s LEFT JOIN supplier_profiles p ON p.supplier_id=s.id
                ORDER BY s.id""")
    for r in rows:
        r["lead_days"] = r["lead_days"] if r["lead_days"] is not None else 7
        r["moq"] = r["moq"] if r["moq"] is not None else 1
        r["perf"] = _supplier_perf(r["id"])
        r["quotes"] = q("""SELECT qt.*, p.sku, p.name FROM supplier_quotes qt
                           JOIN products p ON p.id=qt.product_id
                           WHERE qt.supplier_id=? ORDER BY qt.id DESC LIMIT 20""", (r["id"],))
    return jsonify(rows=rows,
                   products=q("SELECT id,sku,name,cost FROM products ORDER BY id LIMIT 200"))


@bp.post("/suppliers")
def supplier_create():
    d = request.get_json(force=True) or {}
    name = str(d.get("name") or "").strip()
    if not name:
        return jsonify(ok=False, msg="供应商名称必填"), 400
    sid = x("INSERT INTO suppliers(name,lead_time_min) VALUES(?,2)", (name,))
    _save_profile(sid, d)
    return jsonify(ok=True, id=sid)


def _save_profile(sid, d):
    try:
        lead = max(1, min(365, int(d.get("lead_days") or 7)))
        moq = max(1, int(d.get("moq") or 1))
    except (TypeError, ValueError):
        lead, moq = 7, 1
    x("""INSERT INTO supplier_profiles(supplier_id,lead_days,moq,contact,note,updated_at)
         VALUES(?,?,?,?,?,?) ON CONFLICT(supplier_id) DO UPDATE SET
         lead_days=excluded.lead_days, moq=excluded.moq, contact=excluded.contact,
         note=excluded.note, updated_at=excluded.updated_at""",
      (sid, lead, moq, str(d.get("contact") or ""), str(d.get("note") or ""), now()))


@bp.post("/suppliers/<int:sid>/profile")
def supplier_profile(sid):
    if not q("SELECT id FROM suppliers WHERE id=?", (sid,), one=True):
        return jsonify(ok=False, msg="供应商不存在"), 404
    _save_profile(sid, request.get_json(force=True) or {})
    log_event("supplier", f"供应商 #{sid} 档案更新（交期/MOQ）")
    return jsonify(ok=True)


@bp.post("/suppliers/<int:sid>/quotes")
def supplier_quote(sid):
    d = request.get_json(force=True) or {}
    prod = q("SELECT * FROM products WHERE id=? OR sku=?",
             (d.get("product_id"), str(d.get("sku") or "")), one=True)
    if not prod:
        return jsonify(ok=False, msg="商品不存在"), 404
    try:
        price = round(float(d["price"]), 2)
        moq = max(1, int(d.get("moq") or 1))
        lead = max(1, min(365, int(d.get("lead_days") or 7)))
    except (TypeError, ValueError, KeyError):
        return jsonify(ok=False, msg="报价必填且为数字"), 400
    qid = x("""INSERT INTO supplier_quotes(supplier_id,product_id,price,moq,lead_days,operator,created_at)
               VALUES(?,?,?,?,?,?,?)""", (sid, prod["id"], price, moq, lead, _user(), now()))
    return jsonify(ok=True, id=qid)


# ---------------------------------------------------------------- 第四阶段：商品资料 / 批量
@bp.get("/products/completeness")
def product_completeness():
    rows = q("SELECT * FROM products ORDER BY id LIMIT 300")
    for r in rows:
        checks = {
            "名称": bool(r["name"]), "类目": bool(r["category"]),
            "成本": bool(r["cost"]), "售价": bool(r["price"]),
            "重量": bool(r["weight"]), "安全库存": bool(r["safety_stock"]),
        }
        try:
            checks["资料版本"] = bool(q(
                "SELECT 1 FROM workbench_product_content WHERE product_id=? LIMIT 1",
                (r["id"],), one=True))
        except Exception:
            checks["资料版本"] = False
        r["checks"] = checks
        r["score"] = round(sum(checks.values()) / len(checks) * 100)
        r["missing"] = [k for k, v in checks.items() if not v]
    avg = round(sum(r["score"] for r in rows) / len(rows)) if rows else 0
    return jsonify(rows=rows, avg_score=avg)


@bp.post("/products/batch")
def product_batch():
    """批量维护：类目 / 安全库存 / 售价调整（百分比），全程记批量任务进度。"""
    d = request.get_json(force=True) or {}
    ids = [int(i) for i in (d.get("ids") or []) if str(i).isdigit()]
    if not ids:
        return jsonify(ok=False, msg="请选择商品"), 400
    task_id = x("""INSERT INTO fin_batch_tasks(kind,title,total,done,status,operator,created_at)
                   VALUES('product_batch',?,?,0,'RUNNING',?,?)""",
                (f"批量维护 {len(ids)} 个商品", len(ids), _user(), now()))
    done, detail = 0, []
    for pid in ids:
        p = q("SELECT * FROM products WHERE id=?", (pid,), one=True)
        if not p:
            continue
        sets, args = [], []
        if d.get("category"):
            sets.append("category=?"); args.append(str(d["category"]))
        if d.get("safety_stock") not in (None, ""):
            sets.append("safety_stock=?"); args.append(max(0, int(d["safety_stock"])))
        if d.get("price_pct") not in (None, ""):
            pct = float(d["price_pct"])
            sets.append("price=?"); args.append(round((p["price"] or 0) * (1 + pct / 100), 2))
        if sets:
            x(f"UPDATE products SET {','.join(sets)} WHERE id=?", (*args, pid))
            done += 1
            detail.append(p["sku"])
        x("UPDATE fin_batch_tasks SET done=? WHERE id=?", (done, task_id))
    x("""UPDATE fin_batch_tasks SET status='DONE', done=?, detail=?, finished_at=? WHERE id=?""",
      (done, ",".join(detail), now(), task_id))
    log_event("product", f"批量维护完成：{done}/{len(ids)} 个商品")
    return jsonify(ok=True, task_id=task_id, done=done, total=len(ids))


@bp.get("/batch_tasks")
def batch_tasks():
    return jsonify(rows=q("SELECT * FROM fin_batch_tasks ORDER BY id DESC LIMIT 50"))


@bp.get("/overview")
def overview():
    sync_settlements()
    recv = q("""SELECT status, COUNT(*) n, COALESCE(SUM(expected),0) expected,
                COALESCE(SUM(settled),0) settled, COALESCE(SUM(collected),0) collected
                FROM fin_receivables GROUP BY status""")
    by_status = {r["status"]: r for r in recv}
    return jsonify(
        receivable_open=round(sum(r["expected"] for s, r in by_status.items()
                                  if s in ("OPEN", "MATCHED", "PARTIAL", "DIFF")), 2),
        diff_n=by_status.get("DIFF", {}).get("n", 0),
        collected=round(sum(r["collected"] for r in recv), 2),
        landed_total=round(q("SELECT COALESCE(SUM(total),0) v FROM fin_landed_batches",
                             one=True)["v"], 2),
        suppliers=q("SELECT COUNT(*) n FROM suppliers", one=True)["n"],
        by_status=by_status)
