"""物流管理：承运商管理 / 运费模板计价 / 智能选快递 / 轨迹模拟 / 异常监控 / 物流分析。
只读核心 orders 表；本模块数据全部落在 logistics_* 前缀表；异常通过 alerts 表上报。
"""
import json, math, time, random
from flask import Blueprint, request, jsonify
from ..db import q, x, now, log_event, get_setting, set_setting

MODULE = {"key": "logistics", "label": "物流管理", "icon": "🚚", "order": 18}

REGIONS = ["华东", "华南", "华北", "西南"]
STAGES = ["揽收", "干线运输", "到达网点", "派送中", "签收"]
STAGE_INFO = {
    "揽收": "快件已被揽收，等待发往分拨中心",
    "干线运输": "快件已到达分拨中心，正在干线运输",
    "到达网点": "快件已到达派送网点，准备派送",
    "派送中": "快递员正在派送途中，请保持电话畅通",
    "签收": "快件已签收，感谢使用",
}
REGION_HUB = {"华东": "上海青浦", "华南": "广州白云", "华北": "北京顺义", "西南": "成都双流"}


def _stage_info(node, region):
    """轨迹文案：干线/网点节点带上区域分拨中心名称，更接近真实轨迹"""
    hub = REGION_HUB.get(region, "区域")
    if node == "干线运输":
        return f"快件已到达{hub}分拨中心，正在干线运输"
    if node == "到达网点":
        return f"快件已由{hub}分拨中心发出，到达派送网点"
    return STAGE_INFO[node]
DEFAULT_STRATEGY = {"mode": "cheapest"}                    # cheapest=最便宜 / fastest=时效优先
DEFAULT_THRESHOLDS = {"stall_sec": 180, "timeout_sec": 900}  # 滞留阈值 / 超时未签收阈值（秒，演示尺度）

PROVINCE_REGION = {  # 地址省份 → 计费区域（订单 region 缺失/非法时兜底解析）
    "华东": ["上海", "江苏", "浙江", "安徽", "江西", "山东"],
    "华南": ["广东", "广西", "海南", "福建", "深圳", "广州"],
    "华北": ["北京", "天津", "河北", "山西", "内蒙古"],
    "西南": ["四川", "重庆", "云南", "贵州", "西藏", "成都"],
}


def infer_region(address):
    """从收货地址解析计费区域；未命中省份关键词时默认华东"""
    addr = address or ""
    for region, keys in PROVINCE_REGION.items():
        if any(k in addr for k in keys):
            return region
    return "华东"

SCHEMA = """
CREATE TABLE IF NOT EXISTS logistics_carriers(
  id INTEGER PRIMARY KEY, code TEXT UNIQUE, name TEXT,
  avg_hours REAL DEFAULT 48, enabled INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS logistics_freight_rules(
  id INTEGER PRIMARY KEY, carrier_id INTEGER, region TEXT,
  first_weight REAL DEFAULT 1.0, first_fee REAL DEFAULT 8.0,
  cont_weight REAL DEFAULT 1.0, cont_fee REAL DEFAULT 3.0,
  UNIQUE(carrier_id, region));
CREATE TABLE IF NOT EXISTS logistics_shipments(
  id INTEGER PRIMARY KEY, order_id INTEGER UNIQUE, waybill TEXT, carrier_id INTEGER,
  region TEXT, bill_weight REAL, fee REAL, eta_hours REAL,
  status TEXT DEFAULT 'IN_TRANSIT', exception_reason TEXT, urged INTEGER DEFAULT 0,
  node_idx INTEGER DEFAULT 0, node_at REAL, created_at REAL, signed_at REAL);
CREATE INDEX IF NOT EXISTS idx_logistics_ship_status ON logistics_shipments(status);
CREATE TABLE IF NOT EXISTS logistics_tracks(
  id INTEGER PRIMARY KEY, shipment_id INTEGER, node TEXT, info TEXT, ts REAL);
CREATE INDEX IF NOT EXISTS idx_logistics_tracks_sid ON logistics_tracks(shipment_id);
CREATE TABLE IF NOT EXISTS logistics_waybill_pools(
  id INTEGER PRIMARY KEY, carrier_id INTEGER, prefix TEXT,
  start_no INTEGER, end_no INTEGER, next_no INTEGER, created_at REAL);
CREATE TABLE IF NOT EXISTS logistics_claims(
  id INTEGER PRIMARY KEY, shipment_id INTEGER, amount REAL, reason TEXT,
  status TEXT DEFAULT 'PENDING', created_at REAL, resolved_at REAL);
CREATE TABLE IF NOT EXISTS logistics_batches(
  id INTEGER PRIMARY KEY, batch_no TEXT UNIQUE, carrier_id INTEGER,
  n INTEGER, total_weight REAL, total_fee REAL, created_at REAL);
CREATE TABLE IF NOT EXISTS logistics_batch_items(
  batch_id INTEGER, shipment_id INTEGER UNIQUE);
CREATE TABLE IF NOT EXISTS logistics_bill_checks(
  id INTEGER PRIMARY KEY, shipment_id INTEGER UNIQUE, billed REAL, expected REAL,
  diff REAL, status TEXT, created_at REAL);
"""

bp = Blueprint("m_logistics", __name__, url_prefix="/api/logistics")


# ---------------------------------------------------------------- 计价核心
def calc_fee(rule, weight):
    """首重/续重计价：不足首重按首重计；超出部分按续重单位向上取整计费"""
    w = max(0.1, float(weight))
    if w <= rule["first_weight"] + 1e-9:
        return round(rule["first_fee"], 2)
    extra = w - rule["first_weight"]
    units = math.ceil(extra / rule["cont_weight"] - 1e-9)
    return round(rule["first_fee"] + units * rule["cont_fee"], 2)


def bill_weight_of(actual):
    """计费重：实际重量向上取整到 0.1kg，最低 0.1kg"""
    return max(0.1, math.ceil(max(0.0, float(actual)) * 10 - 1e-9) / 10)


def get_quotes(weight, region):
    """报价对比：所有启用承运商在该区域的报价（无该区域模板的承运商不参与）"""
    rows = q("""SELECT c.id carrier_id, c.code, c.name, c.avg_hours, r.first_weight, r.first_fee,
                       r.cont_weight, r.cont_fee
                FROM logistics_carriers c JOIN logistics_freight_rules r ON r.carrier_id=c.id
                WHERE c.enabled=1 AND r.region=?""", (region,))
    w = bill_weight_of(weight)
    quotes = [{"carrier_id": r["carrier_id"], "code": r["code"], "name": r["name"],
               "avg_hours": r["avg_hours"], "bill_weight": w, "fee": calc_fee(r, w),
               "first": f'{r["first_weight"]}kg/{r["first_fee"]}元',
               "cont": f'{r["cont_weight"]}kg/{r["cont_fee"]}元'} for r in rows]
    return sorted(quotes, key=lambda a: (a["fee"], a["avg_hours"]))


