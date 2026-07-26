"""仓储 WMS：库位管理 / 波次拣货（拣货路径优化）/ 复核装箱 / 盘点 / 仓间调拨。

- 波次：定时任务扫描 orders 表 status='ROUTED' 的订单，按仓库聚合生成波次，
  波次下按订单明细生成拣货任务，任务按 巷道→货架→层 排序编号（= 拣货路径优化）。
- 复核：整波拣货完成后按订单生成复核任务，扫描复核通过时按商品 weight 汇总包裹重量。
- 盘点：全盘 / 按类目抽盘，快照账面数量，录入实盘后出差异报告，可一键调整库存
  （写 stocks + stock_logs，type='ADJ'，ref='盘点PD-x'）。
- 调拨：出库 → 在途 → 入库 三态流转，出入库均写 stock_logs，总量守恒。
"""
import time, random
from flask import Blueprint, request, jsonify
from ..db import q, x, now, log_event, get_setting, set_setting

MODULE = {"key": "wms", "label": "仓储 WMS", "icon": "🏭", "order": 10}

WAVE_MAX_ORDERS = 30          # 单波次最大订单数，超出自动拆波
AISLES, RACKS, LEVELS = "ABCDE", 4, 2  # 演示库位规格：5 巷道 × 4 货架 × 2 层 = 40 库位/仓

SCHEMA = """
CREATE TABLE IF NOT EXISTS wms_locations(
  id INTEGER PRIMARY KEY, warehouse_id INTEGER, code TEXT UNIQUE,
  aisle TEXT, rack INTEGER, level INTEGER, ltype TEXT DEFAULT 'PICK',
  product_id INTEGER, capacity INTEGER DEFAULT 100, created_at REAL);
CREATE INDEX IF NOT EXISTS idx_wms_loc_wh ON wms_locations(warehouse_id, product_id);
CREATE TABLE IF NOT EXISTS wms_waves(
  id INTEGER PRIMARY KEY, code TEXT, warehouse_id INTEGER,
  status TEXT DEFAULT 'PICKING', order_count INTEGER DEFAULT 0, task_count INTEGER DEFAULT 0,
  created_at REAL, picked_at REAL, checked_at REAL);
CREATE TABLE IF NOT EXISTS wms_wave_orders(
  id INTEGER PRIMARY KEY, wave_id INTEGER, order_id INTEGER UNIQUE);
CREATE TABLE IF NOT EXISTS wms_pick_tasks(
  id INTEGER PRIMARY KEY, wave_id INTEGER, order_id INTEGER, product_id INTEGER,
  location_id INTEGER, qty INTEGER, seq INTEGER DEFAULT 0,
  status TEXT DEFAULT 'PENDING', picked_at REAL);
CREATE INDEX IF NOT EXISTS idx_wms_pick_wave ON wms_pick_tasks(wave_id, status);
CREATE TABLE IF NOT EXISTS wms_check_tasks(
  id INTEGER PRIMARY KEY, wave_id INTEGER, order_id INTEGER UNIQUE,
  status TEXT DEFAULT 'PENDING', weight REAL, checked_at REAL);
CREATE TABLE IF NOT EXISTS wms_counts(
  id INTEGER PRIMARY KEY, code TEXT, warehouse_id INTEGER, ctype TEXT DEFAULT 'FULL',
  category TEXT, status TEXT DEFAULT 'COUNTING', created_at REAL, finished_at REAL, adjusted_at REAL);
CREATE TABLE IF NOT EXISTS wms_count_items(
  id INTEGER PRIMARY KEY, count_id INTEGER, product_id INTEGER,
  book_qty INTEGER DEFAULT 0, real_qty INTEGER, diff INTEGER);
CREATE INDEX IF NOT EXISTS idx_wms_ci_cnt ON wms_count_items(count_id);
CREATE TABLE IF NOT EXISTS wms_transfers(
  id INTEGER PRIMARY KEY, code TEXT, product_id INTEGER, from_wh INTEGER, to_wh INTEGER,
  qty INTEGER, status TEXT DEFAULT 'CREATED', created_at REAL, out_at REAL, in_at REAL);
CREATE TABLE IF NOT EXISTS wms_pickers(
  id INTEGER PRIMARY KEY, name TEXT, warehouse_id INTEGER, active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS wms_wave_assign(
  id INTEGER PRIMARY KEY, wave_id INTEGER UNIQUE, picker_id INTEGER);
CREATE TABLE IF NOT EXISTS wms_replens(
  id INTEGER PRIMARY KEY, product_id INTEGER, warehouse_id INTEGER,
  from_loc INTEGER, to_loc INTEGER, qty INTEGER,
  status TEXT DEFAULT 'PENDING', src TEXT, created_at REAL, done_at REAL);
CREATE TABLE IF NOT EXISTS wms_handovers(
  id INTEGER PRIMARY KEY, wave_id INTEGER UNIQUE, carrier TEXT,
  parcel_count INTEGER, total_weight REAL, created_at REAL);
"""

bp = Blueprint("m_wms", __name__, url_prefix="/api/wms")


def _fmt(ts):
    return time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else ""


def _today_start():
    lt = time.localtime()
    return time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))


def _config():
    """波次策略：wave_max_orders 单波次订单上限，auto_wave 是否自动生成波次。"""
    cfg = get_setting("wms_config", {}) or {}
    return {"wave_max_orders": int(cfg.get("wave_max_orders", WAVE_MAX_ORDERS)),
            "auto_wave": bool(cfg.get("auto_wave", True))}


def _assign_picker(wave_id, warehouse_id):
    """波次指派拣货员：取该仓在岗且当前负载（进行中波次数）最少的一位。"""
    p = q("""SELECT k.id, k.name,
             (SELECT COUNT(*) FROM wms_wave_assign a
              JOIN wms_waves v ON v.id=a.wave_id
              WHERE a.picker_id=k.id AND v.status='PICKING') load
             FROM wms_pickers k WHERE k.warehouse_id=? AND k.active=1
             ORDER BY load, k.id LIMIT 1""", (warehouse_id,), one=True)
    if p:
        x("INSERT OR IGNORE INTO wms_wave_assign(wave_id,picker_id) VALUES(?,?)", (wave_id, p["id"]))
    return p


# ---------------------------------------------------------------- 波次拣货

