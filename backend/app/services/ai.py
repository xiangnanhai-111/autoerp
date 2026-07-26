"""AI 决策层：预测补货 / 动态定价 / 经营哨兵。
默认用统计模型零依赖运行；配置 LLM_API_KEY + LLM_BASE_URL 后 daily_summary 升级为大模型生成。
"""
import os, json, requests
from ..db import q, x, now, log_event
from . import rules, inventory, purchasing
from ..adapters.mock import competitor_price

LOGISTICS_TIMEOUT = 180  # 秒（演示尺度）：发货超时未签收即告警


def _alert(level, atype, title, detail=""):
    if q("SELECT id FROM alerts WHERE atype=? AND title=? AND status='OPEN'", (atype, title), one=True):
        return
    x("INSERT INTO alerts(ts,level,atype,title,detail) VALUES(?,?,?,?,?)",
      (now(), level, atype, title, detail))
    log_event("alert", f"[{level}] {title}")


def forecast():
    """滑动窗口销速 + 简单趋势外推 → 未来需求与建议补货量。"""
    out = []
    for p in q("SELECT * FROM products"):
        v_recent = purchasing.sales_velocity(p["id"], 15)
        v_long = purchasing.sales_velocity(p["id"], 60)
        trend = (v_recent - v_long) / v_long if v_long > 0 else 0
        demand_next_hour = round(max(0, v_recent * (1 + max(-0.5, min(0.5, trend)))) * 60, 1)
        avail = inventory.available_total(p["id"])
        inbound = purchasing.inbound_qty(p["id"])
        suggest = max(0, int(demand_next_hour * 1.2 - avail - inbound))
        out.append({"sku": p["sku"], "name": p["name"], "available": avail, "inbound": inbound,
                    "velocity_per_min": round(v_recent, 3),
                    "trend_pct": round(max(-50.0, min(50.0, trend * 100)), 1),
                    "demand_next_hour": demand_next_hour, "suggest_replenish": suggest})
    return out


def pricing_scan():
    """竞品比价 + 利润率约束 → 改价建议（PENDING 待人工/自动应用）。"""
    pp = rules.pricing_params()
    n = 0
    for p in q("SELECT * FROM products"):
        if q("SELECT id FROM price_suggestions WHERE product_id=? AND status='PENDING'", (p["id"],), one=True):
            continue
        comp = competitor_price(p["sku"], p["price"])
        min_price = round(p["cost"] * (1 + pp["min_margin_pct"] / 100), 2)
        if comp < p["price"] * 0.97:  # 竞品明显更低才建议调价
            target = max(min_price, round(comp * 0.99, 2))
            max_down = round(p["price"] * (1 - pp["max_change_pct"] / 100), 2)
            target = max(target, max_down)
            if target < p["price"]:
                x("""INSERT INTO price_suggestions(ts,product_id,current_price,suggested,competitor,reason)
                     VALUES(?,?,?,?,?,?)""",
                  (now(), p["id"], p["price"], target, comp,
                   f"竞品价 ¥{comp} 低于现价，建议降至 ¥{target}（保底毛利 {pp['min_margin_pct']}%）"))
                n += 1
    return n


def apply_price(sid):
    s = q("SELECT * FROM price_suggestions WHERE id=? AND status='PENDING'", (sid,), one=True)
    if not s:
        return False
    x("UPDATE products SET price=? WHERE id=?", (s["suggested"], s["product_id"]))
    x("UPDATE price_suggestions SET status='APPLIED' WHERE id=?", (sid,))
    log_event("pricing", f"应用改价建议 #{sid}：¥{s['current_price']} → ¥{s['suggested']}")
    return True


def sentinel():
    """经营哨兵：异常自动巡检。"""
    t = now()
    for r in q("SELECT p.sku, s.qty-s.locked a FROM stocks s JOIN products p ON p.id=s.product_id WHERE s.qty-s.locked<0"):
        _alert("HIGH", "oversell", f"SKU {r['sku']} 可售库存为负（超卖风险）", "请立即核实并调整渠道库存")
    ex = q("SELECT COUNT(*) n FROM orders WHERE status='EXCEPTION'", one=True)["n"]
    if ex >= 8:
        _alert("MED", "backlog", f"例外单人工池积压 {ex} 笔", "请安排运营尽快处理，或检查审单规则是否过严")
    for o in q("SELECT * FROM orders WHERE status='SHIPPED' AND shipped_at<?", (t - LOGISTICS_TIMEOUT,)):
        _alert("MED", "logistics", f"订单 {o['platform_no']} 物流超时未签收", f"运单 {o['waybill']}，请跟进承运商")
    loss = q("SELECT COUNT(*) n FROM orders WHERE profit<0", one=True)["n"]
    if loss >= 5:
        _alert("HIGH", "loss", f"累计亏损单 {loss} 笔", "检查定价/平台扣费/成本配置")
    d = q("SELECT COUNT(*) n FROM recons WHERE status='DIFF'", one=True)["n"]
    m = q("SELECT COUNT(*) n FROM recons WHERE status='MATCHED'", one=True)["n"]
    if d + m >= 20 and d / (d + m) > 0.12:
        _alert("MED", "recon", f"对账差异率 {d/(d+m)*100:.0f}% 偏高", "抽查平台扣费口径是否变化")


def daily_summary():
    """经营日报：默认模板生成；配置 LLM 后由大模型撰写。"""
    s = q("""SELECT COUNT(*) n, COALESCE(SUM(amount),0) gmv,
             SUM(CASE WHEN status='EXCEPTION' THEN 1 ELSE 0 END) ex,
             SUM(CASE WHEN status IN ('SHIPPED','DELIVERED') THEN 1 ELSE 0 END) shipped
             FROM orders""", one=True)
    profit = q("SELECT COALESCE(ROUND(SUM(profit),2),0) v FROM orders WHERE profit IS NOT NULL", one=True)["v"]
    alerts_open = q("SELECT COUNT(*) n FROM alerts WHERE status='OPEN'", one=True)["n"]
    auto_rate = round((1 - (s["ex"] or 0) / s["n"]) * 100, 1) if s["n"] else 100
    facts = (f"累计订单 {s['n']} 笔，GMV ¥{s['gmv']:.0f}，已发货/签收 {s['shipped']} 笔，"
             f"自动化率 {auto_rate}%，例外单 {s['ex'] or 0} 笔，已核算利润 ¥{profit}，未处理告警 {alerts_open} 条。")
    key, base = os.environ.get("LLM_API_KEY"), os.environ.get("LLM_BASE_URL")
    if key and base:
        try:
            resp = requests.post(f"{base.rstrip('/')}/chat/completions",
                                 headers={"Authorization": f"Bearer {key}"},
                                 json={"model": os.environ.get("LLM_MODEL", "gpt-4o-mini"),
                                       "messages": [{"role": "user",
                                                     "content": f"你是电商ERP的经营分析师，根据数据写一段120字内的中文经营简报，给出1条最重要的行动建议：{facts}"}]},
                                 timeout=20)
            return resp.json()["choices"][0]["message"]["content"]
        except Exception:
            pass
    advice = "优先处理例外单积压。" if (s["ex"] or 0) >= 5 else ("关注未处理告警。" if alerts_open else "运行平稳，保持观察。")
    return f"【经营简报】{facts} 建议：{advice}"