def pick_carrier(weight, region, mode="cheapest"):
    """选快递：区域指定承运商优先（须启用且有该区域模板），否则按策略比选"""
    quotes = get_quotes(weight, region)
    if not quotes:
        return None
    prefs = get_setting("logistics_region_pref", {}) or {}
    forced = [a for a in quotes if a["code"] == prefs.get(region)]
    if forced:
        return forced[0]
    if mode == "fastest":
        return min(quotes, key=lambda a: (a["avg_hours"], a["fee"]))
    return quotes[0]  # 已按 (fee, avg_hours) 升序


def issue_waybill(carrier_id, code):
    """电子面单取号：从承运商号段顺序取号；号段耗尽/低水位写告警，无号段时回退随机号"""
    pool = q("""SELECT * FROM logistics_waybill_pools WHERE carrier_id=? AND next_no<=end_no
                ORDER BY id LIMIT 1""", (carrier_id,), one=True)
    if not pool:
        return f"{code}{random.randint(10**11, 10**12 - 1)}"
    no = pool["next_no"]
    x("UPDATE logistics_waybill_pools SET next_no=next_no+1 WHERE id=?", (pool["id"],))
    remaining = pool["end_no"] - no  # 本次取号后剩余
    if remaining == 0:
        x("INSERT INTO alerts(ts,level,atype,title,detail,status) VALUES(?,?,?,?,?,'OPEN')",
          (now(), "HIGH", "logistics", f"承运商 {code} 电子面单号段已耗尽",
           f"号段 {pool['prefix']}{pool['start_no']}-{pool['end_no']} 用完，请及时补充，否则将使用临时单号"))
    elif remaining == 50:
        x("INSERT INTO alerts(ts,level,atype,title,detail,status) VALUES(?,?,?,?,?,'OPEN')",
          (now(), "MED", "logistics", f"承运商 {code} 面单号段低水位",
           f"号段 {pool['prefix']}{pool['start_no']}-{pool['end_no']} 仅剩 50 个可用单号"))
    return f"{pool['prefix']}{no}"


def order_weight(order_id):
    r = q("""SELECT COALESCE(SUM(oi.qty * p.weight), 0) w FROM order_items oi
             JOIN products p ON p.id=oi.product_id WHERE oi.order_id=?""", (order_id,), one=True)
    return r["w"] if r and r["w"] else 0.3  # 无明细按最小默认重量


# ---------------------------------------------------------------- 定时任务
def assign_shipments():
    """智能选快递：为每笔已发货订单补记承运商与运费（幂等：order_id 唯一）"""
    mode = (get_setting("logistics_strategy", DEFAULT_STRATEGY) or DEFAULT_STRATEGY).get("mode", "cheapest")
    n = 0
    for o in q("""SELECT o.* FROM orders o WHERE o.status IN ('SHIPPED','DELIVERED')
                  AND NOT EXISTS(SELECT 1 FROM logistics_shipments s WHERE s.order_id=o.id)
                  ORDER BY o.id LIMIT 100"""):
        region = o["region"] if o["region"] in REGIONS else infer_region(o["address"])
        w = bill_weight_of(order_weight(o["id"]))
        best = pick_carrier(w, region, mode)
        if not best:
            continue
        waybill = issue_waybill(best["carrier_id"], best["code"])  # 从承运商号段取电子面单号
        t = now()
        sid = x("""INSERT INTO logistics_shipments(order_id,waybill,carrier_id,region,bill_weight,
                   fee,eta_hours,status,node_idx,node_at,created_at)
                   VALUES(?,?,?,?,?,?,?,'IN_TRANSIT',0,?,?)""",
                (o["id"], waybill, best["carrier_id"], region, w, best["fee"], best["avg_hours"], t, t))
        x("INSERT INTO logistics_tracks(shipment_id,node,info,ts) VALUES(?,?,?,?)",
          (sid, STAGES[0], f'【{best["name"]}】{STAGE_INFO[STAGES[0]]}', t))
        n += 1
    if n:
        log_event("logistics", f"智能选快递（{'时效优先' if mode == 'fastest' else '最便宜'}）补记 {n} 个包裹运单")
    return n


def _node_dwell(eta_hours):
    """演示尺度：每个节点停留秒数与承运商标称时效正相关（时效越快推进越快）"""
    return 12 + min(60, float(eta_hours or 48))


def advance_tracks():
    """轨迹推进：揽收→干线→网点→派送中→签收；最后一步与 orders 签收状态呼应（只读）"""
    n = 0
    t = now()
    for s in q("SELECT * FROM logistics_shipments WHERE status IN ('IN_TRANSIT','EXCEPTION') AND node_idx < ?",
               (len(STAGES) - 1,)):
        dwell = _node_dwell(s["eta_hours"])
        ready = t - (s["node_at"] or s["created_at"]) >= dwell
        if s["node_idx"] == len(STAGES) - 2:  # 派送中→签收：订单已签收则立即呼应，否则等停留期满
            o = q("SELECT status FROM orders WHERE id=?", (s["order_id"],), one=True)
            if not ready and not (o and o["status"] == "DELIVERED"):
                continue
        elif not ready:
            continue
        idx = s["node_idx"] + 1
        node = STAGES[idx]
        x("INSERT INTO logistics_tracks(shipment_id,node,info,ts) VALUES(?,?,?,?)",
          (s["id"], node, _stage_info(node, s["region"]), t))
        if idx == len(STAGES) - 1:
            x("UPDATE logistics_shipments SET node_idx=?, node_at=?, status='SIGNED', signed_at=? WHERE id=?",
              (idx, t, t, s["id"]))
        else:
            x("UPDATE logistics_shipments SET node_idx=?, node_at=? WHERE id=?", (idx, t, s["id"]))
        n += 1
    return n


def monitor_exceptions():
    """异常监控：节点滞留 / 超时未签收 → 标异常并写 alerts（每个包裹只标一次）"""
    th = get_setting("logistics_thresholds", DEFAULT_THRESHOLDS) or DEFAULT_THRESHOLDS
    stall = float(th.get("stall_sec", 180))
    timeout = float(th.get("timeout_sec", 900))
    t = now()
    n = 0
    for s in q("SELECT * FROM logistics_shipments WHERE status='IN_TRANSIT'"):
        wb, reason = s["waybill"], None
        if t - s["created_at"] > timeout:
            reason, level = f"超时未签收：在途已超 {int(timeout)} 秒", "HIGH"
        elif t - (s["node_at"] or s["created_at"]) > stall:
            reason, level = f"{STAGES[s['node_idx']]}节点滞留超 {int(stall)} 秒", "MED"
        if not reason:
            continue
        x("UPDATE logistics_shipments SET status='EXCEPTION', exception_reason=? WHERE id=?", (reason, s["id"]))
        x("INSERT INTO alerts(ts,level,atype,title,detail,status) VALUES(?,?,?,?,?,'OPEN')",
          (t, level, "logistics", f"物流异常：运单 {wb}", reason))
        log_event("logistics", f"运单 {wb} 标记异常：{reason}")
        n += 1
    return n


