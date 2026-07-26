"""订单履约引擎：抓单→审单→分仓路由(锁库存)→电子面单→发货→物流跟踪→签收。
每一步幂等；异常单转 EXCEPTION 进人工池；处理后可重新进入流水线。
"""
import random
from ..db import q, x, xr, now, log_event, get_setting
from ..adapters import get_adapter
from . import rules, inventory

SHIP_DELAY = 20      # 秒：路由后模拟仓内作业时长
DELIVER_DELAY = 45   # 秒：发货后模拟在途时长
STUCK_TIMEOUT = 120  # 秒：中间态滞留超时（进程中断兜底）


_shop_err_ts = {}  # 店铺级故障限频记录


def _shop_fail(shop, stage, e):
    """单店适配器故障：降噪告警（每店每10分钟最多记一次），不影响其他店铺。"""
    import time as _t
    key = f"{shop['id']}:{stage}"
    if _t.time() - _shop_err_ts.get(key, 0) > 600:
        _shop_err_ts[key] = _t.time()
        log_event("error", f"店铺[{shop['code']}]{stage}失败：{str(e)[:120]}")


def pull_shop_orders(shop, orders=None, cancels=None):
    """单店抓单入库（幂等）+ 取消处理。orders/cancels 传入时直接投喂
    （浏览器插件 ingest 等推送式通道），否则走适配器拉取（轮询/文件摆渡）。"""
    if orders is None:
        ad = get_adapter(shop)
        try:
            orders = ad.fetch_new_orders()
            cancels = ad.fetch_cancellations()
        except NotImplementedError:
            return 0
        except Exception as e:  # 缺凭证/平台故障/限流耗尽：跳过该店，其余店铺继续
            _shop_fail(shop, "抓单", e)
            return 0
    new_orders, cancels = orders, (cancels or [])
    created = 0
    for o in new_orders:
        if q("SELECT id FROM orders WHERE platform_no=?", (o["platform_no"],), one=True):
            continue  # 幂等：重复推送直接跳过
        cost = 0.0
        oid = x("""INSERT INTO orders(shop_id,platform_no,buyer,receiver,address,region,amount,
                   status,auto,created_at,paid_at) VALUES(?,?,?,?,?,?,?,'NEW',1,?,?)""",
                (shop["id"], o["platform_no"], o["buyer"], o["receiver"], o["address"],
                 o["region"], o["amount"], now(), o.get("paid_at", now())))
        for it in o["items"]:
            p = q("SELECT id, cost FROM products WHERE sku=?", (it["sku"],), one=True)
            if p:
                x("INSERT INTO order_items(order_id,product_id,qty,price) VALUES(?,?,?,?)",
                  (oid, p["id"], it["qty"], it["price"]))
                cost += p["cost"] * it["qty"]
        x("UPDATE orders SET cost=? WHERE id=?", (round(cost, 2), oid))
        created += 1
    for pno in cancels:
        # 条件迁移：只允许发货前取消；订单若已被并发线程推进到 ROUTING 及之后则拒绝，避免孤儿锁
        if xr("UPDATE orders SET status='CANCELLED', cancel_reason='买家取消' "
              "WHERE platform_no=? AND status IN ('NEW','AUDITED')", (pno,)) == 1:
            log_event("order", f"订单 {pno} 买家取消，已自动关闭")
    return created


def pull_orders():
    created = 0
    for shop in q("SELECT * FROM shops WHERE enabled=1"):
        created += pull_shop_orders(shop)
    if created:
        log_event("order", f"自动抓单 {created} 笔")
    return created


def audit_new():
    n_ok = n_ex = 0
    for o in q("SELECT * FROM orders WHERE status='NEW' LIMIT 200"):
        items = q("SELECT * FROM order_items WHERE order_id=?", (o["id"],))
        ok, reason = rules.audit_order(o, items)
        if ok:
            # 条件迁移：仅当仍是 NEW 才允许置 AUDITED，防止并发线程用旧快照回退已推进的订单
            if xr("UPDATE orders SET status='AUDITED', audited_at=? WHERE id=? AND status='NEW'",
                  (now(), o["id"])) == 1:
                n_ok += 1
        else:
            if xr("UPDATE orders SET status='EXCEPTION', exception_reason=? WHERE id=? AND status='NEW'",
                  (reason, o["id"])) == 1:
                log_event("exception", f"订单 {o['platform_no']} 转人工池：{reason}")
                n_ex += 1
    return n_ok, n_ex