def generate_waves():
    """扫描已分仓(ROUTED)且未进波次的订单，按仓库聚合生成波次 + 拣货任务。幂等：
    wms_wave_orders.order_id UNIQUE 保证同一订单只进一个波次。"""
    pend = q("""SELECT o.id, o.warehouse_id FROM orders o
                WHERE o.status='ROUTED' AND o.warehouse_id IS NOT NULL
                  AND o.id NOT IN (SELECT order_id FROM wms_wave_orders)
                ORDER BY o.id LIMIT 300""")
    by_wh = {}
    for o in pend:
        by_wh.setdefault(o["warehouse_id"], []).append(o["id"])
    created = []
    wave_max = _config()["wave_max_orders"]
    for wid, oids in sorted(by_wh.items()):
        for i in range(0, len(oids), wave_max):
            batch = oids[i:i + wave_max]
            wave_id = x("""INSERT INTO wms_waves(code,warehouse_id,status,order_count,created_at)
                           VALUES('',?,'PICKING',?,?)""", (wid, len(batch), now()))
            code = f"WV-{wave_id:05d}"
            x("UPDATE wms_waves SET code=? WHERE id=?", (code, wave_id))
            picker = _assign_picker(wave_id, wid)
            ntask = 0
            for oid in batch:
                x("INSERT OR IGNORE INTO wms_wave_orders(wave_id,order_id) VALUES(?,?)", (wave_id, oid))
                for it in q("SELECT product_id, qty FROM order_items WHERE order_id=?", (oid,)):
                    loc = q("""SELECT id FROM wms_locations WHERE warehouse_id=? AND product_id=?
                               ORDER BY CASE ltype WHEN 'PICK' THEN 0 ELSE 1 END, aisle, rack, level
                               LIMIT 1""", (wid, it["product_id"]), one=True)
                    x("""INSERT INTO wms_pick_tasks(wave_id,order_id,product_id,location_id,qty)
                         VALUES(?,?,?,?,?)""",
                      (wave_id, oid, it["product_id"], loc["id"] if loc else None, it["qty"]))
                    ntask += 1
            # 拣货路径优化：按 巷道 → 货架 → 层 排序编号，拣货员按 seq 单向行进
            tasks = q("""SELECT t.id FROM wms_pick_tasks t
                         LEFT JOIN wms_locations l ON l.id=t.location_id
                         WHERE t.wave_id=?
                         ORDER BY COALESCE(l.aisle,'ZZ'), COALESCE(l.rack,99), COALESCE(l.level,99), t.id""",
                     (wave_id,))
            for seq, t in enumerate(tasks, 1):
                x("UPDATE wms_pick_tasks SET seq=? WHERE id=?", (seq, t["id"]))
            x("UPDATE wms_waves SET task_count=? WHERE id=?", (ntask, wave_id))
            log_event("wms", f"波次 {code} 生成：{len(batch)} 单 / {ntask} 个拣货任务"
                             f"{'，指派 ' + picker['name'] if picker else ''}")
            created.append(code)
    return created


def _job_generate():
    """定时任务入口：受波次策略 auto_wave 开关控制。"""
    if _config()["auto_wave"]:
        return generate_waves()
    return []


def _after_pick(wave_id):
    """波次内拣货任务全部完成 → 波次转 PICKED 并按订单生成复核任务。"""
    left = q("SELECT COUNT(*) n FROM wms_pick_tasks WHERE wave_id=? AND status='PENDING'",
             (wave_id,), one=True)["n"]
    if left:
        return
    w = q("SELECT * FROM wms_waves WHERE id=?", (wave_id,), one=True)
    if not w or w["status"] != "PICKING":
        return
    x("UPDATE wms_waves SET status='PICKED', picked_at=? WHERE id=?", (now(), wave_id))
    for r in q("SELECT order_id FROM wms_wave_orders WHERE wave_id=?", (wave_id,)):
        x("INSERT OR IGNORE INTO wms_check_tasks(wave_id,order_id) VALUES(?,?)", (wave_id, r["order_id"]))
    log_event("wms", f"波次 {w['code']} 拣货完成，生成 {w['order_count']} 个复核任务")


@bp.get("/waves")
def waves_list():
    rows = q("""SELECT v.*, w.name wh_name, k.name picker,
                (SELECT COUNT(*) FROM wms_pick_tasks t WHERE t.wave_id=v.id AND t.status='PENDING') pending
                FROM wms_waves v JOIN warehouses w ON w.id=v.warehouse_id
                LEFT JOIN wms_wave_assign a ON a.wave_id=v.id
                LEFT JOIN wms_pickers k ON k.id=a.picker_id
                ORDER BY v.id DESC LIMIT 50""")
    for r in rows:
        r["created"] = _fmt(r["created_at"])
    return jsonify(rows=rows)


@bp.get("/waves/<int:wid>")
def wave_detail(wid):
    w = q("""SELECT v.*, wh.name wh_name FROM wms_waves v
             JOIN warehouses wh ON wh.id=v.warehouse_id WHERE v.id=?""", (wid,), one=True)
    if not w:
        return jsonify(ok=False, msg="波次不存在"), 404
    tasks = q("""SELECT t.*, l.code loc_code, l.aisle, l.rack, l.level, p.sku, p.name pname, o.platform_no
                 FROM wms_pick_tasks t
                 LEFT JOIN wms_locations l ON l.id=t.location_id
                 JOIN products p ON p.id=t.product_id
                 JOIN orders o ON o.id=t.order_id
                 WHERE t.wave_id=? ORDER BY t.seq""", (wid,))
    w["created"] = _fmt(w["created_at"])
    return jsonify(wave=w, tasks=tasks)


@bp.post("/waves/generate")
def waves_generate():
    created = generate_waves()
    return jsonify(ok=True, created=created)


@bp.get("/waves/<int:wid>/picklist_text")
def wave_picklist_text(wid):
    """文字版拣货单（可打印/发拣货员终端）：按拣货路径顺序列出 库位→SKU→数量。"""
    w = q("""SELECT v.*, wh.name wh_name, k.name picker FROM wms_waves v
             JOIN warehouses wh ON wh.id=v.warehouse_id
             LEFT JOIN wms_wave_assign a ON a.wave_id=v.id
             LEFT JOIN wms_pickers k ON k.id=a.picker_id
             WHERE v.id=?""", (wid,), one=True)
    if not w:
        return jsonify(ok=False, msg="波次不存在"), 404
    tasks = q("""SELECT t.seq, t.qty, t.status, l.code loc_code, p.sku, o.platform_no
                 FROM wms_pick_tasks t
                 LEFT JOIN wms_locations l ON l.id=t.location_id
                 JOIN products p ON p.id=t.product_id
                 JOIN orders o ON o.id=t.order_id
                 WHERE t.wave_id=? ORDER BY t.seq""", (wid,))
    lines = [
        f"拣货单 {w['code']}（{w['wh_name']}）",
        f"拣货员 {w['picker'] or '未指派'} · {w['order_count']} 单 / {w['task_count']} 任务 · "
        f"创建 {_fmt(w['created_at'])}",
        "-" * 40,
    ]
    for t in tasks:
        mark = {"DONE": "[✓]", "SHORT": "[缺]"}.get(t["status"], "[ ]")
        lines.append(f"{mark} #{t['seq']:>2} {t['loc_code'] or '未绑库位':<14} "
                     f"{t['sku']:<12} ×{t['qty']}  ({t['platform_no']})")
    path = [t["loc_code"] for t in tasks if t["loc_code"]]
    if path:
        lines.append("-" * 40)
        lines.append("行走路径：" + " → ".join(dict.fromkeys(path)))
    return jsonify(ok=True, text="\n".join(lines))


@bp.post("/pick/<int:tid>/done")
def pick_done(tid):
    t = q("SELECT * FROM wms_pick_tasks WHERE id=?", (tid,), one=True)
    if not t:
        return jsonify(ok=False, msg="拣货任务不存在"), 404
    if t["status"] == "DONE":
        return jsonify(ok=True, msg="已拣（幂等）")
    x("UPDATE wms_pick_tasks SET status='DONE', picked_at=? WHERE id=?", (now(), tid))
    _after_pick(t["wave_id"])
    return jsonify(ok=True)


@bp.post("/waves/<int:wid>/pick_all")
def wave_pick_all(wid):
    w = q("SELECT * FROM wms_waves WHERE id=?", (wid,), one=True)
    if not w:
        return jsonify(ok=False, msg="波次不存在"), 404
    if w["status"] != "PICKING":
        return jsonify(ok=True, msg="波次已拣货（幂等）")
    x("UPDATE wms_pick_tasks SET status='DONE', picked_at=? WHERE wave_id=? AND status='PENDING'",
      (now(), wid))
    _after_pick(wid)
    return jsonify(ok=True)