def reconcile_shipment(shipment_id, expected, billed):
    """单票运费核对：承运商账单金额 vs 我方模板计价；差异写核对表并告警。幂等：shipment 唯一"""
    if q("SELECT id FROM logistics_bill_checks WHERE shipment_id=?", (shipment_id,), one=True):
        return None
    diff = round(billed - expected, 2)
    st = "MATCH" if abs(diff) < 0.01 else "DIFF"
    x("""INSERT INTO logistics_bill_checks(shipment_id,billed,expected,diff,status,created_at)
         VALUES(?,?,?,?,?,?)""", (shipment_id, round(billed, 2), round(expected, 2), diff, st, now()))
    if st == "DIFF":
        s = q("SELECT waybill FROM logistics_shipments WHERE id=?", (shipment_id,), one=True)
        x("INSERT INTO alerts(ts,level,atype,title,detail,status) VALUES(?,?,?,?,?,'OPEN')",
          (now(), "MED", "logistics", f"运费对账差异：运单 {s['waybill'] if s else shipment_id}",
           f"承运商账单 ¥{round(billed, 2)}，模板应收 ¥{round(expected, 2)}，差异 ¥{diff}"))
        log_event("logistics", f"运费对账发现差异 ¥{diff}（运单 {s['waybill'] if s else shipment_id}）")
    return st


def reconcile_bills():
    """运费对账任务：对已签收且未核对的包裹拉取（模拟）承运商账单逐票核对，约 6% 概率超收"""
    n = 0
    for s in q("""SELECT s.id, s.fee FROM logistics_shipments s
                  WHERE s.status='SIGNED'
                  AND NOT EXISTS(SELECT 1 FROM logistics_bill_checks b WHERE b.shipment_id=s.id)
                  LIMIT 100"""):
        billed = s["fee"] if random.random() > 0.06 else round(s["fee"] + random.choice([0.5, 1.0, 2.0]), 2)
        if reconcile_shipment(s["id"], s["fee"], billed):
            n += 1
    return n


def run_all_jobs():
    return {"assigned": assign_shipments(), "advanced": advance_tracks(),
            "exceptions": monitor_exceptions(), "reconciled": reconcile_bills()}


JOBS = [
    ("物流-智能选快递", 10, assign_shipments),
    ("物流-轨迹推进", 8, advance_tracks),
    ("物流-异常监控", 12, monitor_exceptions),
    ("物流-运费对账", 20, reconcile_bills),
]


# ---------------------------------------------------------------- 承运商管理
@bp.get("/carriers")
def carriers_list():
    rows = q("""SELECT c.*, (SELECT COUNT(*) FROM logistics_shipments s WHERE s.carrier_id=c.id) n_ship,
                (SELECT COUNT(*) FROM logistics_freight_rules r WHERE r.carrier_id=c.id) n_rule
                FROM logistics_carriers c ORDER BY c.id""")
    return jsonify(rows=rows)


@bp.post("/carriers")
def carriers_add():
    d = request.get_json(force=True) or {}
    code, name = (d.get("code") or "").strip().upper(), (d.get("name") or "").strip()
    if not code or not name:
        return jsonify(ok=False, msg="编码与名称必填")
    if q("SELECT id FROM logistics_carriers WHERE code=?", (code,), one=True):
        return jsonify(ok=False, msg=f"编码 {code} 已存在")
    try:
        avg_hours = max(1.0, float(d.get("avg_hours", 48)))
    except (TypeError, ValueError):
        return jsonify(ok=False, msg="时效必须为数字")
    cid = x("INSERT INTO logistics_carriers(code,name,avg_hours,enabled) VALUES(?,?,?,1)", (code, name, avg_hours))
    log_event("logistics", f"新增承运商 {name}（{code}），时效均值 {avg_hours} 小时")
    return jsonify(ok=True, id=cid)


@bp.post("/carriers/<int:cid>")
def carriers_update(cid):
    c = q("SELECT * FROM logistics_carriers WHERE id=?", (cid,), one=True)
    if not c:
        return jsonify(ok=False, msg="承运商不存在")
    d = request.get_json(force=True) or {}
    name = (d.get("name") or c["name"]).strip() or c["name"]
    try:
        avg_hours = max(1.0, float(d.get("avg_hours", c["avg_hours"])))
    except (TypeError, ValueError):
        return jsonify(ok=False, msg="时效必须为数字")
    x("UPDATE logistics_carriers SET name=?, avg_hours=? WHERE id=?", (name, avg_hours, cid))
    log_event("logistics", f"更新承运商 {name}：时效均值 {avg_hours} 小时")
    return jsonify(ok=True)


@bp.post("/carriers/<int:cid>/toggle")
def carriers_toggle(cid):
    c = q("SELECT * FROM logistics_carriers WHERE id=?", (cid,), one=True)
    if not c:
        return jsonify(ok=False, msg="承运商不存在")
    nv = 0 if c["enabled"] else 1
    x("UPDATE logistics_carriers SET enabled=? WHERE id=?", (nv, cid))
    log_event("logistics", f"承运商 {c['name']} 已{'启用' if nv else '停用'}")
    return jsonify(ok=True, enabled=nv)


@bp.post("/carriers/<int:cid>/delete")
def carriers_delete(cid):
    c = q("SELECT * FROM logistics_carriers WHERE id=?", (cid,), one=True)
    if not c:
        return jsonify(ok=False, msg="承运商不存在")
    used = q("SELECT COUNT(*) n FROM logistics_shipments WHERE carrier_id=?", (cid,), one=True)["n"]
    if used:
        return jsonify(ok=False, msg=f"已有 {used} 个包裹使用该承运商，只能停用不能删除")
    x("DELETE FROM logistics_freight_rules WHERE carrier_id=?", (cid,))
    x("DELETE FROM logistics_waybill_pools WHERE carrier_id=?", (cid,))
    x("DELETE FROM logistics_carriers WHERE id=?", (cid,))
    log_event("logistics", f"删除承运商 {c['name']}（含其运费模板与面单号段）")
    return jsonify(ok=True)


# ---------------------------------------------------------------- 电子面单号段
@bp.get("/pools")
def pools_list():
    rows = q("""SELECT p.*, c.code, c.name carrier_name FROM logistics_waybill_pools p
                JOIN logistics_carriers c ON c.id=p.carrier_id ORDER BY p.id""")
    for r in rows:
        r["total"] = r["end_no"] - r["start_no"] + 1
        r["remaining"] = max(0, r["end_no"] - r["next_no"] + 1)
        r["used_pct"] = round((r["total"] - r["remaining"]) * 100.0 / r["total"], 1) if r["total"] else 0
    return jsonify(rows=rows)


@bp.post("/pools")
def pools_add():
    d = request.get_json(force=True) or {}
    c = q("SELECT * FROM logistics_carriers WHERE id=?", (d.get("carrier_id"),), one=True)
    if not c:
        return jsonify(ok=False, msg="承运商不存在")
    prefix = (d.get("prefix") or c["code"]).strip().upper()
    try:
        start_no, count = int(d.get("start_no", 0)), int(d.get("count", 0))
    except (TypeError, ValueError):
        return jsonify(ok=False, msg="起始单号与数量必须为整数")
    if start_no <= 0 or count <= 0:
        return jsonify(ok=False, msg="起始单号与数量必须为正整数")
    pid = x("""INSERT INTO logistics_waybill_pools(carrier_id,prefix,start_no,end_no,next_no,created_at)
               VALUES(?,?,?,?,?,?)""", (c["id"], prefix, start_no, start_no + count - 1, start_no, now()))
    log_event("logistics", f"承运商 {c['name']} 新增面单号段 {prefix}{start_no} 起共 {count} 个")
    return jsonify(ok=True, id=pid)


