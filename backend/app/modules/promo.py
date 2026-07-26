"""促销引擎：活动管理（满减/满赠/第N件N折/单品直降）+ 满赠自动执行 + 优惠券 + 效果分析 + 大促日历。
大促日历对外提供 GET /api/promo/calendar/factor，供 AI 补货模块读取当前大促系数。
"""
import json
import time
import random
import string
import datetime

from flask import Blueprint, request, jsonify

from ..db import q, x, now, log_event

MODULE = {"key": "promo", "label": "促销引擎", "icon": "🎁", "order": 13}

# 活动类型：满减 / 满赠 / 第N件N折 / 单品直降
PTYPES = {
    "FULL_REDUCE": "满减",
    "FULL_GIFT": "满赠",
    "NTH_DISCOUNT": "第N件N折",
    "DIRECT_CUT": "单品直降",
}
# 券类型：满减券 / 折扣券
CTYPES = {"CASH": "满减券", "DISCOUNT": "折扣券"}

PRE_DAYS = 7  # 大促开始前 N 天进入"预热期"，系数按 1+(f-1)*0.5 提升

SCHEMA = """
CREATE TABLE IF NOT EXISTS promo_campaigns(
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  ptype TEXT NOT NULL,
  start_ts REAL NOT NULL,
  end_ts REAL NOT NULL,
  shop_id INTEGER,                 -- NULL = 全店通用
  sku TEXT,                        -- NULL = 全品适用（单品类活动必填）
  params_json TEXT DEFAULT '{}',
  enabled INTEGER DEFAULT 1,       -- 0 = 人工停用
  created_at REAL);
CREATE INDEX IF NOT EXISTS idx_promo_camp_time ON promo_campaigns(start_ts, end_ts);

CREATE TABLE IF NOT EXISTS promo_hits(
  id INTEGER PRIMARY KEY,
  ts REAL,
  campaign_id INTEGER,
  order_id INTEGER,
  order_amount REAL,
  discount_amount REAL DEFAULT 0,
  UNIQUE(campaign_id, order_id));
CREATE INDEX IF NOT EXISTS idx_promo_hits_camp ON promo_hits(campaign_id);

CREATE TABLE IF NOT EXISTS promo_gifts(
  id INTEGER PRIMARY KEY,
  ts REAL,
  order_id INTEGER,
  campaign_id INTEGER,
  gift_sku TEXT,
  gift_qty INTEGER,
  cost REAL DEFAULT 0,             -- 赠品成本 = 商品成本 × 数量
  stock_deducted INTEGER DEFAULT 0);

CREATE TABLE IF NOT EXISTS promo_scans(
  order_id INTEGER PRIMARY KEY,    -- 已被促销引擎扫描过的订单（幂等标记）
  ts REAL);

CREATE TABLE IF NOT EXISTS promo_coupon_tpls(
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  ctype TEXT NOT NULL,             -- CASH 满减券 / DISCOUNT 折扣券
  threshold REAL DEFAULT 0,        -- 使用门槛（满 X 元可用，0 = 无门槛）
  value REAL NOT NULL,             -- CASH: 面额(元)；DISCOUNT: 折扣数(如 8.8 = 8.8折)
  valid_from REAL,
  valid_to REAL,
  total INTEGER DEFAULT 0,         -- 发放量上限
  issued INTEGER DEFAULT 0,
  used INTEGER DEFAULT 0,
  created_at REAL);

CREATE TABLE IF NOT EXISTS promo_coupons(
  id INTEGER PRIMARY KEY,
  tpl_id INTEGER,
  code TEXT UNIQUE,
  status TEXT DEFAULT 'UNUSED',    -- UNUSED / USED
  issued_at REAL,
  used_at REAL,
  shop_id INTEGER,                 -- 核销店铺（券成本分摊维度）
  order_amount REAL,
  cost REAL DEFAULT 0);
CREATE INDEX IF NOT EXISTS idx_promo_coupon_tpl ON promo_coupons(tpl_id);

CREATE TABLE IF NOT EXISTS promo_calendar(
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  date_start TEXT NOT NULL,        -- 'MM-DD'（每年循环）
  date_end TEXT NOT NULL,
  factor REAL DEFAULT 1.5,         -- 大促期间销量系数
  preset INTEGER DEFAULT 0,
  note TEXT DEFAULT '');
"""

bp = Blueprint("m_promo", __name__, url_prefix="/api/promo")


# ---------------------------------------------------------------- 工具函数

def _ts(v, default=None):
    """解析时间：epoch 数字 / 'YYYY-MM-DD[ HH:MM[:SS]]' / 'YYYY-MM-DDTHH:MM'"""
    if v in (None, ""):
        return default
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return time.mktime(time.strptime(s, fmt))
        except ValueError:
            pass
    return default


def _fmt(ts, fmt="%m-%d %H:%M"):
    return time.strftime(fmt, time.localtime(ts)) if ts else ""


def _c_status(c, t=None):
    """活动状态：DISABLED 停用 / PENDING 未开始 / ACTIVE 进行中 / ENDED 已结束"""
    t = t if t is not None else now()
    if not c["enabled"]:
        return "DISABLED"
    if t < c["start_ts"]:
        return "PENDING"
    if t > c["end_ts"]:
        return "ENDED"
    return "ACTIVE"


def _params(c):
    try:
        return json.loads(c["params_json"] or "{}")
    except Exception:
        return {}


# ---------------------------------------------------------------- 活动匹配核心

