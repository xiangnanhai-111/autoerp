"""1688货源：跨境无货源(dropship)全链路 —— 货源绑定/比价 → 销售订单自动转 1688 采购 →
国内段物流跟踪 → 中转仓入库/质检 → 国际发货标记；供应商断货/涨价预警。

链路总览（六状态状态机，非法跳转一律拒绝）：
  PENDING(待下单) → ORDERED(已下单) → CN_TRANSIT(国内在途) → ARRIVED_TRANSIT(到达中转仓)
  → QC_DONE(质检通过) → OUTBOUND(已国际发货)
自动化：
  - 扫描 AUDITED 且店铺 config.sourcing_mode=dropship 的销售订单，按货源绑定生成采购流转单；
    金额阈值内自动调 Ali1688Client.create_order 下单（mock 模式返回模拟单号）
  - 轮询 1688 订单状态推进 ORDERED→CN_TRANSIT（取国内快递单号）→签收后入中转仓
  - 质检通过(QC_DONE)后自动标记国际发货(OUTBOUND)，中转仓扣减，全程写库存流水守恒
  - 断货预警任务：拉取货源详情检测下架/涨价（mock 模式模拟波动），写 alerts 告警
"""
import json, time, random, zlib
from flask import Blueprint, request, jsonify
from ..db import q, x, xr, now, log_event, get_setting, set_setting
from ..services.ali1688 import (PAY_NOTE, authorize_url, exchange_token, build_client,
                                clear_credentials, load_credentials, masked_credentials,
                                save_credentials, store_token_token)
from ..vault import dec_config, enc_config

MODULE = {"key": "s1688", "label": "1688货源", "icon": "🧧", "order": 22}

SCHEMA = """
CREATE TABLE IF NOT EXISTS s1688_supply_links(
  id INTEGER PRIMARY KEY, product_id INTEGER, offer_id TEXT, sku_id TEXT,
  supplier TEXT, cost REAL, moq INTEGER DEFAULT 1, url TEXT,
  is_primary INTEGER DEFAULT 0, enabled INTEGER DEFAULT 1,
  status TEXT DEFAULT 'NORMAL', last_price REAL,
  created_at REAL, checked_at REAL);
CREATE INDEX IF NOT EXISTS idx_s1688_links_p ON s1688_supply_links(product_id, enabled);
CREATE TABLE IF NOT EXISTS s1688_purchase_flow(
  id INTEGER PRIMARY KEY, order_id INTEGER, platform_no TEXT, product_id INTEGER,
  link_id INTEGER, offer_id TEXT, sku_id TEXT, supplier TEXT,
  qty INTEGER, unit_cost REAL, amount REAL,
  status TEXT DEFAULT 'PENDING', ali_order_id TEXT, cn_tracking_no TEXT,
  exception TEXT, auto INTEGER DEFAULT 1,
  created_at REAL, ordered_at REAL, transit_at REAL, arrived_at REAL,
  qc_at REAL, outbound_at REAL);
CREATE INDEX IF NOT EXISTS idx_s1688_flow_st ON s1688_purchase_flow(status);
CREATE INDEX IF NOT EXISTS idx_s1688_flow_ord ON s1688_purchase_flow(order_id);
CREATE TABLE IF NOT EXISTS s1688_transit_wh(
  id INTEGER PRIMARY KEY, product_id INTEGER, qc_status TEXT DEFAULT 'PENDING',
  qty INTEGER DEFAULT 0, updated_at REAL,
  UNIQUE(product_id, qc_status));
CREATE TABLE IF NOT EXISTS s1688_wh_logs(
  id INTEGER PRIMARY KEY, ts REAL, product_id INTEGER, delta INTEGER,
  qc_status TEXT, ref TEXT);
CREATE INDEX IF NOT EXISTS idx_s1688_whlog_p ON s1688_wh_logs(product_id);
"""

bp = Blueprint("m_s1688", __name__, url_prefix="/api/s1688")

# 六状态状态机：只允许沿链推进一步，任何跳级/回退均拒绝
STATES = ["PENDING", "ORDERED", "CN_TRANSIT", "ARRIVED_TRANSIT", "QC_DONE", "OUTBOUND"]
NEXT_STATE = dict(zip(STATES[:-1], STATES[1:]))
STATE_TS_COL = {"ORDERED": "ordered_at", "CN_TRANSIT": "transit_at",
                "ARRIVED_TRANSIT": "arrived_at", "QC_DONE": "qc_at", "OUTBOUND": "outbound_at"}

# 中转仓收货地址（create_order 的 addressParam，真实环境改为自有中转仓/集运仓地址）
TRANSIT_WH_ADDRESS = {
    "fullName": "AutoERP中转仓收货组", "mobile": "13800001688",
    "provinceText": "广东省", "cityText": "深圳市", "areaText": "宝安区",
    "address": "福永街道跨境电商产业园A栋 1688代采中转仓", "postCode": "518103",
}


def _fmt(ts):
    return time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else ""


def _config():
    """auto_order_limit: 单笔采购金额阈值(元)，阈值内自动下单，超出留待人工；
    auto_scan: 定时任务是否自动扫单/推进；price_up_warn_pct: 涨价预警百分比；
    mock_flux: mock 模式下断货预警任务是否模拟供应商价格/上下架波动。"""
    cfg = get_setting("s1688_config", {}) or {}
    return {"auto_order_limit": float(cfg.get("auto_order_limit", 2000)),
            "auto_scan": bool(cfg.get("auto_scan", True)),
            "price_up_warn_pct": float(cfg.get("price_up_warn_pct", 10)),
            "mock_flux": bool(cfg.get("mock_flux", True))}


def _load_creds():
    """1688 凭证（解密与容错由 services.ali1688 统一处理）。"""
    return load_credentials()


def _client():
    """1688 客户端：凭证缺省走 mock 模拟全链路；令牌自动刷新后加密回写，跨请求复用。"""
    return build_client()