# ---------------------------------------------------------------- 运费模板
@bp.get("/freight")
def freight_list():
    rows = q("""SELECT r.*, c.code, c.name carrier_name, c.enabled FROM logistics_freight_rules r
                JOIN logistics_carriers c ON c.id=r.carrier_id ORDER BY c.id, r.region""")
    return jsonify(rows=rows, regions=REGIONS)


@bp.post("/freight/save")
def freight_save():
    d = request.get_json(force=True) or {}
    cid, region = d.get("carrier_id"), d.get("region")
    if not q("SELECT id FROM logistics_carriers WHERE id=?", (cid,), one=True):
        return jsonify(ok=False, msg="承运商不存在")
    if region not in REGIONS:
        return jsonify(ok=False, msg=f"区域必须是 {'/'.join(REGIONS)}")
    try:
        fw, ff = float(d["first_weight"]), float(d["first_fee"])
        cw, cf = float(d["cont_weight"]), float(d["cont_fee"])
    except (KeyError, TypeError, ValueError):
        return jsonify(ok=False, msg="首重/续重四项计价参数必须为数字")
    if fw <= 0 or cw <= 0 or ff < 0 or cf < 0:
        return jsonify(ok=False, msg="重量必须为正数，费用不能为负")
    x("""INSERT INTO logistics_freight_rules(carrier_id,region,first_weight,first_fee,cont_weight,cont_fee)
         VALUES(?,?,?,?,?,?) ON CONFLICT(carrier_id,region) DO UPDATE SET
         first_weight=excluded.first_weight, first_fee=excluded.first_fee,
         cont_weight=excluded.cont_weight, cont_fee=excluded.cont_fee""",
      (cid, region, round(fw, 2), round(ff, 2), round(cw, 2), round(cf, 2)))
    log_event("logistics", f"运费模板更新：承运商#{cid} {region} 首重{fw}kg/{ff}元 续重{cw}kg/{cf}元")
    return jsonify(ok=True)


@bp.post("/quote")
def quote():
    d = request.get_json(force=True) or {}
    try:
        weight = float(d.get("weight", 1))
    except (TypeError, ValueError):
        return jsonify(ok=False, msg="重量必须为数字")
    region = d.get("region", "华东")
    if region not in REGIONS:
        return jsonify(ok=False, msg=f"区域必须是 {'/'.join(REGIONS)}")
    rows = get_quotes(weight, region)
    return jsonify(ok=True, rows=rows, bill_weight=bill_weight_of(weight), region=region)


# ---------------------------------------------------------------- 策略与阈值
@bp.get("/config")
def config_get():
    return jsonify(strategy=get_setting("logistics_strategy", DEFAULT_STRATEGY) or DEFAULT_STRATEGY,
                   thresholds=get_setting("logistics_thresholds", DEFAULT_THRESHOLDS) or DEFAULT_THRESHOLDS,
                   region_pref=get_setting("logistics_region_pref", {}) or {})


@bp.post("/config")
def config_set():
    d = request.get_json(force=True) or {}
    if "mode" in d:
        if d["mode"] not in ("cheapest", "fastest"):
            return jsonify(ok=False, msg="策略只支持 cheapest / fastest")
        set_setting("logistics_strategy", {"mode": d["mode"]})
        log_event("logistics", f"选快递策略切换为：{'时效优先' if d['mode'] == 'fastest' else '默认最便宜'}")
    if "stall_sec" in d or "timeout_sec" in d:
        cur = get_setting("logistics_thresholds", DEFAULT_THRESHOLDS) or dict(DEFAULT_THRESHOLDS)
        try:
            if "stall_sec" in d:
                cur["stall_sec"] = max(10, int(d["stall_sec"]))
            if "timeout_sec" in d:
                cur["timeout_sec"] = max(30, int(d["timeout_sec"]))
        except (TypeError, ValueError):
            return jsonify(ok=False, msg="阈值必须为整数秒")
        set_setting("logistics_thresholds", cur)
        log_event("logistics", f"异常阈值更新：滞留 {cur['stall_sec']}s / 超时 {cur['timeout_sec']}s")
    if "region_pref" in d:
        pref = d["region_pref"] or {}
        if not isinstance(pref, dict):
            return jsonify(ok=False, msg="region_pref 必须为 区域→承运商编码 映射")
        clean = {}
        for region, code in pref.items():
            if region not in REGIONS:
                return jsonify(ok=False, msg=f"未知区域：{region}")
            if not code:
                continue  # 空值 = 不指定
            if not q("SELECT id FROM logistics_carriers WHERE code=?", (code,), one=True):
                return jsonify(ok=False, msg=f"承运商编码不存在：{code}")
            clean[region] = code
        set_setting("logistics_region_pref", clean)
        log_event("logistics", "区域指定承运商更新：" +
                  ("、".join(f"{k}→{v}" for k, v in clean.items()) if clean else "全部不指定"))
    return jsonify(ok=True)


# ---------------------------------------------------------------- 包裹与轨迹
def _fmt(ts):
    return time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else "-"


@bp.get("/shipments")
def shipments_list():
    status = request.args.get("status", "")
    kw = (request.args.get("kw") or "").strip()
    carrier = request.args.get("carrier", "")
    page = max(1, int(request.args.get("page", 1) or 1))
    size = 15
    where, args = ["1=1"], []
    if status:
        where.append("s.status=?")
        args.append(status)
    if carrier:
        where.append("s.carrier_id=?")
        args.append(int(carrier))
    if kw:
        where.append("(s.waybill LIKE ? OR o.platform_no LIKE ?)")
        args += [f"%{kw}%", f"%{kw}%"]
    cond = " AND ".join(where)
    total = q(f"""SELECT COUNT(*) n FROM logistics_shipments s
                  LEFT JOIN orders o ON o.id=s.order_id WHERE {cond}""", tuple(args), one=True)["n"]
    rows = q(f"""SELECT s.*, c.name carrier_name, c.code carrier_code,
                 o.platform_no, o.receiver, o.status order_status
                 FROM logistics_shipments s
                 LEFT JOIN logistics_carriers c ON c.id=s.carrier_id
                 LEFT JOIN orders o ON o.id=s.order_id
                 WHERE {cond} ORDER BY s.id DESC LIMIT ? OFFSET ?""",
             tuple(args) + (size, (page - 1) * size))
    for r in rows:
        r["node"] = STAGES[min(r["node_idx"], len(STAGES) - 1)]
        r["created"] = _fmt(r["created_at"])
        r["signed"] = _fmt(r["signed_at"])
    return jsonify(rows=rows, total=total, page=page, size=size)