def _match(c, order, items):
    """判断订单是否命中活动。返回 (命中?, 优惠金额, 赠品(sku,qty)|None)。
    时间以订单审结时刻为准（audited_at），店铺范围/SKU范围/金额阈值逐项校验。"""
    ts = order["audited_at"] or order["created_at"]
    if not (c["start_ts"] <= ts <= c["end_ts"]):
        return False, 0.0, None
    if c["shop_id"] and c["shop_id"] != order["shop_id"]:
        return False, 0.0, None
    p = _params(c)
    by_sku = {}
    for it in items:
        s = by_sku.setdefault(it["sku"], {"qty": 0, "price": it["price"]})
        s["qty"] += it["qty"]

    if c["ptype"] == "FULL_REDUCE":
        if c["sku"] and c["sku"] not in by_sku:
            return False, 0.0, None
        if order["amount"] >= float(p.get("threshold", 0)):
            return True, round(float(p.get("off", 0)), 2), None

    elif c["ptype"] == "FULL_GIFT":
        if c["sku"] and c["sku"] not in by_sku:
            return False, 0.0, None
        if order["amount"] >= float(p.get("threshold", 0)):
            return True, 0.0, (p.get("gift_sku"), int(p.get("gift_qty", 1)))

    elif c["ptype"] == "NTH_DISCOUNT":
        it = by_sku.get(c["sku"])
        nth = int(p.get("nth", 2))
        if it and nth >= 2 and it["qty"] >= nth:
            times = it["qty"] // nth
            disc = times * it["price"] * (1 - float(p.get("pct", 5)) / 10.0)
            return True, round(disc, 2), None

    elif c["ptype"] == "DIRECT_CUT":
        it = by_sku.get(c["sku"])
        if it:
            return True, round(float(p.get("cut", 0)) * it["qty"], 2), None

    return False, 0.0, None


def scan_orders(limit=300):
    """定时任务主体：扫描未处理的已审结订单，记录活动命中与满赠明细。幂等：
    每个订单只扫一次（promo_scans 标记），(活动,订单) 命中唯一（UNIQUE 约束）。"""
    t = now()
    camps = q("SELECT * FROM promo_campaigns WHERE enabled=1")
    rows = q("""SELECT o.* FROM orders o
                WHERE o.audited_at IS NOT NULL
                  AND o.status IN ('AUDITED','ROUTED','SHIPPED','DELIVERED')
                  AND NOT EXISTS(SELECT 1 FROM promo_scans s WHERE s.order_id=o.id)
                ORDER BY o.id LIMIT ?""", (limit,))
    n_hits = n_gifts = 0
    for o in rows:
        items = q("""SELECT oi.qty, oi.price, p.sku, p.cost
                     FROM order_items oi JOIN products p ON p.id=oi.product_id
                     WHERE oi.order_id=?""", (o["id"],))
        for c in camps:
            hit, disc, gift = _match(c, o, items)
            if not hit:
                continue
            if q("SELECT 1 FROM promo_hits WHERE campaign_id=? AND order_id=?",
                 (c["id"], o["id"]), one=True):
                continue
            x("""INSERT INTO promo_hits(ts,campaign_id,order_id,order_amount,discount_amount)
                 VALUES(?,?,?,?,?)""", (t, c["id"], o["id"], o["amount"], disc))
            n_hits += 1
            if gift and gift[0]:
                gp = q("SELECT cost FROM products WHERE sku=?", (gift[0],), one=True)
                cost = round((gp["cost"] if gp else 0) * gift[1], 2)
                x("""INSERT INTO promo_gifts(ts,order_id,campaign_id,gift_sku,gift_qty,cost)
                     VALUES(?,?,?,?,?,?)""", (t, o["id"], c["id"], gift[0], gift[1], cost))
                n_gifts += 1
                log_event("promo", f"订单 {o['platform_no']} 命中满赠[{c['name']}]，"
                                   f"自动登记赠品 {gift[0]} ×{gift[1]}（成本 ¥{cost}）")
        x("INSERT OR IGNORE INTO promo_scans(order_id,ts) VALUES(?,?)", (o["id"], t))
    if n_hits:
        log_event("promo", f"促销引擎扫描：新命中 {n_hits} 笔（其中满赠 {n_gifts} 笔）")
    return n_hits, n_gifts


def expire_coupons():
    """过期券作废：有效期已过仍未使用的券置为 EXPIRED，避免继续流通。幂等。"""
    t = now()
    rows = q("""SELECT c.id, c.code, tp.name FROM promo_coupons c
                JOIN promo_coupon_tpls tp ON tp.id=c.tpl_id
                WHERE c.status='UNUSED' AND tp.valid_to IS NOT NULL AND tp.valid_to < ?""", (t,))
    for r in rows:
        x("UPDATE promo_coupons SET status='EXPIRED' WHERE id=? AND status='UNUSED'", (r["id"],))
    if rows:
        log_event("promo", f"过期券自动作废 {len(rows)} 张")
    return len(rows)


def _job_scan():
    scan_orders()


def _job_expire():
    expire_coupons()


JOBS = [("促销满赠扫描", 12, _job_scan), ("过期券作废", 60, _job_expire)]


# ---------------------------------------------------------------- 概览卡片

@bp.get("/overview")
def overview():
    t = now()
    lt = time.localtime(t)
    day0 = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
    camps = q("SELECT * FROM promo_campaigns")
    active = sum(1 for c in camps if _c_status(c, t) == "ACTIVE")
    today_hits = q("SELECT COUNT(DISTINCT order_id) n FROM promo_hits WHERE ts>=?",
                   (day0,), one=True)["n"]
    disc = q("SELECT COALESCE(SUM(discount_amount),0) v FROM promo_hits", one=True)["v"]
    coupon_cost = q("SELECT COALESCE(SUM(cost),0) v FROM promo_coupons WHERE status='USED'",
                    one=True)["v"]
    gift_cost = q("SELECT COALESCE(SUM(cost),0) v FROM promo_gifts", one=True)["v"]
    return jsonify(active=active, today_hits=today_hits,
                   total_discount=round(disc + coupon_cost, 2),
                   gift_cost=round(gift_cost, 2),
                   factor=calendar_factor())


# ---------------------------------------------------------------- 活动管理

