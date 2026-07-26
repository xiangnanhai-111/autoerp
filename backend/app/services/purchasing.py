"""采购自动化：销速→补货点→自动采购单→到货入库回补。金额阈值内全自动，超阈值转人工确认。"""
from ..db import q, x, now, log_event
from . import rules, inventory


def sales_velocity(product_id, window_min):
    """近 window_min 分钟销量/分钟"""
    since = now() - window_min * 60
    r = q("""SELECT COALESCE(SUM(oi.qty),0) v FROM order_items oi
             JOIN orders o ON o.id=oi.order_id
             WHERE oi.product_id=? AND o.created_at>=? AND o.status NOT IN ('CANCELLED','EXCEPTION')""",
          (product_id, since), one=True)
    return r["v"] / max(window_min, 1)


def inbound_qty(product_id):
    r = q("""SELECT COALESCE(SUM(pi.qty),0) v FROM purchase_items pi
             JOIN purchase_orders po ON po.id=pi.po_id
             WHERE pi.product_id=? AND po.status IN ('SUGGESTED','PLACED')""", (product_id,), one=True)
    return r["v"]


def check_reorder():
    """低于补货点自动生成采购单；阈值内自动下单（PLACED），超阈值留 SUGGESTED 待人工。"""
    p = rules.purchase_params()
    sup = q("SELECT * FROM suppliers ORDER BY id LIMIT 1", one=True)
    if not sup:
        return 0
    lines = []
    for prod in q("SELECT * FROM products"):
        vel = sales_velocity(prod["id"], p["velocity_window_min"])
        reorder_point = max(prod["safety_stock"], vel * p["cover_target_min"] * 0.5)
        avail = inventory.available_total(prod["id"]) + inbound_qty(prod["id"])
        if avail < reorder_point:
            need = int(max(prod["safety_stock"], vel * p["cover_target_min"]) - avail + 1)
            if need > 0:
                lines.append((prod, need))
    if not lines:
        return 0
    total = sum(prod["cost"] * need for prod, need in lines)
    auto = total <= p["auto_po_limit_amount"]
    status = "PLACED" if auto else "SUGGESTED"
    po = x("""INSERT INTO purchase_orders(supplier_id,status,auto,created_at,expected_at,total_cost)
              VALUES(?,?,?,?,?,?)""",
           (sup["id"], status, int(auto), now(), now() + sup["lead_time_min"] * 60, round(total, 2)))
    for prod, need in lines:
        x("INSERT INTO purchase_items(po_id,product_id,qty,cost) VALUES(?,?,?,?)",
          (po, prod["id"], need, prod["cost"]))
    log_event("purchase", f"{'自动下达' if auto else '生成待确认'}采购单 PO-{po}（{len(lines)} SKU，¥{total:.0f}）")
    return 1


def receive_due():
    """到货：交期已到的 PLACED 单自动入库回补（入默认主仓）。"""
    wh = q("SELECT * FROM warehouses ORDER BY priority LIMIT 1", one=True)
    n = 0
    for po in q("SELECT * FROM purchase_orders WHERE status='PLACED' AND expected_at<=?", (now(),)):
        for it in q("SELECT * FROM purchase_items WHERE po_id=?", (po["id"],)):
            inventory.inbound(it["product_id"], wh["id"], it["qty"], f"PO-{po['id']}")
        x("UPDATE purchase_orders SET status='RECEIVED', received_at=? WHERE id=?", (now(), po["id"]))
        log_event("purchase", f"采购单 PO-{po['id']} 到货入库，库存已回补")
        n += 1
    return n


def place(po_id):
    po = q("SELECT * FROM purchase_orders WHERE id=? AND status='SUGGESTED'", (po_id,), one=True)
    if not po:
        return False
    sup = q("SELECT * FROM suppliers WHERE id=?", (po["supplier_id"],), one=True)
    x("UPDATE purchase_orders SET status='PLACED', expected_at=? WHERE id=?",
      (now() + sup["lead_time_min"] * 60, po_id))
    log_event("manual", f"人工确认采购单 PO-{po_id}")
    return True
