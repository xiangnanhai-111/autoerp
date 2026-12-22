"""统一待办、关联单据和采购匹配工作台。

双轨统一（SaaS 第三阶段）：收货/发票登记不再写独立登记表作为主数据，
统一走 workflow 单据链（收货真入库、发票跑三单匹配→应付/财务待办）；
workbench_receipts/invoices 仅作历史镜像保留（编号防重、旧数据不丢），
历史登记由 workflow.sync_workbench_docs() 幂等并入单据链。"""
import json
import math
from collections import defaultdict
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from flask import Blueprint, jsonify, request, session

from ..db import db, q, x, now, log_event

MODULE = {"key": "workbench", "label": "业务工作台", "icon": "📋", "order": 2}
bp = Blueprint("m_workbench", __name__, url_prefix="/api/workbench")

SCHEMA = """
CREATE TABLE IF NOT EXISTS workbench_notes(
  source TEXT NOT NULL, source_id INTEGER NOT NULL, assignee TEXT DEFAULT '',
  note TEXT DEFAULT '', updated_by TEXT, updated_at REAL,
  PRIMARY KEY(source, source_id));
CREATE TABLE IF NOT EXISTS workbench_purchase_reviews(
  po_id INTEGER PRIMARY KEY, decision TEXT NOT NULL, note TEXT DEFAULT '',
  reviewer TEXT, reviewed_at REAL);
CREATE TABLE IF NOT EXISTS workbench_receipts(
  id INTEGER PRIMARY KEY, po_id INTEGER NOT NULL, reference TEXT NOT NULL,
  created_at REAL, operator TEXT, UNIQUE(po_id, reference));
CREATE TABLE IF NOT EXISTS workbench_receipt_lines(
  receipt_id INTEGER NOT NULL, item_id INTEGER NOT NULL, qty INTEGER NOT NULL,
  PRIMARY KEY(receipt_id, item_id));
CREATE TABLE IF NOT EXISTS workbench_invoices(
  id INTEGER PRIMARY KEY, po_id INTEGER NOT NULL, supplier_id INTEGER NOT NULL,
  reference TEXT NOT NULL, created_at REAL, operator TEXT,
  UNIQUE(supplier_id, reference));
CREATE TABLE IF NOT EXISTS workbench_invoice_lines(
  invoice_id INTEGER NOT NULL, item_id INTEGER NOT NULL, qty INTEGER NOT NULL,
  unit_cents INTEGER NOT NULL, PRIMARY KEY(invoice_id, item_id));
CREATE TABLE IF NOT EXISTS workbench_product_content(
  id INTEGER PRIMARY KEY, product_id INTEGER NOT NULL, locale TEXT NOT NULL,
  platform TEXT NOT NULL, version INTEGER NOT NULL, title TEXT NOT NULL,
  description TEXT DEFAULT '', bullets TEXT DEFAULT '[]', category_id TEXT DEFAULT '',
  attributes_json TEXT DEFAULT '{}', images_json TEXT DEFAULT '[]',
  source TEXT DEFAULT 'manual', status TEXT DEFAULT 'DRAFT',
  updated_by TEXT, created_at REAL,
  UNIQUE(product_id, locale, platform, version));
"""

SOURCES = (
    ("order", "订单异常", "orders", "SELECT id, platform_no ref, exception_reason detail, created_at ts FROM orders WHERE status='EXCEPTION'"),
    ("purchase", "采购待确认", "purchases", "SELECT id, 'PO-'||id ref, '待确认采购' detail, created_at ts FROM purchase_orders WHERE status='SUGGESTED'"),
    ("aftersale", "售后待审核", "aftersale", "SELECT id, rma_no ref, reason detail, created_at ts FROM aftersale_tickets WHERE status='PENDING'"),
    ("publish", "铺货失败", "listing_publish", "SELECT id, '任务-'||id ref, error detail, created_at ts FROM publish_tasks WHERE status='FAILED'"),
    ("price", "调价建议", "ai", "SELECT id, '调价-'||id ref, reason detail, ts FROM price_suggestions WHERE status='PENDING'"),
)


def actor():
    return str(session.get("user") or "admin")


@bp.get("/tasks")
def tasks():
    notes = {(r["source"], r["source_id"]): r for r in q("SELECT * FROM workbench_notes")}
    rows = []
    for source, label, route, sql in SOURCES:
        for row in q(sql):
            note = notes.get((source, row["id"]), {})
            rows.append({**row, "source": source, "label": label, "route": route,
                         "assignee": note.get("assignee", ""), "note": note.get("note", "")})
    rows.sort(key=lambda r: r["ts"] or 0, reverse=True)
    return jsonify(rows=rows)


