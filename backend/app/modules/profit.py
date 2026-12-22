"""利润真相引擎（支柱二）：把 8 项真实成本归集到单订单/单 SKU，算出「哪个货真在亏钱」。

与 fx 模块的分工：fx 是**事前试算**（上架前预估），本模块是**事后真相**（真实账单归集）。
复用 fx 的汇率表（get_rate）与市场费率表（反推定价用）。

独立可交付（获客楔子）：不接任何订单流也能工作——只上传
  结算账单 + 采购单 + 头程运费单（+可选：广告/退货/仓储），
即可输出三层结论：单订单利润 → 单 SKU 利润趋势 → 全店损益。
每个数字都能点开看构成（profit_items.basis 记录每一笔的计算依据）。

成本项（§6.2 八项，一项不漏）：
  purchase 采购 | freight 头程(抛比分摊) | commission 平台佣金 | payment 支付/提现费
  ad 广告分摊 | return_loss 退货损失 | storage 仓储分摊 | 汇率(所有外币按结算日时点价折算并记录)
"""
import csv
import io
import time

from flask import Blueprint, Response, jsonify, request

from ..db import q, x, now, get_setting, set_setting, log_event

MODULE = {"key": "profit", "label": "利润真相", "icon": "💰", "order": 6}

SCHEMA = """
CREATE TABLE IF NOT EXISTS profit_bills(
  id INTEGER PRIMARY KEY, shop TEXT DEFAULT '默认店', platform_no TEXT, sku TEXT,
  qty INTEGER DEFAULT 1, currency TEXT DEFAULT 'CNY', gross REAL DEFAULT 0,
  commission REAL DEFAULT 0, fee REAL DEFAULT 0, settled_day TEXT, src TEXT DEFAULT 'csv',
  created_at REAL, UNIQUE(platform_no, sku));
CREATE INDEX IF NOT EXISTS idx_profit_bills_sku ON profit_bills(sku, settled_day);
CREATE TABLE IF NOT EXISTS profit_purchases(
  id INTEGER PRIMARY KEY, sku TEXT, qty INTEGER, unit_cost REAL, bought_day TEXT,
  note TEXT DEFAULT '', created_at REAL);
CREATE INDEX IF NOT EXISTS idx_profit_pur_sku ON profit_purchases(sku);
CREATE TABLE IF NOT EXISTS profit_freight(
  id INTEGER PRIMARY KEY, batch_no TEXT, sku TEXT, qty INTEGER, weight_g INTEGER DEFAULT 0,
  vol_cm3 REAL DEFAULT 0, chargeable_g INTEGER DEFAULT 0, line_fee REAL DEFAULT 0,
  batch_fee REAL DEFAULT 0, day TEXT, created_at REAL);
CREATE INDEX IF NOT EXISTS idx_profit_frt_sku ON profit_freight(sku);
CREATE TABLE IF NOT EXISTS profit_ad(
  id INTEGER PRIMARY KEY, shop TEXT DEFAULT '默认店', day TEXT, amount_cny REAL,
  created_at REAL, UNIQUE(shop, day));
CREATE TABLE IF NOT EXISTS profit_returns(
  id INTEGER PRIMARY KEY, platform_no TEXT DEFAULT '', sku TEXT, qty INTEGER DEFAULT 1,
  refund REAL DEFAULT 0, currency TEXT DEFAULT 'CNY', return_freight REAL DEFAULT 0,
  damage_loss REAL DEFAULT 0, day TEXT, created_at REAL);
CREATE INDEX IF NOT EXISTS idx_profit_ret_sku ON profit_returns(sku);
CREATE TABLE IF NOT EXISTS profit_storage(
  id INTEGER PRIMARY KEY, shop TEXT DEFAULT '默认店', day_from TEXT, day_to TEXT,
  amount_cny REAL, created_at REAL);
CREATE TABLE IF NOT EXISTS profit_items(
  id INTEGER PRIMARY KEY, bill_id INTEGER, cost_type TEXT, amount_cny REAL,
  basis TEXT DEFAULT '', created_at REAL);
CREATE INDEX IF NOT EXISTS idx_profit_items_bill ON profit_items(bill_id);
"""

bp = Blueprint("m_profit", __name__, url_prefix="/api/profit")

COST_LABELS = {
    "revenue": "结算回款", "purchase": "1688 采购成本", "freight": "头程/到岸成本分摊",
    "commission": "平台佣金", "payment": "支付/提现手续费", "ad": "广告费分摊",
    "return_loss": "退货损失", "storage": "仓储费分摊",
}
COST_ORDER = ["purchase", "freight", "commission", "payment", "ad", "return_loss", "storage"]


