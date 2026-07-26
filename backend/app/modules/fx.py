"""跨境金融引擎：多币种汇率 / 市场费用 / 头程运费模板 / 跨境利润试算 / 订单CNY折算 / FBO·FBA备货计划。

- 汇率：fx_rates 保存货币对逐笔行情（内置 2026 基准初值 + 定时小幅波动模拟），
  真实行情源接口见 fetch_external_rates()（TODO：央行中间价 / 欧央行 ECB / openexchangerates）。
- 市场费用：平台×站点 的佣金%、支付处理费%、FBO/FBA 履约费（每单固定 + 每kg），预置行业参考值。
- 头程模板：专线 首重/续重（克）计价 + 体积重抛比取大（chargeable = max(实重, 长×宽×高×1000/抛比)）。
- 利润试算：售价(外币)→佣金→支付费→履约费→头程→汇损buffer→采购成本→净利(CNY)瀑布，支持多平台对比，
  结果可存 fx_calc_history 作选品记录。
- 订单折算 JOB：扫描 shops.config_json.currency 非 CNY 店铺的已核算订单，按订单时点汇率
  折算为 CNY 口径（明细进 fx_order_fx，幂等；仅更新 orders.profit 数值，不改核心表结构）。
- 备货计划：近30天销速 × 覆盖天数 - 海外仓现货(fx_overseas_stock) - 在途(已确认计划)，
  按头程模板估算装箱重量与运费，确认后转备货任务，收货后回补海外仓库存。
"""
import json, time, math, random
from flask import Blueprint, request, jsonify
from ..db import q, x, now, log_event, get_setting, set_setting
from ..vault import dec_config, enc_config

MODULE = {"key": "fx", "label": "跨境金融", "icon": "💱", "order": 24}

# 支持的结算货币对（外币 → CNY）。2026 年静态基准初值（演示用，可手动改/JOB波动/接真实源）
BASE_RATES = {"USD/CNY": 7.02, "EUR/CNY": 7.68, "RUB/CNY": 0.0795}
CURRENCIES = ["USD", "EUR", "RUB"]
DEFAULT_BUFFER_PCT = 2.0      # 汇损缓冲（回款周期内汇率波动预留），可在配置中改
DEFAULT_COVER_DAYS = 45       # 备货覆盖天数默认值
RATE_KEEP = 2000              # 每个货币对保留的行情条数上限

SCHEMA = """
CREATE TABLE IF NOT EXISTS fx_rates(
  id INTEGER PRIMARY KEY, pair TEXT, rate REAL, source TEXT, ts REAL);
CREATE INDEX IF NOT EXISTS idx_fx_rates_pair ON fx_rates(pair, ts);
CREATE TABLE IF NOT EXISTS fx_market_fees(
  id INTEGER PRIMARY KEY, platform TEXT, market TEXT UNIQUE, name TEXT, currency TEXT,
  commission_pct REAL, payment_pct REAL, fulfill_fixed REAL, fulfill_per_kg REAL,
  note TEXT, updated_at REAL);
CREATE TABLE IF NOT EXISTS fx_freight_templates(
  id INTEGER PRIMARY KEY, name TEXT, first_weight_g INTEGER, first_price REAL,
  cont_unit_g INTEGER, cont_price REAL, vol_ratio INTEGER DEFAULT 8000,
  leadtime_days INTEGER, markets TEXT, enabled INTEGER DEFAULT 1, created_at REAL);
CREATE TABLE IF NOT EXISTS fx_calc_history(
  id INTEGER PRIMARY KEY, title TEXT, market TEXT, input_json TEXT, result_json TEXT, created_at REAL);
CREATE TABLE IF NOT EXISTS fx_order_fx(
  order_id INTEGER PRIMARY KEY, currency TEXT, rate REAL,
  amount_cny REAL, fee_cny REAL, profit_cny REAL, created_at REAL);
CREATE TABLE IF NOT EXISTS fx_overseas_stock(
  id INTEGER PRIMARY KEY, market TEXT, product_id INTEGER, qty INTEGER DEFAULT 0,
  updated_at REAL, UNIQUE(market, product_id));
CREATE TABLE IF NOT EXISTS fx_shipment_plans(
  id INTEGER PRIMARY KEY, code TEXT, market TEXT, template_id INTEGER, cover_days INTEGER,
  status TEXT DEFAULT 'SUGGESTED', total_qty INTEGER DEFAULT 0, total_weight_g INTEGER DEFAULT 0,
  freight_est REAL DEFAULT 0, created_at REAL, confirmed_at REAL, received_at REAL);
CREATE TABLE IF NOT EXISTS fx_shipment_items(
  id INTEGER PRIMARY KEY, plan_id INTEGER, product_id INTEGER, qty INTEGER,
  weight_g INTEGER, freight_est REAL);
CREATE INDEX IF NOT EXISTS idx_fx_ship_items ON fx_shipment_items(plan_id);
"""

bp = Blueprint("m_fx", __name__, url_prefix="/api/fx")


def _fmt(ts):
    return time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else ""


def _config():
    """模块配置：buffer_pct 汇损缓冲百分比（占外币回款额），cover_days 默认备货覆盖天数，
    rate_alerts 汇率预警区间 {pair: {"low": x, "high": y}}。"""
    cfg = get_setting("fx_config", {}) or {}
    return {"buffer_pct": float(cfg.get("buffer_pct", DEFAULT_BUFFER_PCT)),
            "cover_days": int(cfg.get("cover_days", DEFAULT_COVER_DAYS)),
            "rate_alerts": cfg.get("rate_alerts", {})}


def _fx_alert(level, atype, title, detail=""):
    """写经营哨兵告警（核心 alerts 表，属明确业务动作）。同标题 OPEN 告警去重防刷屏。"""
    if q("SELECT id FROM alerts WHERE atype=? AND title=? AND status='OPEN'",
         (atype, title), one=True):
        return
    x("INSERT INTO alerts(ts,level,atype,title,detail) VALUES(?,?,?,?,?)",
      (now(), level, atype, title, detail))
    log_event("fx", f"[{level}] {title}")


# ================================================================ 汇率

def fetch_external_rates(provider="pboc"):
    """TODO：接入真实汇率源（当前演示用内置基准 + 模拟波动，本函数为预留接口）。

    可选数据源（任选其一，返回 {"USD/CNY": 7.02, ...}）：
    - provider="pboc"  中国人民银行/外汇交易中心人民币中间价：
        https://www.chinamoney.com.cn/r/cms/www/chinamoney/data/fx/ccpr.json
    - provider="ecb"   欧央行每日参考汇率（EUR 基准，需换算成 /CNY）：
        https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml
    - provider="oxr"   openexchangerates（USD 基准，免费档每小时更新）：
        https://openexchangerates.org/api/latest.json?app_id=<APP_ID>

    接入方式：实现本函数（requests 已在依赖中），在 _job_rates() 开头优先调用，
    成功则以真实值入库（source=provider），异常回退到模拟波动，保证行情不断流。
    """
    raise NotImplementedError("fx: 真实汇率源待接入，签名与数据源见 docstring")


def get_rate(currency, at_ts=None):
    """外币 → CNY 汇率。at_ts 给定时取该时点（<=at_ts 的最近一笔），否则取最新。CNY 恒为 1。"""
    if not currency or currency == "CNY":
        return 1.0
    pair = f"{currency}/CNY"
    if at_ts is not None:
        r = q("SELECT rate FROM fx_rates WHERE pair=? AND ts<=? ORDER BY ts DESC LIMIT 1",
              (pair, at_ts), one=True)
        if r:
            return r["rate"]
    r = q("SELECT rate FROM fx_rates WHERE pair=? ORDER BY ts DESC LIMIT 1", (pair,), one=True)
    return r["rate"] if r else None