def _validate_campaign(d):
    """校验并归一化活动入参。返回 (ok, msg, fields)。"""
    name = str(d.get("name") or "").strip()
    if not name:
        return False, "活动名称不能为空", None
    ptype = d.get("ptype")
    if ptype not in PTYPES:
        return False, f"未知活动类型：{ptype}", None
    start = _ts(d.get("start"))
    end = _ts(d.get("end"))
    if start is None or end is None:
        return False, "开始/结束时间格式错误（支持 YYYY-MM-DD HH:MM 或时间戳）", None
    if end <= start:
        return False, "结束时间必须晚于开始时间", None
    shop_id = d.get("shop_id") or None
    if shop_id:
        if not q("SELECT id FROM shops WHERE id=?", (shop_id,), one=True):
            return False, f"店铺不存在：{shop_id}", None
        shop_id = int(shop_id)
    sku = (str(d.get("sku") or "").strip() or None)
    if sku and not q("SELECT id FROM products WHERE sku=?", (sku,), one=True):
        return False, f"SKU 不存在：{sku}", None

    p = {}
    if ptype == "FULL_REDUCE":
        th, off = float(d.get("threshold") or 0), float(d.get("off") or 0)
        if th <= 0 or off <= 0:
            return False, "满减活动需要 threshold（满X元）与 off（减Y元）且均大于 0", None
        if off >= th:
            return False, "减免金额必须小于门槛金额", None
        p = {"threshold": th, "off": off}
    elif ptype == "FULL_GIFT":
        th = float(d.get("threshold") or 0)
        gsku = str(d.get("gift_sku") or "").strip()
        gqty = int(d.get("gift_qty") or 1)
        if th <= 0:
            return False, "满赠活动需要 threshold（满X元）且大于 0", None
        if not gsku or not q("SELECT id FROM products WHERE sku=?", (gsku,), one=True):
            return False, f"赠品 SKU 不存在：{gsku or '(空)'}", None
        if gqty < 1:
            return False, "赠品数量至少为 1", None
        p = {"threshold": th, "gift_sku": gsku, "gift_qty": gqty}
    elif ptype == "NTH_DISCOUNT":
        nth, pct = int(d.get("nth") or 0), float(d.get("pct") or 0)
        if not sku:
            return False, "第N件N折活动必须指定单品 SKU", None
        if nth < 2:
            return False, "N 必须 ≥ 2（如第 2 件半价）", None
        if not (0 < pct < 10):
            return False, "折扣数需在 0~10 之间（如 5 = 5折）", None
        p = {"nth": nth, "pct": pct}
    elif ptype == "DIRECT_CUT":
        cut = float(d.get("cut") or 0)
        if not sku:
            return False, "单品直降活动必须指定 SKU", None
        if cut <= 0:
            return False, "直降金额必须大于 0", None
        prod = q("SELECT price FROM products WHERE sku=?", (sku,), one=True)
        if prod and cut >= prod["price"]:
            return False, f"直降金额不能超过商品售价 ¥{prod['price']}", None
        p = {"cut": cut}

    return True, None, {"name": name, "ptype": ptype, "start_ts": start, "end_ts": end,
                        "shop_id": shop_id, "sku": sku, "params_json": json.dumps(p)}


@bp.get("/campaigns")
def campaigns_list():
    t = now()
    want = request.args.get("status") or ""
    rows = q("""SELECT c.*, s.name shop_name FROM promo_campaigns c
                LEFT JOIN shops s ON s.id=c.shop_id ORDER BY c.id DESC""")
    stats = {r["campaign_id"]: r for r in q(
        """SELECT campaign_id, COUNT(*) hits, COALESCE(SUM(discount_amount),0) disc
           FROM promo_hits GROUP BY campaign_id""")}
    gstats = {r["campaign_id"]: r for r in q(
        """SELECT campaign_id, COUNT(*) n, COALESCE(SUM(cost),0) cost
           FROM promo_gifts GROUP BY campaign_id""")}
    out = []
    for c in rows:
        st = _c_status(c, t)
        if want and st != want:
            continue
        s, g = stats.get(c["id"]), gstats.get(c["id"])
        out.append({
            "id": c["id"], "name": c["name"], "ptype": c["ptype"],
            "ptype_label": PTYPES.get(c["ptype"], c["ptype"]),
            "status": st, "enabled": c["enabled"],
            "shop_id": c["shop_id"], "shop_name": c["shop_name"] or "全店通用",
            "sku": c["sku"] or "", "sku_label": c["sku"] or "全品适用",
            "params": _params(c),
            "start_ts": c["start_ts"], "end_ts": c["end_ts"],
            "start_input": _fmt(c["start_ts"], "%Y-%m-%dT%H:%M"),
            "end_input": _fmt(c["end_ts"], "%Y-%m-%dT%H:%M"),
            "period": f"{_fmt(c['start_ts'])} ~ {_fmt(c['end_ts'])}",
            "hits": s["hits"] if s else 0,
            "discount": round(s["disc"], 2) if s else 0,
            "gift_n": g["n"] if g else 0,
            "gift_cost": round(g["cost"], 2) if g else 0,
        })
    return jsonify(rows=out,
                   shops=q("SELECT id, name FROM shops ORDER BY id"),
                   skus=q("SELECT sku, name, price, cost FROM products ORDER BY sku"))


@bp.post("/campaigns")
def campaign_create():
    ok, msg, f = _validate_campaign(request.get_json(force=True) or {})
    if not ok:
        return jsonify(ok=False, msg=msg)
    cid = x("""INSERT INTO promo_campaigns(name,ptype,start_ts,end_ts,shop_id,sku,params_json,enabled,created_at)
               VALUES(?,?,?,?,?,?,?,1,?)""",
            (f["name"], f["ptype"], f["start_ts"], f["end_ts"], f["shop_id"], f["sku"],
             f["params_json"], now()))
    log_event("promo", f"新建促销活动[{f['name']}]（{PTYPES[f['ptype']]}）")
    return jsonify(ok=True, id=cid)


@bp.post("/campaigns/<int:cid>")
def campaign_update(cid):
    c = q("SELECT * FROM promo_campaigns WHERE id=?", (cid,), one=True)
    if not c:
        return jsonify(ok=False, msg="活动不存在")
    ok, msg, f = _validate_campaign(request.get_json(force=True) or {})
    if not ok:
        return jsonify(ok=False, msg=msg)
    x("""UPDATE promo_campaigns SET name=?, ptype=?, start_ts=?, end_ts=?, shop_id=?, sku=?, params_json=?
         WHERE id=?""",
      (f["name"], f["ptype"], f["start_ts"], f["end_ts"], f["shop_id"], f["sku"],
       f["params_json"], cid))
    log_event("promo", f"编辑促销活动[{f['name']}]")
    return jsonify(ok=True, id=cid)