@bp.get("/shipments/<int:sid>")
def shipment_detail(sid):
    s = q("""SELECT s.*, c.name carrier_name, c.code carrier_code, o.platform_no, o.receiver,
             o.address, o.status order_status FROM logistics_shipments s
             LEFT JOIN logistics_carriers c ON c.id=s.carrier_id
             LEFT JOIN orders o ON o.id=s.order_id WHERE s.id=?""", (sid,), one=True)
    if not s:
        return jsonify(ok=False, msg="包裹不存在"), 404
    s["node"] = STAGES[min(s["node_idx"], len(STAGES) - 1)]
    s["created"] = _fmt(s["created_at"])
    tracks = q("SELECT node, info, ts FROM logistics_tracks WHERE shipment_id=? ORDER BY ts, id", (sid,))
    for t in tracks:
        t["time"] = _fmt(t["ts"])
    return jsonify(ok=True, shipment=s, tracks=tracks, stages=STAGES)


@bp.get("/shipments/by_order/<int:order_id>")
def shipment_by_order(order_id):
    """按订单查运费与物流状态：供成本分析/其他模块联查（订单级运费成本出口）"""
    s = q("""SELECT s.id, s.waybill, s.carrier_id, s.region, s.bill_weight, s.fee, s.eta_hours,
             s.status, s.node_idx, c.name carrier_name, c.code carrier_code
             FROM logistics_shipments s LEFT JOIN logistics_carriers c ON c.id=s.carrier_id
             WHERE s.order_id=?""", (order_id,), one=True)
    if not s:
        return jsonify(ok=False, msg="该订单尚未补记物流运单")
    s["node"] = STAGES[min(s["node_idx"], len(STAGES) - 1)]
    return jsonify(ok=True, shipment=s, freight_cost=s["fee"])


@bp.post("/shipments/<int:sid>/urge")
def shipment_urge(sid):
    s = q("SELECT * FROM logistics_shipments WHERE id=?", (sid,), one=True)
    if not s:
        return jsonify(ok=False, msg="包裹不存在")
    if s["status"] != "EXCEPTION":
        return jsonify(ok=False, msg="仅异常包裹可催单")
    x("UPDATE logistics_shipments SET urged=1 WHERE id=?", (sid,))
    x("INSERT INTO logistics_tracks(shipment_id,node,info,ts) VALUES(?,?,?,?)",
      (sid, "催单", f"已向承运商发起催单处理：{s['exception_reason'] or ''}", now()))
    log_event("logistics", f"运单 {s['waybill']} 已发起催单处理")
    return jsonify(ok=True)


@bp.post("/exceptions/urge_all")
def urge_all():
    """批量催单：对所有未催单的异常包裹一次性发起催单处理"""
    t = now()
    rows = q("SELECT id, waybill, exception_reason FROM logistics_shipments WHERE status='EXCEPTION' AND urged=0")
    for s in rows:
        x("UPDATE logistics_shipments SET urged=1 WHERE id=?", (s["id"],))
        x("INSERT INTO logistics_tracks(shipment_id,node,info,ts) VALUES(?,?,?,?)",
          (s["id"], "催单", f"批量催单处理：{s['exception_reason'] or ''}", t))
    if rows:
        log_event("logistics", f"批量催单 {len(rows)} 个异常包裹")
    return jsonify(ok=True, n=len(rows))


@bp.post("/shipments/<int:sid>/resume")
def shipment_resume(sid):
    """异常处理完成：恢复在途，重置节点计时，轨迹继续演进"""
    s = q("SELECT * FROM logistics_shipments WHERE id=?", (sid,), one=True)
    if not s:
        return jsonify(ok=False, msg="包裹不存在")
    if s["status"] != "EXCEPTION":
        return jsonify(ok=False, msg="仅异常包裹可恢复在途")
    x("UPDATE logistics_shipments SET status='IN_TRANSIT', exception_reason=NULL, node_at=? WHERE id=?",
      (now(), sid))
    x("INSERT INTO logistics_tracks(shipment_id,node,info,ts) VALUES(?,?,?,?)",
      (sid, "异常恢复", "异常已处理完成，包裹恢复正常运输", now()))
    log_event("logistics", f"运单 {s['waybill']} 异常处理完成，恢复在途")
    return jsonify(ok=True)


@bp.get("/export")
def export_csv():
    """包裹 CSV 导出（与列表同筛选条件）；前端以 Blob 触发下载"""
    status = request.args.get("status", "")
    kw = (request.args.get("kw") or "").strip()
    where, args = ["1=1"], []
    if status:
        where.append("s.status=?")
        args.append(status)
    if kw:
        where.append("(s.waybill LIKE ? OR o.platform_no LIKE ?)")
        args += [f"%{kw}%", f"%{kw}%"]
    rows = q(f"""SELECT s.*, c.name carrier_name, o.platform_no FROM logistics_shipments s
                 LEFT JOIN logistics_carriers c ON c.id=s.carrier_id
                 LEFT JOIN orders o ON o.id=s.order_id
                 WHERE {' AND '.join(where)} ORDER BY s.id DESC LIMIT 2000""", tuple(args))
    st_map = {"IN_TRANSIT": "在途", "SIGNED": "已签收", "EXCEPTION": "异常"}
    lines = ["运单号,平台单号,承运商,区域,计费重(kg),运费(元),状态,当前节点,异常原因,发货时间,签收时间"]
    for s in rows:
        cells = [s["waybill"], s["platform_no"] or "", s["carrier_name"] or "", s["region"],
                 str(s["bill_weight"]), str(s["fee"]), st_map.get(s["status"], s["status"]),
                 STAGES[min(s["node_idx"], len(STAGES) - 1)], s["exception_reason"] or "",
                 _fmt(s["created_at"]), _fmt(s["signed_at"])]
        lines.append(",".join(str(c).replace(",", "，") for c in cells))
    return jsonify(ok=True, filename=f"物流包裹_{time.strftime('%m%d_%H%M')}.csv",
                   csv="\n".join(lines), n=len(rows))


@bp.get("/waybill/<int:sid>")
def waybill_preview(sid):
    """电子面单预览：返回可打印的面单 HTML 片段（前端弹层展示/打印）"""
    s = q("""SELECT s.*, c.name carrier_name, c.code carrier_code, o.platform_no, o.receiver,
             o.address, o.buyer FROM logistics_shipments s
             LEFT JOIN logistics_carriers c ON c.id=s.carrier_id
             LEFT JOIN orders o ON o.id=s.order_id WHERE s.id=?""", (sid,), one=True)
    if not s:
        return jsonify(ok=False, msg="包裹不存在"), 404
    items = q("""SELECT p.sku, p.name, oi.qty FROM order_items oi JOIN products p ON p.id=oi.product_id
                 WHERE oi.order_id=?""", (s["order_id"],))
    bars = "".join(f'<span style="display:inline-block;width:{2 + (ord(ch) % 3)}px;height:36px;'
                   f'background:#111;margin-right:2px"></span>' for ch in (s["waybill"] or "")[:24])
    item_rows = "".join(f'<div style="font-size:12px;color:#444">{i["sku"]} {i["name"]} ×{i["qty"]}</div>'
                        for i in items) or '<div style="font-size:12px;color:#999">（无商品明细）</div>'
    html = f"""<div style="border:2px solid #111;padding:14px;font-family:sans-serif;background:#fff">
      <div style="display:flex;justify-content:space-between;align-items:center;border-bottom:2px solid #111;padding-bottom:8px">
        <b style="font-size:18px">{s['carrier_name'] or ''}（{s['carrier_code'] or ''}）</b>
        <span style="font-size:13px">{s['region']} · 计费重 {s['bill_weight']}kg · 运费 ¥{s['fee']}</span></div>
      <div style="margin:10px 0">{bars}<div style="font-size:15px;letter-spacing:2px"><b>{s['waybill']}</b></div></div>
      <div style="border-top:1px dashed #999;padding-top:8px;font-size:13px">
        <div><b>收件：</b>{s['receiver'] or '-'} · {s['address'] or '-'}</div>
        <div style="color:#666">订单 {s['platform_no'] or '-'} · 买家 {s['buyer'] or '-'}</div></div>
      <div style="border-top:1px dashed #999;margin-top:8px;padding-top:6px">{item_rows}</div>
    </div>"""
    return jsonify(ok=True, html=html, waybill=s["waybill"])


