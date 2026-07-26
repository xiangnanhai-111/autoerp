"""通道 B 落地点：浏览器插件捕获的数据从这里进 ERP（/api/ingest/<platform>）。

安全设计（§5.3 硬要求）：
- 插件带不了 session cookie，本端点用独立令牌认证（X-ERP-Token 头），不许直接放行；
- 令牌优先取环境变量 ERP_INGEST_TOKEN；未设置则首启自动生成并存 settings
  （仅 admin 可在「通道B」页查看/轮换），令牌永不写日志；
- 经 Blueprint.record_once 挂前置门，在核心 auth_guard 之前接管本路径——
  与 rbac 登录门同一个机制，核心零改动。

数据流：插件拦截卖家后台自己的接口响应（JSON）→ POST 原始 payload →
NORMALIZERS[platform] 标准化 → pull_shop_orders 直接投喂（幂等）→ 审单/分仓流水线。
发货回传：插件从 /api/ingest/shipments 取待回填运单号，在平台后台填输入框（用户自己点提交）。
"""
import secrets

from flask import Blueprint, jsonify, request

from ..db import q, x, now, get_setting, set_setting, log_event
from ..services import orders as ordersvc

MODULE = {"key": "ingest", "label": "通道B·插件", "icon": "🧲", "order": 17}

SCHEMA = """
CREATE TABLE IF NOT EXISTS ingest_log(
  id INTEGER PRIMARY KEY, ts REAL, platform TEXT, shop_id INTEGER, kind TEXT,
  items_n INTEGER DEFAULT 0, imported_n INTEGER DEFAULT 0, note TEXT DEFAULT '', ip TEXT);
CREATE INDEX IF NOT EXISTS idx_ingest_log_ts ON ingest_log(ts);
"""

bp = Blueprint("m_ingest", __name__, url_prefix="/api/ingest")

PLATFORMS = ("ozon", "amazon", "tiktok", "generic")


# ---------------- 令牌 ----------------
def get_token():
    import os
    envt = os.environ.get("ERP_INGEST_TOKEN")
    if envt:
        return envt
    t = get_setting("ingest.token")
    if not t:
        t = secrets.token_urlsafe(32)
        set_setting("ingest.token", t)
        log_event("ingest", "通道B接入令牌已自动生成（通道B页可查看/轮换）")
    return t


def _token_ok(req):
    got = req.headers.get("X-ERP-Token") or ""
    return bool(got) and secrets.compare_digest(got, get_token())