@bp.post("/campaigns/<int:cid>/toggle")
def campaign_toggle(cid):
    c = q("SELECT * FROM promo_campaigns WHERE id=?", (cid,), one=True)
    if not c:
        return jsonify(ok=False, msg="活动不存在")
    nv = 0 if c["enabled"] else 1
    x("UPDATE promo_campaigns SET enabled=? WHERE id=?", (nv, cid))
    log_event("promo", f"{'启用' if nv else '停用'}促销活动[{c['name']}]")
    return jsonify(ok=True, enabled=nv)


@bp.post("/campaigns/<int:cid>/del")
def campaign_delete(cid):
    """删除活动：仅允许删除从未产生命中数据的活动（保护效果统计口径）；
    已有命中的活动请用「停用」下线。"""
    c = q("SELECT * FROM promo_campaigns WHERE id=?", (cid,), one=True)
    if not c:
        return jsonify(ok=False, msg="活动不存在")
    if q("SELECT 1 FROM promo_hits WHERE campaign_id=? LIMIT 1", (cid,), one=True):
        return jsonify(ok=False, msg="该活动已产生命中数据，不能删除（请改用停用下线）")
    x("DELETE FROM promo_campaigns WHERE id=?", (cid,))
    log_event("promo", f"删除促销活动[{c['name']}]（无命中数据）")
    return jsonify(ok=True)


@bp.post("/scan")
def scan_now():
    n_hits, n_gifts = scan_orders()
    return jsonify(ok=True, hits=n_hits, gifts=n_gifts)


@bp.post("/simulate")
def simulate():
    """活动试算：给定订单金额/店铺/商品明细，返回当前会命中的活动与总优惠。
    供运营在活动上线前后自查规则是否符合预期，不落库。"""
    d = request.get_json(force=True) or {}
    t = now()
    items = []
    for it in (d.get("items") or []):
        p = q("SELECT sku, price, cost FROM products WHERE sku=?", (it.get("sku"),), one=True)
        if not p:
            return jsonify(ok=False, msg=f"SKU 不存在：{it.get('sku')}")
        items.append({"sku": p["sku"], "qty": int(it.get("qty") or 1),
                      "price": float(it.get("price") or p["price"]), "cost": p["cost"]})
    amount = float(d.get("amount") or 0)
    if amount <= 0:
        amount = round(sum(i["price"] * i["qty"] for i in items), 2)
    if amount <= 0:
        return jsonify(ok=False, msg="请提供订单金额或商品明细")
    shop_id = int(d.get("shop_id")) if d.get("shop_id") else 0
    order = {"amount": amount, "shop_id": shop_id, "audited_at": t, "created_at": t}
    matched, gifts, total_disc = [], [], 0.0
    for c in q("SELECT * FROM promo_campaigns WHERE enabled=1"):
        hit, disc, gift = _match(c, order, items)
        if not hit:
            continue
        entry = {"id": c["id"], "name": c["name"],
                 "ptype_label": PTYPES.get(c["ptype"], c["ptype"]), "discount": disc}
        if gift and gift[0]:
            gp = q("SELECT cost, name FROM products WHERE sku=?", (gift[0],), one=True)
            g = {"sku": gift[0], "qty": gift[1], "name": gp["name"] if gp else "",
                 "cost": round((gp["cost"] if gp else 0) * gift[1], 2)}
            gifts.append(g)
            entry["gift"] = g
        matched.append(entry)
        total_disc += disc
    return jsonify(ok=True, amount=amount, matched=matched, gifts=gifts,
                   total_discount=round(total_disc, 2),
                   final_amount=round(max(0, amount - total_disc), 2))


@bp.get("/hits")
def hits_list():
    """命中明细（效果分析下钻）：可按活动过滤，分页。"""
    cid = request.args.get("campaign_id", type=int)
    page = max(1, request.args.get("page", 1, type=int))
    size = 20
    where, args = "WHERE 1=1", []
    if cid:
        where += " AND h.campaign_id=?"
        args.append(cid)
    total = q(f"SELECT COUNT(*) n FROM promo_hits h {where}", tuple(args), one=True)["n"]
    rows = q(f"""SELECT h.*, c.name camp_name, o.platform_no, o.status order_status,
                        s.name shop_name
                 FROM promo_hits h
                 LEFT JOIN promo_campaigns c ON c.id=h.campaign_id
                 LEFT JOIN orders o ON o.id=h.order_id
                 LEFT JOIN shops s ON s.id=o.shop_id
                 {where} ORDER BY h.id DESC LIMIT ? OFFSET ?""",
             tuple(args + [size, (page - 1) * size]))
    for r in rows:
        r["time"] = _fmt(r["ts"])
    return jsonify(rows=rows, total=total, page=page, size=size)


# ---------------------------------------------------------------- 满赠明细

@bp.get("/gifts")
def gifts_list():
    rows = q("""SELECT g.*, c.name camp_name, o.platform_no, p.name gift_name
                FROM promo_gifts g
                LEFT JOIN promo_campaigns c ON c.id=g.campaign_id
                LEFT JOIN orders o ON o.id=g.order_id
                LEFT JOIN products p ON p.sku=g.gift_sku
                ORDER BY g.id DESC LIMIT 60""")
    for r in rows:
        r["time"] = _fmt(r["ts"])
    return jsonify(rows=rows)


def _deduct_gift(g):
    """执行单条赠品出库：从优先仓扣减库存并写库存流水，打扣减标记（幂等）。
    返回 (ok, msg)。"""
    if g["stock_deducted"]:
        return True, "该赠品已扣减过库存，无需重复操作"
    p = q("SELECT * FROM products WHERE sku=?", (g["gift_sku"],), one=True)
    if not p:
        return False, f"赠品商品不存在：{g['gift_sku']}"
    st = q("""SELECT s.*, w.name wh_name FROM stocks s JOIN warehouses w ON w.id=s.warehouse_id
              WHERE s.product_id=? AND s.qty - s.locked >= ? ORDER BY w.priority LIMIT 1""",
           (p["id"], g["gift_qty"]), one=True)
    if not st:
        return False, "全部仓库可用库存不足，无法出库赠品"
    x("UPDATE stocks SET qty=qty-? WHERE product_id=? AND warehouse_id=?",
      (g["gift_qty"], p["id"], st["warehouse_id"]))
    x("INSERT INTO stock_logs(ts,product_id,warehouse_id,delta,type,ref) VALUES(?,?,?,?,?,?)",
      (now(), p["id"], st["warehouse_id"], -g["gift_qty"], "PROMO", f"GIFT-{g['id']}"))
    x("UPDATE promo_gifts SET stock_deducted=1 WHERE id=?", (g["id"],))
    log_event("promo", f"赠品 {g['gift_sku']} ×{g['gift_qty']} 已从 {st['wh_name']} 出库（GIFT-{g['id']}）")
    return True, st["wh_name"]