def to_cny(amount, currency, at_ts=None):
    """外币金额折算 CNY（round2）。返回 (cny, rate)；无行情返回 (None, None)。"""
    rate = get_rate(currency, at_ts)
    if rate is None:
        return None, None
    return round(amount * rate, 2), rate


@bp.get("/rates")
def rates_list():
    rows = []
    for pair, base in BASE_RATES.items():
        r = q("SELECT * FROM fx_rates WHERE pair=? ORDER BY ts DESC LIMIT 1", (pair,), one=True)
        prev = q("SELECT rate FROM fx_rates WHERE pair=? ORDER BY ts DESC LIMIT 1 OFFSET 1",
                 (pair,), one=True)
        cur = r["rate"] if r else base
        chg = round((cur - prev["rate"]) / prev["rate"] * 100, 3) if prev and prev["rate"] else 0.0
        rows.append({"pair": pair, "rate": round(cur, 6), "base": base,
                     "source": r["source"] if r else "内置基准",
                     "time": _fmt(r["ts"]) if r else "", "change_pct": chg})
    return jsonify(rows=rows, currencies=CURRENCIES, config=_config())


@bp.get("/rates/history")
def rates_history():
    pair = request.args.get("pair", "USD/CNY")
    if pair not in BASE_RATES:
        return jsonify(ok=False, msg=f"不支持的货币对 {pair}"), 400
    n = min(max(request.args.get("n", 60, type=int), 5), 400)
    rows = q("SELECT rate, source, ts FROM fx_rates WHERE pair=? ORDER BY ts DESC LIMIT ?", (pair, n))
    rows.reverse()
    for r in rows:
        r["time"] = _fmt(r["ts"])
        r["rate"] = round(r["rate"], 6)
    return jsonify(pair=pair, rows=rows)


@bp.post("/rates/set")
def rates_set():
    """手动修正汇率：pair + rate，作为一笔新行情入库（source='手动'），历史曲线保留。"""
    d = request.get_json(force=True) or {}
    pair = (d.get("pair") or "").strip().upper()
    if pair not in BASE_RATES:
        return jsonify(ok=False, msg=f"不支持的货币对，可选：{'、'.join(BASE_RATES)}"), 400
    try:
        rate = float(d.get("rate"))
    except (TypeError, ValueError):
        return jsonify(ok=False, msg="汇率必须是数字"), 400
    if not 0.0001 <= rate <= 10000:
        return jsonify(ok=False, msg="汇率超出合理范围 (0.0001 ~ 10000)"), 400
    x("INSERT INTO fx_rates(pair,rate,source,ts) VALUES(?,?,?,?)", (pair, rate, "手动", now()))
    log_event("fx", f"手动修正汇率 {pair} = {rate}")
    return jsonify(ok=True, pair=pair, rate=rate)


@bp.get("/convert")
def convert():
    """折算工具：?amount=&currency=[&at_ts=] → CNY（round2）。"""
    try:
        amount = float(request.args.get("amount"))
    except (TypeError, ValueError):
        return jsonify(ok=False, msg="amount 必须是数字"), 400
    currency = (request.args.get("currency") or "USD").upper()
    if currency != "CNY" and currency not in CURRENCIES:
        return jsonify(ok=False, msg=f"不支持的货币 {currency}"), 400
    at_ts = request.args.get("at_ts", type=float)
    cny, rate = to_cny(amount, currency, at_ts)
    if cny is None:
        return jsonify(ok=False, msg="无可用汇率行情"), 400
    return jsonify(ok=True, amount=amount, currency=currency, rate=rate, cny=cny)


@bp.get("/rates/summary")
def rates_summary():
    """各货币对行情摘要：7 天/30 天均值、30 天高低点、波动率（标准差/均值），
    及已配置的预警区间。供汇率页风险面板使用。"""
    t = now()
    alerts_cfg = _config()["rate_alerts"]
    out = []
    for pair in BASE_RATES:
        r30 = [row["rate"] for row in
               q("SELECT rate FROM fx_rates WHERE pair=? AND ts>=?", (pair, t - 30 * 86400))]
        r7 = [row["rate"] for row in
              q("SELECT rate FROM fx_rates WHERE pair=? AND ts>=?", (pair, t - 7 * 86400))]
        if not r30:
            continue
        avg30 = sum(r30) / len(r30)
        vol = (sum((v - avg30) ** 2 for v in r30) / len(r30)) ** 0.5 / avg30 * 100 if avg30 else 0
        out.append({"pair": pair,
                    "avg7": round(sum(r7) / len(r7), 4) if r7 else None,
                    "avg30": round(avg30, 4),
                    "hi30": round(max(r30), 4), "lo30": round(min(r30), 4),
                    "vol_pct": round(vol, 2), "n30": len(r30),
                    "alert": alerts_cfg.get(pair)})
    return jsonify(rows=out)


@bp.post("/rates/alert")
def rates_alert_set():
    """配置汇率预警区间：pair + low/high，行情跌破 low 或突破 high 时写哨兵告警。
    low/high 传空则删除该货币对的预警。"""
    d = request.get_json(force=True) or {}
    pair = (d.get("pair") or "").strip().upper()
    if pair not in BASE_RATES:
        return jsonify(ok=False, msg=f"不支持的货币对 {pair}"), 400
    cfg = get_setting("fx_config", {}) or {}
    alerts_cfg = cfg.get("rate_alerts", {})
    if d.get("low") in (None, "") and d.get("high") in (None, ""):
        alerts_cfg.pop(pair, None)
        cfg["rate_alerts"] = alerts_cfg
        set_setting("fx_config", cfg)
        return jsonify(ok=True, msg="已删除预警")
    try:
        low, high = float(d.get("low")), float(d.get("high"))
    except (TypeError, ValueError):
        return jsonify(ok=False, msg="上下限必须是数字"), 400
    if not 0 < low < high:
        return jsonify(ok=False, msg="需满足 0 < 下限 < 上限"), 400
    alerts_cfg[pair] = {"low": low, "high": high}
    cfg["rate_alerts"] = alerts_cfg
    set_setting("fx_config", cfg)
    log_event("fx", f"汇率预警设置：{pair} 区间 [{low}, {high}]")
    return jsonify(ok=True)


@bp.post("/rates/import")
def rates_import():
    """批量导入历史行情（迁移/接真实源前的补数工具）：rows=[{pair,rate,ts?}]，ts 缺省为当前。"""
    d = request.get_json(force=True) or {}
    rows = d.get("rows") or []
    if not isinstance(rows, list) or not rows:
        return jsonify(ok=False, msg="rows 必须是非空数组"), 400
    if len(rows) > 1000:
        return jsonify(ok=False, msg="单次最多导入 1000 条"), 400
    imported = 0
    for r in rows:
        pair = str(r.get("pair") or "").strip().upper()
        if pair not in BASE_RATES:
            continue
        try:
            rate = float(r.get("rate"))
            ts = float(r.get("ts") or now())
        except (TypeError, ValueError):
            continue
        if not 0.0001 <= rate <= 10000:
            continue
        x("INSERT INTO fx_rates(pair,rate,source,ts) VALUES(?,?,?,?)", (pair, rate, "导入", ts))
        imported += 1
    if imported:
        log_event("fx", f"批量导入汇率行情 {imported} 条")
    return jsonify(ok=True, imported=imported, skipped=len(rows) - imported)