def _dropship_shop_ids():
    """启用中且 config.sourcing_mode=dropship 的跨境店铺 id 列表。"""
    ids = []
    for s in q("SELECT id, config_json FROM shops WHERE enabled=1"):
        try:
            cfg = dec_config(s["config_json"])
        except ValueError:
            continue
        if cfg.get("sourcing_mode") == "dropship":
            ids.append(s["id"])
    return ids


# ================================================================ 货源绑定 / 比价

def link_score(cost, moq):
    """比价得分（越低越优）：单价 × (1 + (起订量-1)×0.002)。
    起订量代表资金占压与滞销风险 —— 每多 1 件起订加价 0.2% 折算，
    例：10元/500起订 得分 19.98，会输给 11元/2起订 的 11.02。"""
    return round(float(cost) * (1 + max(0, int(moq) - 1) * 0.002), 4)


def best_link(product_id):
    """择优货源：主推(is_primary)优先，其余按比价得分升序；下架货源永不入选。"""
    rows = q("""SELECT * FROM s1688_supply_links
                WHERE product_id=? AND enabled=1 AND status!='OFFSHELF'""", (product_id,))
    if not rows:
        return None
    rows.sort(key=lambda r: (-r["is_primary"], link_score(r["cost"], r["moq"])))
    return rows[0]


@bp.get("/links")
def links_list():
    rows = q("""SELECT l.*, p.sku, p.name pname, p.cost p_cost, p.price p_price
                FROM s1688_supply_links l JOIN products p ON p.id=l.product_id
                ORDER BY p.sku, l.is_primary DESC, l.id""")
    for r in rows:
        r["score"] = link_score(r["cost"], r["moq"])
        r["created"] = _fmt(r["created_at"])
        r["checked"] = _fmt(r["checked_at"])
        # 毛利参考：本地售价 - 1688 成本
        r["margin_pct"] = round((r["p_price"] - r["cost"]) * 100.0 / r["p_price"], 1) \
            if r["p_price"] else 0.0
    # 未绑定货源的商品（提示补绑）
    unbound = q("""SELECT id, sku, name FROM products
                   WHERE id NOT IN (SELECT product_id FROM s1688_supply_links WHERE enabled=1)
                   ORDER BY sku""")
    return jsonify(rows=rows, unbound=unbound)