def _day_ts(day):
    """'2026-07-20' → 当日 23:59 的时间戳（结算日时点汇率取当天收盘口径）。"""
    try:
        return time.mktime(time.strptime(day, "%Y-%m-%d")) + 86399
    except (TypeError, ValueError):
        return now()


def _rate(currency, day):
    """结算日时点汇率（复用 fx 模块行情表）。返回 (rate, basis)。"""
    if not currency or currency.upper() == "CNY":
        return 1.0, ""
    from .fx import get_rate
    r = get_rate(currency.upper(), _day_ts(day))
    if r is None:
        return None, f"⚠ {currency} 无汇率行情（先在跨境金融页维护 {currency}/CNY）"
    return r, f"{currency}/CNY={r}（{day} 时点价）"


def _cfg():
    d = {"payment_pct": 0.0, "vol_ratio": 8000, "return_window_days": 30}
    saved = get_setting("profit.config", {}) or {}
    d.update({k: saved[k] for k in d if k in saved})
    return d


# ================================================================ 数据导入
IMPORT_SPECS = {
    # kind: (必填列, 可选列)；列名全部用简单英文，模板端点可下载
    "bills": (["platform_no", "sku", "qty", "gross"],
              ["shop", "currency", "commission", "fee", "settled_day"]),
    "purchases": (["sku", "qty", "unit_cost"], ["bought_day", "note"]),
    "freight": (["batch_no", "sku", "qty", "batch_fee"], ["weight_g", "l", "w", "h", "day"]),
    "ad": (["day", "amount_cny"], ["shop"]),
    "returns": (["sku", "refund"], ["platform_no", "qty", "currency", "return_freight",
                                    "damage_loss", "day"]),
    "storage": (["day_from", "day_to", "amount_cny"], ["shop"]),
}


def _today():
    return time.strftime("%Y-%m-%d")


def _import_rows(kind, reader):
    """逐行入库，返回 results 列表。所有插入幂等策略：bills 靠 UNIQUE 去重，其余允许追加。"""
    results, ok_n = [], 0
    cfg = _cfg()
    batches = {}  # freight: batch_no -> [row_id...]
    for i, row in enumerate(reader, 2):
        res = {"line": i, "ok": False}
        try:
            if kind == "bills":
                pno, sku = (row.get("platform_no") or "").strip(), (row.get("sku") or "").strip()
                if not pno or not sku:
                    res["msg"] = "platform_no/sku 必填"
                    results.append(res)
                    continue
                dup = bool(q("SELECT 1 FROM profit_bills WHERE platform_no=? AND sku=?",
                             (pno, sku), one=True))
                if not dup:
                    x("""INSERT INTO profit_bills
                         (shop,platform_no,sku,qty,currency,gross,commission,fee,settled_day,src,created_at)
                         VALUES(?,?,?,?,?,?,?,?,?,'csv',?)""",
                      ((row.get("shop") or "默认店").strip(), pno, sku,
                       int(float(row.get("qty") or 1)), (row.get("currency") or "CNY").strip().upper(),
                       round(float(row.get("gross") or 0), 2),
                       round(float(row.get("commission") or 0), 2),
                       round(float(row.get("fee") or 0), 2),
                       (row.get("settled_day") or _today()).strip(), now()))
                res.update(ok=True, msg="已存在，跳过（幂等）" if dup else "入库")
            elif kind == "purchases":
                x("INSERT INTO profit_purchases(sku,qty,unit_cost,bought_day,note,created_at) "
                  "VALUES(?,?,?,?,?,?)",
                  ((row.get("sku") or "").strip(), int(float(row.get("qty") or 0)),
                   round(float(row.get("unit_cost") or 0), 4),
                   (row.get("bought_day") or _today()).strip(), (row.get("note") or "").strip(), now()))
                res.update(ok=True, msg="入库")
            elif kind == "freight":
                w_g = int(float(row.get("weight_g") or 0))
                vol = 0.0
                if row.get("l") and row.get("w") and row.get("h"):
                    vol = float(row["l"]) * float(row["w"]) * float(row["h"])
                rid = x("""INSERT INTO profit_freight(batch_no,sku,qty,weight_g,vol_cm3,batch_fee,day,created_at)
                           VALUES(?,?,?,?,?,?,?,?)""",
                        ((row.get("batch_no") or "").strip(), (row.get("sku") or "").strip(),
                         int(float(row.get("qty") or 0)), w_g, vol,
                         round(float(row.get("batch_fee") or 0), 2),
                         (row.get("day") or _today()).strip(), now()))
                batches.setdefault((row.get("batch_no") or "").strip(), []).append(rid)
                res.update(ok=True, msg="入库")
            elif kind == "ad":
                x("INSERT INTO profit_ad(shop,day,amount_cny,created_at) VALUES(?,?,?,?) "
                  "ON CONFLICT(shop,day) DO UPDATE SET amount_cny=excluded.amount_cny",
                  ((row.get("shop") or "默认店").strip(), (row.get("day") or "").strip(),
                   round(float(row.get("amount_cny") or 0), 2), now()))
                res.update(ok=True, msg="入库（同店同日覆盖）")
            elif kind == "returns":
                x("""INSERT INTO profit_returns(platform_no,sku,qty,refund,currency,return_freight,
                     damage_loss,day,created_at) VALUES(?,?,?,?,?,?,?,?,?)""",
                  ((row.get("platform_no") or "").strip(), (row.get("sku") or "").strip(),
                   int(float(row.get("qty") or 1)), round(float(row.get("refund") or 0), 2),
                   (row.get("currency") or "CNY").strip().upper(),
                   round(float(row.get("return_freight") or 0), 2),
                   round(float(row.get("damage_loss") or 0), 2),
                   (row.get("day") or _today()).strip(), now()))
                res.update(ok=True, msg="入库")
            elif kind == "storage":
                x("INSERT INTO profit_storage(shop,day_from,day_to,amount_cny,created_at) "
                  "VALUES(?,?,?,?,?)",
                  ((row.get("shop") or "默认店").strip(), (row.get("day_from") or "").strip(),
                   (row.get("day_to") or "").strip(), round(float(row.get("amount_cny") or 0), 2), now()))
                res.update(ok=True, msg="入库")
        except (TypeError, ValueError):
            res["msg"] = "数字列格式错误"
            results.append(res)
            continue
        ok_n += res["ok"]
        results.append(res)
    # 头程抛比分摊：同批次按计费重占比分摊 batch_fee → line_fee
    for bno in {b for b in batches if b}:
        _allocate_batch(bno, cfg["vol_ratio"])
    return results, ok_n