@bp.post("/pick/<int:tid>/short")
def pick_short(tid):
    """拣货缺货上报：任务转 SHORT（不阻塞波次完成），并向经营哨兵写一条 HIGH 告警，
    提示补货上架。写核心 alerts 表属于明确业务动作。"""
    t = q("SELECT * FROM wms_pick_tasks WHERE id=?", (tid,), one=True)
    if not t:
        return jsonify(ok=False, msg="拣货任务不存在"), 404
    if t["status"] != "PENDING":
        return jsonify(ok=True, msg="任务已处理（幂等）")
    x("UPDATE wms_pick_tasks SET status='SHORT', picked_at=? WHERE id=?", (now(), tid))
    p = q("SELECT sku, name FROM products WHERE id=?", (t["product_id"],), one=True)
    w = q("SELECT code FROM wms_waves WHERE id=?", (t["wave_id"],), one=True)
    loc = q("SELECT code FROM wms_locations WHERE id=?", (t["location_id"],), one=True)
    x("""INSERT INTO alerts(ts,level,atype,title,detail,status)
         VALUES(?,'HIGH','wms_short',?,?,'OPEN')""",
      (now(), f"拣货缺货：{p['sku']}",
       f"波次 {w['code']} 拣货序号#{t['seq']} 在库位 {loc['code'] if loc else '未绑定'} "
       f"缺货 {t['qty']} 件（{p['name']}），请尽快补货上架"))
    wh_id = q("SELECT warehouse_id FROM wms_waves WHERE id=?", (t["wave_id"],), one=True)["warehouse_id"]
    _create_replen(t["product_id"], wh_id, t["qty"], src=f"缺货上报·{w['code']}")
    log_event("wms", f"波次 {w['code']} 缺货上报：{p['sku']} ×{t['qty']}")
    _after_pick(t["wave_id"])
    return jsonify(ok=True)


@bp.post("/waves/<int:wid>/handover")
def wave_handover(wid):
    """出库交接：复核装箱全部完成(CHECKED)的波次移交干线物流，波次闭环（HANDOVER）。"""
    w = q("SELECT * FROM wms_waves WHERE id=?", (wid,), one=True)
    if not w:
        return jsonify(ok=False, msg="波次不存在"), 404
    if w["status"] == "HANDOVER":
        return jsonify(ok=True, msg="已交接（幂等）")
    if w["status"] != "CHECKED":
        return jsonify(ok=False, msg=f"波次状态 {w['status']}，复核完成后才能交接"), 400
    x("UPDATE wms_waves SET status='HANDOVER' WHERE id=?", (wid,))
    wt = q("SELECT COALESCE(SUM(weight),0) w FROM wms_check_tasks WHERE wave_id=?", (wid,), one=True)["w"]
    carrier = ((request.get_json(silent=True) or {}).get("carrier") or "顺丰干线").strip()
    x("""INSERT OR IGNORE INTO wms_handovers(wave_id,carrier,parcel_count,total_weight,created_at)
         VALUES(?,?,?,?,?)""", (wid, carrier, w["order_count"], round(wt, 2), now()))
    log_event("wms", f"波次 {w['code']} 出库交接 {carrier}：{w['order_count']} 包裹 / 共 {round(wt, 2)} kg")
    return jsonify(ok=True, total_weight=round(wt, 2))


@bp.get("/handovers")
def handovers_list():
    rows = q("""SELECT h.*, v.code wave_code, w.name wh_name
                FROM wms_handovers h
                JOIN wms_waves v ON v.id=h.wave_id
                JOIN warehouses w ON w.id=v.warehouse_id
                ORDER BY h.id DESC LIMIT 30""")
    for r in rows:
        r["created"] = _fmt(r["created_at"])
    return jsonify(rows=rows)


# ---------------------------------------------------------------- 补货上架

def _create_replen(product_id, warehouse_id, qty, src):
    """生成补货上架任务：从该 SKU 的存储位补到拣选位。同 SKU 已有待补任务则跳过（防重复）。"""
    if q("""SELECT id FROM wms_replens WHERE product_id=? AND warehouse_id=? AND status='PENDING'""",
         (product_id, warehouse_id), one=True):
        return None
    frm = q("""SELECT id FROM wms_locations WHERE warehouse_id=? AND product_id=? AND ltype='STORE'
               ORDER BY aisle, rack LIMIT 1""", (warehouse_id, product_id), one=True)
    to = q("""SELECT id FROM wms_locations WHERE warehouse_id=? AND product_id=? AND ltype='PICK'
              ORDER BY aisle, rack LIMIT 1""", (warehouse_id, product_id), one=True)
    return x("""INSERT INTO wms_replens(product_id,warehouse_id,from_loc,to_loc,qty,src,created_at)
                VALUES(?,?,?,?,?,?,?)""",
             (product_id, warehouse_id, frm["id"] if frm else None,
              to["id"] if to else None, qty, src, now()))


@bp.get("/replens")
def replens_list():
    rows = q("""SELECT r.*, p.sku, p.name pname, w.name wh_name,
                lf.code from_code, lt.code to_code
                FROM wms_replens r
                JOIN products p ON p.id=r.product_id
                JOIN warehouses w ON w.id=r.warehouse_id
                LEFT JOIN wms_locations lf ON lf.id=r.from_loc
                LEFT JOIN wms_locations lt ON lt.id=r.to_loc
                ORDER BY (r.status='DONE'), r.id DESC LIMIT 50""")
    for r in rows:
        r["created"] = _fmt(r["created_at"])
    return jsonify(rows=rows)


@bp.post("/replens/create")
def replen_create():
    """手工创建补货上架任务（sku + warehouse_id + qty）。"""
    d = request.get_json(force=True) or {}
    p = q("SELECT id, sku FROM products WHERE sku=?", ((d.get("sku") or "").strip(),), one=True)
    if not p:
        return jsonify(ok=False, msg="SKU 不存在"), 400
    wid = int(d.get("warehouse_id") or 0)
    if not q("SELECT id FROM warehouses WHERE id=?", (wid,), one=True):
        return jsonify(ok=False, msg="仓库不存在"), 400
    qty = int(d.get("qty") or 0)
    if qty <= 0:
        return jsonify(ok=False, msg="补货数量必须为正"), 400
    rid = _create_replen(p["id"], wid, qty, src="手工创建")
    if not rid:
        return jsonify(ok=False, msg="该 SKU 已有待补货任务"), 400
    log_event("wms", f"补货任务创建：{p['sku']} ×{qty}")
    return jsonify(ok=True, id=rid)


@bp.post("/replens/<int:rid>/done")
def replen_done(rid):
    """完成上架：任务转 DONE，并确认同 SKU 的缺货告警（写核心 alerts 属明确业务动作）。"""
    r = q("SELECT * FROM wms_replens WHERE id=?", (rid,), one=True)
    if not r:
        return jsonify(ok=False, msg="补货任务不存在"), 404
    if r["status"] == "DONE":
        return jsonify(ok=True, msg="已完成（幂等）")
    x("UPDATE wms_replens SET status='DONE', done_at=? WHERE id=?", (now(), rid))
    p = q("SELECT sku FROM products WHERE id=?", (r["product_id"],), one=True)
    x("UPDATE alerts SET status='ACKED' WHERE atype='wms_short' AND status='OPEN' AND title LIKE ?",
      (f"%{p['sku']}%",))
    log_event("wms", f"补货上架完成：{p['sku']} ×{r['qty']}")
    return jsonify(ok=True)