@bp.post("/gifts/<int:gid>/deduct")
def gift_deduct(gid):
    g = q("SELECT * FROM promo_gifts WHERE id=?", (gid,), one=True)
    if not g:
        return jsonify(ok=False, msg="赠品记录不存在")
    ok, msg = _deduct_gift(g)
    return jsonify(ok=ok, msg=msg)


@bp.post("/gifts/deduct_all")
def gift_deduct_all():
    """批量出库：处理所有未扣减库存的赠品记录，返回成功/失败计数。"""
    n_ok = n_fail = 0
    fails = []
    for g in q("SELECT * FROM promo_gifts WHERE stock_deducted=0 ORDER BY id"):
        ok, msg = _deduct_gift(g)
        if ok:
            n_ok += 1
        else:
            n_fail += 1
            fails.append({"id": g["id"], "gift_sku": g["gift_sku"], "msg": msg})
    if n_ok:
        log_event("promo", f"赠品批量出库完成：成功 {n_ok} 笔，失败 {n_fail} 笔")
    return jsonify(ok=True, done=n_ok, failed=n_fail, fails=fails[:10])


# ---------------------------------------------------------------- 优惠券

def _gen_code(tpl_id):
    alphabet = string.ascii_uppercase.replace("O", "").replace("I", "") + "23456789"
    for _ in range(20):
        code = f"PM{tpl_id:02d}" + "".join(random.choices(alphabet, k=8))
        if not q("SELECT 1 FROM promo_coupons WHERE code=?", (code,), one=True):
            return code
    raise RuntimeError("券码生成冲突")


@bp.get("/coupons")
def coupons_index():
    t = now()
    tpls = q("SELECT * FROM promo_coupon_tpls ORDER BY id DESC")
    for tp in tpls:
        tp["ctype_label"] = CTYPES.get(tp["ctype"], tp["ctype"])
        tp["period"] = f"{_fmt(tp['valid_from'])} ~ {_fmt(tp['valid_to'])}"
        tp["expired"] = 1 if t > (tp["valid_to"] or 0) else 0
        tp["remain"] = max(0, (tp["total"] or 0) - (tp["issued"] or 0))
        tp["value_label"] = (f"¥{tp['value']}" if tp["ctype"] == "CASH" else f"{tp['value']}折")
    cost_by_shop = q("""SELECT COALESCE(s.name,'未指定店铺') shop, COUNT(*) n,
                               ROUND(COALESCE(SUM(c.cost),0),2) cost
                        FROM promo_coupons c LEFT JOIN shops s ON s.id=c.shop_id
                        WHERE c.status='USED' GROUP BY c.shop_id ORDER BY cost DESC""")
    return jsonify(tpls=tpls, cost_by_shop=cost_by_shop,
                   shops=q("SELECT id, name FROM shops ORDER BY id"))


@bp.get("/coupons/list")
def coupons_list():
    tpl_id = request.args.get("tpl_id", type=int)
    kw = (request.args.get("code") or "").strip().upper()
    sql = """SELECT c.*, t.name tpl_name FROM promo_coupons c
             JOIN promo_coupon_tpls t ON t.id=c.tpl_id WHERE 1=1"""
    args = []
    if tpl_id:
        sql += " AND c.tpl_id=?"
        args.append(tpl_id)
    if kw:
        sql += " AND c.code LIKE ?"
        args.append(f"%{kw}%")
    sql += " ORDER BY c.id DESC LIMIT 40"
    rows = q(sql, tuple(args))
    for r in rows:
        r["issued_time"] = _fmt(r["issued_at"])
        r["used_time"] = _fmt(r["used_at"])
    return jsonify(rows=rows)


@bp.post("/coupons/tpl")
def coupon_tpl_create():
    d = request.get_json(force=True) or {}
    name = str(d.get("name") or "").strip()
    ctype = d.get("ctype")
    if not name:
        return jsonify(ok=False, msg="券名称不能为空")
    if ctype not in CTYPES:
        return jsonify(ok=False, msg=f"未知券类型：{ctype}")
    value = float(d.get("value") or 0)
    if ctype == "CASH" and value <= 0:
        return jsonify(ok=False, msg="满减券面额必须大于 0")
    if ctype == "DISCOUNT" and not (0 < value < 10):
        return jsonify(ok=False, msg="折扣数需在 0~10 之间（如 8.8 = 8.8折）")
    threshold = float(d.get("threshold") or 0)
    if ctype == "CASH" and threshold and value >= threshold:
        return jsonify(ok=False, msg="面额必须小于使用门槛")
    vf = _ts(d.get("valid_from"), now())
    vt = _ts(d.get("valid_to"))
    if vt is None or vt <= vf:
        return jsonify(ok=False, msg="有效期结束时间必须晚于开始时间")
    total = int(d.get("total") or 0)
    if total < 1:
        return jsonify(ok=False, msg="发放量必须 ≥ 1")
    tid = x("""INSERT INTO promo_coupon_tpls(name,ctype,threshold,value,valid_from,valid_to,total,created_at)
               VALUES(?,?,?,?,?,?,?,?)""", (name, ctype, threshold, value, vf, vt, total, now()))
    log_event("promo", f"新建券模板[{name}]（{CTYPES[ctype]}，发放量 {total}）")
    return jsonify(ok=True, id=tid)


