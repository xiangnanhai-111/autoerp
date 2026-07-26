"""财务对账：账单拉取→逐笔勾对→差异归类→成本分摊→订单级利润→报表。"""
from ..db import q, x, now, log_event
from ..adapters import get_adapter


def pull_and_reconcile():
    """对已签收且未对账的订单拉取结算账单并自动勾对。"""
    n_bills = 0
    for shop in q("SELECT * FROM shops WHERE enabled=1"):
        orders = q("""SELECT o.* FROM orders o
                      WHERE o.shop_id=? AND o.status='DELIVERED'
                      AND NOT EXISTS (SELECT 1 FROM recons r WHERE r.order_id=o.id) LIMIT 100""",
                   (shop["id"],))
        if not orders:
            continue
        try:
            bill_data = get_adapter(shop).fetch_settlement(orders)
        except NotImplementedError:
            continue
        except Exception as e:  # 单店结算拉取故障不阻断其他店铺对账
            log_event("error", f"店铺[{shop['code']}]账单拉取失败：{str(e)[:120]}")
            continue
        bill = x("""INSERT INTO bills(shop_id,period,income,commission,ad_fee,other_fee,created_at)
                    VALUES(?,?,?,?,?,?,?)""",
                 (shop["id"], bill_data["period"],
                  round(sum(l["amount"] for l in bill_data["lines"]), 2),
                  round(sum(l["commission"] for l in bill_data["lines"]), 2),
                  bill_data.get("ad_fee", 0),
                  round(sum(l["fee"] for l in bill_data["lines"]), 2), now()))
        n_bills += 1
        omap = {o["platform_no"]: o for o in orders}
        ad_share = bill_data.get("ad_fee", 0) / max(len(bill_data["lines"]), 1)
        import json as _json
        from ..vault import dec_config as _dec
        cr = _dec(shop.get("config_json")).get("commission_rate", 0.05)
        for line in bill_data["lines"]:
            lid = x("INSERT INTO bill_lines(bill_id,platform_no,amount,commission,fee) VALUES(?,?,?,?,?)",
                    (bill, line["platform_no"], line["amount"], line["commission"], line["fee"]))
            o = omap.get(line["platform_no"])
            if not o:
                continue
            expected_comm = round(o["amount"] * cr, 2)
            actual_net = round(line["amount"] - line["commission"] - line["fee"], 2)
            expected_net = round(o["amount"] - expected_comm - line["fee"], 2)
            diff = round(actual_net - expected_net, 2)
            status = "MATCHED" if abs(diff) < 0.01 else "DIFF"
            category = None if status == "MATCHED" else ("平台多扣费" if diff < 0 else "平台少扣费")
            x("""INSERT INTO recons(order_id,bill_line_id,expected,actual,diff,status,category,created_at)
                 VALUES(?,?,?,?,?,?,?,?)""",
              (o["id"], lid, expected_net, actual_net, diff, status, category, now()))
            # 订单级利润 = 回款净额 - 商品成本 - 广告分摊
            fee_total = round(line["commission"] + line["fee"] + ad_share, 2)
            profit = round(line["amount"] - fee_total - o["cost"], 2)
            x("UPDATE orders SET fee=?, profit=? WHERE id=?", (fee_total, profit, o["id"]))
            if profit < 0:
                log_event("finance", f"⚠ 亏损单 {o['platform_no']}：利润 {profit}")
    if n_bills:
        log_event("finance", f"自动拉取并勾对 {n_bills} 份平台账单")
    return n_bills


def profit_summary():
    total = q("""SELECT COUNT(*) n, COALESCE(SUM(amount),0) gmv, COALESCE(SUM(profit),0) profit,
                 COALESCE(SUM(cost),0) cost, COALESCE(SUM(fee),0) fee
                 FROM orders WHERE profit IS NOT NULL""", one=True)
    by_shop = q("""SELECT s.name shop, COUNT(*) n, ROUND(SUM(o.amount),2) gmv, ROUND(SUM(o.profit),2) profit
                   FROM orders o JOIN shops s ON s.id=o.shop_id
                   WHERE o.profit IS NOT NULL GROUP BY o.shop_id ORDER BY profit DESC""")
    by_product = q("""SELECT p.sku, p.name, SUM(oi.qty) qty, ROUND(SUM(oi.qty*oi.price),2) gmv
                      FROM order_items oi JOIN orders o ON o.id=oi.order_id JOIN products p ON p.id=oi.product_id
                      WHERE o.status NOT IN ('CANCELLED') GROUP BY p.id ORDER BY gmv DESC LIMIT 10""")
    diff = q("SELECT COUNT(*) n, COALESCE(ROUND(SUM(diff),2),0) amount FROM recons WHERE status='DIFF'", one=True)
    matched = q("SELECT COUNT(*) n FROM recons WHERE status='MATCHED'", one=True)
    return {"total": total, "by_shop": by_shop, "by_product": by_product,
            "diff": diff, "matched": matched["n"]}