# ---------------------------------------------------------------- 揽收交接批次
@bp.post("/batches/generate")
def batches_generate():
    """按承运商生成揽收交接单：归集所有尚未交接的包裹，供网点核对签字"""
    created = []
    for c in q("SELECT * FROM logistics_carriers ORDER BY id"):
        rows = q("""SELECT s.id, s.bill_weight, s.fee FROM logistics_shipments s
                    WHERE s.carrier_id=?
                    AND NOT EXISTS(SELECT 1 FROM logistics_batch_items bi WHERE bi.shipment_id=s.id)""",
                 (c["id"],))
        if not rows:
            continue
        seq = q("SELECT COUNT(*) n FROM logistics_batches WHERE carrier_id=?", (c["id"],), one=True)["n"] + 1
        batch_no = f"HB{time.strftime('%Y%m%d')}-{c['code']}-{seq:03d}"
        bid = x("""INSERT INTO logistics_batches(batch_no,carrier_id,n,total_weight,total_fee,created_at)
                   VALUES(?,?,?,?,?,?)""",
                (batch_no, c["id"], len(rows),
                 round(sum(r["bill_weight"] for r in rows), 2),
                 round(sum(r["fee"] for r in rows), 2), now()))
        for r in rows:
            x("INSERT INTO logistics_batch_items(batch_id,shipment_id) VALUES(?,?)", (bid, r["id"]))
        created.append(batch_no)
    if created:
        log_event("logistics", f"生成揽收交接单 {len(created)} 份：{'、'.join(created)}")
    return jsonify(ok=True, n=len(created), batch_nos=created)


@bp.get("/batches")
def batches_list():
    rows = q("""SELECT b.*, c.name carrier_name, c.code FROM logistics_batches b
                JOIN logistics_carriers c ON c.id=b.carrier_id ORDER BY b.id DESC LIMIT 50""")
    for r in rows:
        r["created"] = _fmt(r["created_at"])
    return jsonify(rows=rows)


@bp.get("/batches/<int:bid>")
def batches_detail(bid):
    b = q("""SELECT b.*, c.name carrier_name FROM logistics_batches b
             JOIN logistics_carriers c ON c.id=b.carrier_id WHERE b.id=?""", (bid,), one=True)
    if not b:
        return jsonify(ok=False, msg="交接单不存在"), 404
    b["created"] = _fmt(b["created_at"])
    items = q("""SELECT s.waybill, s.region, s.bill_weight, s.fee, s.status, o.platform_no, o.receiver
                 FROM logistics_batch_items bi
                 JOIN logistics_shipments s ON s.id=bi.shipment_id
                 LEFT JOIN orders o ON o.id=s.order_id WHERE bi.batch_id=? ORDER BY s.id""", (bid,))
    return jsonify(ok=True, batch=b, items=items)


# ---------------------------------------------------------------- 运费对账
@bp.get("/bill_checks")
def bill_checks_list():
    rows = q("""SELECT bc.*, s.waybill, c.name carrier_name FROM logistics_bill_checks bc
                JOIN logistics_shipments s ON s.id=bc.shipment_id
                LEFT JOIN logistics_carriers c ON c.id=s.carrier_id
                ORDER BY (bc.status='DIFF') DESC, bc.id DESC LIMIT 50""")
    for r in rows:
        r["created"] = _fmt(r["created_at"])
    sm = q("""SELECT COUNT(*) n, SUM(CASE WHEN status='MATCH' THEN 1 ELSE 0 END) matched,
              SUM(CASE WHEN status='DIFF' THEN 1 ELSE 0 END) diff_n,
              ROUND(COALESCE(SUM(CASE WHEN status='DIFF' THEN diff ELSE 0 END),0),2) diff_amount
              FROM logistics_bill_checks""", one=True)
    sm["match_rate"] = round(sm["matched"] * 100.0 / sm["n"], 1) if sm["n"] else 100.0
    return jsonify(rows=rows, summary=sm)


# ---------------------------------------------------------------- 运营洞察
@bp.get("/insights")
def insights():
    """运营洞察：包裹重量分布 / 异常原因分布 / 在途节点分布"""
    rows = q("SELECT bill_weight, fee, status, exception_reason, node_idx FROM logistics_shipments")
    buckets = [("≤0.5kg", 0, 0.5), ("0.5-1kg", 0.5, 1.0), ("1-2kg", 1.0, 2.0),
               ("2-5kg", 2.0, 5.0), (">5kg", 5.0, 1e18)]
    weight_dist = [{"label": lb, "n": 0, "fee": 0.0} for lb, _, _ in buckets]
    for r in rows:
        for i, (_, lo, hi) in enumerate(buckets):
            if lo < r["bill_weight"] <= hi or (i == 0 and r["bill_weight"] <= hi):
                weight_dist[i]["n"] += 1
                weight_dist[i]["fee"] = round(weight_dist[i]["fee"] + r["fee"], 2)
                break
    ex_reasons = {"滞留": 0, "超时未签收": 0, "其他": 0}
    for r in rows:
        if r["status"] != "EXCEPTION":
            continue
        reason = r["exception_reason"] or ""
        if "滞留" in reason:
            ex_reasons["滞留"] += 1
        elif "超时未签收" in reason:
            ex_reasons["超时未签收"] += 1
        else:
            ex_reasons["其他"] += 1
    node_dist = {st: 0 for st in STAGES[:-1]}  # 在途包裹当前停留节点分布
    for r in rows:
        if r["status"] in ("IN_TRANSIT", "EXCEPTION"):
            node_dist[STAGES[min(r["node_idx"], len(STAGES) - 2)]] += 1
    return jsonify(weight_dist=weight_dist,
                   ex_reasons=[{"label": k, "n": v} for k, v in ex_reasons.items()],
                   node_dist=[{"label": k, "n": v} for k, v in node_dist.items()],
                   total=len(rows))