@bp.post("/coupons/tpl/<int:tid>/issue")
def coupon_issue(tid):
    tpl = q("SELECT * FROM promo_coupon_tpls WHERE id=?", (tid,), one=True)
    if not tpl:
        return jsonify(ok=False, msg="券模板不存在")
    want = int((request.get_json(silent=True) or {}).get("count") or 0)
    if want < 1:
        return jsonify(ok=False, msg="发券数量必须 ≥ 1")
    remain = (tpl["total"] or 0) - (tpl["issued"] or 0)
    if remain <= 0:
        return jsonify(ok=False, msg=f"发放量已达上限（{tpl['total']} 张）")
    gen = min(want, remain)
    t = now()
    codes = []
    for _ in range(gen):
        code = _gen_code(tid)
        x("INSERT INTO promo_coupons(tpl_id,code,status,issued_at) VALUES(?,?,'UNUSED',?)",
          (tid, code, t))
        codes.append(code)
    x("UPDATE promo_coupon_tpls SET issued=issued+? WHERE id=?", (gen, tid))
    capped = gen < want
    log_event("promo", f"券模板[{tpl['name']}]批量发券 {gen} 张" + ("（已触达发放量上限）" if capped else ""))
    return jsonify(ok=True, generated=gen, capped=capped, codes=codes,
                   msg=f"实际生成 {gen} 张" + (f"（申请 {want} 张，受发放量上限截断）" if capped else ""))


@bp.post("/coupons/redeem")
def coupon_redeem():
    """核销：按券码验证 存在→未使用→有效期→门槛，通过后置为已用并记录成本归属店铺。"""
    d = request.get_json(force=True) or {}
    code = str(d.get("code") or "").strip().upper()
    if not code:
        return jsonify(ok=False, msg="请输入券码")
    cp = q("SELECT * FROM promo_coupons WHERE code=?", (code,), one=True)
    if not cp:
        return jsonify(ok=False, msg="券码不存在")
    tpl = q("SELECT * FROM promo_coupon_tpls WHERE id=?", (cp["tpl_id"],), one=True)
    if cp["status"] == "USED":
        return jsonify(ok=False, msg=f"该券已于 {_fmt(cp['used_at'])} 使用，不可重复核销")
    if cp["status"] == "EXPIRED":
        return jsonify(ok=False, msg="该券已过期作废，无法核销")
    t = now()
    if tpl["valid_from"] and t < tpl["valid_from"]:
        return jsonify(ok=False, msg=f"券尚未生效（{_fmt(tpl['valid_from'])} 起可用）")
    if tpl["valid_to"] and t > tpl["valid_to"]:
        return jsonify(ok=False, msg=f"券已过期（有效期至 {_fmt(tpl['valid_to'])}）")
    amt = float(d.get("order_amount") or 0)
    if tpl["threshold"] and amt < tpl["threshold"]:
        return jsonify(ok=False, msg=f"未满足使用门槛：需满 ¥{tpl['threshold']}，当前 ¥{amt}")
    shop_id = d.get("shop_id") or None
    if tpl["ctype"] == "CASH":
        cost = round(float(tpl["value"]), 2)
    else:
        cost = round(amt * (1 - float(tpl["value"]) / 10.0), 2)
    x("""UPDATE promo_coupons SET status='USED', used_at=?, shop_id=?, order_amount=?, cost=?
         WHERE id=? AND status='UNUSED'""", (t, shop_id, amt, cost, cp["id"]))
    x("UPDATE promo_coupon_tpls SET used=used+1 WHERE id=?", (tpl["id"],))
    log_event("promo", f"券码 {code} 核销成功（{tpl['name']}，成本 ¥{cost}）")
    return jsonify(ok=True, cost=cost, tpl_name=tpl["name"],
                   msg=f"核销成功：{tpl['name']}，本单优惠成本 ¥{cost}")


@bp.get("/coupons/export")
def coupon_export():
    """导出券码 CSV（投放到短信/私域渠道用）。可按模板过滤，默认仅导出未使用的券。"""
    tpl_id = request.args.get("tpl_id", type=int)
    include_all = request.args.get("all") == "1"
    sql = """SELECT c.code, t.name tpl, c.status, c.issued_at FROM promo_coupons c
             JOIN promo_coupon_tpls t ON t.id=c.tpl_id WHERE 1=1"""
    args = []
    if tpl_id:
        sql += " AND c.tpl_id=?"
        args.append(tpl_id)
    if not include_all:
        sql += " AND c.status='UNUSED'"
    rows = q(sql + " ORDER BY c.id", tuple(args))
    lines = ["code,template,status,issued_at"]
    for r in rows:
        lines.append(f"{r['code']},{r['tpl']},{r['status']},{_fmt(r['issued_at'], '%Y-%m-%d %H:%M')}")
    body = "\n".join(lines) + "\n"
    return body, 200, {"Content-Type": "text/csv; charset=utf-8",
                       "Content-Disposition": "attachment; filename=promo_coupons.csv"}


# ---------------------------------------------------------------- 效果分析

@bp.get("/effect")
def effect():
    rows = q("""SELECT c.id, c.name, c.ptype, c.start_ts, c.end_ts, c.enabled,
                       COUNT(h.id) hits,
                       ROUND(COALESCE(SUM(h.order_amount),0),2) gmv,
                       ROUND(COALESCE(SUM(h.discount_amount),0),2) discount
                FROM promo_campaigns c LEFT JOIN promo_hits h ON h.campaign_id=c.id
                GROUP BY c.id ORDER BY gmv DESC""")
    gstats = {r["campaign_id"]: r for r in q(
        """SELECT campaign_id, COALESCE(SUM(cost),0) cost, COUNT(*) n
           FROM promo_gifts GROUP BY campaign_id""")}
    t = now()
    out = []
    for r in rows:
        g = gstats.get(r["id"])
        gift_cost = round(g["cost"], 2) if g else 0.0
        total_cost = round(r["discount"] + gift_cost, 2)
        roi = round(r["gmv"] / total_cost, 2) if total_cost > 0 else None
        out.append({
            "id": r["id"], "name": r["name"],
            "ptype_label": PTYPES.get(r["ptype"], r["ptype"]),
            "status": _c_status(r, t),
            "period": f"{_fmt(r['start_ts'])} ~ {_fmt(r['end_ts'])}",
            "hits": r["hits"], "gmv": r["gmv"], "discount": r["discount"],
            "gift_n": g["n"] if g else 0, "gift_cost": gift_cost,
            "total_cost": total_cost, "roi": roi,
        })
    total = {
        "hits": sum(r["hits"] for r in out),
        "gmv": round(sum(r["gmv"] for r in out), 2),
        "cost": round(sum(r["total_cost"] for r in out), 2),
    }
    return jsonify(rows=out, total=total, daily=_effect_daily(), by_shop=_effect_by_shop())