def _allocate_batch(batch_no, vol_ratio):
    lines = q("SELECT * FROM profit_freight WHERE batch_no=?", (batch_no,))
    if not lines:
        return
    total_fee = max((l["batch_fee"] for l in lines), default=0)  # 批次总运费（各行重复填同一值）
    chargeables = []
    for l in lines:
        vol_g = int(round(l["vol_cm3"] * 1000.0 / max(vol_ratio, 1)))  # 抛比：cm³/8000 = kg
        unit_g = max(l["weight_g"] or 0, vol_g)  # 计费重 = max(实重, 体积重)
        chargeables.append((l["id"], unit_g * max(l["qty"] or 1, 1)))
    total_g = sum(c for _, c in chargeables) or 1
    for lid, c_g in chargeables:
        x("UPDATE profit_freight SET chargeable_g=?, line_fee=? WHERE id=?",
          (c_g, round(total_fee * c_g / total_g, 2), lid))


@bp.post("/import/<kind>")
def import_csv(kind):
    if kind not in IMPORT_SPECS:
        return jsonify(ok=False, msg=f"kind 只能是 {'/'.join(IMPORT_SPECS)}"), 400
    text = ((request.get_json(force=True) or {}).get("csv") or "").strip()
    if not text:
        return jsonify(ok=False, msg="CSV 内容为空"), 400
    reader = csv.DictReader(io.StringIO(text.lstrip("﻿")))
    need, _ = IMPORT_SPECS[kind]
    fields = {(f or "").strip() for f in (reader.fieldnames or [])}
    if not set(need).issubset(fields):
        return jsonify(ok=False, msg=f"表头缺少必填列：{','.join(sorted(set(need) - fields))}")
    results, ok_n = _import_rows(kind, reader)
    rebuilt = rebuild()  # 导入即重算，用户立刻看到最新利润真相
    log_event("profit", f"利润引擎导入 {kind}：{ok_n}/{len(results)} 行，重算 {rebuilt} 张账单")
    return jsonify(ok=True, results=results, ok_n=ok_n, total=len(results), rebuilt=rebuilt)


