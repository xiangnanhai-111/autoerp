"""库存中心：中央库存池（一盘货）、锁定/扣减/回补、全渠道同步、库存流水。"""
from ..db import q, x, now, log_event


def available_in_wh(product_id, warehouse_id):
    r = q("SELECT qty, locked FROM stocks WHERE product_id=? AND warehouse_id=?",
          (product_id, warehouse_id), one=True)
    return (r["qty"] - r["locked"]) if r else 0


def available_total(product_id):
    r = q("SELECT COALESCE(SUM(qty-locked),0) v FROM stocks WHERE product_id=?", (product_id,), one=True)
    return r["v"]


def lock(product_id, warehouse_id, qty, ref):
    x("UPDATE stocks SET locked=locked+? WHERE product_id=? AND warehouse_id=?",
      (qty, product_id, warehouse_id))
    x("INSERT INTO stock_logs(ts,product_id,warehouse_id,delta,type,ref) VALUES(?,?,?,?,?,?)",
      (now(), product_id, warehouse_id, -qty, "LOCK", ref))


def unlock(product_id, warehouse_id, qty, ref):
    x("UPDATE stocks SET locked=MAX(0,locked-?) WHERE product_id=? AND warehouse_id=?",
      (qty, product_id, warehouse_id))
    x("INSERT INTO stock_logs(ts,product_id,warehouse_id,delta,type,ref) VALUES(?,?,?,?,?,?)",
      (now(), product_id, warehouse_id, qty, "UNLOCK", ref))


def deduct_locked(product_id, warehouse_id, qty, ref):
    """发货出库：扣减在库量并释放锁定"""
    x("UPDATE stocks SET qty=qty-?, locked=MAX(0,locked-?) WHERE product_id=? AND warehouse_id=?",
      (qty, qty, product_id, warehouse_id))
    x("INSERT INTO stock_logs(ts,product_id,warehouse_id,delta,type,ref) VALUES(?,?,?,?,?,?)",
      (now(), product_id, warehouse_id, -qty, "OUT", ref))


def inbound(product_id, warehouse_id, qty, ref):
    x("""INSERT INTO stocks(product_id,warehouse_id,qty,locked) VALUES(?,?,?,0)
         ON CONFLICT(product_id,warehouse_id) DO UPDATE SET qty=qty+excluded.qty""",
      (product_id, warehouse_id, qty))
    x("INSERT INTO stock_logs(ts,product_id,warehouse_id,delta,type,ref) VALUES(?,?,?,?,?,?)",
      (now(), product_id, warehouse_id, qty, "IN", ref))


def adjust(product_id, warehouse_id, delta, ref="手工调整"):
    x("""INSERT INTO stocks(product_id,warehouse_id,qty,locked) VALUES(?,?,?,0)
         ON CONFLICT(product_id,warehouse_id) DO UPDATE SET qty=qty+excluded.qty""",
      (product_id, warehouse_id, delta))
    x("INSERT INTO stock_logs(ts,product_id,warehouse_id,delta,type,ref) VALUES(?,?,?,?,?,?)",
      (now(), product_id, warehouse_id, delta, "ADJ", ref))


def sync_channels():
    """把可售库存推送到全部启用店铺（一盘货共享）。"""
    from ..adapters import get_adapter
    rows = q("""SELECT p.sku, COALESCE(SUM(s.qty-s.locked),0) avail
                FROM products p LEFT JOIN stocks s ON s.product_id=p.id GROUP BY p.id""")
    m = {r["sku"]: max(0, r["avail"]) for r in rows}
    n = 0
    for shop in q("SELECT * FROM shops WHERE enabled=1"):
        try:
            get_adapter(shop).push_inventory(m)
            n += 1
        except NotImplementedError:
            pass
        except Exception as e:  # 单店同步故障不阻断其他渠道
            log_event("error", f"店铺[{shop['code']}]库存同步失败：{str(e)[:120]}")
    return n


def overview():
    return q("""SELECT p.id, p.sku, p.name, p.category, p.cost, p.price, p.safety_stock,
                COALESCE(SUM(s.qty),0) qty, COALESCE(SUM(s.locked),0) locked,
                COALESCE(SUM(s.qty-s.locked),0) available
                FROM products p LEFT JOIN stocks s ON s.product_id=p.id
                GROUP BY p.id ORDER BY p.sku""")