def _effect_daily(days=14):
    """近 N 天每日命中/优惠/GMV 序列（补零对齐，供前端画趋势）"""
    t = now()
    start = t - (days - 1) * 86400
    agg = {r["d"]: r for r in q(
        """SELECT date(ts,'unixepoch','localtime') d, COUNT(*) n,
                  ROUND(COALESCE(SUM(discount_amount),0),2) disc,
                  ROUND(COALESCE(SUM(order_amount),0),2) gmv
           FROM promo_hits WHERE ts>=? GROUP BY d""", (start,))}
    labels, hits, disc, gmv = [], [], [], []
    for i in range(days):
        day = time.localtime(start + i * 86400)
        key = time.strftime("%Y-%m-%d", day)
        r = agg.get(key)
        labels.append(time.strftime("%m-%d", day))
        hits.append(r["n"] if r else 0)
        disc.append(r["disc"] if r else 0)
        gmv.append(r["gmv"] if r else 0)
    return {"labels": labels, "hits": hits, "discount": disc, "gmv": gmv}


def _effect_by_shop():
    """促销带动效果按店铺拆解（券成本按核销店铺归集）"""
    rows = q("""SELECT COALESCE(s.name,'未知店铺') shop, COUNT(*) hits,
                       ROUND(COALESCE(SUM(h.order_amount),0),2) gmv,
                       ROUND(COALESCE(SUM(h.discount_amount),0),2) discount
                FROM promo_hits h
                LEFT JOIN orders o ON o.id=h.order_id
                LEFT JOIN shops s ON s.id=o.shop_id
                GROUP BY o.shop_id ORDER BY gmv DESC""")
    coupon = {r["shop"]: r["cost"] for r in q(
        """SELECT COALESCE(s.name,'未指定店铺') shop, ROUND(COALESCE(SUM(c.cost),0),2) cost
           FROM promo_coupons c LEFT JOIN shops s ON s.id=c.shop_id
           WHERE c.status='USED' GROUP BY c.shop_id""")}
    for r in rows:
        r["coupon_cost"] = coupon.pop(r["shop"], 0)
    for shop, cost in coupon.items():   # 只有券核销、没有活动命中的店铺也要展示
        rows.append({"shop": shop, "hits": 0, "gmv": 0, "discount": 0, "coupon_cost": cost})
    return rows


# ---------------------------------------------------------------- 大促日历

def _md_in_range(md, a, b):
    """MM-DD 是否落在区间内（支持跨年区间，如 12-28 ~ 01-03）"""
    return (a <= md <= b) if a <= b else (md >= a or md <= b)


def _days_until(d, md):
    """今天 d 距离下一个 MM-DD 的天数（0 = 就是今天）"""
    try:
        m, dd = int(md[:2]), int(md[3:])
        target = datetime.date(d.year, m, dd)
    except ValueError:
        return -1
    if target < d:
        try:
            target = datetime.date(d.year + 1, m, dd)
        except ValueError:
            return -1
    return (target - d).days


def _valid_md(s):
    try:
        m, dd = int(s[:2]), int(s[3:])
        return len(s) == 5 and s[2] == "-" and 1 <= m <= 12 and 1 <= dd <= 31
    except (ValueError, IndexError):
        return False


def calendar_factor(date_str=None):
    """当前（或指定）日期的大促系数：大促中取事件系数、预热期(前7天)取 1+(f-1)*0.5、平时 1.0。
    多事件重叠时取最大值。供 AI 补货放大需求预测。"""
    try:
        d = datetime.date.fromisoformat(date_str) if date_str else datetime.date.today()
    except ValueError:
        d = datetime.date.today()
    md = d.strftime("%m-%d")
    res = {"date": d.isoformat(), "factor": 1.0, "phase": "平时", "event": None}
    for ev in q("SELECT * FROM promo_calendar"):
        f = float(ev["factor"] or 1.0)
        if _md_in_range(md, ev["date_start"], ev["date_end"]):
            if f > res["factor"]:
                res.update(factor=f, phase="大促中", event=ev["name"])
        else:
            delta = _days_until(d, ev["date_start"])
            if 0 < delta <= PRE_DAYS:
                pf = round(1 + (f - 1) * 0.5, 2)
                if pf > res["factor"]:
                    res.update(factor=pf, phase="大促预热", event=ev["name"])
    return res


@bp.get("/calendar")
def calendar_list():
    rows = q("SELECT * FROM promo_calendar ORDER BY date_start")
    return jsonify(rows=rows, today=calendar_factor())


@bp.get("/calendar/factor")
def calendar_factor_api():
    return jsonify(**calendar_factor(request.args.get("date")))


@bp.get("/calendar/upcoming")
def calendar_upcoming():
    """未来 N 天内的大促预告（含进行中），给运营备货/AI 补货提前量参考。"""
    try:
        d = datetime.date.fromisoformat(request.args.get("date") or "")
    except ValueError:
        d = datetime.date.today()
    days = min(365, max(1, request.args.get("days", 90, type=int)))
    md = d.strftime("%m-%d")
    out = []
    for ev in q("SELECT * FROM promo_calendar"):
        if _md_in_range(md, ev["date_start"], ev["date_end"]):
            out.append({"id": ev["id"], "name": ev["name"], "factor": ev["factor"],
                        "date_start": ev["date_start"], "date_end": ev["date_end"],
                        "days_to": 0, "phase": "进行中"})
            continue
        delta = _days_until(d, ev["date_start"])
        if 0 < delta <= days:
            out.append({"id": ev["id"], "name": ev["name"], "factor": ev["factor"],
                        "date_start": ev["date_start"], "date_end": ev["date_end"],
                        "days_to": delta,
                        "phase": "预热期" if delta <= PRE_DAYS else "待开始"})
    out.sort(key=lambda r: r["days_to"])
    return jsonify(rows=out, date=d.isoformat(), window_days=days)