# ---------------------------------------------------------------- 物流日报
@bp.get("/daily_report")
def daily_report():
    """物流日报：今日发运/签收/异常/运费/最优承运商 一句话摘要"""
    t0 = time.mktime(time.strptime(time.strftime("%Y-%m-%d"), "%Y-%m-%d"))
    d = q("""SELECT COUNT(*) n, ROUND(COALESCE(SUM(fee),0),2) fee,
             SUM(CASE WHEN status='SIGNED' THEN 1 ELSE 0 END) signed,
             SUM(CASE WHEN status='EXCEPTION' THEN 1 ELSE 0 END) ex
             FROM logistics_shipments WHERE created_at>=?""", (t0,), one=True)
    best = q("""SELECT c.name, COUNT(*) n FROM logistics_shipments s
                JOIN logistics_carriers c ON c.id=s.carrier_id
                WHERE s.created_at>=? GROUP BY c.id ORDER BY n DESC LIMIT 1""", (t0,), one=True)
    diff = q("""SELECT COUNT(*) n FROM logistics_bill_checks WHERE status='DIFF' AND created_at>=?""",
             (t0,), one=True)["n"]
    text = (f"【物流日报】今日发运 {d['n']} 单，签收 {d['signed'] or 0} 单，异常 {d['ex'] or 0} 单，"
            f"运费支出 ¥{d['fee']}；" +
            (f"主力承运商 {best['name']}（{best['n']} 单）；" if best else "暂无发运；") +
            (f"运费对账差异 {diff} 笔待跟进。" if diff else "运费对账无差异。"))
    return jsonify(text=text, shipped=d["n"], signed=d["signed"] or 0,
                   exceptions=d["ex"] or 0, fee=d["fee"], bill_diff=diff)


# ---------------------------------------------------------------- 理赔管理
@bp.get("/claims")
def claims_list():
    rows = q("""SELECT cl.*, s.waybill, s.fee, c.name carrier_name, o.platform_no, o.amount order_amount
                FROM logistics_claims cl
                JOIN logistics_shipments s ON s.id=cl.shipment_id
                LEFT JOIN logistics_carriers c ON c.id=s.carrier_id
                LEFT JOIN orders o ON o.id=s.order_id
                ORDER BY cl.id DESC LIMIT 100""")
    for r in rows:
        r["created"] = _fmt(r["created_at"])
        r["resolved"] = _fmt(r["resolved_at"])
    return jsonify(rows=rows)


@bp.post("/claims")
def claims_add():
    d = request.get_json(force=True) or {}
    s = q("""SELECT s.*, o.amount order_amount FROM logistics_shipments s
             LEFT JOIN orders o ON o.id=s.order_id WHERE s.id=?""", (d.get("shipment_id"),), one=True)
    if not s:
        return jsonify(ok=False, msg="包裹不存在")
    if s["status"] != "EXCEPTION":
        return jsonify(ok=False, msg="仅异常包裹可发起理赔")
    if q("SELECT id FROM logistics_claims WHERE shipment_id=? AND status='PENDING'",
         (s["id"],), one=True):
        return jsonify(ok=False, msg="该包裹已有待处理理赔")
    try:
        amount = round(float(d.get("amount", 0)), 2)
    except (TypeError, ValueError):
        return jsonify(ok=False, msg="理赔金额必须为数字")
    cap = round((s["order_amount"] or 0) + s["fee"], 2) or 2000.0  # 上限：货值 + 运费
    if amount <= 0 or amount > cap:
        return jsonify(ok=False, msg=f"理赔金额须在 0-{cap} 元之间（货值+运费）")
    cid = x("""INSERT INTO logistics_claims(shipment_id,amount,reason,status,created_at)
               VALUES(?,?,?,'PENDING',?)""",
            (s["id"], amount, (d.get("reason") or "包裹异常理赔").strip(), now()))
    log_event("logistics", f"运单 {s['waybill']} 发起理赔 ¥{amount}")
    return jsonify(ok=True, id=cid)


@bp.post("/claims/<int:cid>/<action>")
def claims_resolve(cid, action):
    if action not in ("approve", "reject"):
        return jsonify(ok=False, msg="不支持的操作"), 404
    cl = q("SELECT * FROM logistics_claims WHERE id=?", (cid,), one=True)
    if not cl:
        return jsonify(ok=False, msg="理赔单不存在")
    if cl["status"] != "PENDING":
        return jsonify(ok=False, msg="仅待处理理赔可操作")
    st = "APPROVED" if action == "approve" else "REJECTED"
    x("UPDATE logistics_claims SET status=?, resolved_at=? WHERE id=?", (st, now(), cid))
    log_event("logistics", f"理赔单 #{cid} {'赔付通过 ¥' + str(cl['amount']) if st == 'APPROVED' else '已驳回'}")
    return jsonify(ok=True, status=st)


# ---------------------------------------------------------------- 统计与分析
@bp.get("/stats")
def stats():
    t0 = time.mktime(time.strptime(time.strftime("%Y-%m-%d"), "%Y-%m-%d"))  # 今日零点
    in_transit = q("SELECT COUNT(*) n FROM logistics_shipments WHERE status='IN_TRANSIT'", one=True)["n"]
    ex = q("SELECT COUNT(*) n FROM logistics_shipments WHERE status='EXCEPTION'", one=True)["n"]
    signed_today = q("SELECT COUNT(*) n FROM logistics_shipments WHERE status='SIGNED' AND signed_at>=?",
                     (t0,), one=True)["n"]
    fee = q("SELECT COALESCE(SUM(fee),0) v, COUNT(*) n FROM logistics_shipments", one=True)
    return jsonify(in_transit=in_transit + ex, exceptions=ex, signed_today=signed_today,
                   total_fee=round(fee["v"], 2), total=fee["n"],
                   avg_fee=round(fee["v"] / fee["n"], 2) if fee["n"] else 0)