# ---------------------------------------------------------------- 复核装箱

@bp.get("/checks")
def checks_list():
    rows = q("""SELECT c.*, v.code wave_code, o.platform_no, o.receiver
                FROM wms_check_tasks c
                JOIN wms_waves v ON v.id=c.wave_id
                JOIN orders o ON o.id=c.order_id
                ORDER BY (c.status='PASSED'), c.id DESC LIMIT 80""")
    for r in rows:
        r["checked"] = _fmt(r["checked_at"])
    return jsonify(rows=rows)


@bp.post("/checks/<int:tid>/scan")
def check_scan(tid):
    """扫描复核：核对订单明细（模拟扫码逐件匹配），通过后按商品 weight 汇总包裹重量。"""
    t = q("SELECT * FROM wms_check_tasks WHERE id=?", (tid,), one=True)
    if not t:
        return jsonify(ok=False, msg="复核任务不存在"), 404
    if t["status"] == "PASSED":
        return jsonify(ok=True, weight=t["weight"], msg="已复核（幂等）")
    weight = q("""SELECT COALESCE(SUM(p.weight * i.qty), 0) w
                  FROM order_items i JOIN products p ON p.id=i.product_id
                  WHERE i.order_id=?""", (t["order_id"],), one=True)["w"]
    weight = round(weight, 2)
    x("UPDATE wms_check_tasks SET status='PASSED', weight=?, checked_at=? WHERE id=?",
      (weight, now(), tid))
    _after_check(t["wave_id"])
    return jsonify(ok=True, weight=weight)


def _after_check(wave_id):
    """波次内复核任务全部处理（通过或异常）→ 波次转 CHECKED。"""
    left = q("SELECT COUNT(*) n FROM wms_check_tasks WHERE wave_id=? AND status='PENDING'",
             (wave_id,), one=True)["n"]
    if left == 0:
        x("UPDATE wms_waves SET status='CHECKED', checked_at=? WHERE id=? AND status='PICKED'",
          (now(), wave_id))
        w = q("SELECT code FROM wms_waves WHERE id=?", (wave_id,), one=True)
        log_event("wms", f"波次 {w['code']} 复核装箱全部完成")


@bp.post("/checks/<int:tid>/fail")
def check_fail(tid):
    """复核异常（缺件/错件/重量不符）：任务转 FAILED 并写 HIGH 告警转人工，
    异常单不阻塞波次其余订单交接。"""
    t = q("SELECT * FROM wms_check_tasks WHERE id=?", (tid,), one=True)
    if not t:
        return jsonify(ok=False, msg="复核任务不存在"), 404
    if t["status"] != "PENDING":
        return jsonify(ok=False, msg=f"任务状态 {t['status']}，不可标记异常"), 400
    reason = ((request.get_json(silent=True) or {}).get("reason") or "复核不符").strip()
    x("UPDATE wms_check_tasks SET status='FAILED', checked_at=? WHERE id=?", (now(), tid))
    o = q("SELECT platform_no FROM orders WHERE id=?", (t["order_id"],), one=True)
    w = q("SELECT code FROM wms_waves WHERE id=?", (t["wave_id"],), one=True)
    x("""INSERT INTO alerts(ts,level,atype,title,detail,status)
         VALUES(?,'HIGH','wms_checkfail',?,?,'OPEN')""",
      (now(), f"复核异常：{o['platform_no']}",
       f"波次 {w['code']} 订单 {o['platform_no']} 复核异常（{reason}），请人工处理"))
    log_event("wms", f"波次 {w['code']} 订单 {o['platform_no']} 复核异常：{reason}")
    _after_check(t["wave_id"])
    return jsonify(ok=True)


# ---------------------------------------------------------------- 库位管理

@bp.get("/locations")
def locations_list():
    wid = request.args.get("warehouse_id", type=int)
    conds, args = [], []
    if wid:
        conds.append("l.warehouse_id=?")
        args.append(wid)
    if request.args.get("ltype") in ("PICK", "STORE"):
        conds.append("l.ltype=?")
        args.append(request.args["ltype"])
    if request.args.get("free") == "1":
        conds.append("l.product_id IS NULL")
    where = ("WHERE " + " AND ".join(conds)) if conds else ""
    rows = q(f"""SELECT l.*, w.code wh_code, w.name wh_name, p.sku, p.name pname
                 FROM wms_locations l
                 JOIN warehouses w ON w.id=l.warehouse_id
                 LEFT JOIN products p ON p.id=l.product_id
                 {where} ORDER BY w.id, l.aisle, l.rack, l.level""", tuple(args))
    util = q("""SELECT w.id wid, w.name, w.code, COUNT(l.id) total,
                COALESCE(SUM(CASE WHEN l.product_id IS NOT NULL THEN 1 ELSE 0 END),0) used
                FROM warehouses w LEFT JOIN wms_locations l ON l.warehouse_id=w.id
                GROUP BY w.id ORDER BY w.id""")
    for u in util:
        u["rate"] = round(u["used"] * 100.0 / u["total"], 1) if u["total"] else 0.0
    return jsonify(rows=rows, util=util)


@bp.post("/locations/<int:lid>/bind")
def location_bind(lid):
    """SKU-库位绑定：body.sku 为空则解绑。"""
    loc = q("SELECT * FROM wms_locations WHERE id=?", (lid,), one=True)
    if not loc:
        return jsonify(ok=False, msg="库位不存在"), 404
    d = request.get_json(force=True) or {}
    sku = (d.get("sku") or "").strip()
    if not sku:
        x("UPDATE wms_locations SET product_id=NULL WHERE id=?", (lid,))
        log_event("wms", f"库位 {loc['code']} 解绑 SKU")
        return jsonify(ok=True, msg="已解绑")
    p = q("SELECT id, sku FROM products WHERE sku=?", (sku,), one=True)
    if not p:
        return jsonify(ok=False, msg=f"SKU {sku} 不存在"), 400
    x("UPDATE wms_locations SET product_id=? WHERE id=?", (p["id"], lid))
    log_event("wms", f"库位 {loc['code']} 绑定 {p['sku']}")
    return jsonify(ok=True)


# ---------------------------------------------------------------- 盘点

@bp.get("/counts")
def counts_list():
    rows = q("""SELECT c.*, w.name wh_name,
                (SELECT COUNT(*) FROM wms_count_items i WHERE i.count_id=c.id) n_items,
                (SELECT COUNT(*) FROM wms_count_items i WHERE i.count_id=c.id AND i.real_qty IS NOT NULL) n_recorded,
                (SELECT COUNT(*) FROM wms_count_items i WHERE i.count_id=c.id AND COALESCE(i.diff,0)!=0) n_diff
                FROM wms_counts c JOIN warehouses w ON w.id=c.warehouse_id
                ORDER BY c.id DESC LIMIT 30""")
    for r in rows:
        r["created"] = _fmt(r["created_at"])
    return jsonify(rows=rows)