@bp.post("/calendar")
def calendar_add():
    d = request.get_json(force=True) or {}
    name = str(d.get("name") or "").strip()
    ds, de = str(d.get("date_start") or "").strip(), str(d.get("date_end") or "").strip()
    if not name:
        return jsonify(ok=False, msg="事件名称不能为空")
    if not (_valid_md(ds) and _valid_md(de)):
        return jsonify(ok=False, msg="日期格式需为 MM-DD（如 06-18）")
    try:
        factor = float(d.get("factor") or 1.5)
    except (TypeError, ValueError):
        return jsonify(ok=False, msg="系数格式错误")
    if not (1.0 <= factor <= 10):
        return jsonify(ok=False, msg="大促系数需在 1.0 ~ 10 之间")
    eid = x("INSERT INTO promo_calendar(name,date_start,date_end,factor,preset,note) VALUES(?,?,?,?,0,?)",
            (name, ds, de, factor, str(d.get("note") or "")))
    log_event("promo", f"营销日历新增事件[{name}]（{ds}~{de}，系数 {factor}）")
    return jsonify(ok=True, id=eid)


@bp.post("/calendar/<int:eid>/del")
def calendar_del(eid):
    ev = q("SELECT * FROM promo_calendar WHERE id=?", (eid,), one=True)
    if not ev:
        return jsonify(ok=False, msg="事件不存在")
    if ev["preset"]:
        return jsonify(ok=False, msg="预置大促节点不可删除（可新增自定义事件覆盖系数）")
    x("DELETE FROM promo_calendar WHERE id=?", (eid,))
    log_event("promo", f"营销日历删除事件[{ev['name']}]")
    return jsonify(ok=True)


# ---------------------------------------------------------------- 演示数据

def seed_demo():
    if q("SELECT 1 FROM promo_campaigns LIMIT 1", one=True):
        return
    t = now()
    day = 86400.0
    shops = {s["code"]: s["id"] for s in q("SELECT id, code FROM shops")}
    tb = shops.get("TB01")

    camps = [
        # name, ptype, start, end, shop_id, sku, params, enabled
        ("全店满199减30", "FULL_REDUCE", t - day, t + 30 * day, None, None,
         {"threshold": 199, "off": 30}, 1),
        ("满299赠陶瓷马克杯", "FULL_GIFT", t - day, t + 30 * day, None, None,
         {"threshold": 299, "gift_sku": "SKU-H101", "gift_qty": 1}, 1),
        ("蓝牙耳机 Pro 直降20", "DIRECT_CUT", t - day, t + 15 * day, tb, "SKU-D201",
         {"cut": 20}, 1),
        ("补水面膜第2件半价", "NTH_DISCOUNT", t - day, t + 15 * day, None, "SKU-B301",
         {"nth": 2, "pct": 5}, 1),
        ("双11预售满500减88", "FULL_REDUCE", t + 60 * day, t + 75 * day, None, None,
         {"threshold": 500, "off": 88}, 1),
        ("618返场满100减10", "FULL_REDUCE", t - 40 * day, t - 20 * day, None, None,
         {"threshold": 100, "off": 10}, 1),
        ("内部压测活动(勿启用)", "FULL_REDUCE", t - day, t + 5 * day, None, None,
         {"threshold": 99, "off": 5}, 0),
    ]
    for name, ptype, s, e, sid, sku, p, en in camps:
        x("""INSERT INTO promo_campaigns(name,ptype,start_ts,end_ts,shop_id,sku,params_json,enabled,created_at)
             VALUES(?,?,?,?,?,?,?,?,?)""",
          (name, ptype, s, e, sid, sku, json.dumps(p), en, t))

    # 券模板 + 批量券码 + 部分已核销（体现店铺成本分摊）
    t1 = x("""INSERT INTO promo_coupon_tpls(name,ctype,threshold,value,valid_from,valid_to,total,created_at)
              VALUES('新客满100减10券','CASH',100,10,?,?,500,?)""", (t - day, t + 30 * day, t))
    t2 = x("""INSERT INTO promo_coupon_tpls(name,ctype,threshold,value,valid_from,valid_to,total,created_at)
              VALUES('会员日全场8.8折券','DISCOUNT',0,8.8,?,?,200,?)""", (t - day, t + 15 * day, t))
    shop_ids = list(shops.values())
    for tid, n_issue, n_used in ((t1, 30, 6), (t2, 10, 2)):
        tpl = q("SELECT * FROM promo_coupon_tpls WHERE id=?", (tid,), one=True)
        for i in range(n_issue):
            code = _gen_code(tid)
            cid = x("INSERT INTO promo_coupons(tpl_id,code,status,issued_at) VALUES(?,?,'UNUSED',?)",
                    (tid, code, t - 3600))
            if i < n_used:
                amt = round(random.uniform(120, 320), 2)
                cost = tpl["value"] if tpl["ctype"] == "CASH" else round(amt * (1 - tpl["value"] / 10), 2)
                x("""UPDATE promo_coupons SET status='USED', used_at=?, shop_id=?, order_amount=?, cost=?
                     WHERE id=?""",
                  (t - random.uniform(60, 3000), random.choice(shop_ids), amt, round(cost, 2), cid))
        x("UPDATE promo_coupon_tpls SET issued=?, used=? WHERE id=?", (n_issue, n_used, tid))

    # 营销日历：常规大促预置 + 自定义示例
    presets = [
        ("年货节", "01-10", "01-25", 2.0), ("38焕新周", "03-01", "03-08", 1.8),
        ("618大促", "06-01", "06-18", 2.5), ("818暑期大促", "08-10", "08-18", 1.8),
        ("99划算节", "09-01", "09-09", 1.8), ("双11", "10-20", "11-11", 3.0),
        ("双12", "12-01", "12-12", 2.2), ("双旦礼遇季", "12-20", "12-31", 1.6),
    ]
    for name, ds, de, f in presets:
        x("INSERT INTO promo_calendar(name,date_start,date_end,factor,preset) VALUES(?,?,?,?,1)",
          (name, ds, de, f))
    x("""INSERT INTO promo_calendar(name,date_start,date_end,factor,preset,note)
         VALUES('夏季清仓周','07-20','07-30',1.5,0,'自定义示例：清库存专场')""")

    log_event("promo", "促销引擎演示数据初始化：7 个活动 / 2 类券 / 9 个大促节点")
