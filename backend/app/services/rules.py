"""规则引擎：审单 / 分仓路由 / 采购 / 定价 规则均存库、可在设置页调整，运营自助配置。"""
import json
from ..db import q


def get_rules(rtype):
    rows = q("SELECT * FROM rules WHERE rtype=? AND enabled=1 ORDER BY priority", (rtype,))
    for r in rows:
        r["params"] = json.loads(r["params_json"] or "{}")
    return rows


def audit_order(order, items):
    """返回 (通过?, 原因)。规则全部通过才自动放行。"""
    for r in get_rules("AUDIT"):
        p = r["params"]
        if order["buyer"] in p.get("blacklist_buyers", []):
            return False, f"命中黑名单买家[{order['buyer']}]"
        if p.get("max_amount") and order["amount"] > p["max_amount"]:
            return False, f"订单金额 {order['amount']} 超过阈值 {p['max_amount']}"
        if p.get("max_qty_per_item"):
            for it in items:
                if it["qty"] > p["max_qty_per_item"]:
                    return False, f"单品数量 {it['qty']} 超过阈值（疑似异常/批发单）"
        if p.get("min_address_len") and len(order["address"] or "") < p["min_address_len"]:
            return False, "收货地址过短/不完整"
    return True, None


def route_warehouse(order, items):
    """返回 (warehouse_id, 原因)。优先区域映射仓，库存不足自动改仓。"""
    from .inventory import available_in_wh
    whs = q("SELECT * FROM warehouses ORDER BY priority")
    ordered = list(whs)
    for r in get_rules("ROUTING"):
        code = (r["params"].get("region_map") or {}).get(order["region"])
        if code:
            ordered = sorted(whs, key=lambda w: (w["code"] != code, w["priority"]))
            break
    for w in ordered:
        if all(available_in_wh(it["product_id"], w["id"]) >= it["qty"] for it in items):
            return w["id"], None
    return None, "全部仓库库存不足"


def purchase_params():
    rs = get_rules("PURCHASE")
    p = rs[0]["params"] if rs else {}
    return {"velocity_window_min": p.get("velocity_window_min", 30),
            "cover_target_min": p.get("cover_target_min", 60),
            "auto_po_limit_amount": p.get("auto_po_limit_amount", 5000)}


def pricing_params():
    rs = get_rules("PRICING")
    p = rs[0]["params"] if rs else {}
    return {"min_margin_pct": p.get("min_margin_pct", 15), "max_change_pct": p.get("max_change_pct", 10)}