@bp.post("/tasks/<source>/<int:ident>")
def save_task(source, ident):
    spec = next((s for s in SOURCES if s[0] == source), None)
    if not spec or not any(r["id"] == ident for r in q(spec[3])):
        return jsonify(ok=False, msg="待办已处理或不存在"), 404
    data = request.get_json(silent=True) or {}
    assignee, note = str(data.get("assignee", "")).strip(), str(data.get("note", "")).strip()
    if len(assignee) > 80 or len(note) > 1000:
        return jsonify(ok=False, msg="负责人或备注过长"), 400
    x("""INSERT INTO workbench_notes(source,source_id,assignee,note,updated_by,updated_at)
         VALUES(?,?,?,?,?,?) ON CONFLICT(source,source_id) DO UPDATE SET
         assignee=excluded.assignee,note=excluded.note,updated_by=excluded.updated_by,updated_at=excluded.updated_at""",
      (source, ident, assignee, note, actor(), now()))
    log_event("workbench", f"更新待办 {source} #{ident} 的负责人和备注")
    return jsonify(ok=True)


@bp.post("/purchase/<int:po_id>/review")
def review_purchase(po_id):
    data = request.get_json(silent=True) or {}
    decision, note = data.get("decision"), str(data.get("note", "")).strip()
    if decision not in ("approve", "reject") or len(note) > 1000:
        return jsonify(ok=False, msg="请选择审核结果并检查备注"), 400
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        po = c.execute("""SELECT po.status,s.lead_time_min FROM purchase_orders po
            LEFT JOIN suppliers s ON s.id=po.supplier_id WHERE po.id=?""", (po_id,)).fetchone()
        if not po or po["status"] != "SUGGESTED":
            return jsonify(ok=False, msg="采购单已处理或不存在"), 409
        status = "PLACED" if decision == "approve" else "CANCELLED"
        expected = now() + (po["lead_time_min"] or 0) * 60 if decision == "approve" else None
        c.execute("UPDATE purchase_orders SET status=?,expected_at=? WHERE id=?", (status, expected, po_id))
        c.execute("INSERT INTO workbench_purchase_reviews VALUES(?,?,?,?,?)", (po_id, decision, note, actor(), now()))
    log_event("workbench", f"采购单 PO-{po_id} {'通过' if decision == 'approve' else '拒绝'}审核")
    return jsonify(ok=True, status=status)


@bp.get("/documents")
def documents():
    term = request.args.get("q", "").strip()[:100]
    like = "%" + term + "%"
    orders = q("SELECT id,platform_no ref,status,created_at ts FROM orders WHERE platform_no LIKE ? OR CAST(id AS TEXT)=? ORDER BY id DESC LIMIT 50", (like, term))
    purchases = q("SELECT id,'PO-'||id ref,status,created_at ts FROM purchase_orders WHERE ('PO-'||id) LIKE ? OR CAST(id AS TEXT)=? ORDER BY id DESC LIMIT 50", (like, term))
    aftersales = q("SELECT id,rma_no ref,status,created_at ts FROM aftersale_tickets WHERE rma_no LIKE ? ORDER BY id DESC LIMIT 50", (like,))
    publishes = q("SELECT id,'批次-'||id ref,status,created_at ts FROM publish_batches WHERE ('批次-'||id) LIKE ? OR name LIKE ? ORDER BY id DESC LIMIT 50", (like, like))
    rows = [{**r, "type": typ, "label": label} for typ, label, group in
            (("order", "销售订单", orders), ("purchase", "采购单", purchases),
             ("aftersale", "售后单", aftersales), ("publish", "铺货批次", publishes)) for r in group]
    rows.sort(key=lambda r: r["ts"] or 0, reverse=True)
    return jsonify(rows=rows[:100])


@bp.get("/documents/<kind>/<int:ident>")
def document(kind, ident):
    tables = {"order": "orders", "purchase": "purchase_orders", "aftersale": "aftersale_tickets", "publish": "publish_batches"}
    if kind not in tables:
        return jsonify(ok=False, msg="未知单据类型"), 404
    row = q(f"SELECT * FROM {tables[kind]} WHERE id=?", (ident,), one=True)
    if not row:
        return jsonify(ok=False, msg="单据不存在"), 404
    related, items = [], []
    if kind == "order":
        items = q("SELECT p.sku,p.name,i.qty,i.price FROM order_items i JOIN products p ON p.id=i.product_id WHERE i.order_id=?", (ident,))
        related = [{"type": "aftersale", "id": r["id"], "ref": r["rma_no"]} for r in q("SELECT id,rma_no FROM aftersale_tickets WHERE order_id=?", (ident,))]
    elif kind == "aftersale" and row.get("order_id"):
        order = q("SELECT id,platform_no ref FROM orders WHERE id=?", (row["order_id"],), one=True)
        if order:
            related.append({**order, "type": "order"})
    elif kind == "purchase":
        items = q("SELECT i.id,p.sku,p.name,i.qty,i.cost FROM purchase_items i JOIN products p ON p.id=i.product_id WHERE i.po_id=?", (ident,))
    elif kind == "publish":
        related = [{"type": "task", **r} for r in q("SELECT id,platform,status FROM publish_tasks WHERE batch_id=?", (ident,))]
        row.pop("listing_json", None)
    return jsonify(ok=True, record=row, items=items, related=related)