def route_audited():
    """并发安全：先原子认领（AUDITED→ROUTING），认领成功者才允许锁库存，杜绝双线程重复锁定。"""
    n = 0
    for o in q("SELECT * FROM orders WHERE status='AUDITED' LIMIT 200"):
        if xr("UPDATE orders SET status='ROUTING' WHERE id=? AND status='AUDITED'", (o["id"],)) != 1:
            continue  # 已被其他工作线程认领
        items = q("SELECT * FROM order_items WHERE order_id=?", (o["id"],))
        wid, reason = rules.route_warehouse(o, items)
        if wid is None:
            x("UPDATE orders SET status='EXCEPTION', exception_reason=? WHERE id=?", (reason, o["id"]))
            log_event("exception", f"订单 {o['platform_no']} 转人工池：{reason}")
            continue
        for it in items:
            inventory.lock(it["product_id"], wid, it["qty"], f"ORD-{o['id']}")
        waybill = f"SF{random.randint(10**11, 10**12-1)}"
        x("UPDATE orders SET status='ROUTED', warehouse_id=?, waybill=? WHERE id=?", (wid, waybill, o["id"]))
        n += 1
    return n


def ship_routed():
    """并发安全：原子认领（ROUTED→PACKING）后才扣减库存，防重复出库。"""
    n = 0
    t = now()
    for o in q("SELECT * FROM orders WHERE status='ROUTED'"):
        if t - (o["audited_at"] or o["created_at"]) < SHIP_DELAY:
            continue
        if xr("UPDATE orders SET status='PACKING' WHERE id=? AND status='ROUTED'", (o["id"],)) != 1:
            continue
        items = q("SELECT * FROM order_items WHERE order_id=?", (o["id"],))
        for it in items:
            inventory.deduct_locked(it["product_id"], o["warehouse_id"], it["qty"], f"ORD-{o['id']}")
        shop = q("SELECT * FROM shops WHERE id=?", (o["shop_id"],), one=True)
        try:
            get_adapter(shop).notify_shipment(o["platform_no"], o["waybill"])
        except NotImplementedError:
            pass
        x("UPDATE orders SET status='SHIPPED', shipped_at=? WHERE id=?", (t, o["id"]))
        n += 1
    if n:
        log_event("ship", f"自动打单发货 {n} 笔")
    return n


def sweep_stuck():
    """中间态兜底：进程若在 ROUTING/PACKING 中途中断，滞留单转例外池人工核查（不自动重锁，避免资损）。"""
    t = now()
    for st in ("ROUTING", "PACKING"):
        for o in q("SELECT id, platform_no, audited_at, created_at FROM orders WHERE status=?", (st,)):
            if t - (o["audited_at"] or o["created_at"]) > STUCK_TIMEOUT:
                if xr("UPDATE orders SET status='EXCEPTION', exception_reason=? WHERE id=? AND status=?",
                      (f"{st} 态滞留超时（疑似进程中断），请核查库存后人工放行", o["id"], st)) == 1:
                    log_event("exception", f"订单 {o['platform_no']} {st} 滞留超时转人工池")


def track_shipped():
    n = 0
    t = now()
    for o in q("SELECT * FROM orders WHERE status='SHIPPED'"):
        if t - o["shipped_at"] >= DELIVER_DELAY:
            x("UPDATE orders SET status='DELIVERED', delivered_at=? WHERE id=?", (t, o["id"]))
            n += 1
    return n


def resolve_exception(order_id, action, note=""):
    """人工池处理：approve=放行重审 / cancel=关闭订单"""
    o = q("SELECT * FROM orders WHERE id=?", (order_id,), one=True)
    if not o or o["status"] != "EXCEPTION":
        return False
    if action == "approve":
        ok = xr("UPDATE orders SET status='AUDITED', audited_at=?, exception_reason=NULL, auto=0 "
                "WHERE id=? AND status='EXCEPTION'", (now(), order_id)) == 1
        if ok:
            log_event("manual", f"人工放行订单 {o['platform_no']} {note}")
        return ok
    ok = xr("UPDATE orders SET status='CANCELLED', cancel_reason=? WHERE id=? AND status='EXCEPTION'",
            (note or "人工关闭", order_id)) == 1
    if ok:
        log_event("manual", f"人工关闭订单 {o['platform_no']} {note}")
    return ok


def run_pipeline():
    audit_new()
    route_audited()
    ship_routed()
    track_shipped()
    sweep_stuck()