@bp.post("/links/bind")
def link_bind():
    """绑定本地 SKU ↔ 1688 货源。body: sku(或 product_id), offer_id, sku_id, supplier,
    cost, moq, url。offer_id 存在且未填 supplier/cost 时自动拉详情补全。"""
    d = request.get_json(force=True) or {}
    sku = (d.get("sku") or "").strip()
    p = q("SELECT id, sku FROM products WHERE sku=?", (sku,), one=True) if sku else \
        q("SELECT id, sku FROM products WHERE id=?", (int(d.get("product_id") or 0),), one=True)
    if not p:
        return jsonify(ok=False, msg="本地 SKU 不存在"), 400
    offer_id = str(d.get("offer_id") or "").strip()
    if not offer_id:
        return jsonify(ok=False, msg="offer_id 必填"), 400
    if q("SELECT id FROM s1688_supply_links WHERE product_id=? AND offer_id=? AND enabled=1",
         (p["id"], offer_id), one=True):
        return jsonify(ok=False, msg="该货源已绑定此 SKU"), 400
    supplier, cost, moq = d.get("supplier"), d.get("cost"), d.get("moq")
    if not supplier or not cost:
        detail = _client().get_product_detail(offer_id)   # 自动补全（mock 确定性）
        supplier = supplier or detail["supplier"]
        cost = cost or detail["price"]
        moq = moq or detail["moq"]
    try:
        cost = round(float(cost), 2)
        moq = max(1, int(moq or 1))
    except (TypeError, ValueError):
        return jsonify(ok=False, msg="cost/moq 必须是数字"), 400
    if cost <= 0:
        return jsonify(ok=False, msg="成本价必须为正"), 400
    lid = x("""INSERT INTO s1688_supply_links(product_id,offer_id,sku_id,supplier,cost,moq,url,
               is_primary,created_at,last_price)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (p["id"], offer_id, str(d.get("sku_id") or ""), supplier, cost, moq,
             d.get("url") or f"https://detail.1688.com/offer/{offer_id}.html",
             int(bool(d.get("is_primary"))), now(), cost))
    log_event("s1688", f"货源绑定：{p['sku']} ↔ 1688#{offer_id}（{supplier}，¥{cost}/起订{moq}）")
    return jsonify(ok=True, id=lid)


@bp.post("/links/<int:lid>/unbind")
def link_unbind(lid):
    l = q("SELECT * FROM s1688_supply_links WHERE id=?", (lid,), one=True)
    if not l:
        return jsonify(ok=False, msg="货源绑定不存在"), 404
    if not l["enabled"]:
        return jsonify(ok=True, msg="已解绑（幂等）")
    x("UPDATE s1688_supply_links SET enabled=0, is_primary=0 WHERE id=?", (lid,))
    p = q("SELECT sku FROM products WHERE id=?", (l["product_id"],), one=True)
    log_event("s1688", f"货源解绑：{p['sku'] if p else l['product_id']} ✕ 1688#{l['offer_id']}")
    return jsonify(ok=True)


@bp.post("/links/<int:lid>/primary")
def link_primary(lid):
    """设为主推货源：同 SKU 其余货源自动取消主推（择优时主推优先于比价得分）。"""
    l = q("SELECT * FROM s1688_supply_links WHERE id=? AND enabled=1", (lid,), one=True)
    if not l:
        return jsonify(ok=False, msg="货源绑定不存在或已解绑"), 404
    if l["status"] == "OFFSHELF":
        return jsonify(ok=False, msg="该货源已下架，不能设为主推"), 400
    x("UPDATE s1688_supply_links SET is_primary=0 WHERE product_id=?", (l["product_id"],))
    x("UPDATE s1688_supply_links SET is_primary=1 WHERE id=?", (lid,))
    return jsonify(ok=True)


@bp.get("/compare")
def compare():
    """多货源比价：同 SKU 全部在绑货源按得分排序，标记最优与主推。"""
    pid = request.args.get("product_id", type=int)
    conds = "WHERE l.enabled=1" + (" AND l.product_id=?" if pid else "")
    rows = q(f"""SELECT l.*, p.sku, p.name pname, p.price p_price
                 FROM s1688_supply_links l JOIN products p ON p.id=l.product_id
                 {conds} ORDER BY p.sku""", ((pid,) if pid else ()))
    by_prod = {}
    for r in rows:
        r["score"] = link_score(r["cost"], r["moq"])
        by_prod.setdefault(r["product_id"], []).append(r)
    out = []
    for _pid, ls in by_prod.items():
        chosen = best_link(_pid)
        ls.sort(key=lambda r: r["score"])
        for rank, r in enumerate(ls, 1):
            r["rank"] = rank
            r["chosen"] = bool(chosen and chosen["id"] == r["id"])
        out.append({"product_id": _pid, "sku": ls[0]["sku"], "pname": ls[0]["pname"],
                    "sources": ls, "n": len(ls)})
    return jsonify(rows=sorted(out, key=lambda g: g["sku"]))


@bp.get("/search")
def search():
    """1688 货源搜索（绑定页选品用）：mock 模式返回关键词派生的确定性货源。"""
    kw = (request.args.get("keyword") or "").strip()
    if not kw:
        return jsonify(ok=False, msg="keyword 必填"), 400
    c = _client()
    return jsonify(ok=True, mock=c.is_mock, rows=c.search_product(kw))


# ================================================================ 中转仓（含守恒流水）

def _wh_change(product_id, qc_status, delta, ref):
    """中转仓库存变动统一入口：upsert 数量并写流水（守恒审计的唯一通道）。"""
    x("""INSERT INTO s1688_transit_wh(product_id,qc_status,qty,updated_at) VALUES(?,?,?,?)
         ON CONFLICT(product_id,qc_status) DO UPDATE SET qty=qty+excluded.qty, updated_at=excluded.updated_at""",
      (product_id, qc_status, delta, now()))
    x("INSERT INTO s1688_wh_logs(ts,product_id,delta,qc_status,ref) VALUES(?,?,?,?,?)",
      (now(), product_id, delta, qc_status, ref))


def _wh_qty(product_id, qc_status):
    r = q("SELECT qty FROM s1688_transit_wh WHERE product_id=? AND qc_status=?",
          (product_id, qc_status), one=True)
    return r["qty"] if r else 0


@bp.get("/transit")
def transit():
    rows = q("""SELECT w.product_id, p.sku, p.name pname,
                SUM(CASE WHEN w.qc_status='PENDING' THEN w.qty ELSE 0 END) pending,
                SUM(CASE WHEN w.qc_status='PASSED' THEN w.qty ELSE 0 END) passed,
                MAX(w.updated_at) updated_at
                FROM s1688_transit_wh w JOIN products p ON p.id=w.product_id
                GROUP BY w.product_id HAVING SUM(w.qty)>0 OR pending>0 ORDER BY p.sku""")
    for r in rows:
        r["total"] = r["pending"] + r["passed"]
        r["updated"] = _fmt(r["updated_at"])
    logs = q("""SELECT g.*, p.sku FROM s1688_wh_logs g JOIN products p ON p.id=g.product_id
                ORDER BY g.id DESC LIMIT 40""")
    for l in logs:
        l["time"] = _fmt(l["ts"])
    return jsonify(rows=rows, logs=logs)


# ================================================================ 采购流转状态机

def _place_order(flow):
    """PENDING → ORDERED 的副作用：调 1688 下单（收货地址=中转仓）。
    amount 保留绑定成本口径（对账基准）；平台实收金额差异走财务对账，不覆盖。"""
    r = _client().create_order(flow["offer_id"], flow["sku_id"], flow["qty"], TRANSIT_WH_ADDRESS)
    x("UPDATE s1688_purchase_flow SET ali_order_id=? WHERE id=?", (r["orderId"], flow["id"]))
    return r["orderId"]


def advance_flow(fid, to=None, tracking=None, src="手动"):
    """推进流转单一步。返回 (err, flow)；err 非空表示拒绝（非法跳转/前置条件不满足）。

    每步副作用：ORDERED=真实/模拟下单，CN_TRANSIT=登记国内快递单号，
    ARRIVED_TRANSIT=中转仓入库(+qty 待检)，QC_DONE=待检转合格(数量守恒)，
    OUTBOUND=中转仓扣减(合格区)并标记国际发货。"""
    f = q("SELECT * FROM s1688_purchase_flow WHERE id=?", (fid,), one=True)
    if not f:
        return "流转单不存在", None
    cur = f["status"]
    if cur == "OUTBOUND":
        return "已是终态 OUTBOUND，不可再推进", None
    target = NEXT_STATE.get(cur)
    if to and to != target:
        return f"非法跳转：{cur} 只能推进到 {target}，收到 {to}", None
    if target == "ORDERED":
        try:
            _place_order(f)
        except Exception as e:
            return f"1688 下单失败：{e}", None
    elif target == "CN_TRANSIT":
        wb = (tracking or "").strip()
        if not wb:   # 兜底：轮询没拿到就查一次状态；仍无则生成占位由人工补录
            st = _client().get_order_status(f["ali_order_id"] or f"MO-{fid}")
            wb = st.get("logisticsNo") or f"待补录-{fid}"
        x("UPDATE s1688_purchase_flow SET cn_tracking_no=? WHERE id=?", (wb, fid))
    elif target == "ARRIVED_TRANSIT":
        _wh_change(f["product_id"], "PENDING", f["qty"], f"流转#{fid} 到货入库")
    elif target == "QC_DONE":
        if _wh_qty(f["product_id"], "PENDING") < f["qty"]:
            return "中转仓待检数量不足，不能质检放行（请先确认到货入库）", None
        _wh_change(f["product_id"], "PENDING", -f["qty"], f"流转#{fid} 质检转出")
        _wh_change(f["product_id"], "PASSED", f["qty"], f"流转#{fid} 质检合格")
    elif target == "OUTBOUND":
        if _wh_qty(f["product_id"], "PASSED") < f["qty"]:
            return "中转仓合格区数量不足，不能国际发货", None
        _wh_change(f["product_id"], "PASSED", -f["qty"], f"流转#{fid} 国际发货出库")
    # 原子条件迁移：并发/重复请求下只允许一次成功
    if xr(f"UPDATE s1688_purchase_flow SET status=?, {STATE_TS_COL[target]}=? WHERE id=? AND status=?",
          (target, now(), fid, cur)) != 1:
        return "状态已被并发推进，请刷新", None
    if target == "OUTBOUND":
        log_event("s1688", f"流转#{fid} {f['platform_no']} 质检通过已标记国际发货（{src}）")
    return None, q("SELECT * FROM s1688_purchase_flow WHERE id=?", (fid,), one=True)


@bp.get("/flows")
def flows_list():
    st = request.args.get("status", "")
    conds = "WHERE f.status=?" if st in STATES else ""
    rows = q(f"""SELECT f.*, p.sku, p.name pname FROM s1688_purchase_flow f
                 JOIN products p ON p.id=f.product_id {conds}
                 ORDER BY f.id DESC LIMIT 100""", ((st,) if conds else ()))
    for r in rows:
        r["created"] = _fmt(r["created_at"])
        r["next"] = NEXT_STATE.get(r["status"])
    return jsonify(rows=rows)


@bp.get("/board")
def board():
    """六状态泳道看板：每道最近 30 单 + 计数。"""
    lanes = []
    for st in STATES:
        rows = q("""SELECT f.*, p.sku FROM s1688_purchase_flow f
                    JOIN products p ON p.id=f.product_id
                    WHERE f.status=? ORDER BY f.id DESC LIMIT 30""", (st,))
        for r in rows:
            r["created"] = _fmt(r["created_at"])
        n = q("SELECT COUNT(*) n FROM s1688_purchase_flow WHERE status=?", (st,), one=True)["n"]
        lanes.append({"status": st, "count": n, "rows": rows})
    return jsonify(lanes=lanes, states=STATES)


@bp.post("/flows/scan")
def flows_scan():
    created, ordered = scan_new_orders()
    return jsonify(ok=True, created=created, auto_ordered=ordered)


@bp.post("/flows/<int:fid>/advance")
def flow_advance(fid):
    d = request.get_json(silent=True) or {}
    err, f = advance_flow(fid, to=(d.get("to") or None), tracking=d.get("tracking"), src="手动")
    if err:
        code = 404 if "不存在" in err else 400
        return jsonify(ok=False, msg=err), code
    return jsonify(ok=True, status=f["status"], flow=f)


@bp.get("/flows/<int:fid>")
def flow_detail(fid):
    """流转单明细 + 六节点时间线（前端点「明细」查看全程轨迹）。"""
    f = q("""SELECT f.*, p.sku, p.name pname FROM s1688_purchase_flow f
             JOIN products p ON p.id=f.product_id WHERE f.id=?""", (fid,), one=True)
    if not f:
        return jsonify(ok=False, msg="流转单不存在"), 404
    ts_map = {"PENDING": f["created_at"], "ORDERED": f["ordered_at"],
              "CN_TRANSIT": f["transit_at"], "ARRIVED_TRANSIT": f["arrived_at"],
              "QC_DONE": f["qc_at"], "OUTBOUND": f["outbound_at"]}
    labels = {"PENDING": "生成采购意向", "ORDERED": "1688 已下单",
              "CN_TRANSIT": "供应商发货·国内在途", "ARRIVED_TRANSIT": "到达中转仓·待质检",
              "QC_DONE": "质检通过·合格区", "OUTBOUND": "已国际发货"}
    reached = STATES.index(f["status"])
    timeline = [{"state": st, "label": labels[st], "ts": ts_map[st],
                 "time": _fmt(ts_map[st]), "done": i <= reached}
                for i, st in enumerate(STATES)]
    link = q("SELECT * FROM s1688_supply_links WHERE id=?", (f["link_id"],), one=True)
    f["created"] = _fmt(f["created_at"])
    return jsonify(ok=True, flow=f, timeline=timeline, link=link)


@bp.get("/flows/<int:fid>/po_text")
def flow_po_text(fid):
    """文字版采购单：超阈值待人工下单/待人工付款时，直接复制到 1688 网页端操作。"""
    f = q("""SELECT f.*, p.sku, p.name pname FROM s1688_purchase_flow f
             JOIN products p ON p.id=f.product_id WHERE f.id=?""", (fid,), one=True)
    if not f:
        return jsonify(ok=False, msg="流转单不存在"), 404
    a = TRANSIT_WH_ADDRESS
    lines = [
        f"1688 采购单（流转#{f['id']} · 销售单 {f['platform_no'] or '-'}）",
        "-" * 40,
        f"货源：https://detail.1688.com/offer/{f['offer_id']}.html",
        f"规格：{f['sku_id'] or '默认'}   本地 SKU：{f['sku']}（{f['pname']}）",
        f"供应商：{f['supplier']}",
        f"数量：{f['qty']} 件 × ¥{f['unit_cost']} = ¥{f['amount']}",
        f"收货（中转仓）：{a['fullName']} {a['mobile']}",
        f"　{a['provinceText']}{a['cityText']}{a['areaText']}{a['address']} {a['postCode']}",
        "-" * 40,
    ]
    if f["status"] == "PENDING":
        lines.append("状态：待下单 —— 请人工在 1688 完成下单后，回看板点「推进」登记。")
    else:
        lines.append(f"状态：{f['status']}   1688 单号：{f['ali_order_id'] or '-'}"
                     f"   国内快递：{f['cn_tracking_no'] or '-'}")
    if f["status"] in ("PENDING", "ORDERED"):
        lines.append("付款：未开通诚E赊/代扣时需网页端人工付款（详见配置页支付说明）。")
    if f["exception"]:
        lines.append(f"⚠ 异常：{f['exception']}")
    return jsonify(ok=True, text="\n".join(lines))


@bp.post("/links/<int:lid>/refresh")
def link_refresh(lid):
    """手动刷新单个货源报价：拉 1688 最新详情并立即体检（下架/涨价即时告警）。"""
    l = q("SELECT * FROM s1688_supply_links WHERE id=? AND enabled=1", (lid,), one=True)
    if not l:
        return jsonify(ok=False, msg="货源绑定不存在或已解绑"), 404
    detail = _client().get_product_detail(l["offer_id"])
    _evaluate_link(l, detail, warn_pct=_config()["price_up_warn_pct"])
    l2 = q("SELECT * FROM s1688_supply_links WHERE id=?", (lid,), one=True)
    return jsonify(ok=True, status=l2["status"], last_price=l2["last_price"],
                   checked=_fmt(l2["checked_at"]))


@bp.get("/summary")
def summary():
    """采购汇总：供应商维度金额/件数、近 12 小时下单曲线、待人工下单积压。"""
    by_supplier = q("""SELECT supplier, COUNT(*) n, SUM(qty) pieces,
                       ROUND(SUM(amount),2) amount
                       FROM s1688_purchase_flow GROUP BY supplier
                       ORDER BY amount DESC LIMIT 10""")
    start = now() - 12 * 3600
    series = [0] * 12
    for r in q("""SELECT CAST((ordered_at-?)/3600 AS INT) h, COUNT(*) n
                  FROM s1688_purchase_flow WHERE ordered_at>=? GROUP BY h""", (start, start)):
        if 0 <= r["h"] < 12:
            series[r["h"]] = r["n"]
    manual = q("""SELECT COUNT(*) n, ROUND(COALESCE(SUM(amount),0),2) amount
                  FROM s1688_purchase_flow WHERE status='PENDING'""", one=True)
    outbound = q("""SELECT COUNT(*) n, ROUND(COALESCE(SUM(amount),0),2) amount
                    FROM s1688_purchase_flow WHERE status='OUTBOUND'""", one=True)
    total = q("SELECT COUNT(*) n, ROUND(COALESCE(SUM(amount),0),2) amount FROM s1688_purchase_flow",
              one=True)
    return jsonify(by_supplier=by_supplier, series=series,
                   manual_pending=manual, outbound=outbound, total=total)


@bp.post("/flows/<int:fid>/exception")
def flow_exception(fid):
    """记录异常原因（供应商缺货/质检不合格/物流丢件…），不改变状态，人工处置后可继续推进。"""
    f = q("SELECT * FROM s1688_purchase_flow WHERE id=?", (fid,), one=True)
    if not f:
        return jsonify(ok=False, msg="流转单不存在"), 404
    reason = ((request.get_json(silent=True) or {}).get("reason") or "").strip()
    if not reason:
        return jsonify(ok=False, msg="异常原因必填"), 400
    x("UPDATE s1688_purchase_flow SET exception=? WHERE id=?", (reason, fid))
    x("""INSERT INTO alerts(ts,level,atype,title,detail,status) VALUES(?,'MED','s1688_flow',?,?,'OPEN')""",
      (now(), f"1688采购异常：{f['platform_no']}",
       f"流转#{fid}（{f['status']}）异常：{reason}，1688单号 {f['ali_order_id'] or '未下单'}"))
    log_event("s1688", f"流转#{fid} 异常登记：{reason}")
    return jsonify(ok=True)


# ================================================================ 自动化 JOB

def scan_new_orders():
    """扫描 dropship 跨境店铺的已签核(AUDITED)订单 → 生成 1688 采购流转单。
    幂等：同一订单已有流转单则跳过；无货源绑定的明细写去重告警。
    金额阈值内自动下单（PENDING→ORDERED），超阈值留 PENDING 待人工。"""
    shop_ids = _dropship_shop_ids()
    if not shop_ids:
        return 0, 0
    cfg = _config()
    created = ordered = 0
    ph = ",".join("?" * len(shop_ids))
    for o in q(f"""SELECT * FROM orders WHERE status='AUDITED' AND shop_id IN ({ph})
                   AND id NOT IN (SELECT order_id FROM s1688_purchase_flow WHERE order_id IS NOT NULL)
                   ORDER BY id LIMIT 100""", tuple(shop_ids)):
        for it in q("SELECT * FROM order_items WHERE order_id=?", (o["id"],)):
            link = best_link(it["product_id"])
            if not link:
                p = q("SELECT sku FROM products WHERE id=?", (it["product_id"],), one=True)
                title = f"无货源绑定：{p['sku'] if p else it['product_id']}"
                if not q("SELECT id FROM alerts WHERE atype='s1688_nolink' AND status='OPEN' AND title=?",
                         (title,), one=True):    # 告警去重
                    x("""INSERT INTO alerts(ts,level,atype,title,detail,status)
                         VALUES(?,'HIGH','s1688_nolink',?,?,'OPEN')""",
                      (now(), title, f"订单 {o['platform_no']} 需采购但该 SKU 未绑定 1688 货源，"
                                     f"请到「1688货源→货源绑定」补绑后重扫"))
                continue
            buy_qty = max(it["qty"], link["moq"])    # 不足起订量按起订量采购，余量沉淀中转仓
            amount = round(buy_qty * link["cost"], 2)
            fid = x("""INSERT INTO s1688_purchase_flow(order_id,platform_no,product_id,link_id,
                       offer_id,sku_id,supplier,qty,unit_cost,amount,status,auto,created_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,'PENDING',1,?)""",
                    (o["id"], o["platform_no"], it["product_id"], link["id"], link["offer_id"],
                     link["sku_id"], link["supplier"], buy_qty, link["cost"], amount, now()))
            created += 1
            if amount <= cfg["auto_order_limit"]:
                err, _f = advance_flow(fid, src="自动")
                if not err:
                    ordered += 1
            else:
                x("UPDATE s1688_purchase_flow SET auto=0 WHERE id=?", (fid,))
                log_event("s1688", f"流转#{fid} 金额 ¥{amount} 超阈值 ¥{cfg['auto_order_limit']:.0f}，待人工下单")
    if created:
        log_event("s1688", f"扫描 dropship 订单生成 {created} 张采购流转单，自动下单 {ordered} 张")
    return created, ordered


def poll_flows():
    """轮询 1688 订单状态推进流转：已发货→CN_TRANSIT(取快递单号)，签收→到达中转仓入库；
    质检通过(QC_DONE)的单自动标记国际发货。mock 模式下状态随下单时间自动演进。"""
    c = _client()
    n = 0
    # 先快照三条泳道再推进：每次轮询每单最多前进一步，状态演进可观测、可回放
    ordered = q("SELECT * FROM s1688_purchase_flow WHERE status='ORDERED' AND ali_order_id IS NOT NULL")
    transit = q("SELECT * FROM s1688_purchase_flow WHERE status='CN_TRANSIT' AND ali_order_id IS NOT NULL")
    qc_done = q("SELECT * FROM s1688_purchase_flow WHERE status='QC_DONE'")
    for f in ordered:
        st = c.get_order_status(f["ali_order_id"])
        if st["status"] in ("waitbuyerreceive", "confirm_goods", "signed", "success"):
            err, _ = advance_flow(f["id"], tracking=st.get("logisticsNo"), src="轮询")
            n += 0 if err else 1
    for f in transit:
        st = c.get_order_status(f["ali_order_id"])
        if st["status"] in ("signed", "success", "confirm_goods"):
            err, _ = advance_flow(f["id"], src="轮询签收")
            n += 0 if err else 1
    for f in qc_done:
        err, _ = advance_flow(f["id"], src="质检后自动")
        n += 0 if err else 1
    return n


def check_supply():
    """断货预警：逐货源拉详情，检测下架与涨价（超过 price_up_warn_pct%）。
    mock 模式且开了 mock_flux 时，对详情注入小概率随机波动用于演示。"""
    cfg = _config()
    c = _client()
    n = 0
    for l in q("SELECT * FROM s1688_supply_links WHERE enabled=1"):
        detail = c.get_product_detail(l["offer_id"])
        if c.is_mock and cfg["mock_flux"]:
            roll = random.random()
            if roll < 0.03:
                detail = dict(detail, offline=True)
            elif roll < 0.10:
                detail = dict(detail, price=round(l["cost"] * random.uniform(1.08, 1.35), 2))
            else:
                detail = dict(detail, price=l["cost"])    # 大多数时候价稳
        n += _evaluate_link(l, detail, warn_pct=cfg["price_up_warn_pct"])
    return n


def _evaluate_link(link, detail, warn_pct=10):
    """单货源体检（纯函数化便于测试注入）：下架→OFFSHELF+HIGH 告警；
    涨价超阈值→PRICE_UP+MED 告警；恢复正常自动回 NORMAL。返回是否新增告警。"""
    alerted = 0
    price = float(detail.get("price") or link["cost"])
    p = q("SELECT sku FROM products WHERE id=?", (link["product_id"],), one=True)
    sku = p["sku"] if p else str(link["product_id"])
    if detail.get("offline"):
        if link["status"] != "OFFSHELF":
            x("UPDATE s1688_supply_links SET status='OFFSHELF', checked_at=? WHERE id=?",
              (now(), link["id"]))
            x("""INSERT INTO alerts(ts,level,atype,title,detail,status)
                 VALUES(?,'HIGH','s1688_supply',?,?,'OPEN')""",
              (now(), f"1688货源下架：{sku}",
               f"货源 #{link['offer_id']}（{link['supplier']}）已下架，"
               f"该 SKU 自动采购将切换备用货源；若无备用请立即补绑"))
            log_event("s1688", f"断货预警：{sku} 货源#{link['offer_id']} 下架")
            alerted = 1
    elif price > link["cost"] * (1 + warn_pct / 100.0):
        if link["status"] != "PRICE_UP":
            up = round((price - link["cost"]) * 100.0 / link["cost"], 1)
            x("UPDATE s1688_supply_links SET status='PRICE_UP', last_price=?, checked_at=? WHERE id=?",
              (price, now(), link["id"]))
            x("""INSERT INTO alerts(ts,level,atype,title,detail,status)
                 VALUES(?,'MED','s1688_supply',?,?,'OPEN')""",
              (now(), f"1688货源涨价：{sku} +{up}%",
               f"货源 #{link['offer_id']}（{link['supplier']}）报价 ¥{link['cost']}→¥{price}"
               f"（+{up}%），请评估调价或换源"))
            log_event("s1688", f"涨价预警：{sku} 货源#{link['offer_id']} ¥{link['cost']}→¥{price}")
            alerted = 1
    else:
        x("UPDATE s1688_supply_links SET status='NORMAL', last_price=?, checked_at=? WHERE id=?",
          (price, now(), link["id"]))
    return alerted


def _job_flow():
    if _config()["auto_scan"]:
        scan_new_orders()
        poll_flows()


def _job_supply():
    if _config()["auto_scan"]:
        check_supply()


JOBS = [("1688采购流转", 15, _job_flow), ("1688断货预警", 120, _job_supply)]


# ================================================================ 统计 / 配置 / 文档

@bp.get("/stats")
def stats():
    by_state = {st: 0 for st in STATES}
    for r in q("SELECT status, COUNT(*) n FROM s1688_purchase_flow GROUP BY status"):
        by_state[r["status"]] = r["n"]
    wh = q("""SELECT SUM(CASE WHEN qc_status='PENDING' THEN qty ELSE 0 END) pending,
              SUM(CASE WHEN qc_status='PASSED' THEN qty ELSE 0 END) passed
              FROM s1688_transit_wh""", one=True)
    links_n = q("SELECT COUNT(*) n FROM s1688_supply_links WHERE enabled=1", one=True)["n"]
    covered = q("SELECT COUNT(DISTINCT product_id) n FROM s1688_supply_links WHERE enabled=1",
                one=True)["n"]
    total_p = q("SELECT COUNT(*) n FROM products", one=True)["n"]
    alerts_open = q("SELECT COUNT(*) n FROM alerts WHERE atype LIKE 's1688%' AND status='OPEN'",
                    one=True)["n"]
    return jsonify(by_state=by_state, states=STATES,
                   wh_pending=wh["pending"] or 0, wh_passed=wh["passed"] or 0,
                   links=links_n, covered=covered, total_products=total_p,
                   alerts_open=alerts_open, dropship_shops=len(_dropship_shop_ids()),
                   mock=_client().is_mock, config=_config())


@bp.get("/alerts")
def alerts_list():
    rows = q("""SELECT * FROM alerts WHERE atype LIKE 's1688%'
                ORDER BY (status!='OPEN'), id DESC LIMIT 30""")
    for r in rows:
        r["time"] = _fmt(r["ts"])
    return jsonify(rows=rows)


@bp.get("/config")
def config_get():
    return jsonify(**_config(), pay_note=PAY_NOTE)


@bp.post("/config")
def config_set():
    d = request.get_json(force=True) or {}
    cfg = _config()
    if "auto_order_limit" in d:
        try:
            v = float(d["auto_order_limit"])
        except (TypeError, ValueError):
            return jsonify(ok=False, msg="auto_order_limit 必须是数字"), 400
        if v < 0:
            return jsonify(ok=False, msg="auto_order_limit 不能为负"), 400
        cfg["auto_order_limit"] = v
    if "price_up_warn_pct" in d:
        try:
            v = float(d["price_up_warn_pct"])
        except (TypeError, ValueError):
            return jsonify(ok=False, msg="price_up_warn_pct 必须是数字"), 400
        if not 1 <= v <= 100:
            return jsonify(ok=False, msg="price_up_warn_pct 取值 1~100"), 400
        cfg["price_up_warn_pct"] = v
    if "auto_scan" in d:
        cfg["auto_scan"] = bool(d["auto_scan"])
    if "mock_flux" in d:
        cfg["mock_flux"] = bool(d["mock_flux"])
    set_setting("s1688_config", cfg)
    log_event("s1688", f"1688配置更新：自动下单阈值 ¥{cfg['auto_order_limit']:.0f}，"
                       f"涨价预警 {cfg['price_up_warn_pct']}%，自动扫描{'开' if cfg['auto_scan'] else '关'}")
    return jsonify(ok=True, **cfg)


# ================================================================ 1688 开放平台凭据

CRED_FIELDS = ("app_key", "app_secret", "access_token", "refresh_token", "redirect_uri")


@bp.get("/credentials")
def cred_get():
    """1688 接入状态：密钥一律脱敏（前2+***+后2），永不返回明文。"""
    cfg = load_credentials()
    return jsonify(ok=True,
                   mock=build_client().is_mock,
                   configured=bool(cfg.get("app_key") and cfg.get("app_secret")),
                   token_ready=bool(cfg.get("access_token")),
                   credentials=masked_credentials(),
                   pay_note=PAY_NOTE)


@bp.post("/credentials")
def cred_set():
    """保存自研应用凭证（app_key / app_secret）。

    约定：某字段传空字符串 = 清空该字段；clear=true = 全部清空回到 mock。
    access_token/refresh_token 请走 /credentials/token 用授权码换取，不手工填写。
    """
    d = request.get_json(force=True) or {}
    if d.get("clear"):
        clear_credentials()
        log_event("s1688", "1688 凭证已清空，回到 mock 模式")
        return jsonify(ok=True, mock=True, msg="已清空")
    cfg = load_credentials()
    for k in CRED_FIELDS:
        if k in d:
            v = str(d.get(k) or "").strip()
            if v:
                cfg[k] = v
            else:
                cfg.pop(k, None)
    if not cfg.get("app_key") or not cfg.get("app_secret"):
        return jsonify(ok=False, msg="app_key 与 app_secret 必填（缺一不可，缺失则保持 mock）"), 400
    save_credentials(cfg)
    log_event("s1688", "1688 应用凭证已更新（vault 加密存储）")
    return jsonify(ok=True, configured=True, mock=build_client().is_mock,
                   token_ready=bool(cfg.get("access_token")))


@bp.get("/credentials/oauth_url")
def cred_oauth_url():
    """生成买家账号授权链接。redirect_uri 必须与开放平台应用里登记的回调地址完全一致。"""
    cfg = load_credentials()
    if not cfg.get("app_key"):
        return jsonify(ok=False, msg="请先配置 app_key"), 400
    redirect = (request.args.get("redirect_uri") or cfg.get("redirect_uri") or "").strip()
    if not redirect:
        return jsonify(ok=False, msg="缺少 redirect_uri（须与应用登记的回调地址一致）"), 400
    return jsonify(ok=True, url=authorize_url(cfg["app_key"], redirect),
                   hint="浏览器打开该链接登录 1688 授权，回调地址会带 code 参数，"
                        "再 POST /api/s1688/credentials/token 换取令牌")


@bp.post("/credentials/token")
def cred_token():
    """授权码换令牌：body {code, redirect_uri}。成功后即脱离 mock，走真实 1688 API。"""
    d = request.get_json(force=True) or {}
    code = str(d.get("code") or "").strip()
    if not code:
        return jsonify(ok=False, msg="授权码 code 必填"), 400
    cfg = load_credentials()
    if not (cfg.get("app_key") and cfg.get("app_secret")):
        return jsonify(ok=False, msg="请先配置 app_key / app_secret"), 400
    redirect = str(d.get("redirect_uri") or cfg.get("redirect_uri") or "").strip()
    try:
        tok = exchange_token(cfg["app_key"], cfg["app_secret"], code, redirect)
    except Exception as e:
        return jsonify(ok=False, msg=f"换取令牌失败：{type(e).__name__}: {e}"), 400
    store_token_token(tok, extra={"redirect_uri": redirect})
    log_event("s1688", "1688 授权完成，已切换到真实 API 模式")
    return jsonify(ok=True, mock=False, expires_in=tok.get("expires_in"),
                   owner=tok.get("resource_owner"))


# ================================================================ 演示数据

DEMO_LINKS = [
    # (本地SKU, offer后缀, 供应商, 成本折扣, 起订量, 主推)
    ("SKU-T001", "8001", "杭州四季青服饰一件代发", 0.72, 2, 1),
    ("SKU-T001", "8002", "义乌市百汇日用品厂", 0.66, 50, 0),     # 更便宜但高起订：比价演示
    ("SKU-D201", "8101", "深圳华强北数码批发行", 0.80, 2, 1),
    ("SKU-D202", "8102", "深圳华强北数码批发行", 0.78, 10, 0),
    ("SKU-B301", "8201", "广州白云美妆源头工厂", 0.70, 10, 1),
    ("SKU-H101", "8301", "佛山南海家居用品公司", 0.75, 2, 0),
]


def seed_demo():
    """演示数据（分段幂等）：1 家 dropship 跨境店 + 6 条货源绑定（含同 SKU 双货源比价样本）
    + 3 张不同状态流转单 + 中转仓期初库存（与流水守恒一致）。"""
    if not q("SELECT id FROM shops WHERE code='CB1688'", one=True):
        x("""INSERT INTO shops(code,name,platform,adapter,enabled,config_json)
             VALUES('CB1688','TikTok Shop 美区（无货源）','TikTok','mock',1,?)""",
          (enc_config({"order_rate": 1, "commission_rate": 0.08,
                       "sourcing_mode": "dropship"}),))
        log_event("s1688", "跨境无货源店铺 CB1688 已接入（sourcing_mode=dropship）")
    if not q("SELECT id FROM s1688_supply_links LIMIT 1", one=True):
        for sku, suffix, supplier, disc, moq, primary in DEMO_LINKS:
            p = q("SELECT id, cost FROM products WHERE sku=?", (sku,), one=True)
            if not p:
                continue
            cost = round(p["cost"] * disc, 2)
            x("""INSERT INTO s1688_supply_links(product_id,offer_id,sku_id,supplier,cost,moq,url,
                 is_primary,created_at,last_price)
                 VALUES(?,?,?,?,?,?,?,?,?,?)""",
              (p["id"], f"66{suffix}882{suffix}", f"sku-{suffix}-0", supplier, cost, moq,
               f"https://detail.1688.com/offer/66{suffix}882{suffix}.html",
               primary, now(), cost))
        log_event("s1688", f"演示货源绑定 {len(DEMO_LINKS)} 条（含同 SKU 多货源比价样本）")
    if not q("SELECT id FROM s1688_purchase_flow LIMIT 1", one=True):
        demo = [("DEMO-CB-1001", "SKU-T001", 2, "ORDERED"),
                ("DEMO-CB-1002", "SKU-D201", 1, "CN_TRANSIT"),
                ("DEMO-CB-1003", "SKU-B301", 10, "ARRIVED_TRANSIT")]
        for pno, sku, qty, st in demo:
            p = q("SELECT id FROM products WHERE sku=?", (sku,), one=True)
            link = best_link(p["id"]) if p else None
            if not link:
                continue
            buy_qty = max(qty, link["moq"])
            fid = x("""INSERT INTO s1688_purchase_flow(order_id,platform_no,product_id,link_id,
                       offer_id,sku_id,supplier,qty,unit_cost,amount,status,auto,created_at,
                       ali_order_id,cn_tracking_no,ordered_at,transit_at,arrived_at)
                       VALUES(NULL,?,?,?,?,?,?,?,?,?,?,1,?,?,?,?,?,?)""",
                    (pno, p["id"], link["id"], link["offer_id"], link["sku_id"], link["supplier"],
                     buy_qty, link["cost"], round(buy_qty * link["cost"], 2), st, now(),
                     f"MODEMO{fid_suffix(pno)}",
                     f"YT88{fid_suffix(pno):08d}" if st != "ORDERED" else None,
                     now() - 600,
                     now() - 300 if st in ("CN_TRANSIT", "ARRIVED_TRANSIT") else None,
                     now() - 60 if st == "ARRIVED_TRANSIT" else None))
            if st == "ARRIVED_TRANSIT":   # 到货单同步入中转仓，保持流水守恒
                _wh_change(p["id"], "PENDING", buy_qty, f"流转#{fid} 到货入库（演示）")
        log_event("s1688", "演示流转单 3 张（已下单/国内在途/到达中转仓）")


def fid_suffix(pno):
    """演示单号派生稳定数字后缀（CRC32，跨进程确定）。"""
    return zlib.crc32(str(pno).encode("utf-8")) % 10 ** 8