def _check_rate_alerts(pair, rate):
    """行情落库后检查预警区间，破位则写哨兵告警（OPEN 去重）。"""
    band = _config()["rate_alerts"].get(pair)
    if not band:
        return
    if rate < band["low"]:
        _fx_alert("HIGH", "fx_rate", f"汇率预警：{pair} 跌破下限 {band['low']}",
                  f"最新行情 {rate}，低于预警下限，外币回款折 CNY 将缩水，建议评估锁汇/调价")
    elif rate > band["high"]:
        _fx_alert("MED", "fx_rate", f"汇率预警：{pair} 突破上限 {band['high']}",
                  f"最新行情 {rate}，高于预警上限，可考虑集中结汇")


def _job_rates():
    """汇率 JOB：优先尝试真实源（fetch_external_rates，未实现则跳过），
    回退为对最新行情做 ±0.3% 随机小幅波动，模拟盘中行情；并滚动清理历史。"""
    real = None
    try:
        real = fetch_external_rates()
    except NotImplementedError:
        pass
    except Exception:
        real = None  # 真实源异常：静默回退模拟，保证行情不断流
    n = 0
    for pair, base in BASE_RATES.items():
        if real and pair in real:
            rate, source = float(real[pair]), "外部源"
        else:
            last = q("SELECT rate FROM fx_rates WHERE pair=? ORDER BY ts DESC LIMIT 1",
                     (pair,), one=True)
            cur = last["rate"] if last else base
            rate = round(cur * (1 + random.uniform(-0.003, 0.003)), 6)
            # 均值回归：偏离基准 ±5% 时向基准收敛，防长跑漂移离谱
            if abs(rate - base) / base > 0.05:
                rate = round(cur + (base - cur) * 0.2, 6)
            source = "模拟波动"
        x("INSERT INTO fx_rates(pair,rate,source,ts) VALUES(?,?,?,?)", (pair, rate, source, now()))
        x("""DELETE FROM fx_rates WHERE pair=? AND id NOT IN
             (SELECT id FROM fx_rates WHERE pair=? ORDER BY id DESC LIMIT ?)""",
          (pair, pair, RATE_KEEP))
        _check_rate_alerts(pair, rate)
        n += 1
    return n


# ================================================================ 市场费用

def _fee_payload(d, partial=None):
    """费用行入参校验。partial 传现有行时允许缺省字段沿用旧值。返回 (err, dict)。"""
    base = dict(partial or {})
    for k in ("platform", "market", "name", "currency"):
        if k in d:
            base[k] = str(d[k]).strip()
    for k, lo, hi in (("commission_pct", 0, 100), ("payment_pct", 0, 30),
                      ("fulfill_fixed", 0, 100000), ("fulfill_per_kg", 0, 100000)):
        if k in d or partial is None:
            try:
                v = float(d.get(k, 0 if partial is None else base.get(k, 0)))
            except (TypeError, ValueError):
                return f"{k} 必须是数字", None
            if not lo <= v <= hi:
                return f"{k} 取值范围 {lo}~{hi}", None
            base[k] = v
    if not base.get("platform") or not base.get("market"):
        return "platform / market 必填", None
    cur = (base.get("currency") or "USD").upper()
    if cur != "CNY" and cur not in CURRENCIES:
        return f"不支持的货币 {cur}", None
    base["currency"] = cur
    base.setdefault("name", base["market"])
    return None, base


@bp.get("/fees")
def fees_list():
    rows = q("SELECT * FROM fx_market_fees ORDER BY platform, market")
    for r in rows:
        r["updated"] = _fmt(r["updated_at"])
    return jsonify(rows=rows)