@bp.get("/template/<kind>.csv")
def template(kind):
    if kind not in IMPORT_SPECS:
        return jsonify(ok=False, msg="未知模板"), 404
    need, opt = IMPORT_SPECS[kind]
    buf = io.StringIO()
    csv.writer(buf).writerow(need + opt)
    return Response("﻿" + buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename=profit_{kind}.csv"})


# ================================================================ 成本归集引擎
def _sku_purchase_cost(sku):
    """加权平均采购价。返回 (unit_cost, basis)。回落顺序：采购单 → 商品资料 cost。"""
    r = q("SELECT SUM(qty*unit_cost) t, SUM(qty) n FROM profit_purchases WHERE sku=? AND qty>0",
          (sku,), one=True)
    if r and r["n"]:
        c = round(r["t"] / r["n"], 4)
        return c, f"采购单加权均价 {c}（{int(r['n'])} 件进货记录）"
    p = q("SELECT cost FROM products WHERE sku=?", (sku,), one=True)
    if p and p["cost"]:
        return p["cost"], f"商品资料成本 {p['cost']}（无采购单，建议导入采购数据）"
    return 0.0, "⚠ 无采购数据，成本按 0 计——该 SKU 利润被高估"


def _sku_freight_unit(sku):
    r = q("SELECT SUM(line_fee) t, SUM(qty) n FROM profit_freight WHERE sku=? AND qty>0",
          (sku,), one=True)
    if r and r["n"]:
        f = round(r["t"] / r["n"], 4)
        batches = [b["batch_no"] for b in q(
            "SELECT DISTINCT batch_no FROM profit_freight WHERE sku=? AND qty>0", (sku,))]
        return f, (f"头程/到岸分摊均价 {f}/件（{int(r['n'])} 件，"
                   f"批次 {'、'.join(batches[:5])}）")
    return 0.0, "⚠ 无头程运费数据，按 0 计——跨境单利润被高估"


def _sku_return_unit(sku, rate_cache):
    """SKU 级退货损失池 / 已售件数 = 每件退货拨备。"""
    rows = q("SELECT * FROM profit_returns WHERE sku=?", (sku,))
    if not rows:
        return 0.0, ""
    total = 0.0
    for r in rows:
        rate, _ = rate_cache(r["currency"], r["day"])
        total += (r["refund"] or 0) * (rate or 1) + (r["return_freight"] or 0) + (r["damage_loss"] or 0)
    sold = q("SELECT SUM(qty) n FROM profit_bills WHERE sku=?", (sku,), one=True)["n"] or 1
    u = round(total / sold, 4)
    return u, f"退货损失池 ¥{round(total, 2)}（{len(rows)} 笔）÷ 已售 {int(sold)} 件"


def rebuild():
    """全量重算：每张账单行生成 revenue + 7 项成本的构成明细（basis 记录计算依据）。"""
    cfg = _cfg()
    bills = q("SELECT * FROM profit_bills")
    if not bills:
        return 0
    x("DELETE FROM profit_items")
    _rc = {}

    def rate_cache(cur, day):
        k = (cur or "CNY", day or "")
        if k not in _rc:
            _rc[k] = _rate(cur, day)
        return _rc[k]

    # 广告分摊基数：店×日 的回款合计；仓储分摊基数：店×期间 件数合计
    day_rev, period_qty = {}, {}
    for b in bills:
        rate, _ = rate_cache(b["currency"], b["settled_day"])
        day_rev.setdefault((b["shop"], b["settled_day"]), 0.0)
        day_rev[(b["shop"], b["settled_day"])] += b["gross"] * (rate or 1)
    storages = q("SELECT * FROM profit_storage")
    for s in storages:
        key = (s["shop"], s["day_from"], s["day_to"])
        period_qty[key] = sum(b["qty"] for b in bills
                              if b["shop"] == s["shop"] and s["day_from"] <= (b["settled_day"] or "") <= s["day_to"]) or 1
    ads = {(a["shop"], a["day"]): a["amount_cny"] for a in q("SELECT * FROM profit_ad")}
    sku_cache = {}

    n = 0
    for b in bills:
        rate, rate_basis = rate_cache(b["currency"], b["settled_day"])
        r = rate or 1.0
        items = []
        revenue = round(b["gross"] * r, 2)
        items.append(("revenue", revenue,
                      f"{b['gross']} {b['currency']}" + (f" × {rate_basis}" if rate_basis else "")))
        items.append(("commission", round(b["commission"] * r, 2),
                      f"账单佣金 {b['commission']} {b['currency']}"
                      + (f"（实际费率 {round(b['commission'] / b['gross'] * 100, 1)}%）" if b["gross"] else "")))
        items.append(("payment", round(b["fee"] * r + revenue * cfg["payment_pct"] / 100, 2),
                      f"账单杂费 {b['fee']} {b['currency']}"
                      + (f" + 提现费 {cfg['payment_pct']}%" if cfg["payment_pct"] else "")))
        if b["sku"] not in sku_cache:
            pc, pb = _sku_purchase_cost(b["sku"])
            fc, fb = _sku_freight_unit(b["sku"])
            rc_, rb = _sku_return_unit(b["sku"], rate_cache)
            sku_cache[b["sku"]] = (pc, pb, fc, fb, rc_, rb)
        pc, pb, fc, fb, rc_, rb = sku_cache[b["sku"]]
        items.append(("purchase", round(pc * b["qty"], 2), f"{b['qty']} 件 × {pb}"))
        items.append(("freight", round(fc * b["qty"], 2), f"{b['qty']} 件 × {fb}" if fc else fb))
        if rc_:
            items.append(("return_loss", round(rc_ * b["qty"], 2), f"{b['qty']} 件 × 拨备 {rb}"))
        ad_total = ads.get((b["shop"], b["settled_day"]))
        if ad_total:
            base = day_rev.get((b["shop"], b["settled_day"])) or 1
            share = round(ad_total * (revenue / base), 2)
            items.append(("ad", share,
                          f"当日广告 ¥{ad_total} × 回款占比 {round(revenue / base * 100, 1)}%"))
        for s in storages:
            if s["shop"] == b["shop"] and s["day_from"] <= (b["settled_day"] or "") <= s["day_to"]:
                tq = period_qty[(s["shop"], s["day_from"], s["day_to"])]
                items.append(("storage", round(s["amount_cny"] * b["qty"] / tq, 2),
                              f"期间仓储 ¥{s['amount_cny']} × 件数占比 {b['qty']}/{int(tq)}"))
        for ct, amt, basis in items:
            x("INSERT INTO profit_items(bill_id,cost_type,amount_cny,basis,created_at) VALUES(?,?,?,?,?)",
              (b["id"], ct, amt, basis, now()))
        n += 1
    return n


@bp.post("/rebuild")
def rebuild_api():
    n = rebuild()
    log_event("profit", f"利润引擎全量重算：{n} 张账单行")
    return jsonify(ok=True, rebuilt=n)


# ================================================================ 三层输出 + 下钻
def _bill_profit_rows(where="1=1", args=()):
    """账单行 + 各成本项透视。"""
    rows = q(f"""SELECT b.*, COALESCE(SUM(CASE WHEN i.cost_type='revenue' THEN i.amount_cny END),0) revenue,
                 COALESCE(SUM(CASE WHEN i.cost_type!='revenue' THEN i.amount_cny END),0) total_cost
                 FROM profit_bills b LEFT JOIN profit_items i ON i.bill_id=b.id
                 WHERE {where} GROUP BY b.id ORDER BY b.settled_day DESC, b.id DESC""", args)
    for r in rows:
        r["profit"] = round(r["revenue"] - r["total_cost"], 2)
        r["unit_profit"] = round(r["profit"] / r["qty"], 2) if r["qty"] else r["profit"]
    return rows


@bp.get("/overview")
def overview():
    """首屏：全店损益 + 亏损 SKU 榜 + 病毒时刻标语。"""
    days = int(request.args.get("days", 30))
    since = time.strftime("%Y-%m-%d", time.localtime(now() - days * 86400))
    rows = _bill_profit_rows("b.settled_day>=?", (since,))
    total = {"revenue": 0.0, "profit": 0.0, "orders": len(rows), "units": 0}
    by_type = {}
    for r in rows:
        total["revenue"] += r["revenue"]
        total["profit"] += r["profit"]
        total["units"] += r["qty"]
    for it in q("""SELECT i.cost_type, SUM(i.amount_cny) v FROM profit_items i
                   JOIN profit_bills b ON b.id=i.bill_id
                   WHERE b.settled_day>=? AND i.cost_type!='revenue' GROUP BY i.cost_type""", (since,)):
        by_type[it["cost_type"]] = round(it["v"], 2)
    skus = _sku_rollup(since)
    losers = [s for s in skus if s["profit"] < 0]
    hero = None
    if losers:
        s = min(losers, key=lambda v: v["unit_profit"])
        hero = {"sku": s["sku"], "name": s["name"], "unit_loss": abs(s["unit_profit"]),
                "total_loss": abs(s["profit"]), "units": s["units"], "days": days,
                "headline": f"你卖得最好的 {s['sku']}，算完头程和佣金，每单亏 {abs(s['unit_profit'])} 元。"
                            f"过去 {days} 天累计亏损 ¥{abs(s['profit'])}。"}
    total = {k: (round(v, 2) if isinstance(v, float) else v) for k, v in total.items()}
    total["margin_pct"] = round(total["profit"] / total["revenue"] * 100, 1) if total["revenue"] else 0.0
    warn = []
    if not q("SELECT 1 FROM profit_purchases LIMIT 1", one=True):
        warn.append("未导入采购单：成本用商品资料回落，结论可信度打折")
    if not q("SELECT 1 FROM profit_freight LIMIT 1", one=True):
        warn.append("未导入头程运费：跨境单利润被高估")
    return jsonify(ok=True, days=days, total=total, cost_breakdown=by_type,
                   cost_labels=COST_LABELS, skus=skus[:50], hero=hero, warnings=warn,
                   bills_n=q("SELECT COUNT(*) n FROM profit_bills", one=True)["n"])


def _sku_rollup(since):
    rows = q("""SELECT b.sku, SUM(b.qty) units, COUNT(*) orders,
                COALESCE(SUM(CASE WHEN i.cost_type='revenue' THEN i.amount_cny END),0) revenue,
                COALESCE(SUM(CASE WHEN i.cost_type!='revenue' THEN i.amount_cny END),0) cost
                FROM profit_bills b LEFT JOIN profit_items i ON i.bill_id=b.id
                WHERE b.settled_day>=? GROUP BY b.sku""", (since,))
    for r in rows:
        r["profit"] = round(r["revenue"] - r["cost"], 2)
        r["revenue"] = round(r["revenue"], 2)
        r["unit_profit"] = round(r["profit"] / r["units"], 2) if r["units"] else 0.0
        p = q("SELECT name FROM products WHERE sku=?", (r["sku"],), one=True)
        r["name"] = p["name"] if p else r["sku"]
    rows.sort(key=lambda r: r["profit"])
    return rows


@bp.get("/sku/<path:sku>")
def sku_detail(sku):
    """单 SKU：日趋势 + 成本构成 + 明细账单行。"""
    days = int(request.args.get("days", 30))
    since = time.strftime("%Y-%m-%d", time.localtime(now() - days * 86400))
    bills = _bill_profit_rows("b.sku=? AND b.settled_day>=?", (sku, since))
    trend = {}
    for b in bills:
        t = trend.setdefault(b["settled_day"], {"day": b["settled_day"], "units": 0,
                                                "revenue": 0.0, "profit": 0.0})
        t["units"] += b["qty"]
        t["revenue"] = round(t["revenue"] + b["revenue"], 2)
        t["profit"] = round(t["profit"] + b["profit"], 2)
    comp = q("""SELECT i.cost_type, SUM(i.amount_cny) v, COUNT(*) n FROM profit_items i
                JOIN profit_bills b ON b.id=i.bill_id WHERE b.sku=? AND b.settled_day>=?
                GROUP BY i.cost_type""", (sku, since))
    return jsonify(ok=True, sku=sku, days=days, bills=bills,
                   trend=sorted(trend.values(), key=lambda t: t["day"]),
                   composition={c["cost_type"]: round(c["v"], 2) for c in comp},
                   cost_labels=COST_LABELS)


@bp.get("/explain/<int:bill_id>")
def explain(bill_id):
    """下钻到单账单行：这 4.2 元的亏损是怎么算出来的（构成 + 每项依据）。"""
    b = q("SELECT * FROM profit_bills WHERE id=?", (bill_id,), one=True)
    if not b:
        return jsonify(ok=False, msg="账单行不存在"), 404
    items = q("SELECT cost_type, amount_cny, basis FROM profit_items WHERE bill_id=? ORDER BY id",
              (bill_id,))
    revenue = sum(i["amount_cny"] for i in items if i["cost_type"] == "revenue")
    cost = sum(i["amount_cny"] for i in items if i["cost_type"] != "revenue")
    for i in items:
        i["label"] = COST_LABELS.get(i["cost_type"], i["cost_type"])
    return jsonify(ok=True, bill=b, items=items, profit=round(revenue - cost, 2),
                   unit_profit=round((revenue - cost) / b["qty"], 2) if b["qty"] else 0)


# ================================================================ 反推定价器
@bp.post("/reverse")
def reverse_pricing():
    """输入目标利润率，反推三个平台各自该定多少（用真实归集成本 + fx 市场费率表）。
    price×(1-佣金%-支付%) - 单件真实成本 = price×目标利润率 → price 解一元一次方程。"""
    d = request.get_json(force=True) or {}
    sku = (d.get("sku") or "").strip()
    try:
        margin = float(d.get("target_margin_pct", 15)) / 100.0
    except (TypeError, ValueError):
        return jsonify(ok=False, msg="target_margin_pct 必须是数字"), 400
    if not sku:
        return jsonify(ok=False, msg="缺少 sku"), 400
    if not 0 <= margin < 0.8:
        return jsonify(ok=False, msg="目标利润率取 0~80%"), 400
    pc, pb = _sku_purchase_cost(sku)
    fc, fb = _sku_freight_unit(sku)
    rc_, rb = _sku_return_unit(sku, lambda c, day: _rate(c, day))
    unit_cost = round(pc + fc + rc_, 2)
    markets = q("SELECT * FROM fx_market_fees ORDER BY market")
    if not markets:
        return jsonify(ok=False, msg="fx 市场费率表为空：先在跨境金融页配置各平台佣金"), 400
    from .fx import get_rate
    rows = []
    for m in markets:
        rate = get_rate(m["currency"])
        take = 1 - (m["commission_pct"] + m["payment_pct"]) / 100.0 - margin
        if take <= 0 or not rate:
            rows.append({"market": m["market"], "name": m["name"], "ok": False,
                         "msg": "费率+目标利润率 ≥ 100% 或无汇率"})
            continue
        price_cny = unit_cost / take
        rows.append({
            "market": m["market"], "name": m["name"], "platform": m["platform"],
            "currency": m["currency"], "ok": True,
            "price_foreign": round(price_cny / rate, 2), "price_cny": round(price_cny, 2),
            "commission_pct": m["commission_pct"], "payment_pct": m["payment_pct"],
            "basis": f"单件成本 ¥{unit_cost} ÷ (1 - {m['commission_pct']}% 佣金"
                     f" - {m['payment_pct']}% 支付 - {round(margin * 100)}% 目标利润)",
        })
    return jsonify(ok=True, sku=sku, unit_cost=unit_cost,
                   cost_basis={"purchase": pb, "freight": fb, "return_loss": rb},
                   target_margin_pct=round(margin * 100, 1), markets=rows)


# ================================================================ 配置 + ERP 同步
@bp.get("/config")
def config_get():
    return jsonify(ok=True, config=_cfg())


@bp.post("/config")
def config_set():
    d = (request.get_json(force=True) or {}).get("config") or {}
    cfg = _cfg()
    try:
        if "payment_pct" in d:
            cfg["payment_pct"] = max(0.0, min(10.0, float(d["payment_pct"])))
        if "vol_ratio" in d:
            cfg["vol_ratio"] = max(1000, min(20000, int(d["vol_ratio"])))
        if "return_window_days" in d:
            cfg["return_window_days"] = max(7, min(180, int(d["return_window_days"])))
    except (TypeError, ValueError):
        return jsonify(ok=False, msg="参数必须是数字"), 400
    set_setting("profit.config", cfg)
    rebuild()
    return jsonify(ok=True, config=cfg)


@bp.post("/sync_erp")
def sync_erp():
    """把 ERP 内已对账订单同步进利润引擎（有订单流时无需重复上传账单）。
    金额按订单商品行的收入占比拆分到 SKU；幂等靠 UNIQUE(platform_no, sku)。"""
    n = 0
    rows = q("""SELECT o.id, o.platform_no, o.amount, o.fee, o.delivered_at, s.name shop_name,
                s.config_json FROM orders o JOIN shops s ON s.id=o.shop_id
                WHERE o.status='DELIVERED' AND o.profit IS NOT NULL""")
    for o in rows:
        items = q("""SELECT oi.qty, oi.price, p.sku FROM order_items oi
                     JOIN products p ON p.id=oi.product_id WHERE oi.order_id=?""", (o["id"],))
        if not items:
            continue
        base = sum(i["qty"] * i["price"] for i in items) or 1
        day = time.strftime("%Y-%m-%d", time.localtime(o["delivered_at"] or now()))
        for i in items:
            if q("SELECT 1 FROM profit_bills WHERE platform_no=? AND sku=?",
                 (o["platform_no"], i["sku"]), one=True):
                continue
            share = i["qty"] * i["price"] / base
            x("""INSERT INTO profit_bills
                 (shop,platform_no,sku,qty,currency,gross,commission,fee,settled_day,src,created_at)
                 VALUES(?,?,?,?,?,?,?,?,?,'erp',?)""",
              (o["shop_name"], o["platform_no"], i["sku"], i["qty"], "CNY",
               round(o["amount"] * share, 2), 0.0, round((o["fee"] or 0) * share, 2),
               day, now()))
            n += 1
    rebuilt = rebuild()
    log_event("profit", f"ERP 订单同步进利润引擎：新增 {n} 行，重算 {rebuilt} 行")
    return jsonify(ok=True, synced=n, rebuilt=rebuilt)


# ================================================================ 演示数据
def seed_demo():
    """独立演示：不依赖订单流。SKU-B301 设计为爆款亏损样本（病毒传播时刻）。"""
    if q("SELECT 1 FROM profit_bills LIMIT 1", one=True):
        return
    from .fx import get_rate
    if get_rate("RUB") is None:
        x("INSERT INTO fx_rates(pair,rate,source,ts) VALUES('RUB/CNY',0.082,'seed',?)", (now(),))
    days = [time.strftime("%Y-%m-%d", time.localtime(now() - i * 86400)) for i in range(20, 0, -1)]
    # 采购：B301 面膜 15 元、D201 耳机 68 元、T001 T恤 18 元
    for sku, qty, cost in [("SKU-B301", 500, 15.0), ("SKU-D201", 120, 68.0), ("SKU-T001", 200, 18.0)]:
        x("INSERT INTO profit_purchases(sku,qty,unit_cost,bought_day,note,created_at) VALUES(?,?,?,?,?,?)",
          (sku, qty, cost, days[0], "演示：1688 进货", now()))
    # 头程：B301 是重货（液体面膜 650g/件，头程 15 元/kg，抛比吃亏——亏损的元凶之一）
    for bno, sku, qty, w, fee in [("FRT-01", "SKU-B301", 500, 650, 4875.0),
                                  ("FRT-02", "SKU-D201", 120, 180, 460.0),
                                  ("FRT-03", "SKU-T001", 200, 210, 620.0)]:
        x("""INSERT INTO profit_freight(batch_no,sku,qty,weight_g,vol_cm3,batch_fee,day,created_at)
             VALUES(?,?,?,?,0,?,?,?)""", (bno, sku, qty, w, fee, days[0], now()))
        _allocate_batch(bno, 8000)
    # 账单：B301 售价 380 RUB 走量，佣金实际 12.5%（费率表只写 8%——真实世界的坑）
    i = 0
    for d in days:
        for sku, unit_rub, qty, comm_pct in [("SKU-B301", 380, 9, 0.125),
                                             ("SKU-D201", 2900, 2, 0.10),
                                             ("SKU-T001", 700, 4, 0.09)]:
            i += 1
            gross = unit_rub * qty
            x("""INSERT OR IGNORE INTO profit_bills
                 (shop,platform_no,sku,qty,currency,gross,commission,fee,settled_day,src,created_at)
                 VALUES('Ozon 演示店',?,?,?,'RUB',?,?,?,?,'demo',?)""",
              (f"DEMO-{d}-{i}", sku, qty, gross, round(gross * comm_pct, 2),
               round(gross * 0.015, 2), d, now()))
    # 广告 + 退货 + 仓储
    for d in days[::2]:
        x("INSERT OR IGNORE INTO profit_ad(shop,day,amount_cny,created_at) VALUES('Ozon 演示店',?,120,?)",
          (d, now()))
    x("""INSERT INTO profit_returns(platform_no,sku,qty,refund,currency,return_freight,damage_loss,day,created_at)
         VALUES('','SKU-B301',12,4560,'RUB',96,60,?,?)""", (days[10], now()))
    x("INSERT INTO profit_storage(shop,day_from,day_to,amount_cny,created_at) VALUES('Ozon 演示店',?,?,300,?)",
      (days[0], days[-1], now()))
    rebuild()
    log_event("profit", "利润真相引擎演示数据就绪：SKU-B301 为爆款亏损样本，打开利润页即见结论")