# ---------------- 标准化器：平台内部接口 JSON → 标准订单列表 ----------------
def _f(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _addr(v):
    """地址兜底：捕获数据常只有城市名，补齐后缀避免误触「地址过短」审单规则
    ——插件通道拿不到完整地址是常态（平台脱敏），完整地址以平台后台为准。"""
    s = str(v or "").strip() or "插件捕获"
    return s if len(s) >= 8 else s + "·详见平台后台"


def _dig(d, *paths):
    """按候选路径取第一个非空值。路径 'a.b' 表示 d['a']['b']。"""
    for p in paths:
        cur = d
        ok = True
        for k in p.split("."):
            if isinstance(cur, dict) and k in cur:
                cur = cur[k]
            else:
                ok = False
                break
        if ok and cur not in (None, "", []):
            return cur
    return None


def _norm_ozon(payload):
    """Ozon 卖家后台 posting 列表（/api/v3/posting/fbs/list 等）。"""
    rows = _dig(payload, "result.postings", "result.orders", "postings", "result") or []
    if isinstance(rows, dict):
        rows = [rows]
    out = []
    for p in rows:
        if not isinstance(p, dict):
            continue
        pno = _dig(p, "posting_number", "order_number", "order_id")
        items = []
        for it in (p.get("products") or p.get("items") or []):
            sku = _dig(it, "offer_id", "sku", "article")
            if sku:
                items.append({"sku": str(sku), "qty": int(_f(it.get("quantity") or it.get("qty"), 1)),
                              "price": _f(_dig(it, "price", "unit_price"))})
        if not pno or not items:
            continue
        buyer = _dig(p, "customer.name", "addressee.name", "buyer") or "Ozon 买家"
        addr = _addr(_dig(p, "customer.address.address_tail", "analytics_data.city",
                          "delivery_address", "address"))
        out.append({"platform_no": str(pno), "buyer": buyer, "receiver": buyer,
                    "address": addr, "region": "跨境", "paid_at": now(),
                    "amount": round(sum(i["qty"] * i["price"] for i in items), 2), "items": items})
    return out


def _norm_tiktok(payload):
    rows = _dig(payload, "data.orders", "data.order_list", "orders", "data") or []
    if isinstance(rows, dict):
        rows = [rows]
    out = []
    for p in rows:
        if not isinstance(p, dict):
            continue
        pno = _dig(p, "order_id", "id", "main_order_id")
        items = []
        for it in (p.get("line_items") or p.get("items") or p.get("order_line_list") or []):
            sku = _dig(it, "seller_sku", "sku", "sku_id")
            if sku:
                items.append({"sku": str(sku), "qty": int(_f(it.get("quantity") or it.get("qty"), 1)),
                              "price": _f(_dig(it, "sale_price", "price", "unit_price"))})
        if not pno or not items:
            continue
        buyer = _dig(p, "buyer_username", "buyer", "user_name") or "TikTok 买家"
        addr = _addr(_dig(p, "recipient_address.full_address", "shipping_address", "address"))
        out.append({"platform_no": str(pno), "buyer": buyer, "receiver": buyer,
                    "address": addr, "region": "跨境", "paid_at": now(),
                    "amount": round(sum(i["qty"] * i["price"] for i in items), 2), "items": items})
    return out


def _norm_amazon(payload):
    rows = _dig(payload, "payload.Orders", "Orders", "orders", "payload") or []
    if isinstance(rows, dict):
        rows = [rows]
    out = []
    for p in rows:
        if not isinstance(p, dict):
            continue
        pno = _dig(p, "AmazonOrderId", "amazon_order_id", "order_id")
        items = []
        for it in (p.get("OrderItems") or p.get("items") or []):
            sku = _dig(it, "SellerSKU", "seller_sku", "sku")
            if sku:
                items.append({"sku": str(sku),
                              "qty": int(_f(_dig(it, "QuantityOrdered", "quantity", "qty"), 1)),
                              "price": _f(_dig(it, "ItemPrice.Amount", "price", "unit_price"))})
        if not pno or not items:
            continue
        buyer = _dig(p, "BuyerInfo.BuyerName", "buyer") or "Amazon 买家"
        addr = _addr(_dig(p, "ShippingAddress.AddressLine1", "ShippingAddress.City", "address"))
        out.append({"platform_no": str(pno), "buyer": buyer, "receiver": buyer,
                    "address": addr, "region": "跨境", "paid_at": now(),
                    "amount": round(sum(i["qty"] * i["price"] for i in items), 2), "items": items})
    return out


def _norm_generic(payload):
    """插件/脚本已标准化的直传格式：[{platform_no, buyer, address, items:[{sku,qty,price}]}]"""
    rows = payload if isinstance(payload, list) else _dig(payload, "orders", "rows") or []
    out = []
    for p in rows:
        if not isinstance(p, dict) or not p.get("platform_no") or not p.get("items"):
            continue
        items = [{"sku": str(i["sku"]), "qty": int(_f(i.get("qty"), 1)), "price": _f(i.get("price"))}
                 for i in p["items"] if i.get("sku")]
        if not items:
            continue
        out.append({"platform_no": str(p["platform_no"]),
                    "buyer": p.get("buyer") or "插件导入买家",
                    "receiver": p.get("receiver") or p.get("buyer") or "插件导入买家",
                    "address": _addr(p.get("address")),
                    "region": p.get("region") or "跨境", "paid_at": now(),
                    "amount": round(_f(p.get("amount")) or
                                    sum(i["qty"] * i["price"] for i in items), 2),
                    "items": items})
    return out


NORMALIZERS = {"ozon": _norm_ozon, "tiktok": _norm_tiktok,
               "amazon": _norm_amazon, "generic": _norm_generic}


# ---------------- 店铺路由：platform → 接收店铺 ----------------
def _target_shop(platform, shop_id=None):
    if shop_id:
        return q("SELECT * FROM shops WHERE id=? AND enabled=1", (shop_id,), one=True)
    # 优先 csv 通道且映射预设匹配的店铺（通道 B 与通道 C 共用店铺与出箱队列）
    for s in q("SELECT * FROM shops WHERE enabled=1 ORDER BY id"):
        try:
            from ..adapters.csv_file import ferry_platform
            if s["adapter"] == "csv" and ferry_platform(s) == platform:
                return s
        except Exception:
            continue
    for s in q("SELECT * FROM shops WHERE enabled=1 ORDER BY id"):
        if platform in (s["platform"] or "").lower() or platform in (s["adapter"] or "").lower():
            return s
    # 兜底：任一 csv 通道店铺（generic 直传等场景；建议显式传 shop_id 精确路由）
    return q("SELECT * FROM shops WHERE enabled=1 AND adapter='csv' ORDER BY id LIMIT 1", one=True)


# ---------------- 请求处理（由前置门在核心 auth_guard 之前调用） ----------------
def _handle_ingest(platform):
    if not _token_ok(request):
        return jsonify(ok=False, msg="令牌无效"), 401
    if platform not in NORMALIZERS:
        return jsonify(ok=False, msg=f"platform 只能是 {'/'.join(PLATFORMS)}"), 400
    d = request.get_json(silent=True) or {}
    payload = d.get("payload")
    if payload is None:
        return jsonify(ok=False, msg="缺少 payload"), 400
    try:
        rows = NORMALIZERS[platform](payload)
    except Exception as e:
        return jsonify(ok=False, msg=f"payload 解析失败: {str(e)[:100]}"), 400
    shop = _target_shop(platform, d.get("shop_id"))
    if not shop:
        return jsonify(ok=False, msg=f"找不到接收 {platform} 数据的启用店铺"), 404
    known = {r["sku"] for row in rows for r in row["items"]}
    missing = {s for s in known
               if not q("SELECT 1 FROM products WHERE sku=?", (s,), one=True)}
    rows_ok = [r for r in rows if not any(i["sku"] in missing for i in r["items"])]
    imported = ordersvc.pull_shop_orders(shop, orders=rows_ok)
    ordersvc.audit_new()
    ordersvc.route_audited()
    ip = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip() or request.remote_addr
    x("INSERT INTO ingest_log(ts,platform,shop_id,kind,items_n,imported_n,note,ip) "
      "VALUES(?,?,?,?,?,?,?,?)",
      (now(), platform, shop["id"], "orders", len(rows), imported,
       f"未登记SKU跳过 {len(rows) - len(rows_ok)} 单: {','.join(sorted(missing)[:5])}" if missing else "",
       ip))
    if imported:
        log_event("ingest", f"通道B捕获入库 {imported} 单（{platform} → {shop['code']}），已走完审单/分仓")
    return jsonify(ok=True, total=len(rows), imported=imported,
                   skipped_unknown_sku=len(rows) - len(rows_ok),
                   unknown_skus=sorted(missing)[:20], shop=shop["code"])


def _handle_shipments(platform):
    """插件取待回填运单号（复用通道 C 的 ferry_outbox 出箱队列）。"""
    if not _token_ok(request):
        return jsonify(ok=False, msg="令牌无效"), 401
    rows = q("""SELECT f.platform_no, f.waybill, f.carrier, s.code shop_code
                FROM ferry_outbox f JOIN shops s ON s.id=f.shop_id
                WHERE f.exported_at IS NULL ORDER BY f.id LIMIT 200""")
    return jsonify(ok=True, rows=rows)


@bp.record_once
def _install_gate(state):
    app = state.app

    def ingest_gate():
        p = request.path
        if not p.startswith("/api/ingest/"):
            return None
        seg = p.split("/")[3] if p.count("/") >= 3 else ""
        if request.method == "POST" and seg in NORMALIZERS:
            return _handle_ingest(seg)
        if request.method == "GET" and seg == "shipments":
            return _handle_shipments(request.args.get("platform"))
        return None  # 其余 /api/ingest/*（状态页等）走正常 session + 权限链路

    app.before_request(ingest_gate)


@bp.post("/<platform>")
def ingest_route(platform):
    """保证 URL 显式存在；正常情况下由前置门（token 认证）提前接管。"""
    return _handle_ingest(platform)


# ---------------- 会话侧管理端点（走正常权限） ----------------
@bp.get("/status")
def status():
    from flask import session
    tok = get_token()
    is_admin = session.get("role") == "admin" or session.get("user") == "admin"
    logs = q("SELECT * FROM ingest_log ORDER BY id DESC LIMIT 30")
    import time as _t
    for l in logs:
        l["time"] = _t.strftime("%m-%d %H:%M:%S", _t.localtime(l["ts"]))
        s = q("SELECT code FROM shops WHERE id=?", (l["shop_id"],), one=True)
        l["shop_code"] = s["code"] if s else "-"
    total = q("SELECT COUNT(*) n, COALESCE(SUM(imported_n),0) i FROM ingest_log", one=True)
    import os
    return jsonify(ok=True, token=(tok if is_admin else tok[:4] + "****"),
                   token_source="env" if os.environ.get("ERP_INGEST_TOKEN") else "settings",
                   captures=total["n"], imported=total["i"], logs=logs,
                   platforms=list(PLATFORMS),
                   pending_shipments=q("SELECT COUNT(*) n FROM ferry_outbox WHERE exported_at IS NULL",
                                       one=True)["n"])


@bp.post("/token/rotate")
def rotate_token():
    from flask import session
    if not (session.get("role") == "admin" or session.get("user") == "admin"):
        return jsonify(ok=False, msg="仅管理员可轮换令牌"), 403
    import os
    if os.environ.get("ERP_INGEST_TOKEN"):
        return jsonify(ok=False, msg="令牌由环境变量 ERP_INGEST_TOKEN 提供，请在部署配置中更换"), 400
    t = secrets.token_urlsafe(32)
    set_setting("ingest.token", t)
    log_event("ingest", "通道B接入令牌已轮换（旧令牌立即失效）")
    return jsonify(ok=True, token=t)