@bp.get("/counts/<int:cid>")
def count_detail(cid):
    c = q("""SELECT c.*, w.name wh_name FROM wms_counts c
             JOIN warehouses w ON w.id=c.warehouse_id WHERE c.id=?""", (cid,), one=True)
    if not c:
        return jsonify(ok=False, msg="盘点任务不存在"), 404
    items = q("""SELECT i.*, p.sku, p.name pname, p.category FROM wms_count_items i
                 JOIN products p ON p.id=i.product_id WHERE i.count_id=? ORDER BY p.sku""", (cid,))
    diffs = [i for i in items if (i["diff"] or 0) != 0]
    report = {
        "n_items": len(items),
        "n_recorded": sum(1 for i in items if i["real_qty"] is not None),
        "n_diff": len(diffs),
        "surplus": sum(i["diff"] for i in diffs if i["diff"] > 0),
        "shortage": -sum(i["diff"] for i in diffs if i["diff"] < 0),
    }
    c["created"] = _fmt(c["created_at"])
    return jsonify(count=c, items=items, report=report)


@bp.post("/counts/create")
def count_create():
    """创建盘点任务：ctype=FULL 全盘 / PART 按类目抽盘；明细快照账面数量(stocks.qty)。"""
    d = request.get_json(force=True) or {}
    wid = int(d.get("warehouse_id") or 0)
    ctype = (d.get("ctype") or "FULL").upper()
    category = (d.get("category") or "").strip()
    if not q("SELECT id FROM warehouses WHERE id=?", (wid,), one=True):
        return jsonify(ok=False, msg="仓库不存在"), 400
    if ctype not in ("FULL", "PART"):
        return jsonify(ok=False, msg="盘点类型必须是 FULL / PART"), 400
    if ctype == "PART":
        if not category:
            return jsonify(ok=False, msg="抽盘必须指定类目"), 400
        prods = q("SELECT id FROM products WHERE category=? ORDER BY sku", (category,))
        if not prods:
            return jsonify(ok=False, msg=f"类目「{category}」下没有商品"), 400
    else:
        prods = q("SELECT id FROM products ORDER BY sku")
    cid = x("""INSERT INTO wms_counts(code,warehouse_id,ctype,category,created_at)
               VALUES('',?,?,?,?)""", (wid, ctype, category, now()))
    code = f"PD-{cid}"
    x("UPDATE wms_counts SET code=? WHERE id=?", (code, cid))
    for p in prods:
        s = q("SELECT qty FROM stocks WHERE product_id=? AND warehouse_id=?", (p["id"], wid), one=True)
        x("INSERT INTO wms_count_items(count_id,product_id,book_qty) VALUES(?,?,?)",
          (cid, p["id"], s["qty"] if s else 0))
    log_event("wms", f"盘点任务 {code} 创建（{'全盘' if ctype == 'FULL' else '抽盘·' + category}，{len(prods)} SKU）")
    return jsonify(ok=True, id=cid, code=code)


@bp.post("/counts/<int:cid>/record")
def count_record(cid):
    """录入单条实盘数量，差异 = 实盘 - 账面。"""
    c = q("SELECT * FROM wms_counts WHERE id=?", (cid,), one=True)
    if not c:
        return jsonify(ok=False, msg="盘点任务不存在"), 404
    if c["status"] != "COUNTING":
        return jsonify(ok=False, msg="盘点已结束，不能再录入"), 400
    d = request.get_json(force=True) or {}
    it = q("SELECT * FROM wms_count_items WHERE id=? AND count_id=?",
           (int(d.get("item_id") or 0), cid), one=True)
    if not it:
        return jsonify(ok=False, msg="盘点明细不存在"), 404
    try:
        real = int(d.get("real_qty"))
    except (TypeError, ValueError):
        return jsonify(ok=False, msg="实盘数量必须是整数"), 400
    if real < 0:
        return jsonify(ok=False, msg="实盘数量不能为负"), 400
    x("UPDATE wms_count_items SET real_qty=?, diff=? WHERE id=?",
      (real, real - it["book_qty"], it["id"]))
    return jsonify(ok=True, diff=real - it["book_qty"])


@bp.post("/counts/<int:cid>/simulate")
def count_simulate(cid):
    """演示辅助：对未录入的明细模拟实盘（账面 ± 少量随机偏差）。"""
    c = q("SELECT * FROM wms_counts WHERE id=?", (cid,), one=True)
    if not c:
        return jsonify(ok=False, msg="盘点任务不存在"), 404
    if c["status"] != "COUNTING":
        return jsonify(ok=False, msg="盘点已结束"), 400
    n = 0
    for it in q("SELECT * FROM wms_count_items WHERE count_id=? AND real_qty IS NULL", (cid,)):
        real = max(0, it["book_qty"] + random.choice([0, 0, 0, 0, -2, -1, 1, 2]))
        x("UPDATE wms_count_items SET real_qty=?, diff=? WHERE id=?",
          (real, real - it["book_qty"], it["id"]))
        n += 1
    return jsonify(ok=True, filled=n)


@bp.post("/counts/<int:cid>/finish")
def count_finish(cid):
    """完成盘点：全部明细已录入才可结束，生成差异报告（COUNTING → DONE）。"""
    c = q("SELECT * FROM wms_counts WHERE id=?", (cid,), one=True)
    if not c:
        return jsonify(ok=False, msg="盘点任务不存在"), 404
    if c["status"] != "COUNTING":
        return jsonify(ok=True, msg="盘点已完成（幂等）")
    left = q("SELECT COUNT(*) n FROM wms_count_items WHERE count_id=? AND real_qty IS NULL",
             (cid,), one=True)["n"]
    if left:
        return jsonify(ok=False, msg=f"还有 {left} 条明细未录入实盘"), 400
    x("UPDATE wms_counts SET status='DONE', finished_at=? WHERE id=?", (now(), cid))
    nd = q("SELECT COUNT(*) n FROM wms_count_items WHERE count_id=? AND diff!=0", (cid,), one=True)["n"]
    log_event("wms", f"盘点 {c['code']} 完成：{nd} 条差异")
    return jsonify(ok=True, n_diff=nd)


@bp.post("/counts/<int:cid>/adjust")
def count_adjust(cid):
    """一键调整库存：对差异明细写 stocks（qty += diff）并记 stock_logs
    （type='ADJ'，ref='盘点PD-x'）。仅 DONE 状态可调整，调整后转 ADJUSTED（幂等）。"""
    c = q("SELECT * FROM wms_counts WHERE id=?", (cid,), one=True)
    if not c:
        return jsonify(ok=False, msg="盘点任务不存在"), 404
    if c["status"] == "ADJUSTED":
        return jsonify(ok=True, adjusted=0, msg="已调整过（幂等）")
    if c["status"] != "DONE":
        return jsonify(ok=False, msg="请先完成盘点再调整"), 400
    ref = f"盘点{c['code']}"
    n = 0
    for it in q("SELECT * FROM wms_count_items WHERE count_id=? AND diff!=0", (cid,)):
        x("""INSERT INTO stocks(product_id,warehouse_id,qty,locked) VALUES(?,?,?,0)
             ON CONFLICT(product_id,warehouse_id) DO UPDATE SET qty=qty+excluded.qty""",
          (it["product_id"], c["warehouse_id"], it["diff"]))
        x("INSERT INTO stock_logs(ts,product_id,warehouse_id,delta,type,ref) VALUES(?,?,?,?,?,?)",
          (now(), it["product_id"], c["warehouse_id"], it["diff"], "ADJ", ref))
        n += 1
    x("UPDATE wms_counts SET status='ADJUSTED', adjusted_at=? WHERE id=?", (now(), cid))
    log_event("wms", f"盘点 {c['code']} 差异调整完成：{n} 条库存已修正")
    return jsonify(ok=True, adjusted=n)