@bp.post("/fees")
def fees_create():
    err, p = _fee_payload(request.get_json(force=True) or {})
    if err:
        return jsonify(ok=False, msg=err), 400
    if q("SELECT id FROM fx_market_fees WHERE market=?", (p["market"],), one=True):
        return jsonify(ok=False, msg=f"市场站点 {p['market']} 已存在"), 400
    fid = x("""INSERT INTO fx_market_fees(platform,market,name,currency,commission_pct,payment_pct,
               fulfill_fixed,fulfill_per_kg,note,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (p["platform"], p["market"], p["name"], p["currency"], p["commission_pct"],
             p["payment_pct"], p["fulfill_fixed"], p["fulfill_per_kg"], "客户自建", now()))
    log_event("fx", f"新增市场费用配置 {p['market']}（佣金 {p['commission_pct']}%）")
    return jsonify(ok=True, id=fid)


@bp.post("/fees/<int:fid>")
def fees_update(fid):
    row = q("SELECT * FROM fx_market_fees WHERE id=?", (fid,), one=True)
    if not row:
        return jsonify(ok=False, msg="费用配置不存在"), 404
    d = request.get_json(force=True) or {}
    d.pop("market", None)  # 站点编码不可改，避免历史试算/备货记录错位
    err, p = _fee_payload(d, partial=row)
    if err:
        return jsonify(ok=False, msg=err), 400
    x("""UPDATE fx_market_fees SET platform=?, name=?, currency=?, commission_pct=?,
         payment_pct=?, fulfill_fixed=?, fulfill_per_kg=?, updated_at=? WHERE id=?""",
      (p["platform"], p["name"], p["currency"], p["commission_pct"], p["payment_pct"],
       p["fulfill_fixed"], p["fulfill_per_kg"], now(), fid))
    log_event("fx", f"市场费用更新 {row['market']}：佣金 {p['commission_pct']}% / 支付 {p['payment_pct']}%")
    return jsonify(ok=True)


@bp.post("/fees/<int:fid>/delete")
def fees_delete(fid):
    row = q("SELECT * FROM fx_market_fees WHERE id=?", (fid,), one=True)
    if not row:
        return jsonify(ok=True, msg="已删除（幂等）")
    x("DELETE FROM fx_market_fees WHERE id=?", (fid,))
    log_event("fx", f"删除市场费用配置 {row['market']}")
    return jsonify(ok=True)


# ================================================================ 头程/国际运费模板

def calc_freight(weight_g, dims_cm, tpl):
    """头程计费：抛比取大。
    - 体积重(g) = 长×宽×高(cm³) × 1000 / vol_ratio（抛比 8000 即 cm³/8000 = kg）
    - 计费重 = max(实重, 体积重)，不足首重按首重收
    - 运费 = 首重价 + ceil((计费重-首重)/续重单位) × 续重价
    返回 (fee_cny, chargeable_g, vol_weight_g)。"""
    weight_g = max(int(weight_g or 0), 0)
    vol_g = 0
    if dims_cm and all(dims_cm):
        l, w, h = (float(v) for v in dims_cm)
        vol_g = int(round(l * w * h * 1000.0 / max(tpl["vol_ratio"] or 8000, 1)))
    chargeable = max(weight_g, vol_g)
    first_g = max(int(tpl["first_weight_g"] or 1), 1)
    unit_g = max(int(tpl["cont_unit_g"] or 100), 1)
    if chargeable <= first_g:
        fee = tpl["first_price"]
    else:
        fee = tpl["first_price"] + math.ceil((chargeable - first_g) / unit_g) * tpl["cont_price"]
    return round(fee, 2), chargeable, vol_g


def _pick_template(market, template_id=None):
    """选头程模板：指定 id 优先，否则取可达该市场的启用模板中最先创建的一条。"""
    if template_id:
        return q("SELECT * FROM fx_freight_templates WHERE id=? AND enabled=1", (template_id,), one=True)
    return q("""SELECT * FROM fx_freight_templates
                WHERE enabled=1 AND (','||markets||',') LIKE ?
                ORDER BY id LIMIT 1""", (f"%,{market},%",), one=True)


def _tpl_payload(d, partial=None):
    base = dict(partial or {})
    if "name" in d or partial is None:
        base["name"] = str(d.get("name") or "").strip()
        if not base["name"]:
            return "模板名称必填", None
    for k, lo, hi, cast in (("first_weight_g", 1, 100000, int), ("first_price", 0, 100000, float),
                            ("cont_unit_g", 1, 100000, int), ("cont_price", 0, 100000, float),
                            ("vol_ratio", 1000, 20000, int), ("leadtime_days", 1, 120, int)):
        if k in d or partial is None:
            try:
                v = cast(float(d.get(k, base.get(k, 0) if partial else 0)))
            except (TypeError, ValueError):
                return f"{k} 必须是数字", None
            if not lo <= v <= hi:
                return f"{k} 取值范围 {lo}~{hi}", None
            base[k] = v
    if "markets" in d or partial is None:
        mk = d.get("markets") or ""
        if isinstance(mk, list):
            mk = ",".join(mk)
        base["markets"] = ",".join(m.strip() for m in str(mk).split(",") if m.strip())
        if not base["markets"]:
            return "可达市场必填（逗号分隔站点编码）", None
    if "enabled" in d:
        base["enabled"] = 1 if d["enabled"] else 0
    base.setdefault("enabled", 1)
    return None, base


@bp.get("/freight")
def freight_list():
    rows = q("SELECT * FROM fx_freight_templates ORDER BY enabled DESC, id")
    for r in rows:
        r["created"] = _fmt(r["created_at"])
        r["market_list"] = [m for m in (r["markets"] or "").split(",") if m]
    return jsonify(rows=rows)


@bp.post("/freight")
def freight_create():
    err, p = _tpl_payload(request.get_json(force=True) or {})
    if err:
        return jsonify(ok=False, msg=err), 400
    tid = x("""INSERT INTO fx_freight_templates(name,first_weight_g,first_price,cont_unit_g,
               cont_price,vol_ratio,leadtime_days,markets,enabled,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (p["name"], p["first_weight_g"], p["first_price"], p["cont_unit_g"], p["cont_price"],
             p["vol_ratio"], p["leadtime_days"], p["markets"], p["enabled"], now()))
    log_event("fx", f"新增头程模板「{p['name']}」（首重 {p['first_weight_g']}g ¥{p['first_price']}）")
    return jsonify(ok=True, id=tid)


@bp.post("/freight/<int:tid>")
def freight_update(tid):
    row = q("SELECT * FROM fx_freight_templates WHERE id=?", (tid,), one=True)
    if not row:
        return jsonify(ok=False, msg="模板不存在"), 404
    err, p = _tpl_payload(request.get_json(force=True) or {}, partial=row)
    if err:
        return jsonify(ok=False, msg=err), 400
    x("""UPDATE fx_freight_templates SET name=?, first_weight_g=?, first_price=?, cont_unit_g=?,
         cont_price=?, vol_ratio=?, leadtime_days=?, markets=?, enabled=? WHERE id=?""",
      (p["name"], p["first_weight_g"], p["first_price"], p["cont_unit_g"], p["cont_price"],
       p["vol_ratio"], p["leadtime_days"], p["markets"], p["enabled"], tid))
    log_event("fx", f"头程模板「{p['name']}」已更新")
    return jsonify(ok=True)


@bp.post("/freight/<int:tid>/delete")
def freight_delete(tid):
    row = q("SELECT * FROM fx_freight_templates WHERE id=?", (tid,), one=True)
    if not row:
        return jsonify(ok=True, msg="已删除（幂等）")
    x("DELETE FROM fx_freight_templates WHERE id=?", (tid,))
    log_event("fx", f"删除头程模板「{row['name']}」")
    return jsonify(ok=True)


@bp.post("/freight/quote")
def freight_quote():
    """试算单票头程：template_id + weight_g [+ l/w/h(cm)]。"""
    d = request.get_json(force=True) or {}
    tpl = q("SELECT * FROM fx_freight_templates WHERE id=?", (int(d.get("template_id") or 0),), one=True)
    if not tpl:
        return jsonify(ok=False, msg="模板不存在"), 404
    try:
        weight_g = int(float(d.get("weight_g") or 0))
    except (TypeError, ValueError):
        return jsonify(ok=False, msg="重量必须是数字"), 400
    if weight_g <= 0:
        return jsonify(ok=False, msg="重量必须为正"), 400
    dims = None
    if d.get("l") and d.get("w") and d.get("h"):
        try:
            dims = (float(d["l"]), float(d["w"]), float(d["h"]))
        except (TypeError, ValueError):
            return jsonify(ok=False, msg="尺寸必须是数字"), 400
    fee, chargeable, vol_g = calc_freight(weight_g, dims, tpl)
    return jsonify(ok=True, fee=fee, chargeable_g=chargeable, vol_weight_g=vol_g,
                   used="体积重（抛比取大）" if chargeable > weight_g else "实重",
                   template=tpl["name"], leadtime_days=tpl["leadtime_days"])


# ================================================================ 跨境利润试算器

def _calc_one(inp, market_code):
    """单市场利润瀑布。inp: cost_cny/weight_g/l/w/h/price_foreign/buffer_pct/template_id。
    返回 (err, result)。所有金额 CNY round2，逐项先舍入再求和，保证瀑布分项与净利到分可对账。"""
    mf = q("SELECT * FROM fx_market_fees WHERE market=?", (market_code,), one=True)
    if not mf:
        return f"市场 {market_code} 未配置费用", None
    rate = get_rate(mf["currency"])
    if rate is None:
        return f"货币 {mf['currency']} 无汇率行情", None
    tpl = _pick_template(market_code, inp.get("template_id"))
    if not tpl:
        return f"市场 {market_code} 无可用头程模板", None
    price = float(inp["price_foreign"])
    weight_g = int(float(inp.get("weight_g") or 0))
    dims = inp.get("dims")
    buffer_pct = float(inp.get("buffer_pct", _config()["buffer_pct"]))
    cost = round(float(inp.get("cost_cny") or 0), 2)

    revenue = round(price * rate, 2)
    commission = round(revenue * mf["commission_pct"] / 100, 2)
    payment = round(revenue * mf["payment_pct"] / 100, 2)
    fulfill_foreign = round(mf["fulfill_fixed"] + mf["fulfill_per_kg"] * weight_g / 1000.0, 2)
    fulfill = round(fulfill_foreign * rate, 2)
    freight, chargeable, vol_g = calc_freight(weight_g, dims, tpl)
    fx_buffer = round(revenue * buffer_pct / 100, 2)
    steps = [
        {"key": "commission", "label": f"平台佣金 {mf['commission_pct']}%", "amount": commission},
        {"key": "payment", "label": f"支付处理费 {mf['payment_pct']}%", "amount": payment},
        {"key": "fulfill", "label": f"平台履约费({fulfill_foreign} {mf['currency']})", "amount": fulfill},
        {"key": "freight", "label": f"头程运费·{tpl['name']}", "amount": freight},
        {"key": "buffer", "label": f"汇损缓冲 {buffer_pct}%", "amount": fx_buffer},
        {"key": "cost", "label": "采购成本(1688)", "amount": cost},
    ]
    net = round(revenue - sum(s["amount"] for s in steps), 2)
    return None, {
        "market": market_code, "market_name": mf["name"], "platform": mf["platform"],
        "currency": mf["currency"], "rate": rate, "price_foreign": price,
        "revenue_cny": revenue, "steps": steps, "net_cny": net,
        "margin_pct": round(net / revenue * 100, 1) if revenue > 0 else 0.0,
        "template": tpl["name"], "template_id": tpl["id"], "leadtime_days": tpl["leadtime_days"],
        "chargeable_g": chargeable, "vol_weight_g": vol_g, "buffer_pct": buffer_pct,
    }


def _calc_input(d):
    """试算入参解析与校验，market(s) 之外的公共部分。返回 (err, inp)。"""
    try:
        inp = {"cost_cny": float(d.get("cost_cny") or 0),
               "weight_g": int(float(d.get("weight_g") or 0)),
               "price_foreign": float(d.get("price_foreign"))}
    except (TypeError, ValueError):
        return "成本/重量/售价必须是数字", None
    if inp["price_foreign"] <= 0:
        return "预期售价必须为正", None
    if inp["cost_cny"] < 0 or inp["weight_g"] < 0:
        return "成本与重量不能为负", None
    if d.get("l") and d.get("w") and d.get("h"):
        try:
            inp["dims"] = (float(d["l"]), float(d["w"]), float(d["h"]))
        except (TypeError, ValueError):
            return "尺寸必须是数字", None
    if d.get("buffer_pct") not in (None, ""):
        try:
            inp["buffer_pct"] = float(d["buffer_pct"])
        except (TypeError, ValueError):
            return "汇损缓冲必须是数字", None
        if not 0 <= inp["buffer_pct"] <= 20:
            return "汇损缓冲取值 0~20%", None
    if d.get("template_id"):
        inp["template_id"] = int(d["template_id"])
    return None, inp


@bp.post("/calc")
def calc():
    d = request.get_json(force=True) or {}
    err, inp = _calc_input(d)
    if err:
        return jsonify(ok=False, msg=err), 400
    err, r = _calc_one(inp, (d.get("market") or "").strip())
    if err:
        return jsonify(ok=False, msg=err), 400
    return jsonify(ok=True, result=r)


@bp.post("/calc/compare")
def calc_compare():
    """同一商品多平台并排对比：markets 传 2~4 个站点编码。模板按各市场自动匹配。"""
    d = request.get_json(force=True) or {}
    err, inp = _calc_input(d)
    if err:
        return jsonify(ok=False, msg=err), 400
    markets = [m.strip() for m in (d.get("markets") or []) if str(m).strip()]
    if not 2 <= len(markets) <= 4:
        return jsonify(ok=False, msg="对比需选择 2~4 个市场"), 400
    inp.pop("template_id", None)  # 对比模式各市场自动匹配专线，保证口径公平
    results, errors = [], []
    for m in markets:
        e, r = _calc_one(inp, m)
        (errors.append(f"{m}: {e}") if e else results.append(r))
    if not results:
        return jsonify(ok=False, msg="；".join(errors)), 400
    best = max(results, key=lambda r: r["net_cny"])
    return jsonify(ok=True, results=results, errors=errors, best_market=best["market"])


@bp.post("/calc/target_price")
def calc_target_price():
    """反推定价：给定成本/重量/市场 + 目标利润率(%)，求最低外币售价。
    解：回款R×(1 - 佣金% - 支付% - buffer% - 目标利润率%) = 履约费 + 头程 + 成本，
    售价 = R/汇率，向上取整到分（保证达标）。"""
    d = request.get_json(force=True) or {}
    market = (d.get("market") or "").strip()
    mf = q("SELECT * FROM fx_market_fees WHERE market=?", (market,), one=True)
    if not mf:
        return jsonify(ok=False, msg=f"市场 {market} 未配置费用"), 400
    rate = get_rate(mf["currency"])
    if rate is None:
        return jsonify(ok=False, msg=f"货币 {mf['currency']} 无汇率行情"), 400
    tpl = _pick_template(market, d.get("template_id"))
    if not tpl:
        return jsonify(ok=False, msg=f"市场 {market} 无可用头程模板"), 400
    try:
        cost = float(d.get("cost_cny") or 0)
        weight_g = int(float(d.get("weight_g") or 0))
        margin = float(d.get("target_margin_pct"))
    except (TypeError, ValueError):
        return jsonify(ok=False, msg="成本/重量/目标利润率必须是数字"), 400
    if not 0 <= margin <= 60:
        return jsonify(ok=False, msg="目标利润率取值 0~60%"), 400
    dims = None
    if d.get("l") and d.get("w") and d.get("h"):
        try:
            dims = (float(d["l"]), float(d["w"]), float(d["h"]))
        except (TypeError, ValueError):
            return jsonify(ok=False, msg="尺寸必须是数字"), 400
    buffer_pct = float(d.get("buffer_pct", _config()["buffer_pct"]))
    pct_total = (mf["commission_pct"] + mf["payment_pct"] + buffer_pct + margin) / 100.0
    if pct_total >= 0.95:
        return jsonify(ok=False, msg="比例项(佣金+支付+汇损+目标利润率)过高，无解"), 400
    fulfill_cny = round(round(mf["fulfill_fixed"] + mf["fulfill_per_kg"] * weight_g / 1000.0, 2) * rate, 2)
    freight, _, _ = calc_freight(weight_g, dims, tpl)
    fixed_cny = fulfill_cny + freight + round(cost, 2)
    revenue_needed = fixed_cny / (1 - pct_total)
    price = math.ceil(revenue_needed / rate * 100) / 100.0  # 向上取整到分
    err, verify = _calc_one({"cost_cny": cost, "weight_g": weight_g, "dims": dims,
                             "price_foreign": price, "buffer_pct": buffer_pct,
                             "template_id": tpl["id"]}, market)
    if err:
        return jsonify(ok=False, msg=err), 400
    return jsonify(ok=True, price_foreign=price, currency=mf["currency"], rate=rate,
                   target_margin_pct=margin, achieved_margin_pct=verify["margin_pct"],
                   net_cny=verify["net_cny"], revenue_cny=verify["revenue_cny"],
                   template=tpl["name"], result=verify)


@bp.post("/calc/save")
def calc_save():
    """保存试算为选品记录：title + input(原始入参) + result(试算输出/对比输出)。"""
    d = request.get_json(force=True) or {}
    title = (d.get("title") or "").strip()
    if not title:
        return jsonify(ok=False, msg="记录标题必填"), 400
    if not d.get("result"):
        return jsonify(ok=False, msg="缺少试算结果"), 400
    hid = x("INSERT INTO fx_calc_history(title,market,input_json,result_json,created_at) VALUES(?,?,?,?,?)",
            (title, (d.get("market") or "").strip(),
             json.dumps(d.get("input") or {}, ensure_ascii=False),
             json.dumps(d["result"], ensure_ascii=False), now()))
    log_event("fx", f"利润试算存档「{title}」")
    return jsonify(ok=True, id=hid)


@bp.get("/calc/history")
def calc_history():
    rows = q("SELECT * FROM fx_calc_history ORDER BY id DESC LIMIT 30")
    for r in rows:
        r["created"] = _fmt(r["created_at"])
        r["input"] = json.loads(r.pop("input_json") or "{}")
        r["result"] = json.loads(r.pop("result_json") or "{}")
    return jsonify(rows=rows)


@bp.post("/calc/history/<int:hid>/delete")
def calc_history_delete(hid):
    x("DELETE FROM fx_calc_history WHERE id=?", (hid,))
    return jsonify(ok=True)


@bp.get("/config")
def config_get():
    return jsonify(**_config())


@bp.post("/config")
def config_set():
    d = request.get_json(force=True) or {}
    cfg = _config()
    if "buffer_pct" in d:
        try:
            v = float(d["buffer_pct"])
        except (TypeError, ValueError):
            return jsonify(ok=False, msg="buffer_pct 必须是数字"), 400
        if not 0 <= v <= 20:
            return jsonify(ok=False, msg="buffer_pct 取值 0~20"), 400
        cfg["buffer_pct"] = v
    if "cover_days" in d:
        try:
            v = int(d["cover_days"])
        except (TypeError, ValueError):
            return jsonify(ok=False, msg="cover_days 必须是整数"), 400
        if not 7 <= v <= 180:
            return jsonify(ok=False, msg="cover_days 取值 7~180"), 400
        cfg["cover_days"] = v
    set_setting("fx_config", cfg)
    log_event("fx", f"跨境配置更新：汇损缓冲 {cfg['buffer_pct']}%，备货覆盖 {cfg['cover_days']} 天")
    return jsonify(ok=True, **cfg)


# ================================================================ 订单利润跨境化

def _cross_shops():
    """启用中的跨境店铺（config_json.currency 非 CNY 且在支持列表内）。"""
    out = []
    for s in q("SELECT * FROM shops WHERE enabled=1"):
        try:
            cur = (dec_config(s["config_json"]).get("currency") or "CNY").upper()
        except (ValueError, TypeError):
            continue
        if cur != "CNY" and cur in CURRENCIES:
            s["currency"] = cur
            out.append(s)
    return out


def _job_order_fx():
    """订单 CNY 折算 JOB：对跨境店铺已核算利润(profit 非空)的订单，按订单创建时点汇率
    把 amount/fee/profit 折算为 CNY，明细写 fx_order_fx（order_id 主键=天然幂等），
    并把 orders.profit 更新为 CNY 口径（只改数值不改结构）。"""
    n = 0
    for shop in _cross_shops():
        orders = q("""SELECT o.id, o.amount, o.fee, o.profit, o.created_at FROM orders o
                      WHERE o.shop_id=? AND o.profit IS NOT NULL
                        AND o.id NOT IN (SELECT order_id FROM fx_order_fx)
                      ORDER BY o.id LIMIT 200""", (shop["id"],))
        for o in orders:
            rate = get_rate(shop["currency"], o["created_at"])
            if rate is None:
                continue
            amount_cny = round((o["amount"] or 0) * rate, 2)
            fee_cny = round((o["fee"] or 0) * rate, 2)
            profit_cny = round((o["profit"] or 0) * rate, 2)
            x("""INSERT OR IGNORE INTO fx_order_fx(order_id,currency,rate,amount_cny,fee_cny,profit_cny,created_at)
                 VALUES(?,?,?,?,?,?,?)""",
              (o["id"], shop["currency"], rate, amount_cny, fee_cny, profit_cny, now()))
            # NOT IN 过滤 + order_id 主键双保险：重复运行不会二次折算（幂等）
            x("UPDATE orders SET profit=? WHERE id=?", (profit_cny, o["id"]))
            n += 1
            if profit_cny < 0:
                pno = q("SELECT platform_no FROM orders WHERE id=?", (o["id"],), one=True)
                _fx_alert("HIGH", "fx_loss",
                          f"跨境亏损单：{pno['platform_no']}",
                          f"折算后利润 ¥{profit_cny}（{shop['currency']} 口径 {o['profit']}，"
                          f"汇率 {rate}），请核查该市场定价与费用配置")
    if n:
        log_event("fx", f"跨境订单折算：{n} 单利润已转 CNY 口径（按订单时点汇率）")
    return n


@bp.get("/orders")
def orders_fx_list():
    rows = q("""SELECT f.*, o.platform_no, o.amount amount_fx, o.profit profit_now, s.name shop_name
                FROM fx_order_fx f JOIN orders o ON o.id=f.order_id
                JOIN shops s ON s.id=o.shop_id ORDER BY f.order_id DESC LIMIT 50""")
    for r in rows:
        r["created"] = _fmt(r["created_at"])
    total = q("""SELECT COUNT(*) n, COALESCE(ROUND(SUM(profit_cny),2),0) profit,
                 COALESCE(ROUND(SUM(amount_cny),2),0) gmv FROM fx_order_fx""", one=True)
    return jsonify(rows=rows, total=total,
                   shops=[{"code": s["code"], "name": s["name"], "currency": s["currency"]}
                          for s in _cross_shops()],
                   note="口径说明：外币订单按「订单创建时点」的 fx_rates 行情折算为 CNY；"
                        "orders.profit 已更新为 CNY 口径，原币种金额与所用汇率见本表明细。")


@bp.post("/orders/run")
def orders_fx_run():
    return jsonify(ok=True, converted=_job_order_fx())


# ================================================================ 海外仓库存（手工维护）

@bp.get("/overseas")
def overseas_list():
    rows = q("""SELECT v.*, p.sku, p.name pname, p.weight FROM fx_overseas_stock v
                JOIN products p ON p.id=v.product_id ORDER BY v.market, p.sku""")
    for r in rows:
        r["updated"] = _fmt(r["updated_at"])
    return jsonify(rows=rows)


@bp.post("/overseas/set")
def overseas_set():
    """维护海外仓现货：market + sku + qty（覆盖式，幂等）。"""
    d = request.get_json(force=True) or {}
    market = (d.get("market") or "").strip()
    if not q("SELECT id FROM fx_market_fees WHERE market=?", (market,), one=True):
        return jsonify(ok=False, msg=f"市场 {market} 未配置"), 400
    p = q("SELECT id, sku FROM products WHERE sku=?", ((d.get("sku") or "").strip(),), one=True)
    if not p:
        return jsonify(ok=False, msg="SKU 不存在"), 400
    try:
        qty = int(d.get("qty"))
    except (TypeError, ValueError):
        return jsonify(ok=False, msg="数量必须是整数"), 400
    if qty < 0:
        return jsonify(ok=False, msg="数量不能为负"), 400
    x("""INSERT INTO fx_overseas_stock(market,product_id,qty,updated_at) VALUES(?,?,?,?)
         ON CONFLICT(market,product_id) DO UPDATE SET qty=excluded.qty, updated_at=excluded.updated_at""",
      (market, p["id"], qty, now()))
    log_event("fx", f"海外仓库存维护：{market} {p['sku']} = {qty}")
    return jsonify(ok=True)


# ================================================================ FBO/FBA 备货计划

def _velocity_30d(product_id):
    """近 30 天日均销量（读核心 orders/order_items，剔除取消/异常单）。"""
    since = now() - 30 * 86400
    r = q("""SELECT COALESCE(SUM(oi.qty),0) v FROM order_items oi
             JOIN orders o ON o.id=oi.order_id
             WHERE oi.product_id=? AND o.created_at>=?
               AND o.status NOT IN ('CANCELLED','EXCEPTION')""", (product_id, since), one=True)
    return r["v"] / 30.0


def _in_transit(market, product_id):
    """在途 = 已确认(CONFIRMED)未收货的备货计划中的该 SKU 数量。"""
    r = q("""SELECT COALESCE(SUM(i.qty),0) v FROM fx_shipment_items i
             JOIN fx_shipment_plans p ON p.id=i.plan_id
             WHERE p.market=? AND i.product_id=? AND p.status='CONFIRMED'""",
          (market, product_id), one=True)
    return r["v"]


def generate_plan(market, cover_days=None, template_id=None):
    """生成备货计划：建议量 = ceil(日均销速×覆盖天数) - 海外仓现货 - 在途。
    仅收录建议量 > 0 的 SKU；装箱重量 = qty × 商品单重，头程费用按模板逐 SKU 估算。
    返回 (err, plan_id or None)。无缺口时返回 (None, None)。"""
    if not q("SELECT id FROM fx_market_fees WHERE market=?", (market,), one=True):
        return f"市场 {market} 未配置费用", None
    cover = int(cover_days or _config()["cover_days"])
    tpl = _pick_template(market, template_id)
    if not tpl:
        return f"市场 {market} 无可用头程模板", None
    onhand = {r["product_id"]: r["qty"] for r in
              q("SELECT product_id, qty FROM fx_overseas_stock WHERE market=?", (market,))}
    items = []
    for p in q("SELECT * FROM products ORDER BY sku"):
        vel = _velocity_30d(p["id"])
        target = math.ceil(vel * cover)
        need = target - onhand.get(p["id"], 0) - _in_transit(market, p["id"])
        if need <= 0:
            continue
        weight_g = int(round(need * (p["weight"] or 0.3) * 1000))
        fee, _, _ = calc_freight(weight_g, None, tpl)
        items.append((p["id"], need, weight_g, fee, round(vel, 2)))
    if not items:
        return None, None
    pid = x("""INSERT INTO fx_shipment_plans(code,market,template_id,cover_days,status,
               total_qty,total_weight_g,freight_est,created_at) VALUES('',?,?,?,'SUGGESTED',?,?,?,?)""",
            (market, tpl["id"], cover, sum(i[1] for i in items),
             sum(i[2] for i in items), round(sum(i[3] for i in items), 2), now()))
    code = f"SP-{pid:05d}"
    x("UPDATE fx_shipment_plans SET code=? WHERE id=?", (code, pid))
    for prod_id, qty, weight_g, fee, _vel in items:
        x("""INSERT INTO fx_shipment_items(plan_id,product_id,qty,weight_g,freight_est)
             VALUES(?,?,?,?,?)""", (pid, prod_id, qty, weight_g, fee))
    log_event("fx", f"备货计划 {code} 生成：{market} · {len(items)} SKU / "
                    f"{sum(i[1] for i in items)} 件 · 头程约 ¥{round(sum(i[3] for i in items), 2)}")
    return None, pid


@bp.get("/plans")
def plans_list():
    rows = q("""SELECT pl.*, t.name tpl_name, t.leadtime_days,
                (SELECT COUNT(*) FROM fx_shipment_items i WHERE i.plan_id=pl.id) n_sku
                FROM fx_shipment_plans pl
                LEFT JOIN fx_freight_templates t ON t.id=pl.template_id
                ORDER BY pl.id DESC LIMIT 40""")
    for r in rows:
        r["created"] = _fmt(r["created_at"])
        r["confirmed"] = _fmt(r["confirmed_at"])
    return jsonify(rows=rows)


@bp.get("/plans/<int:pid>")
def plan_detail(pid):
    pl = q("""SELECT pl.*, t.name tpl_name FROM fx_shipment_plans pl
              LEFT JOIN fx_freight_templates t ON t.id=pl.template_id WHERE pl.id=?""",
           (pid,), one=True)
    if not pl:
        return jsonify(ok=False, msg="计划不存在"), 404
    items = q("""SELECT i.*, p.sku, p.name pname FROM fx_shipment_items i
                 JOIN products p ON p.id=i.product_id WHERE i.plan_id=? ORDER BY p.sku""", (pid,))
    pl["created"] = _fmt(pl["created_at"])
    return jsonify(plan=pl, items=items)


@bp.get("/plans/<int:pid>/manifest_text")
def plan_manifest_text(pid):
    """备货装箱交接单文字版（可打印/交货代）：SKU 明细、装箱重量、预估头程、
    申报价值（按采购成本口径）。"""
    pl = q("""SELECT pl.*, t.name tpl_name, t.leadtime_days FROM fx_shipment_plans pl
              LEFT JOIN fx_freight_templates t ON t.id=pl.template_id WHERE pl.id=?""",
           (pid,), one=True)
    if not pl:
        return jsonify(ok=False, msg="计划不存在"), 404
    items = q("""SELECT i.*, p.sku, p.name pname, p.cost FROM fx_shipment_items i
                 JOIN products p ON p.id=i.product_id WHERE i.plan_id=? ORDER BY p.sku""", (pid,))
    st_txt = {"SUGGESTED": "待确认", "CONFIRMED": "备货中(在途)",
              "RECEIVED": "已入海外仓", "CANCELLED": "已取消"}.get(pl["status"], pl["status"])
    lines = [
        f"跨境备货装箱单 {pl['code']}（目的市场 {pl['market']} · {st_txt}）",
        f"头程专线 {pl['tpl_name'] or '-'} · 预计时效 {pl['leadtime_days'] or '-'} 天 · "
        f"覆盖 {pl['cover_days']} 天销量 · 创建 {_fmt(pl['created_at'])}",
        "-" * 46,
    ]
    declare_total = 0.0
    for it in items:
        declare = round(it["cost"] * it["qty"], 2)
        declare_total += declare
        lines.append(f"{it['sku']:<12} ×{it['qty']:<5} {it['weight_g'] / 1000:>7.1f} kg  "
                     f"头程约 ¥{it['freight_est']:<9} 申报 ¥{declare}（{it['pname']}）")
    lines.append("-" * 46)
    lines.append(f"合计 {pl['total_qty']} 件 / {pl['total_weight_g'] / 1000:.1f} kg · "
                 f"头程预估 ¥{pl['freight_est']} · 申报价值合计 ¥{round(declare_total, 2)}（采购成本口径）")
    return jsonify(ok=True, text="\n".join(lines))


@bp.post("/plans/generate")
def plans_generate():
    d = request.get_json(force=True) or {}
    market = (d.get("market") or "").strip()
    cover = d.get("cover_days")
    if cover is not None:
        try:
            cover = int(cover)
        except (TypeError, ValueError):
            return jsonify(ok=False, msg="覆盖天数必须是整数"), 400
        if not 7 <= cover <= 180:
            return jsonify(ok=False, msg="覆盖天数取值 7~180"), 400
    err, pid = generate_plan(market, cover, d.get("template_id"))
    if err:
        return jsonify(ok=False, msg=err), 400
    if pid is None:
        return jsonify(ok=True, created=0, msg="海外仓现货+在途已覆盖目标销量，无需备货")
    return jsonify(ok=True, created=1, id=pid)


@bp.post("/plans/<int:pid>/confirm")
def plan_confirm(pid):
    """确认为备货任务：SUGGESTED → CONFIRMED，计入在途。幂等。"""
    pl = q("SELECT * FROM fx_shipment_plans WHERE id=?", (pid,), one=True)
    if not pl:
        return jsonify(ok=False, msg="计划不存在"), 404
    if pl["status"] == "CONFIRMED":
        return jsonify(ok=True, msg="已确认（幂等）")
    if pl["status"] != "SUGGESTED":
        return jsonify(ok=False, msg=f"状态 {pl['status']} 不可确认"), 400
    x("UPDATE fx_shipment_plans SET status='CONFIRMED', confirmed_at=? WHERE id=?", (now(), pid))
    log_event("fx", f"备货计划 {pl['code']} 已确认为备货任务（{pl['total_qty']} 件转在途）")
    return jsonify(ok=True)


@bp.post("/plans/<int:pid>/receive")
def plan_receive(pid):
    """海外仓收货：CONFIRMED → RECEIVED，明细数量回补 fx_overseas_stock（在途转现货）。"""
    pl = q("SELECT * FROM fx_shipment_plans WHERE id=?", (pid,), one=True)
    if not pl:
        return jsonify(ok=False, msg="计划不存在"), 404
    if pl["status"] == "RECEIVED":
        return jsonify(ok=True, msg="已收货（幂等）")
    if pl["status"] != "CONFIRMED":
        return jsonify(ok=False, msg=f"状态 {pl['status']} 不可收货，请先确认"), 400
    for it in q("SELECT * FROM fx_shipment_items WHERE plan_id=?", (pid,)):
        x("""INSERT INTO fx_overseas_stock(market,product_id,qty,updated_at) VALUES(?,?,?,?)
             ON CONFLICT(market,product_id) DO UPDATE
             SET qty=qty+excluded.qty, updated_at=excluded.updated_at""",
          (pl["market"], it["product_id"], it["qty"], now()))
    x("UPDATE fx_shipment_plans SET status='RECEIVED', received_at=? WHERE id=?", (now(), pid))
    log_event("fx", f"备货计划 {pl['code']} 海外仓收货完成，{pl['total_qty']} 件已入 {pl['market']} 现货")
    return jsonify(ok=True)


@bp.post("/plans/<int:pid>/cancel")
def plan_cancel(pid):
    pl = q("SELECT * FROM fx_shipment_plans WHERE id=?", (pid,), one=True)
    if not pl:
        return jsonify(ok=False, msg="计划不存在"), 404
    if pl["status"] == "CANCELLED":
        return jsonify(ok=True, msg="已取消（幂等）")
    if pl["status"] not in ("SUGGESTED", "CONFIRMED"):
        return jsonify(ok=False, msg=f"状态 {pl['status']} 不可取消"), 400
    x("UPDATE fx_shipment_plans SET status='CANCELLED' WHERE id=?", (pid,))
    log_event("fx", f"备货计划 {pl['code']} 已取消")
    return jsonify(ok=True)


# ================================================================ 概览统计

@bp.get("/stats")
def stats():
    conv = q("""SELECT COUNT(*) n, COALESCE(ROUND(SUM(profit_cny),2),0) profit
                FROM fx_order_fx""", one=True)
    plans = q("""SELECT SUM(CASE WHEN status='SUGGESTED' THEN 1 ELSE 0 END) suggested,
                 SUM(CASE WHEN status='CONFIRMED' THEN 1 ELSE 0 END) confirmed
                 FROM fx_shipment_plans""", one=True)
    return jsonify(
        pairs=len(BASE_RATES), markets=q("SELECT COUNT(*) n FROM fx_market_fees", one=True)["n"],
        templates=q("SELECT COUNT(*) n FROM fx_freight_templates WHERE enabled=1", one=True)["n"],
        converted_orders=conv["n"], converted_profit=conv["profit"],
        plans_suggested=plans["suggested"] or 0, plans_confirmed=plans["confirmed"] or 0,
        overseas_units=q("SELECT COALESCE(SUM(qty),0) v FROM fx_overseas_stock", one=True)["v"],
        calc_saved=q("SELECT COUNT(*) n FROM fx_calc_history", one=True)["n"],
        markets_list=q("SELECT market, name, platform, currency FROM fx_market_fees ORDER BY platform, market"),
        products=q("SELECT sku, name, cost, weight FROM products ORDER BY sku"),
        config=_config())


# ================================================================ 定时任务 / 演示数据

JOBS = [("FX汇率刷新", 45, _job_rates), ("FX订单折算", 30, _job_order_fx)]

# 市场费用行业参考值（客户可在页面自行修改）：
# 佣金/支付费为公开费率表常见档位；FBO/FBA 履约费为轻小件参考（当地货币计）
FEE_PRESETS = [
    ("ozon", "ozon-ru", "Ozon 俄罗斯", "RUB", 16.0, 1.6, 76.0, 12.0),
    ("amazon", "amazon-us", "Amazon 美国站", "USD", 15.0, 2.9, 3.2, 0.4),
    ("amazon", "amazon-de", "Amazon 德国站", "EUR", 15.0, 2.7, 3.0, 0.45),
    ("tiktok", "tt-us", "TikTok Shop 美国", "USD", 8.0, 2.0, 2.5, 0.35),
    ("tiktok", "tt-sea", "TikTok Shop 东南亚", "USD", 6.0, 2.0, 1.2, 0.3),
]
# 头程专线参考：名称 / 首重g / 首重价¥ / 续重单位g / 续重价¥ / 抛比 / 时效天 / 可达市场
FREIGHT_PRESETS = [
    ("云途全球专线标准", 100, 22.0, 100, 8.5, 8000, 12, "amazon-us,tt-us,amazon-de"),
    ("燕文经济小包", 100, 15.0, 100, 6.0, 8000, 18, "amazon-us,amazon-de,tt-us,tt-sea,ozon-ru"),
    ("俄罗斯优先专线", 200, 18.0, 100, 5.5, 8000, 10, "ozon-ru"),
    ("美森海运快船(FBA重货)", 1000, 12.0, 1000, 9.0, 6000, 28, "amazon-us"),
]


def seed_demo():
    """演示数据（分段幂等）：30 天汇率历史（确定性随机游走）、费用参考值、头程模板、
    海外仓现货样例；并为 Amazon US 店铺补 currency=USD（跨境订单折算 JOB 的扫描依据，
    与 ozon 适配器的 config_json.currency 约定一致）。"""
    if not q("SELECT id FROM fx_rates LIMIT 1", one=True):
        rnd = random.Random(20260726)
        t0 = now()
        for pair, base in BASE_RATES.items():
            rate = base * (1 + rnd.uniform(-0.012, 0.012))
            for day in range(30, 0, -1):
                rate = rate * (1 + rnd.uniform(-0.004, 0.004))
                x("INSERT INTO fx_rates(pair,rate,source,ts) VALUES(?,?,?,?)",
                  (pair, round(rate, 6), "内置基准", t0 - day * 86400))
            x("INSERT INTO fx_rates(pair,rate,source,ts) VALUES(?,?,?,?)",
              (pair, base, "内置基准", t0))
        log_event("fx", f"内置基准汇率就绪：{'、'.join(f'{p}={v}' for p, v in BASE_RATES.items())}（2026 静态初值）")
    if not q("SELECT id FROM fx_market_fees LIMIT 1", one=True):
        for pf, mk, name, cur, comm, pay, fixed, per_kg in FEE_PRESETS:
            x("""INSERT INTO fx_market_fees(platform,market,name,currency,commission_pct,payment_pct,
                 fulfill_fixed,fulfill_per_kg,note,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)""",
              (pf, mk, name, cur, comm, pay, fixed, per_kg, "参考值，客户可改", now()))
        log_event("fx", f"市场费用参考值预置：{len(FEE_PRESETS)} 个平台站点")
    if not q("SELECT id FROM fx_freight_templates LIMIT 1", one=True):
        for name, fg, fp, cg, cp, ratio, days, markets in FREIGHT_PRESETS:
            x("""INSERT INTO fx_freight_templates(name,first_weight_g,first_price,cont_unit_g,
                 cont_price,vol_ratio,leadtime_days,markets,enabled,created_at)
                 VALUES(?,?,?,?,?,?,?,?,1,?)""",
              (name, fg, fp, cg, cp, ratio, days, markets, now()))
        log_event("fx", f"头程运费模板预置：{len(FREIGHT_PRESETS)} 条专线")
    if not q("SELECT id FROM fx_overseas_stock LIMIT 1", one=True):
        demo = [("amazon-us", "SKU-D201", 120), ("amazon-us", "SKU-D202", 80),
                ("ozon-ru", "SKU-H101", 60), ("ozon-ru", "SKU-T001", 90), ("tt-us", "SKU-B301", 40)]
        for market, sku, qty in demo:
            p = q("SELECT id FROM products WHERE sku=?", (sku,), one=True)
            if p:
                x("""INSERT OR IGNORE INTO fx_overseas_stock(market,product_id,qty,updated_at)
                     VALUES(?,?,?,?)""", (market, p["id"], qty, now()))
        log_event("fx", "海外仓现货样例已就绪（页面可手工维护）")
    # 跨境店铺标记：Amazon US 结算币种 USD（仅补充 config_json 键值，属明确业务配置动作）
    s = q("SELECT * FROM shops WHERE code='AMZ01'", (), one=True)
    if s:
        try:
            cfg = dec_config(s["config_json"])
        except ValueError:
            cfg = {}
        if "currency" not in cfg:
            cfg["currency"] = "USD"
            x("UPDATE shops SET config_json=? WHERE id=?", (enc_config(cfg), s["id"]))
            log_event("fx", "店铺 AMZ01 标记为跨境店（结算币种 USD），订单利润将按时点汇率折算 CNY")