def cents(value):
    try:
        n = Decimal(str(value))
        if not n.is_finite() or n < 0 or n > Decimal("100000000"):
            raise ValueError("单价超出范围")
        return int((n * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except (InvalidOperation, TypeError):
        raise ValueError("单价格式错误") from None


def parse_lines(data, invoice=False):
    lines = data.get("lines")
    if not isinstance(lines, list) or not lines:
        raise ValueError("请填写明细")
    result, seen = [], set()
    for line in lines:
        if not isinstance(line, dict):
            raise ValueError("明细格式错误")
        item, qty = line.get("item_id"), line.get("qty")
        if type(item) is not int or type(qty) is not int or item <= 0 or not 0 < qty <= 1000000 or item in seen:
            raise ValueError("明细编号或数量无效，且不能重复")
        seen.add(item)
        result.append((item, qty, cents(line.get("unit_price"))) if invoice else (item, qty))
    return result


@bp.get("/matching/<int:po_id>")
def matching(po_id):
    from . import workflow as wf
    wf.sync_workbench_docs()  # 历史登记先并入单据链，再汇总（幂等）
    po = q("SELECT id,supplier_id,status,total_cost FROM purchase_orders WHERE id=?", (po_id,), one=True)
    if not po:
        return jsonify(ok=False, msg="采购单不存在"), 404
    items = q("SELECT i.id item_id,p.sku,i.qty,i.cost FROM purchase_items i JOIN products p ON p.id=i.product_id WHERE i.po_id=?", (po_id,))
    # 收货/开票汇总以 workflow 单据链为准（含已并入的历史登记），不再双轨计数
    received = {r["item_id"]: r["qty"] for r in q("""SELECT pi.id item_id,SUM(ri.qty) qty
        FROM wf_receipt_items ri JOIN wf_receipts rc ON rc.id=ri.receipt_id
        JOIN purchase_items pi ON pi.po_id=rc.po_id AND pi.product_id=ri.product_id
        WHERE rc.po_id=? GROUP BY pi.id""", (po_id,))}
    invoiced = {r["item_id"]: r for r in q("""SELECT pi.id item_id,SUM(bi.qty) qty,
        SUM(bi.qty*bi.price*100) amount, MIN(bi.price*100) min_price, MAX(bi.price*100) max_price
        FROM wf_supplier_bill_items bi JOIN wf_supplier_bills b ON b.id=bi.bill_id
        JOIN purchase_items pi ON pi.po_id=b.po_id AND pi.product_id=bi.product_id
        WHERE b.po_id=? GROUP BY pi.id""", (po_id,))}
    for item in items:
        i = item["item_id"]
        inv = invoiced.get(i, {})
        item.update(received=received.get(i, 0), invoiced=inv.get("qty", 0),
                    amount_cents=inv.get("amount", 0))
        item["difference"] = (item["invoiced"] > item["received"] or item["received"] > item["qty"]
                              or (bool(inv) and (inv["min_price"] != cents(item["cost"])
                                                 or inv["max_price"] != cents(item["cost"]))))
    status = "DIFFERENCE" if any(i["difference"] for i in items) else (
        "MATCHED" if items and all(i["invoiced"] == i["received"] == i["qty"] for i in items) else "PENDING")
    return jsonify(ok=True, po=po, items=items, status=status,
                   receipts=q("""SELECT id, COALESCE(NULLIF(note,''),'RC-'||id) reference, created_at
                                 FROM wf_receipts WHERE po_id=? ORDER BY id""", (po_id,)),
                   invoices=q("""SELECT id, COALESCE(NULLIF(bill_no,''),'账单#'||id) reference, created_at
                                 FROM wf_supplier_bills WHERE po_id=? ORDER BY id""", (po_id,)),
                   unified=True)


@bp.post("/matching/<int:po_id>/<kind>")
def record_match(po_id, kind):
    """登记收货/发票：统一走 workflow 单据链（收货真入库、发票三单匹配），
    workbench 表只留镜像防编号重复。旧入口保留，行为与待办审批页一致。"""
    if kind not in ("receipts", "invoices"):
        return jsonify(ok=False, msg="未知单据类型"), 400
    from . import workflow as wf
    data = request.get_json(silent=True) or {}
    try:
        ref = str(data.get("reference", "")).strip()
        if not ref or len(ref) > 100:
            raise ValueError("请填写有效的单据编号")
        lines = parse_lines(data, kind == "invoices")
        po = q("SELECT * FROM purchase_orders WHERE id=?", (po_id,), one=True)
        if not po or po["status"] not in ("PLACED", "PARTIAL", "RECEIVED"):
            raise ValueError("仅已下达或已收货的采购单可登记匹配资料")
        item_map = {r["id"]: r["product_id"] for r in
                    q("SELECT id,product_id FROM purchase_items WHERE po_id=?", (po_id,))}
        if any(line[0] not in item_map for line in lines):
            raise ValueError("明细不属于该采购单")
        # 编号防重（镜像表唯一约束 + 单据链标记双查）
        if kind == "receipts":
            dup = q("SELECT id FROM workbench_receipts WHERE po_id=? AND reference=?",
                    (po_id, ref), one=True) or q(
                "SELECT id FROM wf_receipts WHERE po_id=? AND note=?", (po_id, f"WB:{ref}"), one=True)
        else:
            dup = q("SELECT id FROM workbench_invoices WHERE supplier_id=? AND reference=?",
                    (po["supplier_id"], ref), one=True) or q(
                "SELECT id FROM wf_supplier_bills WHERE po_id=? AND bill_no=?",
                (po_id, f"WB:{ref}"), one=True)
        if dup:
            return jsonify(ok=False, msg="单据编号已存在"), 409
        if kind == "receipts":
            # 已收货完成的单只补单据不重复入库；未收完的真收货入库
            ok, msg, rid, status = wf.receive_po_lines(
                po_id, [(item_map[i], qty) for i, qty in lines],
                note=f"WB:{ref}", do_inbound=po["status"] != "RECEIVED")
            if not ok:
                raise ValueError(msg)
            with db() as c:
                cur = c.execute("INSERT INTO workbench_receipts(po_id,reference,created_at,operator) VALUES(?,?,?,?)",
                                (po_id, ref, now(), actor()))
                c.executemany("INSERT INTO workbench_receipt_lines VALUES(?,?,?)",
                              [(cur.lastrowid, i, qty) for i, qty in lines])
            result = {"receipt_id": rid, "status": status}
        else:
            ok, msg, bid, match = wf.register_bill_lines(
                po_id, [(item_map[i], qty, unit_cents / 100) for i, qty, unit_cents in lines],
                bill_no=f"WB:{ref}")
            if not ok:
                raise ValueError(msg)
            with db() as c:
                cur = c.execute("""INSERT INTO workbench_invoices(po_id,supplier_id,reference,created_at,operator)
                                   VALUES(?,?,?,?,?)""", (po_id, po["supplier_id"], ref, now(), actor()))
                c.executemany("INSERT INTO workbench_invoice_lines VALUES(?,?,?,?)",
                              [(cur.lastrowid, i, qty, uc) for i, qty, uc in lines])
            result = {"bill_id": bid, "match": match}
    except (ValueError, TypeError) as e:
        return jsonify(ok=False, msg=str(e)), 400
    except __import__("sqlite3").IntegrityError:
        return jsonify(ok=False, msg="单据编号已存在"), 409
    log_event("workbench", f"采购单 PO-{po_id} 登记{kind} {ref}（已并入单据链）")
    return jsonify(ok=True, unified=True, **result)


def plan_rows(conn, lead_days, cover_days):
    """按近 30 天销量、在库可用量、在途和安全库存计算建议量。"""
    rows = conn.execute("""SELECT p.id,p.sku,p.name,p.cost,p.safety_stock,
      COALESCE((SELECT SUM(s.qty-s.locked) FROM stocks s WHERE s.product_id=p.id),0) available,
      COALESCE((SELECT SUM(i.qty) FROM purchase_items i JOIN purchase_orders po ON po.id=i.po_id
        WHERE i.product_id=p.id AND po.status IN ('SUGGESTED','PLACED')),0) inbound,
      COALESCE((SELECT SUM(i.qty) FROM order_items i JOIN orders o ON o.id=i.order_id
        WHERE i.product_id=p.id AND o.created_at>=? AND o.status NOT IN ('CANCELLED','EXCEPTION')),0) sold
      FROM products p ORDER BY p.id""", (now() - 30 * 86400,)).fetchall()
    result = []
    for row in rows:
        r = dict(row)
        r["daily_sales"] = round(r["sold"] / 30, 2)
        target = math.ceil(r["sold"] / 30 * (lead_days + cover_days) + r["safety_stock"])
        r["suggested"] = max(0, target - r["available"] - r["inbound"])
        if r["suggested"]:
            result.append(r)
    return result


def plan_days(data):
    lead, cover = data.get("lead_days", 7), data.get("cover_days", 14)
    try:
        lead, cover = int(lead), int(cover)
    except (ValueError, TypeError):
        raise ValueError("天数必须是整数") from None
    if not 1 <= lead <= 365 or not 1 <= cover <= 365:
        raise ValueError("天数须在 1 至 365 之间")
    return lead, cover


@bp.get("/plan")
def plan():
    try:
        lead, cover = plan_days(request.args)
    except ValueError as e:
        return jsonify(ok=False, msg=str(e)), 400
    with db() as c:
        rows = plan_rows(c, lead, cover)
    return jsonify(ok=True, rows=rows, suppliers=q("SELECT id,name FROM suppliers ORDER BY id"))


@bp.post("/plan/draft")
def draft_plan():
    data = request.get_json(silent=True) or {}
    try:
        lead, cover = plan_days(data)
        supplier, product = data.get("supplier_id"), data.get("product_id")
        if type(supplier) is not int or type(product) is not int:
            raise ValueError("请选择供应商和商品")
        with db() as c:
            c.execute("BEGIN IMMEDIATE")
            if not c.execute("SELECT id FROM suppliers WHERE id=?", (supplier,)).fetchone():
                raise ValueError("供应商不存在")
            row = next((r for r in plan_rows(c, lead, cover) if r["id"] == product), None)
            if not row:
                raise ValueError("当前商品无需补货，请刷新计划")
            qty = row["suggested"]
            po = c.execute("""INSERT INTO purchase_orders(supplier_id,status,auto,created_at,total_cost)
                VALUES(?,'SUGGESTED',0,?,?)""", (supplier, now(), round(qty * row["cost"], 2))).lastrowid
            c.execute("INSERT INTO purchase_items(po_id,product_id,qty,cost) VALUES(?,?,?,?)", (po, product, qty, row["cost"]))
    except ValueError as e:
        return jsonify(ok=False, msg=str(e)), 400
    log_event("workbench", f"采购计划生成待确认采购单 PO-{po}")
    return jsonify(ok=True, po_id=po, qty=qty)


@bp.get("/content/<int:product_id>")
def content_history(product_id):
    product = q("SELECT id,sku,name FROM products WHERE id=?", (product_id,), one=True)
    if not product:
        return jsonify(ok=False, msg="商品不存在"), 404
    return jsonify(ok=True, product=product, rows=q("SELECT * FROM workbench_product_content WHERE product_id=? ORDER BY id DESC", (product_id,)))


@bp.get("/content")
def content_products():
    term = "%" + request.args.get("q", "").strip()[:100] + "%"
    return jsonify(rows=q("SELECT id,sku,name FROM products WHERE sku LIKE ? OR name LIKE ? ORDER BY id LIMIT 50", (term, term)))


@bp.post("/content/<int:product_id>")
def save_content(product_id):
    data = request.get_json(silent=True) or {}
    locale, platform = str(data.get("locale", "")).strip(), str(data.get("platform", "")).strip()
    title, description = str(data.get("title", "")).strip(), str(data.get("description", "")).strip()
    if not locale or not platform or not title or len(locale) > 20 or len(platform) > 30 or len(title) > 500 or len(description) > 20000:
        return jsonify(ok=False, msg="请填写有效的语言、平台和标题，检查文本长度"), 400
    with db() as c:
        c.execute("BEGIN IMMEDIATE")
        if not c.execute("SELECT id FROM products WHERE id=?", (product_id,)).fetchone():
            return jsonify(ok=False, msg="商品不存在"), 404
        version = c.execute("""SELECT COALESCE(MAX(version),0)+1 FROM workbench_product_content
            WHERE product_id=? AND locale=? AND platform=?""", (product_id, locale, platform)).fetchone()[0]
        c.execute("""INSERT INTO workbench_product_content(product_id,locale,platform,version,title,description,updated_by,created_at)
            VALUES(?,?,?,?,?,?,?,?)""", (product_id, locale, platform, version, title, description, actor(), now()))
    log_event("workbench", f"商品 #{product_id} 保存资料 {locale}/{platform} v{version}")
    return jsonify(ok=True, version=version)