# ---------------------------------------------------------------- 仓间调拨

@bp.get("/transfers")
def transfers_list():
    rows = q("""SELECT t.*, p.sku, p.name pname, wf.name from_name, wt.name to_name
                FROM wms_transfers t
                JOIN products p ON p.id=t.product_id
                JOIN warehouses wf ON wf.id=t.from_wh
                JOIN warehouses wt ON wt.id=t.to_wh
                ORDER BY t.id DESC LIMIT 50""")
    for r in rows:
        r["created"] = _fmt(r["created_at"])
        r["outed"] = _fmt(r["out_at"])
        r["ined"] = _fmt(r["in_at"])
    return jsonify(rows=rows)


def _transfer_new(p, from_wh, to_wh, qty):
    """建单公共校验：返回 (错误信息, None) 或 (None, 调拨单id)。"""
    if qty <= 0:
        return "调拨数量必须为正", None
    if from_wh == to_wh:
        return "来源仓与目标仓不能相同", None
    for wid in (from_wh, to_wh):
        if not q("SELECT id FROM warehouses WHERE id=?", (wid,), one=True):
            return f"仓库 {wid} 不存在", None
    s = q("SELECT qty, locked FROM stocks WHERE product_id=? AND warehouse_id=?",
          (p["id"], from_wh), one=True)
    avail = (s["qty"] - s["locked"]) if s else 0
    if avail < qty:
        return f"来源仓可用库存不足（可用 {avail}，需 {qty}）", None
    tid = x("""INSERT INTO wms_transfers(code,product_id,from_wh,to_wh,qty,created_at)
               VALUES('',?,?,?,?,?)""", (p["id"], from_wh, to_wh, qty, now()))
    x("UPDATE wms_transfers SET code=? WHERE id=?", (f"TR-{tid}", tid))
    log_event("wms", f"调拨单 TR-{tid} 创建：{p['sku']} ×{qty}")
    return None, tid


@bp.post("/transfers/create")
def transfer_create():
    """创建调拨单：校验商品/仓库存在、来源仓可用库存充足（qty - locked）。"""
    d = request.get_json(force=True) or {}
    sku = (d.get("sku") or "").strip()
    p = q("SELECT id, sku FROM products WHERE sku=?", (sku,), one=True) if sku else \
        q("SELECT id, sku FROM products WHERE id=?", (int(d.get("product_id") or 0),), one=True)
    if not p:
        return jsonify(ok=False, msg="商品不存在"), 400
    try:
        from_wh, to_wh, qty = int(d.get("from_wh")), int(d.get("to_wh")), int(d.get("qty"))
    except (TypeError, ValueError):
        return jsonify(ok=False, msg="参数不完整"), 400
    err, tid = _transfer_new(p, from_wh, to_wh, qty)
    if err:
        return jsonify(ok=False, msg=err), 400
    return jsonify(ok=True, id=tid, code=f"TR-{tid}")


@bp.get("/transfers/suggest")
def transfer_suggest():
    """调拨智能建议：同一 SKU 两仓可用库存严重失衡（多仓 ≥ 2×少仓 + 20）时，
    建议从富余仓向紧缺仓调平（建议量 = 差额的 1/3）。"""
    sug = []
    for p in q("SELECT id, sku, name, safety_stock FROM products ORDER BY sku"):
        rows = q("""SELECT s.warehouse_id, s.qty - s.locked avail, w.name wh_name
                    FROM stocks s JOIN warehouses w ON w.id=s.warehouse_id
                    WHERE s.product_id=? ORDER BY avail DESC""", (p["id"],))
        if len(rows) < 2:
            continue
        hi, lo = rows[0], rows[-1]
        if hi["avail"] >= 2 * max(lo["avail"], 0) + 20:
            qty = (hi["avail"] - max(lo["avail"], 0)) // 3
            if qty > 0:
                sug.append({"product_id": p["id"], "sku": p["sku"], "name": p["name"],
                            "from_wh": hi["warehouse_id"], "from_name": hi["wh_name"],
                            "from_avail": hi["avail"],
                            "to_wh": lo["warehouse_id"], "to_name": lo["wh_name"],
                            "to_avail": lo["avail"], "qty": qty})
    return jsonify(rows=sug)


@bp.post("/transfers/suggest/accept")
def transfer_suggest_accept():
    """采纳调拨建议：按建议参数直接建单，走标准 出库→在途→入库 流程。"""
    d = request.get_json(force=True) or {}
    p = q("SELECT id, sku FROM products WHERE id=?", (int(d.get("product_id") or 0),), one=True)
    if not p:
        return jsonify(ok=False, msg="商品不存在"), 400
    try:
        err, tid = _transfer_new(p, int(d.get("from_wh")), int(d.get("to_wh")), int(d.get("qty")))
    except (TypeError, ValueError):
        return jsonify(ok=False, msg="参数不完整"), 400
    if err:
        return jsonify(ok=False, msg=err), 400
    return jsonify(ok=True, id=tid, code=f"TR-{tid}")


@bp.post("/transfers/<int:tid>/cancel")
def transfer_cancel(tid):
    """取消调拨：仅未出库(CREATED)的单可取消；已出库的必须走完入库闭环，保证守恒。"""
    t = q("SELECT * FROM wms_transfers WHERE id=?", (tid,), one=True)
    if not t:
        return jsonify(ok=False, msg="调拨单不存在"), 404
    if t["status"] == "CANCELLED":
        return jsonify(ok=True, msg="已取消（幂等）")
    if t["status"] != "CREATED":
        return jsonify(ok=False, msg=f"当前状态 {t['status']} 不可取消，已出库请继续入库闭环"), 400
    x("UPDATE wms_transfers SET status='CANCELLED' WHERE id=?", (tid,))
    log_event("wms", f"调拨 {t['code']} 已取消（未出库，库存无变动）")
    return jsonify(ok=True)


@bp.post("/transfers/<int:tid>/out")
def transfer_out(tid):
    """调拨出库：CREATED → TRANSIT，来源仓扣减库存并写 stock_logs(OUT)。状态机保证幂等。"""
    t = q("SELECT * FROM wms_transfers WHERE id=?", (tid,), one=True)
    if not t:
        return jsonify(ok=False, msg="调拨单不存在"), 404
    if t["status"] != "CREATED":
        return jsonify(ok=False, msg=f"当前状态 {t['status']} 不可出库"), 400
    s = q("SELECT qty, locked FROM stocks WHERE product_id=? AND warehouse_id=?",
          (t["product_id"], t["from_wh"]), one=True)
    avail = (s["qty"] - s["locked"]) if s else 0
    if avail < t["qty"]:
        return jsonify(ok=False, msg=f"来源仓可用库存不足（可用 {avail}）"), 400
    x("UPDATE stocks SET qty=qty-? WHERE product_id=? AND warehouse_id=?",
      (t["qty"], t["product_id"], t["from_wh"]))
    x("INSERT INTO stock_logs(ts,product_id,warehouse_id,delta,type,ref) VALUES(?,?,?,?,?,?)",
      (now(), t["product_id"], t["from_wh"], -t["qty"], "OUT", f"调拨{t['code']}"))
    x("UPDATE wms_transfers SET status='TRANSIT', out_at=? WHERE id=?", (now(), tid))
    log_event("wms", f"调拨 {t['code']} 出库，货物在途")
    return jsonify(ok=True)


