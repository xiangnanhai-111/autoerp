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
    mode = (request.get_json(silent=True) or {}).get("mode") or "auto"
    if mode == "llm" and not llm_available():
        return jsonify(ok=False, msg="LLM 引擎不可用：需安装 anthropic SDK 并配置 "
                       "ANTHROPIC_API_KEY（rules 引擎随时可用）"), 400
    if mode == "auto":
        mode = "llm" if llm_available() else "rules"
    r = run_restock_llm() if mode == "llm" else run_restock()
    return jsonify(ok=True, engine=mode, **r)


@bp.get("/overview")
def overview():
    day0 = now() - 86400
    runs = q("SELECT COALESCE(SUM(actions_n),0) a, COALESCE(SUM(confirms_n),0) c, COUNT(*) n "
             "FROM agent_runs WHERE ts>=?", (day0,), one=True)
    pending = q("SELECT COUNT(*) n FROM agent_tasks WHERE status='PENDING'", one=True)["n"]
    return jsonify(ok=True, headline=f"过去 24 小时 AI 处理了 {runs['a']} 件事，"
                   f"其中 {pending} 件需要你确认",
                   runs_24h=runs["n"], actions_24h=runs["a"], pending=pending,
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
    """周期巡检：有缺货才会真正动手；全自动模式下红级动作仍走人工确认。"""
    run_restock(trigger="scheduler")


JOBS = [("AI员工·断货比价巡检", 900, _job_patrol)]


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
