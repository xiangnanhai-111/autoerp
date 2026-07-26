"""AI 员工（支柱三 MVP）：第一个闭环场景——断货自动比价采购。

  库存跌破补货点 → 查销速算补货量 → 1688 多货源比价 → 查历史记忆
  （这家供应商之前出过问题吗）→ 生成采购单 → 阈值内直接下单，
  超阈值弹人工确认 → 决策与后果写回记忆。

双引擎设计：
- rules 引擎（默认可用）：确定性决策器，逻辑与上面完全一致，离线可测可演示；
- llm 引擎（配置 ANTHROPIC_API_KEY 且安装 anthropic SDK 后启用）：claude-opus-5
  tool runner 驱动同一套工具函数，按 §7.2/§7.4 规格（effort=high、不关思考、
  简洁与范围纪律指令）。两个引擎共用工具层、记忆层、权限分级与审计轨迹。

权限分级（§7.3，阈值存 rules 表 rtype=AGENT，界面可配）：
- 绿：查询/比价/写记忆 → 直接做
- 黄：下采购单（金额 < auto_po_limit_amount）→ 阈值内自主
- 红：超阈值采购 → 生成 SUGGESTED 单 + 待确认任务，永不自主下单

每次运行的完整决策轨迹存 agent_runs.steps_json——每个动作都可解释（§10-9）。
"""
import json
import os
import time

from flask import Blueprint, jsonify, request, session

from ..db import q, x, now, log_event
from ..services import purchasing, rules as rulesvc
from ..services import inventory as invsvc

MODULE = {"key": "aiagent", "label": "AI 员工", "icon": "🤖", "order": 5}

SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_runs(
  id INTEGER PRIMARY KEY, ts REAL, scenario TEXT, engine TEXT DEFAULT 'rules',
  trigger_src TEXT DEFAULT 'manual', status TEXT DEFAULT 'DONE',
  summary TEXT DEFAULT '', steps_json TEXT DEFAULT '[]',
  actions_n INTEGER DEFAULT 0, confirms_n INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS idx_agent_runs_ts ON agent_runs(ts);
CREATE TABLE IF NOT EXISTS agent_tasks(
  id INTEGER PRIMARY KEY, run_id INTEGER, ts REAL, action_type TEXT, title TEXT,
  detail TEXT DEFAULT '', params_json TEXT DEFAULT '{}', level TEXT DEFAULT 'red',
  status TEXT DEFAULT 'PENDING', decided_at REAL, decided_by TEXT);
CREATE INDEX IF NOT EXISTS idx_agent_tasks_status ON agent_tasks(status);
CREATE TABLE IF NOT EXISTS agent_memory(
  id INTEGER PRIMARY KEY, ts REAL, kind TEXT DEFAULT 'decision', subject TEXT,
  content TEXT, source_run INTEGER, weight INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS idx_agent_memory_subject ON agent_memory(subject);
"""

bp = Blueprint("m_aiagent", __name__, url_prefix="/api/aiagent")

NEGATIVE_HINTS = ("不再优先", "发货慢", "客诉", "质量问题", "涨价", "断供", "拉黑")


# ================================================================ 权限阈值
def agent_params():
    rs = rulesvc.get_rules("AGENT")
    p = rs[0]["params"] if rs else {}
    return {"auto_po_limit_amount": p.get("auto_po_limit_amount", 3000),
            "max_skus_per_run": p.get("max_skus_per_run", 10),
            "cover_target_min": p.get("cover_target_min", 120)}


# ================================================================ 工具层（rules 引擎与 LLM tool runner 共用）
def t_low_stock_skus(limit=10):
    """绿·查询：低于补货点的 SKU 及建议补货量（销速×覆盖目标）。"""
    p = rulesvc.purchase_params()
    out = []
    for prod in q("SELECT * FROM products ORDER BY id"):
        vel = purchasing.sales_velocity(prod["id"], p["velocity_window_min"])
        reorder_point = max(prod["safety_stock"], vel * p["cover_target_min"] * 0.5)
        avail = invsvc.available_total(prod["id"]) + purchasing.inbound_qty(prod["id"])
        if avail < reorder_point:
            need = int(max(prod["safety_stock"], vel * p["cover_target_min"]) - avail + 1)
            if need > 0:
                out.append({"product_id": prod["id"], "sku": prod["sku"], "name": prod["name"],
                            "available": avail, "reorder_point": round(reorder_point, 1),
                            "velocity_per_min": round(vel, 3), "need_qty": need,
                            "fallback_cost": prod["cost"]})
        if len(out) >= limit:
            break
    return out


def t_compare_suppliers(product_id):
    """绿·比价：该 SKU 全部在绑 1688 货源，按比价得分升序（含主推标记）。"""
    from .s1688 import link_score
    rows = q("""SELECT * FROM s1688_supply_links
                WHERE product_id=? AND enabled=1 AND status!='OFFSHELF'""", (product_id,))
    for r in rows:
        r["score"] = link_score(r["cost"], r["moq"])
    rows.sort(key=lambda r: r["score"])
    return rows


def t_check_memory(subject_kw):
    """绿·记忆检索：主题（供应商名/SKU）相关的历史决策与后果。"""
    return q("""SELECT * FROM agent_memory WHERE subject LIKE ? OR content LIKE ?
                ORDER BY id DESC LIMIT 10""", (f"%{subject_kw}%", f"%{subject_kw}%"))


def t_write_memory(kind, subject, content, source_run=None):
    """绿·写记忆：记的是决策与后果，不是流水账。"""
    return x("INSERT INTO agent_memory(ts,kind,subject,content,source_run) VALUES(?,?,?,?,?)",
             (now(), kind, subject, content, source_run))


def _supplier_id(name):
    r = q("SELECT id FROM suppliers WHERE name=?", (name,), one=True)
    if r:
        return r["id"]
    return x("INSERT INTO suppliers(name,lead_time_min) VALUES(?,3)", (name,))


def t_create_po(product_id, qty, unit_cost, supplier_name, auto_place):
    """黄/红·下采购单：auto_place=True 直接 PLACED（阈值内），否则 SUGGESTED 待确认。"""
    sup_id = _supplier_id(supplier_name)
    total = round(qty * unit_cost, 2)
    status = "PLACED" if auto_place else "SUGGESTED"
    lead = q("SELECT lead_time_min FROM suppliers WHERE id=?", (sup_id,), one=True)["lead_time_min"]
    po = x("""INSERT INTO purchase_orders(supplier_id,status,auto,created_at,expected_at,total_cost)
              VALUES(?,?,1,?,?,?)""", (sup_id, status, now(), now() + lead * 60, total))
    x("INSERT INTO purchase_items(po_id,product_id,qty,cost) VALUES(?,?,?,?)",
      (po, product_id, qty, unit_cost))
    return {"po_id": po, "status": status, "total": total, "supplier": supplier_name}


def t_escalate(run_id, action_type, title, detail, params, level="red"):
    """红·人工确认：永不自主执行的动作进这里。"""
    return x("""INSERT INTO agent_tasks(run_id,ts,action_type,title,detail,params_json,level)
                VALUES(?,?,?,?,?,?,?)""",
             (run_id, now(), action_type, title, detail,
              json.dumps(params, ensure_ascii=False), level))


# ================================================================ rules 决策引擎（断货比价采购闭环）
def _memory_flags(supplier):
    """记忆里这家供应商是否有负面记录。返回命中的记忆内容（空=干净）。"""
    hits = []
    for m in t_check_memory(supplier):
        if any(h in (m["content"] or "") for h in NEGATIVE_HINTS):
            hits.append(m["content"][:80])
    return hits


def run_restock(trigger="manual"):
    """断货自动比价采购：一次运行处理至多 max_skus_per_run 个缺货 SKU。"""
    ap = agent_params()
    steps, actions, confirms = [], 0, 0
    run_id = x("""INSERT INTO agent_runs(ts,scenario,engine,trigger_src,status)
                  VALUES(?,?,?,?,'RUNNING')""", (now(), "restock", "rules", trigger))
    low = t_low_stock_skus(ap["max_skus_per_run"])
    steps.append({"tool": "low_stock_skus", "result": f"{len(low)} 个 SKU 低于补货点",
                  "detail": [f"{s['sku']} 可用{s['available']} < 补货点{s['reorder_point']}" for s in low]})
    for s in low:
        sources = t_compare_suppliers(s["product_id"])
        step = {"sku": s["sku"], "need": s["need_qty"]}
        if not sources:
            # 无货源绑定：退回通用供应链兜底（与既有自动采购一致），记忆提醒补绑定
            po = t_create_po(s["product_id"], s["need_qty"], s["fallback_cost"],
                             "通用供应链（默认）",
                             auto_place=s["need_qty"] * s["fallback_cost"] <= ap["auto_po_limit_amount"])
            step.update(action="fallback_po", po=po,
                        note="无 1688 货源绑定，走默认供应商；建议在 1688 货源页补绑定")
            t_write_memory("fact", s["sku"], f"{s['sku']} 无 1688 货源绑定，补货走了默认供应商", run_id)
            actions += 1
            steps.append(step)
            continue
        # 比价 + 记忆过滤：负面记忆的供应商降级（不再优先）
        ranked, skipped = [], []
        for src in sources:
            flags = _memory_flags(src["supplier"])
            (skipped if flags else ranked).append((src, flags))
        chosen = (ranked or skipped)[0][0]  # 全被拉黑时仍取最优并转人工
        all_flagged = not ranked
        primary = next((s0 for s0 in sources if s0["is_primary"]), sources[0])
        saved = None
        if chosen["id"] != primary["id"]:
            saved = round((primary["cost"] - chosen["cost"]) * max(s["need_qty"], chosen["moq"]), 2)
        qty = max(s["need_qty"], chosen["moq"])
        total = round(qty * chosen["cost"], 2)
        step.update(compare=[{"supplier": c["supplier"], "cost": c["cost"], "moq": c["moq"],
                              "score": c["score"], "memory_flags": f}
                             for c, f in (ranked + skipped)],
                    chosen=chosen["supplier"], qty=qty, total=total)
        if saved and saved > 0:
            step["note"] = f"避开原主推 {primary['supplier']}（记忆有负面记录），省了 ¥{saved}"
        within = total <= ap["auto_po_limit_amount"] and not all_flagged
        po = t_create_po(s["product_id"], qty, chosen["cost"], chosen["supplier"], auto_place=within)
        step.update(action="auto_po" if within else "need_confirm", po=po)
        if within:
            actions += 1
            t_write_memory("decision", chosen["supplier"],
                           f"为 {s['sku']} 向「{chosen['supplier']}」下单 {qty} 件（¥{total}）"
                           + (f"，弃用 {primary['supplier']}" if saved else ""), run_id)
        else:
            confirms += 1
            reason = ("全部货源在记忆中有负面记录" if all_flagged
                      else f"金额 ¥{total} 超过自主阈值 ¥{ap['auto_po_limit_amount']}")
            t_escalate(run_id, "place_po", f"采购确认：{s['sku']} × {qty}（¥{total}）",
                       f"{reason}；供应商 {chosen['supplier']}", {"po_id": po["po_id"]}, "red")
            t_write_memory("decision", chosen["supplier"],
                           f"{s['sku']} 采购 ¥{total} 转人工确认（{reason}）", run_id)
        steps.append(step)
    summary = (f"巡检 {len(low)} 个缺货 SKU：自主下单 {actions} 件事，{confirms} 件需要你确认"
               if low else "库存健康，无需补货")
    x("""UPDATE agent_runs SET status=?, summary=?, steps_json=?, actions_n=?, confirms_n=?
         WHERE id=?""",
      ("NEED_CONFIRM" if confirms else "DONE", summary,
       json.dumps(steps, ensure_ascii=False), actions, confirms, run_id))
    if low:
        log_event("agent", f"AI员工·断货比价采购：{summary}")
    return {"run_id": run_id, "summary": summary, "actions": actions,
            "confirms": confirms, "steps": steps}


# ================================================================ 场景 2：异常单处理
def _buyer_history(buyer, exclude_order=None):
    """买家历史：成功单数 + 最近一个有效地址（≥8 字符）。"""
    rows = q("""SELECT * FROM orders WHERE buyer=? AND status IN ('SHIPPED','DELIVERED')
                ORDER BY id DESC LIMIT 20""", (buyer,))
    rows = [r for r in rows if r["id"] != exclude_order]
    good_addr = next((r["address"] for r in rows if len(r["address"] or "") >= 8), None)
    return len(rows), good_addr


def run_exceptions(trigger="manual"):
    """异常单处理：能查证的自己修完放行（黄），拿不准的给出建议转人工（红）。"""
    from ..services import orders as ordersvc, rules as rsvc
    steps, actions, confirms = [], 0, 0
    run_id = x("INSERT INTO agent_runs(ts,scenario,engine,trigger_src,status) "
               "VALUES(?, 'exceptions', 'rules', ?, 'RUNNING')", (now(), trigger))
    for o in q("SELECT * FROM orders WHERE status='EXCEPTION' ORDER BY id LIMIT 20"):
        reason = o["exception_reason"] or ""
        step = {"order": o["platform_no"], "reason": reason}
        bad_mem = _memory_flags(o["buyer"]) + [m["content"][:80] for m in t_check_memory(o["buyer"])
                                               if "退货" in (m["content"] or "")]
        n_hist, good_addr = _buyer_history(o["buyer"], o["id"])
        if "黑名单" in reason or bad_mem:
            confirms += 1
            t_escalate(run_id, "resolve_order", f"异常单确认：{o['platform_no']}",
                       f"{reason}；记忆/黑名单命中：{'；'.join(bad_mem[:2]) or '审单规则'}——建议人工判断",
                       {"order_id": o["id"], "action": "cancel"}, "red")
            step.update(action="need_confirm", note="黑名单/负面记忆，永不自主放行")
        elif ("地址" in reason) and good_addr:
            x("UPDATE orders SET address=? WHERE id=? AND status='EXCEPTION'", (good_addr, o["id"]))
            ordersvc.resolve_exception(o["id"], "approve", "AI：按买家历史订单地址修复")
            t_write_memory("decision", o["buyer"],
                           f"买家「{o['buyer']}」地址异常，用历史地址修复放行（{o['platform_no']}）", run_id)
            actions += 1
            step.update(action="fixed_address", note=f"从买家 {n_hist} 笔历史单找到有效地址，改单放行")
        elif "库存不足" in reason:
            items = q("SELECT * FROM order_items WHERE order_id=?", (o["id"],))
            wid, _ = rsvc.route_warehouse(o, items)
            if wid:
                ordersvc.resolve_exception(o["id"], "approve", "AI：库存已回补，重新放行")
                actions += 1
                step.update(action="restock_release", note="库存已回补，放行重审")
            else:
                step.update(action="skip", note="库存仍不足，等回补")
        elif ("金额" in reason or "数量" in reason) and n_hist >= 2:
            ordersvc.resolve_exception(o["id"], "approve", f"AI：老买家（{n_hist} 笔成功单），放行")
            t_write_memory("decision", o["buyer"],
                           f"大额/大量单放行：买家「{o['buyer']}」有 {n_hist} 笔成功历史（{o['platform_no']}）",
                           run_id)
            actions += 1
            step.update(action="trusted_release", note=f"老买家 {n_hist} 笔成功单，放行")
        else:
            confirms += 1
            t_escalate(run_id, "resolve_order", f"异常单确认：{o['platform_no']}",
                       f"{reason}；无足够历史佐证，建议人工处理",
                       {"order_id": o["id"], "action": "approve"}, "red")
            step.update(action="need_confirm")
        steps.append(step)
    summary = f"异常池处理：自主解决 {actions} 单，{confirms} 单转人工" if steps else "例外池是空的"
    x("UPDATE agent_runs SET status=?, summary=?, steps_json=?, actions_n=?, confirms_n=? WHERE id=?",
      ("NEED_CONFIRM" if confirms else "DONE", summary,
       json.dumps(steps, ensure_ascii=False), actions, confirms, run_id))
    return {"run_id": run_id, "summary": summary, "actions": actions, "confirms": confirms,
            "steps": steps}


# ================================================================ 场景 3：改价决策
def run_pricing(trigger="manual"):
    """改价：毛利与变动幅度双约束内自动应用（黄），越界转人工（红）。"""
    from ..services import ai as aisvc
    pp = rulesvc.pricing_params()
    steps, actions, confirms = [], 0, 0
    run_id = x("INSERT INTO agent_runs(ts,scenario,engine,trigger_src,status) "
               "VALUES(?, 'pricing', 'rules', ?, 'RUNNING')", (now(), trigger))
    rows = q("""SELECT ps.*, p.sku, p.cost, p.price FROM price_suggestions ps
                JOIN products p ON p.id=ps.product_id WHERE ps.status='PENDING'
                ORDER BY ps.id LIMIT 20""")
    for s in rows:
        margin = (s["suggested"] - s["cost"]) / s["suggested"] * 100 if s["suggested"] else -1
        change = abs(s["suggested"] - s["current_price"]) / s["current_price"] * 100 \
            if s["current_price"] else 100
        step = {"sku": s["sku"], "current": s["current_price"], "suggested": s["suggested"],
                "margin_pct": round(margin, 1), "change_pct": round(change, 1)}
        if margin >= pp["min_margin_pct"] and change <= pp["max_change_pct"]:
            aisvc.apply_price(s["id"])
            t_write_memory("decision", s["sku"],
                           f"{s['sku']} 改价 {s['current_price']}→{s['suggested']}"
                           f"（毛利 {round(margin, 1)}% / 变动 {round(change, 1)}%，规则内自动应用）", run_id)
            actions += 1
            step["action"] = "applied"
        else:
            confirms += 1
            why = (f"毛利 {round(margin, 1)}% 低于下限 {pp['min_margin_pct']}%" if margin < pp["min_margin_pct"]
                   else f"变动 {round(change, 1)}% 超过上限 {pp['max_change_pct']}%")
            t_escalate(run_id, "apply_price", f"改价确认：{s['sku']} {s['current_price']}→{s['suggested']}",
                       f"{why}；理由：{s['reason']}", {"suggestion_id": s["id"]}, "red")
            step.update(action="need_confirm", note=why)
        steps.append(step)
    summary = f"改价：自动应用 {actions} 条，{confirms} 条转人工" if steps else "无待处理改价建议"
    x("UPDATE agent_runs SET status=?, summary=?, steps_json=?, actions_n=?, confirms_n=? WHERE id=?",
      ("NEED_CONFIRM" if confirms else "DONE", summary,
       json.dumps(steps, ensure_ascii=False), actions, confirms, run_id))
    return {"run_id": run_id, "summary": summary, "actions": actions, "confirms": confirms,
            "steps": steps}


# ================================================================ 场景 4：库存调拨
def run_rebalance(trigger="manual"):
    """两仓失衡（多仓 ≥ 2×少仓+20）自动建调拨单（黄，量内），大调拨转人工（红）。"""
    from .wms import _transfer_new
    ap = agent_params()
    max_qty = ap.get("max_transfer_qty", 200)
    steps, actions, confirms = [], 0, 0
    run_id = x("INSERT INTO agent_runs(ts,scenario,engine,trigger_src,status) "
               "VALUES(?, 'rebalance', 'rules', ?, 'RUNNING')", (now(), trigger))
    for p in q("SELECT id, sku, name FROM products ORDER BY sku"):
        rows = q("""SELECT s.warehouse_id, s.qty - s.locked avail FROM stocks s
                    WHERE s.product_id=? ORDER BY avail DESC""", (p["id"],))
        if len(rows) < 2:
            continue
        hi, lo = rows[0], rows[-1]
        if hi["avail"] < 2 * max(lo["avail"], 0) + 20:
            continue
        qty = (hi["avail"] - max(lo["avail"], 0)) // 3
        if qty <= 0:
            continue
        step = {"sku": p["sku"], "from_wh": hi["warehouse_id"], "to_wh": lo["warehouse_id"],
                "qty": qty}
        if qty <= max_qty:
            err, tid = _transfer_new(p, hi["warehouse_id"], lo["warehouse_id"], qty)
            if err:
                step.update(action="skip", note=err)
            else:
                t_write_memory("decision", p["sku"],
                               f"{p['sku']} 两仓失衡（{hi['avail']} vs {lo['avail']}），"
                               f"自动调拨 {qty} 件（TR-{tid}）", run_id)
                actions += 1
                step.update(action="transfer_created", transfer=f"TR-{tid}")
        else:
            confirms += 1
            t_escalate(run_id, "create_transfer", f"调拨确认：{p['sku']} × {qty}",
                       f"建议量 {qty} 超过自主上限 {max_qty}",
                       {"product_id": p["id"], "from_wh": hi["warehouse_id"],
                        "to_wh": lo["warehouse_id"], "qty": qty}, "red")
            step["action"] = "need_confirm"
        steps.append(step)
    summary = f"调拨：自动建单 {actions}，{confirms} 转人工" if steps else "各仓库存均衡，无需调拨"
    x("UPDATE agent_runs SET status=?, summary=?, steps_json=?, actions_n=?, confirms_n=? WHERE id=?",
      ("NEED_CONFIRM" if confirms else "DONE", summary,
       json.dumps(steps, ensure_ascii=False), actions, confirms, run_id))
    return {"run_id": run_id, "summary": summary, "actions": actions, "confirms": confirms,
            "steps": steps}


# ================================================================ 场景 5：售后判定
def run_aftersale(trigger="manual"):
    """售后：小额同意（黄）；高频退货买家/大额转人工并给建议（红）。退款执行是
    不可逆动作，本场景只推进审核状态，实际打款仍走售后模块既有流程。"""
    from .aftersale import _approve, _ticket
    ap = agent_params()
    limit_amt = ap.get("aftersale_auto_amount", 80)
    steps, actions, confirms = [], 0, 0
    run_id = x("INSERT INTO agent_runs(ts,scenario,engine,trigger_src,status) "
               "VALUES(?, 'aftersale', 'rules', ?, 'RUNNING')", (now(), trigger))
    for t in q("SELECT * FROM aftersale_tickets WHERE status='PENDING' ORDER BY id LIMIT 20"):
        step = {"rma": t["rma_no"], "buyer": t["buyer"], "amount": t["amount"]}
        n_prev = q("SELECT COUNT(*) n FROM aftersale_tickets WHERE buyer=? AND id!=?",
                   (t["buyer"], t["id"]), one=True)["n"]
        bad_mem = [m["content"][:80] for m in t_check_memory(t["buyer"] or "")
                   if "退货" in (m["content"] or "")]
        if n_prev >= 3 or bad_mem:
            confirms += 1
            t_escalate(run_id, "aftersale_decide", f"售后确认：{t['rma_no']}（¥{t['amount']:g}）",
                       f"买家「{t['buyer']}」历史售后 {n_prev} 次"
                       + (f"；记忆：{bad_mem[0]}" if bad_mem else "") + "——建议人工核实",
                       {"ticket_id": t["id"], "decision": "approve"}, "red")
            step.update(action="need_confirm", note=f"高频售后买家（{n_prev} 次）")
        elif (t["amount"] or 0) <= limit_amt:
            ok, err = _approve(_ticket(t["id"]), "AI员工",
                               note=f"金额 ¥{t['amount']:g} ≤ 自主阈值 ¥{limit_amt}，同意")
            if ok:
                t_write_memory("decision", t["buyer"] or t["rma_no"],
                               f"售后 {t['rma_no']}（¥{t['amount']:g}）小额自动同意", run_id)
                actions += 1
                step["action"] = "approved"
            else:
                step.update(action="skip", note=err)
        else:
            confirms += 1
            t_escalate(run_id, "aftersale_decide", f"售后确认：{t['rma_no']}（¥{t['amount']:g}）",
                       f"金额超自主阈值 ¥{limit_amt}", {"ticket_id": t["id"], "decision": "approve"},
                       "red")
            step.update(action="need_confirm", note="金额超阈值")
        steps.append(step)
    summary = f"售后：自主同意 {actions} 单，{confirms} 单转人工" if steps else "无待审售后工单"
    x("UPDATE agent_runs SET status=?, summary=?, steps_json=?, actions_n=?, confirms_n=? WHERE id=?",
      ("NEED_CONFIRM" if confirms else "DONE", summary,
       json.dumps(steps, ensure_ascii=False), actions, confirms, run_id))
    return {"run_id": run_id, "summary": summary, "actions": actions, "confirms": confirms,
            "steps": steps}


SCENARIOS = {"restock": run_restock, "exceptions": run_exceptions, "pricing": run_pricing,
             "rebalance": run_rebalance, "aftersale": run_aftersale}


def run_all(trigger="manual"):
    out, actions, confirms = [], 0, 0
    for name, fn in SCENARIOS.items():
        r = fn(trigger)
        actions += r["actions"]
        confirms += r["confirms"]
        out.append({"scenario": name, "summary": r["summary"]})
    return {"summary": f"全场景巡检：自主完成 {actions} 件事，{confirms} 件需要确认",
            "actions": actions, "confirms": confirms, "scenarios": out, "steps": out,
            "run_id": None}


# ================================================================ LLM 引擎（可选，claude-opus-5）
def llm_available():
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return False
    try:
        import anthropic  # noqa: F401
        return True
    except ImportError:
        return False


AGENT_SYSTEM = """你是 AutoERP 的采购运营员工。任务：处理缺货 SKU 的比价补货。
纪律（务必遵守）：
- 交付要求的范围，不要静默地收窄、扩大或改造任务
- 输出保持简洁：每个决定一行结论 + 关键数字，不写过程散文
- 只在错误会改变用户决策时才说明纠错
- 不派生子任务；工具够用
- 红线：超过阈值的采购必须 escalate，绝不 place"""


def run_restock_llm(trigger="manual"):
    """claude-opus-5 tool runner 驱动同一套工具（需 ANTHROPIC_API_KEY）。
    工具描述与 rules 引擎共享同一实现，决策轨迹同样落 agent_runs。"""
    from anthropic import Anthropic, beta_tool

    run_id = x("INSERT INTO agent_runs(ts,scenario,engine,trigger_src,status) "
               "VALUES(?,?,?,?,'RUNNING')", (now(), "restock", "llm", trigger))
    ap = agent_params()

    @beta_tool
    def low_stock_skus() -> str:
        """列出低于补货点的 SKU：可用量、补货点、销速、建议补货量。"""
        return json.dumps(t_low_stock_skus(ap["max_skus_per_run"]), ensure_ascii=False)

    @beta_tool
    def compare_suppliers(product_id: int) -> str:
        """该 SKU 的全部 1688 货源按比价得分排序（cost/moq/score/is_primary/supplier）。"""
        return json.dumps(t_compare_suppliers(product_id), ensure_ascii=False, default=str)

    @beta_tool
    def check_memory(keyword: str) -> str:
        """检索历史记忆：供应商过往表现、价格异常、历史决策与后果。"""
        return json.dumps(t_check_memory(keyword), ensure_ascii=False, default=str)

    @beta_tool
    def place_po(product_id: int, qty: int, unit_cost: float, supplier: str) -> str:
        """下采购单。金额 ≤ 阈值自动 PLACED；超阈值本工具会拒绝，请改用 escalate。"""
        total = qty * unit_cost
        if total > ap["auto_po_limit_amount"]:
            return json.dumps({"ok": False, "msg": f"金额 ¥{total} 超阈值 "
                               f"¥{ap['auto_po_limit_amount']}，红级动作请用 escalate"})
        return json.dumps(t_create_po(product_id, qty, unit_cost, supplier, True))

    @beta_tool
    def escalate(product_id: int, qty: int, unit_cost: float, supplier: str, reason: str) -> str:
        """超阈值/拿不准的采购转人工确认（生成 SUGGESTED 采购单 + 待办）。"""
        po = t_create_po(product_id, qty, unit_cost, supplier, False)
        t_escalate(run_id, "place_po", f"采购确认（LLM）：¥{po['total']}", reason,
                   {"po_id": po["po_id"]}, "red")
        return json.dumps(po)

    @beta_tool
    def write_memory(subject: str, content: str) -> str:
        """把本次决策（换了谁、为什么、省/花了多少）写入长期记忆。"""
        return str(t_write_memory("decision", subject, content, run_id))

    client = Anthropic()
    runner = client.beta.messages.tool_runner(
        model="claude-opus-5",
        max_tokens=16000,
        output_config={"effort": "high"},
        system=AGENT_SYSTEM,
        tools=[low_stock_skus, compare_suppliers, check_memory, place_po, escalate, write_memory],
        messages=[{"role": "user", "content":
                   "巡检缺货 SKU 并完成比价补货闭环。规则：先查缺货，逐个比价并查记忆，"
                   "负面记录的供应商不再优先；阈值内 place_po，超阈值 escalate；"
                   "每个决定写回记忆。最后一条消息给出一行汇总。"}],
    )
    final = runner.until_done()
    if getattr(final, "stop_reason", "") == "refusal":
        x("UPDATE agent_runs SET status='FAILED', summary='模型拒绝执行' WHERE id=?", (run_id,))
        return {"run_id": run_id, "summary": "模型拒绝执行", "engine": "llm"}
    text = "".join(b.text for b in final.content if getattr(b, "type", "") == "text")
    confirms = q("SELECT COUNT(*) n FROM agent_tasks WHERE run_id=? AND status='PENDING'",
                 (run_id,), one=True)["n"]
    x("UPDATE agent_runs SET status=?, summary=? WHERE id=?",
      ("NEED_CONFIRM" if confirms else "DONE", text[:300], run_id))
    return {"run_id": run_id, "summary": text[:300], "engine": "llm", "confirms": confirms}


# ================================================================ API
@bp.post("/run")
def api_run():
    d = request.get_json(silent=True) or {}
    mode = d.get("mode") or "auto"
    scenario = d.get("scenario") or "all"
    if scenario != "all" and scenario not in SCENARIOS:
        return jsonify(ok=False, msg=f"scenario 只能是 all/{'/'.join(SCENARIOS)}"), 400
    if mode == "llm" and not llm_available():
        return jsonify(ok=False, msg="LLM 引擎不可用：需安装 anthropic SDK 并配置 "
                       "ANTHROPIC_API_KEY（rules 引擎随时可用）"), 400
    if mode == "auto":
        mode = "llm" if llm_available() else "rules"
    if mode == "llm" and scenario == "restock":
        r = run_restock_llm()
    elif scenario == "all":
        r = run_all()
    else:
        r = SCENARIOS[scenario]()
    return jsonify(ok=True, engine=mode, **r)


@bp.get("/overview")
def overview():
    day0 = now() - 86400
    runs = q("SELECT COALESCE(SUM(actions_n),0) a, COALESCE(SUM(confirms_n),0) c, COUNT(*) n "
             "FROM agent_runs WHERE ts>=?", (day0,), one=True)
    pending = q("SELECT COUNT(*) n FROM agent_tasks WHERE status='PENDING'", one=True)["n"]
    # 自动化率：全程无人干预（auto=1）完成的订单占比（§9 阶段6 完成判据口径）
    d = q("""SELECT COUNT(*) n, SUM(CASE WHEN auto=1 THEN 1 ELSE 0 END) a FROM orders
             WHERE status IN ('SHIPPED','DELIVERED')""", one=True)
    auto_rate = round((d["a"] or 0) * 100.0 / d["n"], 1) if d["n"] else 100.0
    return jsonify(ok=True, headline=f"过去 24 小时 AI 处理了 {runs['a']} 件事，"
                   f"其中 {pending} 件需要你确认",
                   runs_24h=runs["n"], actions_24h=runs["a"], pending=pending,
                   auto_rate=auto_rate, scenarios=list(SCENARIOS),
                   llm_available=llm_available(),
                   params=agent_params(),
                   memory_n=q("SELECT COUNT(*) n FROM agent_memory", one=True)["n"])


@bp.get("/runs")
def runs_list():
    rows = q("SELECT * FROM agent_runs ORDER BY id DESC LIMIT 30")
    for r in rows:
        r["time"] = time.strftime("%m-%d %H:%M:%S", time.localtime(r["ts"]))
        r["steps"] = json.loads(r["steps_json"] or "[]")
    return jsonify(rows=rows)


@bp.get("/tasks")
def tasks_list():
    status = request.args.get("status", "PENDING")
    rows = q("SELECT * FROM agent_tasks WHERE status=? ORDER BY id DESC LIMIT 50", (status,))
    for r in rows:
        r["time"] = time.strftime("%m-%d %H:%M:%S", time.localtime(r["ts"]))
        r["params"] = json.loads(r["params_json"] or "{}")
    return jsonify(rows=rows)


@bp.post("/tasks/<int:tid>/approve")
def task_approve(tid):
    t = q("SELECT * FROM agent_tasks WHERE id=? AND status='PENDING'", (tid,), one=True)
    if not t:
        return jsonify(ok=False, msg="任务不存在或已处理"), 404
    params = json.loads(t["params_json"] or "{}")
    ok = True
    if t["action_type"] == "place_po" and params.get("po_id"):
        ok = purchasing.place(params["po_id"])
    elif t["action_type"] == "apply_price" and params.get("suggestion_id"):
        from ..services import ai as aisvc
        ok = bool(aisvc.apply_price(params["suggestion_id"]))
    elif t["action_type"] == "resolve_order" and params.get("order_id"):
        from ..services import orders as ordersvc
        ok = ordersvc.resolve_exception(params["order_id"], params.get("action", "approve"),
                                        "AI建议+人工批准")
    elif t["action_type"] == "create_transfer":
        from .wms import _transfer_new
        p = q("SELECT id, sku FROM products WHERE id=?", (params.get("product_id"),), one=True)
        err, _tid = _transfer_new(p, params["from_wh"], params["to_wh"], params["qty"]) \
            if p else ("商品不存在", None)
        ok = err is None
    elif t["action_type"] == "aftersale_decide" and params.get("ticket_id"):
        from .aftersale import _approve, _ticket
        ok, _err = _approve(_ticket(params["ticket_id"]), session.get("user") or "人工",
                            note="AI建议+人工批准")
    x("UPDATE agent_tasks SET status='APPROVED', decided_at=?, decided_by=? WHERE id=?",
      (now(), session.get("user"), tid))
    t_write_memory("outcome", t["title"], f"人工批准：{t['title']}（{session.get('user')}）",
                   t["run_id"])
    log_event("agent", f"AI员工待办已批准：{t['title']}")
    return jsonify(ok=ok)


@bp.post("/tasks/<int:tid>/reject")
def task_reject(tid):
    t = q("SELECT * FROM agent_tasks WHERE id=? AND status='PENDING'", (tid,), one=True)
    if not t:
        return jsonify(ok=False, msg="任务不存在或已处理"), 404
    note = (request.get_json(silent=True) or {}).get("note") or "人工驳回"
    x("UPDATE agent_tasks SET status='REJECTED', decided_at=?, decided_by=? WHERE id=?",
      (now(), session.get("user"), tid))
    t_write_memory("outcome", t["title"], f"人工驳回：{t['title']}——{note}。下次同类决策先复核", t["run_id"])
    log_event("agent", f"AI员工待办被驳回：{t['title']}（{note}）")
    return jsonify(ok=True)


@bp.get("/memory")
def memory_list():
    kw = (request.args.get("kw") or "").strip()
    where, args = "1=1", []
    if kw:
        where, args = "(subject LIKE ? OR content LIKE ?)", [f"%{kw}%", f"%{kw}%"]
    rows = q(f"SELECT * FROM agent_memory WHERE {where} ORDER BY id DESC LIMIT 100", args)
    for r in rows:
        r["time"] = time.strftime("%m-%d %H:%M", time.localtime(r["ts"]))
    return jsonify(rows=rows)


@bp.post("/memory")
def memory_add():
    d = request.get_json(force=True) or {}
    if not d.get("subject") or not d.get("content"):
        return jsonify(ok=False, msg="subject/content 必填"), 400
    mid = t_write_memory(d.get("kind") or "fact", d["subject"].strip(), d["content"].strip())
    return jsonify(ok=True, id=mid)


@bp.delete("/memory/<int:mid>")
def memory_del(mid):
    x("DELETE FROM agent_memory WHERE id=?", (mid,))
    return jsonify(ok=True)


# ================================================================ 定时巡检 + 演示数据
def _job_patrol():
    """周期全场景巡检：有活才真正动手；全自动模式下红级动作仍走人工确认。"""
    run_all(trigger="scheduler")


JOBS = [("AI员工·全场景巡检", 900, _job_patrol)]


def seed_demo():
    if not rulesvc.get_rules("AGENT") and not q(
            "SELECT 1 FROM rules WHERE rtype='AGENT' LIMIT 1", one=True):
        x("INSERT INTO rules(rtype,name,params_json,priority) VALUES('AGENT','AI员工权限阈值',?,5)",
          (json.dumps({"auto_po_limit_amount": 3000, "max_skus_per_run": 10},
                      ensure_ascii=False),))
    if not q("SELECT 1 FROM agent_memory LIMIT 1", one=True):
        t_write_memory("outcome", "杭州四季青服饰一件代发",
                       "2026-07-20 换供应商「杭州四季青服饰一件代发」→ 结果发货慢 3 天，客诉 2 单 → 不再优先选")
        t_write_memory("fact", "SKU-B301",
                       "SKU-B301 在 Ozon 的实际佣金是 12.5%，不是费率表写的 8%（含类目附加费）")
        log_event("agent", "AI员工记忆层就绪：含供应商负面样本（比价时自动避开）")