@bp.post("/transfers/<int:tid>/in")
def transfer_in(tid):
    """调拨入库：TRANSIT → DONE，目标仓增加库存并写 stock_logs(IN)。总量守恒。"""
    t = q("SELECT * FROM wms_transfers WHERE id=?", (tid,), one=True)
    if not t:
        return jsonify(ok=False, msg="调拨单不存在"), 404
    if t["status"] != "TRANSIT":
        return jsonify(ok=False, msg=f"当前状态 {t['status']} 不可入库"), 400
    x("""INSERT INTO stocks(product_id,warehouse_id,qty,locked) VALUES(?,?,?,0)
         ON CONFLICT(product_id,warehouse_id) DO UPDATE SET qty=qty+excluded.qty""",
      (t["product_id"], t["to_wh"], t["qty"]))
    x("INSERT INTO stock_logs(ts,product_id,warehouse_id,delta,type,ref) VALUES(?,?,?,?,?,?)",
      (now(), t["product_id"], t["to_wh"], t["qty"], "IN", f"调拨{t['code']}"))
    x("UPDATE wms_transfers SET status='DONE', in_at=? WHERE id=?", (now(), tid))
    log_event("wms", f"调拨 {t['code']} 入库完成")
    return jsonify(ok=True)


# ---------------------------------------------------------------- 报表 / KPI

@bp.get("/kpi")
def kpi():
    """仓内作业 KPI：今日拣货量/缺货数、平均波次拣货时长、平均包裹重量、复核完成率、
    近 12 小时波次曲线、待拣任务巷道分布（用于热力展示）。"""
    t0 = _today_start()
    picked_today = q("SELECT COUNT(*) n FROM wms_pick_tasks WHERE status='DONE' AND picked_at>=?",
                     (t0,), one=True)["n"]
    short_today = q("SELECT COUNT(*) n FROM wms_pick_tasks WHERE status='SHORT' AND picked_at>=?",
                    (t0,), one=True)["n"]
    dur = q("""SELECT AVG(picked_at - created_at) v FROM wms_waves
               WHERE picked_at IS NOT NULL AND created_at>=?""", (t0,), one=True)["v"]
    avg_wave_min = round(dur / 60.0, 1) if dur else 0.0
    aw = q("SELECT AVG(weight) v FROM wms_check_tasks WHERE status='PASSED'", one=True)["v"]
    ck = q("""SELECT COUNT(*) total,
              SUM(CASE WHEN status='PASSED' THEN 1 ELSE 0 END) passed
              FROM wms_check_tasks""", one=True)
    check_rate = round(ck["passed"] * 100.0 / ck["total"], 1) if ck["total"] else 100.0
    # 近 12 小时每小时波次数（首尾对齐当前小时）
    start = now() - 12 * 3600
    series = [0] * 12
    for r in q("""SELECT CAST((created_at - ?) / 3600 AS INT) h, COUNT(*) n
                  FROM wms_waves WHERE created_at>=? GROUP BY h""", (start, start)):
        if 0 <= r["h"] < 12:
            series[r["h"]] = r["n"]
    aisle_dist = q("""SELECT COALESCE(l.aisle, '?') aisle, COUNT(*) n
                      FROM wms_pick_tasks t
                      LEFT JOIN wms_locations l ON l.id=t.location_id
                      WHERE t.status='PENDING' GROUP BY COALESCE(l.aisle, '?') ORDER BY aisle""")
    by_picker = q("""SELECT k.name, w.name wh_name,
                     COUNT(DISTINCT a.wave_id) waves,
                     COALESCE(SUM(CASE WHEN t.status='DONE' THEN 1 ELSE 0 END),0) picked
                     FROM wms_pickers k
                     JOIN warehouses w ON w.id=k.warehouse_id
                     LEFT JOIN wms_wave_assign a ON a.picker_id=k.id
                     LEFT JOIN wms_pick_tasks t ON t.wave_id=a.wave_id
                     WHERE k.active=1
                     GROUP BY k.id ORDER BY picked DESC""")
    return jsonify(picked_today=picked_today, short_today=short_today,
                   avg_wave_min=avg_wave_min, avg_weight=round(aw, 2) if aw else 0.0,
                   check_rate=check_rate, series=series, aisle_dist=aisle_dist,
                   by_picker=by_picker)


@bp.get("/locations/heat")
def locations_heat():
    """库位巷道热力：每仓每巷道的 库位数 / 绑定数 / 待拣任务数。"""
    rows = q("""SELECT l.warehouse_id, w.name wh_name, l.aisle,
                COUNT(*) total,
                SUM(CASE WHEN l.product_id IS NOT NULL THEN 1 ELSE 0 END) bound,
                (SELECT COUNT(*) FROM wms_pick_tasks t
                 JOIN wms_locations li ON li.id=t.location_id
                 WHERE li.warehouse_id=l.warehouse_id AND li.aisle=l.aisle
                   AND t.status='PENDING') pending
                FROM wms_locations l JOIN warehouses w ON w.id=l.warehouse_id
                GROUP BY l.warehouse_id, l.aisle
                ORDER BY l.warehouse_id, l.aisle""")
    for r in rows:
        r["rate"] = round(r["bound"] * 100.0 / r["total"], 1) if r["total"] else 0.0
    return jsonify(rows=rows)


@bp.get("/counts/<int:cid>/report_text")
def count_report_text(cid):
    """盘点差异文字报告（可直接粘贴到工单/邮件）。"""
    c = q("""SELECT c.*, w.name wh_name FROM wms_counts c
             JOIN warehouses w ON w.id=c.warehouse_id WHERE c.id=?""", (cid,), one=True)
    if not c:
        return jsonify(ok=False, msg="盘点任务不存在"), 404
    items = q("""SELECT i.*, p.sku, p.name pname FROM wms_count_items i
                 JOIN products p ON p.id=i.product_id WHERE i.count_id=? ORDER BY p.sku""", (cid,))
    diffs = [i for i in items if (i["diff"] or 0) != 0]
    kind = "全盘" if c["ctype"] == "FULL" else f"抽盘·{c['category']}"
    lines = [
        f"盘点报告 {c['code']}（{c['wh_name']} · {kind}）",
        f"创建 {_fmt(c['created_at'])}  完成 {_fmt(c['finished_at']) or '—'}  状态 {c['status']}",
        f"盘点 SKU {len(items)} 项 · 差异 {len(diffs)} 项 · "
        f"盘盈 {sum(i['diff'] for i in diffs if i['diff'] > 0)} 件 · "
        f"盘亏 {-sum(i['diff'] for i in diffs if i['diff'] < 0)} 件",
        "-" * 40,
    ]
    for i in diffs:
        lines.append(f"{i['sku']}  {i['pname']}：账面 {i['book_qty']} / 实盘 {i['real_qty']}"
                     f" / 差异 {i['diff']:+d}")
    if not diffs:
        lines.append("账实一致，无差异 ✓")
    if c["status"] == "ADJUSTED":
        lines.append(f"库存已按差异修正（stock_logs 类型 ADJ，ref=盘点{c['code']}）")
    elif diffs:
        lines.append("差异尚未调整库存，可在盘点明细中一键调整。")
    return jsonify(ok=True, text="\n".join(lines))


# ---------------------------------------------------------------- 波次策略配置

@bp.get("/config")
def config_get():
    return jsonify(**_config())