@bp.get("/analysis")
def analysis():
    by_carrier = q("""SELECT c.id, c.code, c.name, c.avg_hours, c.enabled, COUNT(s.id) n,
                      COALESCE(SUM(s.fee),0) fee,
                      SUM(CASE WHEN s.status='EXCEPTION' THEN 1 ELSE 0 END) ex,
                      SUM(CASE WHEN s.status='SIGNED' THEN 1 ELSE 0 END) signed,
                      SUM(CASE WHEN s.signed_at IS NOT NULL
                               AND (s.signed_at - s.created_at) / 60.0 <= c.avg_hours
                          THEN 1 ELSE 0 END) ontime,
                      AVG(CASE WHEN s.signed_at IS NOT NULL THEN s.signed_at - s.created_at END) avg_sec
                      FROM logistics_carriers c LEFT JOIN logistics_shipments s ON s.carrier_id=c.id
                      GROUP BY c.id ORDER BY n DESC""")
    for r in by_carrier:
        r["fee"] = round(r["fee"], 2)
        r["ex_rate"] = round(r["ex"] * 100.0 / r["n"], 1) if r["n"] else 0.0
        r["avg_min"] = round(r["avg_sec"] / 60.0, 1) if r["avg_sec"] else None  # 演示尺度：分钟
        # 时效达成率（演示换算 1 分钟≈1 小时）：签收时长不超标称时效的占比
        r["ontime_rate"] = round(r["ontime"] * 100.0 / r["signed"], 1) if r["signed"] else None
    by_region = q("""SELECT region, COUNT(*) n, COALESCE(SUM(fee),0) fee,
                     SUM(CASE WHEN status='SIGNED' THEN 1 ELSE 0 END) signed,
                     SUM(CASE WHEN status='EXCEPTION' THEN 1 ELSE 0 END) ex,
                     AVG(CASE WHEN signed_at IS NOT NULL THEN signed_at - created_at END) avg_sec
                     FROM logistics_shipments GROUP BY region ORDER BY n DESC""")
    for r in by_region:
        r["fee"] = round(r["fee"], 2)
        r["avg_min"] = round(r["avg_sec"] / 60.0, 1) if r["avg_sec"] else None
    tot = q("SELECT COUNT(*) n, COALESCE(SUM(fee),0) fee FROM logistics_shipments", one=True)
    gmv = q("""SELECT COALESCE(SUM(o.amount),0) v FROM orders o
               JOIN logistics_shipments s ON s.order_id=o.id""", one=True)["v"]
    claims = q("""SELECT COALESCE(SUM(CASE WHEN status='APPROVED' THEN amount ELSE 0 END),0) approved,
                  COUNT(*) n FROM logistics_claims""", one=True)
    summary = {"total": tot["n"], "total_fee": round(tot["fee"], 2),
               "avg_fee": round(tot["fee"] / tot["n"], 2) if tot["n"] else 0,
               "gmv": round(gmv, 2),
               "fee_ratio": round(tot["fee"] * 100.0 / gmv, 2) if gmv else 0,
               "claims_total": round(claims["approved"], 2), "claims_n": claims["n"],
               "net_fee": round(tot["fee"] - claims["approved"], 2)}  # 理赔冲抵后净运费成本
    return jsonify(by_carrier=by_carrier, by_region=by_region, summary=summary, regions=REGIONS)


@bp.get("/trend")
def trend():
    """近 30 分钟每分钟 发货量/签收量 曲线（前端 svgLine 展示）"""
    t = int(now())
    win = 30
    shipped, signed = [0] * win, [0] * win
    for r in q("""SELECT created_at, signed_at FROM logistics_shipments
                  WHERE created_at >= ? OR (signed_at IS NOT NULL AND signed_at >= ?)""",
               (t - win * 60, t - win * 60)):
        i = win - 1 - int((t - r["created_at"]) // 60)
        if 0 <= i < win:
            shipped[i] += 1
        if r["signed_at"]:
            j = win - 1 - int((t - r["signed_at"]) // 60)
            if 0 <= j < win:
                signed[j] += 1
    return jsonify(shipped=shipped, signed=signed, window_min=win)


@bp.get("/matrix")
def matrix():
    """承运商 × 区域 发货量/运费矩阵（承运商画像）"""
    carriers = q("SELECT id, code, name, enabled FROM logistics_carriers ORDER BY id")
    cells = {}
    for r in q("""SELECT carrier_id, region, COUNT(*) n, ROUND(COALESCE(SUM(fee),0),2) fee
                  FROM logistics_shipments GROUP BY carrier_id, region"""):
        cells[f"{r['carrier_id']}:{r['region']}"] = {"n": r["n"], "fee": r["fee"]}
    return jsonify(carriers=carriers, regions=REGIONS, cells=cells)


@bp.get("/coverage")
def coverage():
    """模板覆盖检查：启用中的承运商缺失哪些区域计价（缺失区域不参与该区比价）"""
    missing = []
    for c in q("SELECT * FROM logistics_carriers WHERE enabled=1 ORDER BY id"):
        have = {r["region"] for r in q("SELECT region FROM logistics_freight_rules WHERE carrier_id=?", (c["id"],))}
        lack = [rg for rg in REGIONS if rg not in have]
        if lack:
            missing.append({"carrier_id": c["id"], "code": c["code"], "name": c["name"], "regions": lack})
    return jsonify(rows=missing, ok_all=not missing)


@bp.get("/cost_daily")
def cost_daily():
    """近 7 天每日运费支出 / 发货单量 / 单均运费（运费成本分析）"""
    rows = q("""SELECT strftime('%m-%d', created_at, 'unixepoch', 'localtime') day,
                COUNT(*) n, ROUND(COALESCE(SUM(fee),0),2) fee
                FROM logistics_shipments GROUP BY day ORDER BY day DESC LIMIT 7""")
    for r in rows:
        r["avg_fee"] = round(r["fee"] / r["n"], 2) if r["n"] else 0
    return jsonify(rows=rows)


@bp.post("/run")
def run_now():
    r = run_all_jobs()
    log_event("logistics", f"手动执行物流任务：选快递 {r['assigned']} / 轨迹推进 {r['advanced']} / 新异常 {r['exceptions']}")
    return jsonify(ok=True, **r)


# ---------------------------------------------------------------- 演示数据
CARRIER_SEED = [  # (code, name, avg_hours)
    ("ZTO", "中通快递", 48), ("YTO", "圆通速递", 52), ("SF", "顺丰速运", 24),
    ("JD", "京东物流", 36), ("EMS", "邮政 EMS", 72),
]
FREIGHT_SEED = {  # code -> region -> (first_fee, cont_fee)，首重/续重单位均 1kg
    "ZTO": {"华东": (6.0, 2.0), "华南": (7.0, 2.5), "华北": (7.0, 2.5), "西南": (9.0, 4.0)},
    "YTO": {"华东": (5.5, 2.2), "华南": (7.0, 3.0), "华北": (7.5, 3.0), "西南": (9.5, 4.5)},
    "SF":  {"华东": (13.0, 5.0), "华南": (14.0, 6.0), "华北": (14.0, 6.0), "西南": (16.0, 8.0)},
    "JD":  {"华东": (9.0, 3.0), "华南": (10.0, 4.0), "华北": (9.0, 3.5), "西南": (12.0, 5.0)},
    "EMS": {"华东": (8.0, 3.0), "华南": (8.0, 3.5), "华北": (8.0, 3.5), "西南": (9.0, 4.0)},
}


def seed_demo():
    if q("SELECT 1 FROM logistics_carriers LIMIT 1", one=True):
        return
    for i, (code, name, avg_hours) in enumerate(CARRIER_SEED):
        cid = x("INSERT INTO logistics_carriers(code,name,avg_hours,enabled) VALUES(?,?,?,1)",
                (code, name, avg_hours))
        for region, (ff, cf) in FREIGHT_SEED[code].items():
            x("""INSERT INTO logistics_freight_rules(carrier_id,region,first_weight,first_fee,cont_weight,cont_fee)
                 VALUES(?,?,1.0,?,1.0,?)""", (cid, region, ff, cf))
        start = (i + 1) * 10 ** 11 + 1  # 每家承运商预置 10 万个电子面单号
        x("""INSERT INTO logistics_waybill_pools(carrier_id,prefix,start_no,end_no,next_no,created_at)
             VALUES(?,?,?,?,?,?)""", (cid, code, start, start + 99999, start, now()))
    log_event("logistics", "物流模块初始化：预置 5 家承运商 × 4 区域运费模板 + 电子面单号段")