@bp.post("/config")
def config_set():
    """更新波次策略：wave_max_orders(1~100) / auto_wave。立即生效（定时任务读实时配置）。"""
    d = request.get_json(force=True) or {}
    cfg = _config()
    if "wave_max_orders" in d:
        try:
            v = int(d["wave_max_orders"])
        except (TypeError, ValueError):
            return jsonify(ok=False, msg="wave_max_orders 必须是整数"), 400
        if not 1 <= v <= 100:
            return jsonify(ok=False, msg="wave_max_orders 取值 1~100"), 400
        cfg["wave_max_orders"] = v
    if "auto_wave" in d:
        cfg["auto_wave"] = bool(d["auto_wave"])
    set_setting("wms_config", cfg)
    log_event("wms", f"波次策略更新：单波上限 {cfg['wave_max_orders']} 单，"
                     f"自动生成{'开' if cfg['auto_wave'] else '关'}")
    return jsonify(ok=True, **cfg)


# ---------------------------------------------------------------- 仓储流水

@bp.get("/stock_logs")
def stock_logs():
    """WMS 相关库存流水：盘点调整(ADJ) 与 仓间调拨(OUT/IN) 的最近记录。"""
    rows = q("""SELECT sl.*, p.sku, w.name wh_name FROM stock_logs sl
                JOIN products p ON p.id=sl.product_id
                JOIN warehouses w ON w.id=sl.warehouse_id
                WHERE sl.ref LIKE '盘点%' OR sl.ref LIKE '调拨%'
                ORDER BY sl.id DESC LIMIT 50""")
    for r in rows:
        r["time"] = _fmt(r["ts"])
    return jsonify(rows=rows)


# ---------------------------------------------------------------- 统计

@bp.get("/stats")
def stats():
    t0 = _today_start()
    waves_today = q("SELECT COUNT(*) n FROM wms_waves WHERE created_at>=?", (t0,), one=True)["n"]
    pending_picks = q("SELECT COUNT(*) n FROM wms_pick_tasks WHERE status='PENDING'", one=True)["n"]
    pending_checks = q("SELECT COUNT(*) n FROM wms_check_tasks WHERE status='PENDING'", one=True)["n"]
    count_diffs = q("""SELECT COUNT(*) n FROM wms_count_items i
                       JOIN wms_counts c ON c.id=i.count_id
                       WHERE COALESCE(i.diff,0)!=0 AND c.status IN ('COUNTING','DONE')""",
                    one=True)["n"]
    transit = q("SELECT COUNT(*) n FROM wms_transfers WHERE status='TRANSIT'", one=True)["n"]
    replen_pending = q("SELECT COUNT(*) n FROM wms_replens WHERE status='PENDING'", one=True)["n"]
    handover_today = q("SELECT COUNT(*) n FROM wms_handovers WHERE created_at>=?", (t0,), one=True)["n"]
    pickers_on = q("SELECT COUNT(*) n FROM wms_pickers WHERE active=1", one=True)["n"]
    return jsonify(
        waves_today=waves_today, pending_picks=pending_picks, pending_checks=pending_checks,
        count_diffs=count_diffs, transit=transit, replen_pending=replen_pending,
        handover_today=handover_today, pickers_on=pickers_on,
        warehouses=q("SELECT id, code, name FROM warehouses ORDER BY id"),
        categories=[r["category"] for r in q("SELECT DISTINCT category FROM products ORDER BY category")])


# ---------------------------------------------------------------- 定时任务 / 演示数据

def _job_cycle_count():
    """循环抽盘：每仓每天自动创建一单按类目轮换的抽盘任务（无进行中盘点时才创建），
    保证库存准确率持续有抽检覆盖。"""
    t0 = _today_start()
    cats = [r["category"] for r in q("SELECT DISTINCT category FROM products ORDER BY category")]
    if not cats:
        return 0
    created = 0
    for w in q("SELECT id FROM warehouses ORDER BY id"):
        if q("""SELECT id FROM wms_counts
                WHERE warehouse_id=? AND (status='COUNTING' OR created_at>=?) LIMIT 1""",
             (w["id"], t0), one=True):
            continue  # 该仓今天盘过或还有进行中的盘点
        cat = cats[int(now() // 86400 + w["id"]) % len(cats)]  # 按天轮换类目
        prods = q("SELECT id FROM products WHERE category=?", (cat,))
        if not prods:
            continue
        cid = x("""INSERT INTO wms_counts(code,warehouse_id,ctype,category,created_at)
                   VALUES('',?,'PART',?,?)""", (w["id"], cat, now()))
        x("UPDATE wms_counts SET code=? WHERE id=?", (f"PD-{cid}", cid))
        for p in prods:
            s = q("SELECT qty FROM stocks WHERE product_id=? AND warehouse_id=?",
                  (p["id"], w["id"]), one=True)
            x("INSERT INTO wms_count_items(count_id,product_id,book_qty) VALUES(?,?,?)",
              (cid, p["id"], s["qty"] if s else 0))
        log_event("wms", f"循环抽盘 PD-{cid} 自动创建（类目 {cat}）")
        created += 1
    return created


JOBS = [("WMS波次生成", 15, _job_generate), ("WMS循环抽盘", 3600, _job_cycle_count)]


PICKER_NAMES = ["张小拣", "李快手", "王稳准", "赵麻利", "钱细心", "孙一趟"]


def seed_demo():
    """演示数据：两仓各 5 巷道 × 4 货架 × 2 层 = 40 库位（1 层拣选位 / 2 层存储位），
    每个 SKU 在每仓绑定一个拣选位 + 一个存储位；每仓 3 名拣货员。分段幂等。"""
    if not q("SELECT id FROM wms_locations LIMIT 1", one=True):
        whs = q("SELECT * FROM warehouses ORDER BY id")
        prods = q("SELECT id, sku FROM products ORDER BY sku")
        total = 0
        for w in whs:
            pick_ids, store_ids = [], []
            for aisle in AISLES:
                for rack in range(1, RACKS + 1):
                    for level in range(1, LEVELS + 1):
                        ltype = "PICK" if level == 1 else "STORE"
                        lid = x("""INSERT INTO wms_locations(warehouse_id,code,aisle,rack,level,ltype,capacity,created_at)
                                   VALUES(?,?,?,?,?,?,?,?)""",
                                (w["id"], f"{w['code']}-{aisle}{rack:02d}-{level}", aisle, rack, level,
                                 ltype, 100 if ltype == "PICK" else 300, now()))
                        (pick_ids if ltype == "PICK" else store_ids).append(lid)
                        total += 1
            for idx, p in enumerate(prods):
                if idx < len(pick_ids):
                    x("UPDATE wms_locations SET product_id=? WHERE id=?", (p["id"], pick_ids[idx]))
                if idx < len(store_ids):
                    x("UPDATE wms_locations SET product_id=? WHERE id=?", (p["id"], store_ids[idx]))
        log_event("wms", f"WMS 演示数据：{len(whs)} 仓共 {total} 库位，每仓绑定 {len(prods)} SKU 拣选/存储位")
    if not q("SELECT id FROM wms_pickers LIMIT 1", one=True):
        whs = q("SELECT id FROM warehouses ORDER BY id")
        for i, name in enumerate(PICKER_NAMES):
            x("INSERT INTO wms_pickers(name,warehouse_id,active) VALUES(?,?,1)",
              (name, whs[i % len(whs)]["id"]))
        log_event("wms", f"WMS 拣货员就位：{len(PICKER_NAMES)} 人分驻 {len(whs)} 仓")
