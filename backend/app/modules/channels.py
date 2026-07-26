"""渠道接入：店铺接入向导、适配器状态总览、抓单监控、API 限流配置与平台接入文档。"""
import json, time
from flask import Blueprint, request, jsonify
from ..db import q, x, now, log_event
from ..adapters import REGISTRY, get_adapter
from ..vault import dec_config, enc_config

MODULE = {"key": "channels", "label": "渠道接入", "icon": "🔌", "order": 20}

SCHEMA = """
CREATE TABLE IF NOT EXISTS channels_fetch_stats(
  id INTEGER PRIMARY KEY, shop_id INTEGER, ts REAL,
  fetched INTEGER DEFAULT 0, failed INTEGER DEFAULT 0, note TEXT DEFAULT '');
CREATE INDEX IF NOT EXISTS idx_channels_fetch_shop ON channels_fetch_stats(shop_id, ts);
CREATE TABLE IF NOT EXISTS channels_rate_limits(
  platform TEXT PRIMARY KEY, qps REAL, daily_quota INTEGER, burst INTEGER, note TEXT, updated_at REAL);
CREATE TABLE IF NOT EXISTS channels_push_log(
  id INTEGER PRIMARY KEY, shop_id INTEGER, ts REAL, platform TEXT,
  verified INTEGER, topic TEXT, body TEXT);
"""

bp = Blueprint("m_channels", __name__, url_prefix="/api/channels")

# ---------------- 平台目录：凭证字段清单 / 申请入口 / 接入 checklist ----------------
PLATFORMS = {
    "mock": {
        "label": "模拟平台", "apply_url": "-",
        "fields": [
            {"key": "order_rate", "label": "每次抓单平均单量", "hint": "数字，演示流量强度，如 2", "required": False},
            {"key": "commission_rate", "label": "模拟佣金率", "hint": "小数，如 0.05", "required": False},
        ],
        "apply_note": "无需申请：本地模拟适配器，保存即可跑通全链路，用于演示与联调。",
        "checklist": ["新建店铺（本页向导保存即可）", "总览页自检应返回 ok", "观察订单页开始自动进单"],
    },
    "csv": {
        "label": "文件摆渡（通道C）", "apply_url": "-",
        "fields": [
            {"key": "ferry_platform", "label": "列名映射预设", "hint": "ozon/amazon/tiktok/generic，决定导入文件表头识别", "required": False},
            {"key": "commission_rate", "label": "平台佣金率", "hint": "小数，如 0.08，勾对期望值用", "required": False},
        ],
        "sign_algo": "无（不调平台接口，用户上传后台导出文件）",
        "apply_note": "无需任何申请与授权，今天下午就能用：平台后台导出订单/账单文件 → 文件摆渡页上传；"
                      "发货后导出平台模板回传。官方 API 审批下来后可无缝切换适配器。",
        "checklist": ["本页向导保存店铺（选择列名映射预设）", "平台后台导出订单 CSV",
                      "文件摆渡页上传 → 自动走完审单/分仓", "发货后导出批量发货模板回传平台"],
    },
    "taobao": {
        "label": "淘宝/天猫", "apply_url": "https://open.taobao.com",
        "fields": [
            {"key": "app_key", "label": "AppKey", "hint": "开放平台应用 Key", "required": True},
            {"key": "app_secret", "label": "AppSecret", "hint": "应用密钥，仅服务端保存", "required": True},
            {"key": "session", "label": "Session(access_token)", "hint": "店铺授权后获得", "required": True},
        ],
        "sign_algo": "MD5(secret + k1v1k2v2升序 + secret) 大写",
        "apply_note": "入驻淘宝开放平台/聚石塔创建应用，店铺授权后获得 session；订单收件人为密文需申请解密资质。",
        "checklist": ["注册开放平台开发者并企业认证", "创建应用申请「订单管理」权限包",
                      "店铺账号扫码授权获取 session", "申请消费者信息解密（奇门）资质",
                      "沙箱联调 trades.sold.get 抓单", "灰度：单店铺低频轮询 3 天核对单量",
                      "上线：切换店铺 adapter=taobao 并配置限流"],
    },
    "jd": {
        "label": "京东", "apply_url": "https://open.jd.com",
        "fields": [
            {"key": "app_key", "label": "app_key", "hint": "宙斯应用 Key", "required": True},
            {"key": "app_secret", "label": "app_secret", "hint": "宙斯应用密钥", "required": True},
            {"key": "access_token", "label": "access_token", "hint": "店铺授权 token（1 年有效）", "required": True},
            {"key": "refresh_token", "label": "refresh_token", "hint": "到期前刷新 access_token 用", "required": False},
        ],
        "sign_algo": "MD5(secret + k1v1k2v2升序 + secret) 大写，业务参数打包 360buy_param_json",
        "apply_note": "入驻京东宙斯创建自研商家应用；MD5 拼接签名，统一路由网关 api.jd.com/routerjson。",
        "checklist": ["注册宙斯开发者并创建自研应用", "申请「订单信息」权限包与 TDE 解密资质",
                      "店铺主账号 OAuth 授权取 access_token", "沙箱 routerjson 联调 pop.order.search",
                      "配置 token 年度刷新提醒任务", "灰度：与商家后台单量核对 3 天", "上线并配置限流参数"],
    },
    "pdd": {
        "label": "拼多多", "apply_url": "https://open.pinduoduo.com",
        "fields": [
            {"key": "client_id", "label": "client_id", "hint": "开放平台应用 ID", "required": True},
            {"key": "client_secret", "label": "client_secret", "hint": "应用密钥", "required": True},
            {"key": "access_token", "label": "access_token", "hint": "店铺授权 token（90 天，需刷新）", "required": True},
            {"key": "refresh_token", "label": "refresh_token", "hint": "单次有效，刷新后立即落库覆盖", "required": False},
        ],
        "sign_algo": "MD5(secret + k1v1k2v2升序 + secret) 大写，type 参数路由接口",
        "apply_note": "MD5 大写签名 + type 参数路由；订单解密需过消费者信息保护审核；限流严格（默认约 5 QPS）。",
        "checklist": ["注册开放平台创建应用", "申请「订单」权限包并通过数据安全审核",
                      "店铺授权换 access_token 并落 refresh_token 定时刷新", "实现令牌桶限流（70031 退避重试）",
                      "联调增量抓单 order.number.list.increment.get", "灰度：大促外时段低频试运行", "上线"],
    },
    "douyin": {
        "label": "抖音小店", "apply_url": "https://op.jinritemai.com",
        "fields": [
            {"key": "app_key", "label": "app_key", "hint": "抖店应用 Key", "required": True},
            {"key": "app_secret", "label": "app_secret", "hint": "抖店应用密钥", "required": True},
            {"key": "access_token", "label": "access_token", "hint": "店铺授权 token（7 天，必须自动刷新）", "required": True},
            {"key": "refresh_token", "label": "refresh_token", "hint": "token.refresh 定时刷新用", "required": False},
        ],
        "sign_algo": "HMAC-SHA256(secret, app_key..method..param_json..timestamp..v)，param_json 按 marshal 规范",
        "apply_note": "HMAC-SHA256 签名 + marshal 参数排序；抓单主链路走消息推送，轮询仅兜底。",
        "checklist": ["注册抖音电商开放平台创建应用", "申请商家自研订单权限包 + 数据安全评估",
                      "店铺授权并部署 token 7 天自动刷新任务", "配置消息推送回调并订阅 trade_TradePaid",
                      "联调 order.searchList 兜底轮询（注意金额单位为分）", "灰度：推送与轮询双链路核对", "上线"],
    },
    "amazon": {
        "label": "Amazon", "apply_url": "https://developer.amazonservices.com",
        "fields": [
            {"key": "lwa_client_id", "label": "LWA Client ID", "hint": "SP-API 应用 LWA 凭证", "required": True},
            {"key": "lwa_client_secret", "label": "LWA Client Secret", "hint": "LWA 密钥", "required": True},
            {"key": "refresh_token", "label": "Refresh Token", "hint": "店铺自授权生成", "required": True},
            {"key": "marketplace_id", "label": "Marketplace ID", "hint": "如 US=ATVPDKIKX0DER", "required": True},
            {"key": "region", "label": "区域端点", "hint": "na / eu / fe，默认 na", "required": False},
        ],
        "sign_algo": "LWA access_token（x-amz-access-token 头）；SigV4 保留实现供 grantless 场景",
        "apply_note": "LWA token 刷新 + 区域端点调用；收件人 PII 需 RDT 受限令牌；库存/发货走异步 Feeds。",
        "checklist": ["Seller Central 注册开发者并创建 SP-API 应用", "完成数据保护政策（DPP）审核",
                      "自授权生成 refresh_token", "联调 LWA 刷新与 GET /orders/v0/orders",
                      "申请 PII 角色并接入 RDT 取收件地址", "Feeds 流程联调（库存/发货回传）",
                      "灰度：单市场（US）核对订单与结算", "上线多市场"],
    },
    "shopee": {
        "label": "Shopee", "apply_url": "https://open.shopee.com",
        "fields": [
            {"key": "partner_id", "label": "partner_id", "hint": "应用（ISV）级 ID", "required": True},
            {"key": "partner_key", "label": "partner_key", "hint": "应用密钥，参与所有签名", "required": True},
            {"key": "shop_id", "label": "shop_id", "hint": "店铺授权后获得", "required": True},
            {"key": "access_token", "label": "access_token", "hint": "4 小时有效，必须自动刷新", "required": True},
            {"key": "refresh_token", "label": "refresh_token", "hint": "30 天有效、单次可用，刷新后覆盖", "required": False},
        ],
        "sign_algo": "HMAC-SHA256(partner_key, partner_id+path+timestamp+token+shop_id) 小写",
        "apply_note": "HMAC-SHA256 签名；partner_id(应用)/shop_id(店铺) 双层体系；发货三步流程，运单号多由平台分配。",
        "checklist": ["注册 Shopee 开放平台创建应用", "测试环境（test-stable）联调签名与授权",
                      "店铺授权获得 shop_id + token，部署 4 小时自动刷新", "联调 get_order_list 抓单",
                      "打通发货三步流（shipping_parameter→ship_order→tracking_number）",
                      "灰度：单站点（SG/MY）跑通结算 escrow 核对", "申请生产权限并多站点上线"],
    },
    "ozon": {
        "label": "Ozon", "apply_url": "https://seller.ozon.ru",
        "fields": [
            {"key": "client_id", "label": "Client-Id", "hint": "Ozon 后台 Settings→Seller API 生成", "required": True},
            {"key": "api_key", "label": "Api-Key", "hint": "与 Client-Id 同页生成，注意权限范围", "required": True},
            {"key": "warehouse_id", "label": "仓库 ID", "hint": "FBS 发货仓，可用 list_warehouses 自检获取", "required": False},
            {"key": "fulfillment", "label": "履约模式", "hint": "fbs（默认）/ fbo", "required": False},
        ],
        "sign_algo": "无签名：HTTP 头 Client-Id + Api-Key 直接认证（务必仅走 HTTPS）",
        "apply_note": "全平台接入门槛最低：卖家后台自助生成密钥即可；429 需 honor Retry-After；结算走 finance/transaction。",
        "checklist": ["Ozon 卖家后台生成 Client-Id / Api-Key", "list_warehouses 自检选定 FBS 仓",
                      "联调 /v3/posting/fbs/unfulfilled/list 抓单", "打通 /v4/posting/fbs/ship 发货回传与面单打印",
                      "对接 /v3/finance/transaction/list 结算归集（RUB 口径入跨境金融模块折算）",
                      "灰度：FBS 单仓核对 3 天", "上线（FBO 店铺切 fulfillment=fbo）"],
    },
    "tiktok": {
        "label": "TikTok Shop", "apply_url": "https://partner.tiktokshop.com",
        "fields": [
            {"key": "app_key", "label": "App Key", "hint": "TikTok Shop 开放平台应用", "required": True},
            {"key": "app_secret", "label": "App Secret", "hint": "参与 HMAC-SHA256 签名", "required": True},
            {"key": "access_token", "label": "Access Token", "hint": "店铺授权生成，走 x-tts-access-token 头", "required": True},
            {"key": "shop_cipher", "label": "Shop Cipher", "hint": "多店授权时区分店铺", "required": False},
        ],
        "sign_algo": "HMAC-SHA256(app_secret, path+排序参数+body)；token 走 x-tts-access-token 头",
        "apply_note": "202309 版本 API；订单搜索 page_token 分页；结算 statements+transactions 两级归集；webhook 可验签。",
        "checklist": ["注册 TikTok Shop 开放平台创建应用", "店铺授权获取 access_token（部署刷新任务）",
                      "联调 /order/202309/orders/search 抓单", "打通 packages ship 发货回传",
                      "对接 finance statements 结算归集", "配置 webhook 验签（订单状态推送）",
                      "灰度：单店核对后多店上线"],
    },
}

DEFAULT_LIMITS = {          # platform: (qps, daily_quota, burst, note)
    "mock": (100, 10000000, 200, "本地模拟，无真实限流"),
    "csv": (100, 10000000, 200, "文件摆渡不调平台接口，无限流"),
    "taobao": (10, 1000000, 20, "TOP 按应用等级限流，超限返回 isv.rate-limit"),
    "jd": (5, 100000, 10, "宙斯按接口配额，大促收紧；超限 code=19"),
    "pdd": (5, 100000, 8, "限流最严：70031/70032 需令牌桶+指数退避"),
    "douyin": (10, 500000, 20, "按 app 维度限流，推送为主可调低轮询频率"),
    "amazon": (2, 50000, 5, "SP-API 按接口 rate/burst，见 x-amzn-RateLimit-Limit 头"),
    "shopee": (10, 200000, 20, "partner 维度限流，批量接口单次上限 50"),
    "ozon": (5, 200000, 10, "Seller API 未公布硬限，429 时 honor Retry-After 指数退避"),
    "tiktok": (10, 200000, 20, "开放平台按 app 维度限流，订单搜索建议 page_size≤50"),
}


def _shop_selftest(shop):
    """连通性自检：mock 直接 ok；真实适配器检查凭证是否配齐（不真实外呼）。"""
    adapter_key = shop["adapter"]
    cls = REGISTRY.get(adapter_key)
    if cls is None:
        return {"status": "unknown", "label": "未知适配器", "detail": f"REGISTRY 中不存在 {adapter_key}"}
    if adapter_key == "mock":
        adp = get_adapter(shop)          # 实例化 + 探活（mock push_inventory 恒 ok）
        r = adp.push_inventory({})
        return {"status": "ok", "label": "ok", "detail": "模拟适配器连通正常" if r.get("ok") else "异常"}
    cfg = dec_config(shop.get("config_json"))
    required = list(getattr(cls, "REQUIRED_KEYS", ()) or
                    [f["key"] for f in PLATFORMS.get(adapter_key, {}).get("fields", []) if f.get("required")])
    missing = [k for k in required if not str(cfg.get(k) or "").strip()]
    if missing:
        return {"status": "pending", "label": "待配置",
                "detail": "缺少凭证字段: " + ", ".join(missing)}
    return {"status": "configured", "label": "已配置(未验证)",
            "detail": "凭证已齐，真实连通验证需在业务方法实现后触发试调用"}


# ---------------- 1. 店铺接入向导 ----------------
@bp.get("/platforms")
def platforms():
    rows = []
    for key in REGISTRY:
        meta = PLATFORMS.get(key, {"label": key, "fields": [], "apply_url": "-", "apply_note": "", "checklist": []})
        rows.append({"key": key, "label": meta["label"], "fields": meta["fields"],
                     "apply_url": meta["apply_url"], "apply_note": meta["apply_note"]})
    return jsonify(rows=rows)


@bp.post("/shops")
def create_shop():
    d = request.get_json(force=True) or {}
    code = (d.get("code") or "").strip()
    name = (d.get("name") or "").strip()
    platform = (d.get("platform") or "").strip()
    creds = d.get("credentials") or {}
    if not code or not name:
        return jsonify(ok=False, msg="店铺编码与名称必填"), 400
    if platform not in REGISTRY:
        return jsonify(ok=False, msg=f"未知平台适配器: {platform}"), 400
    if q("SELECT id FROM shops WHERE code=?", (code,), one=True):
        return jsonify(ok=False, msg=f"店铺编码 {code} 已存在"), 400
    meta = PLATFORMS.get(platform, {})
    cfg = {}
    for f in meta.get("fields", []):
        v = str(creds.get(f["key"]) or "").strip()
        if v:
            cfg[f["key"]] = v
    if platform == "mock":       # mock 数值字段转型，保持与 seed 店铺一致
        cfg = {"order_rate": float(creds.get("order_rate") or 2),
               "commission_rate": float(creds.get("commission_rate") or 0.05)}
    elif platform == "csv":      # 文件摆渡：佣金率转数值，映射预设留字符串
        cfg = {"ferry_platform": (str(creds.get("ferry_platform") or "generic").strip().lower()),
               "commission_rate": float(creds.get("commission_rate") or 0.05)}
    sid = x("INSERT INTO shops(code,name,platform,adapter,enabled,config_json) VALUES(?,?,?,?,1,?)",
            (code, name, meta.get("label", platform), platform, enc_config(cfg)))
    log_event("system", f"渠道接入：新增店铺 {name}({code}) → 适配器 {platform}")
    shop = q("SELECT * FROM shops WHERE id=?", (sid,), one=True)
    return jsonify(ok=True, id=sid, selftest=_shop_selftest(shop))


@bp.post("/shops/<int:sid>/credentials")
def update_credentials(sid):
    """补录/更新已接入店铺的凭证（向导保存后仍可完善「待配置」店铺）。"""
    shop = q("SELECT * FROM shops WHERE id=?", (sid,), one=True)
    if not shop:
        return jsonify(ok=False, msg="店铺不存在"), 404
    d = request.get_json(force=True) or {}
    creds = d.get("credentials") or {}
    if not isinstance(creds, dict) or not creds:
        return jsonify(ok=False, msg="credentials 不能为空"), 400
    allowed = {f["key"] for f in PLATFORMS.get(shop["adapter"], {}).get("fields", [])}
    cfg = dec_config(shop["config_json"])
    changed = []
    for k, v in creds.items():
        if allowed and k not in allowed:
            return jsonify(ok=False, msg=f"平台 {shop['adapter']} 不支持凭证字段 {k}"), 400
        v = str(v).strip()
        if v:
            cfg[k] = v
            changed.append(k)
    x("UPDATE shops SET config_json=? WHERE id=?", (enc_config(cfg), sid))
    log_event("system", f"渠道接入：更新店铺 {shop['name']} 凭证字段 {','.join(changed) or '-'}")
    shop = q("SELECT * FROM shops WHERE id=?", (sid,), one=True)
    return jsonify(ok=True, changed=changed, selftest=_shop_selftest(shop))


# ---------------- 2. 适配器状态总览 + 自检 ----------------
@bp.get("/overview")
def overview():
    shops = q("SELECT * FROM shops ORDER BY id")
    by_adapter = {}
    for s in shops:
        by_adapter.setdefault(s["adapter"], []).append(s)
    rows = []
    for key, cls in REGISTRY.items():
        bound = by_adapter.get(key, [])
        rows.append({
            "adapter": key,
            "label": PLATFORMS.get(key, {}).get("label", key),
            "class_name": cls.__name__,
            "kind": "模拟" if key == "mock" else "真实骨架",
            "shops": [{"id": s["id"], "code": s["code"], "name": s["name"], "enabled": s["enabled"],
                       "selftest": _shop_selftest(s)} for s in bound],
            "shop_count": len(bound),
        })
    orphan = [s for s in shops if s["adapter"] not in REGISTRY]
    return jsonify(rows=rows, orphan=[{"id": s["id"], "code": s["code"], "adapter": s["adapter"]} for s in orphan])


@bp.get("/selftest/<int:sid>")
def selftest(sid):
    shop = q("SELECT * FROM shops WHERE id=?", (sid,), one=True)
    if not shop:
        return jsonify(ok=False, msg="店铺不存在"), 404
    return jsonify(ok=True, shop_id=sid, **_shop_selftest(shop))


# ---------------- 3. 抓单监控 ----------------
@bp.get("/monitor")
def monitor():
    shops = q("SELECT * FROM shops ORDER BY id")
    agg = {r["shop_id"]: r for r in q(
        "SELECT shop_id, COUNT(*) n, MAX(created_at) last_ts, SUM(amount) gmv FROM orders GROUP BY shop_id")}
    stat = {r["shop_id"]: r for r in q(
        "SELECT shop_id, SUM(fetched) fetched, SUM(failed) failed, MAX(ts) last_check, COUNT(*) checks "
        "FROM channels_fetch_stats GROUP BY shop_id")}
    day_ago = now() - 86400
    today = {r["shop_id"]: r["n"] for r in q(
        "SELECT shop_id, COUNT(*) n FROM orders WHERE created_at>=? GROUP BY shop_id", (day_ago,))}
    rows = []
    for s in shops:
        a, st = agg.get(s["id"]), stat.get(s["id"])
        rows.append({
            "shop_id": s["id"], "code": s["code"], "name": s["name"], "adapter": s["adapter"],
            "enabled": s["enabled"],
            "total_orders": (a or {}).get("n") or 0,
            "orders_24h": today.get(s["id"], 0),
            "gmv": round((a or {}).get("gmv") or 0, 2),
            "last_order": time.strftime("%m-%d %H:%M", time.localtime((a or {}).get("last_ts"))) if a and a.get("last_ts") else "-",
            "fetched": (st or {}).get("fetched") or 0,
            "failed": (st or {}).get("failed") or 0,
            "checks": (st or {}).get("checks") or 0,
            "last_check": time.strftime("%m-%d %H:%M", time.localtime(st["last_check"])) if st and st.get("last_check") else "-",
        })
    total = {"orders": sum(r["total_orders"] for r in rows), "failed": sum(r["failed"] for r in rows),
             "shops": len(rows), "enabled": sum(1 for r in rows if r["enabled"])}
    return jsonify(rows=rows, total=total)


@bp.get("/monitor/<int:sid>")
def monitor_detail(sid):
    """单店抓单采样明细：供前端画迷你趋势线与排障。"""
    shop = q("SELECT * FROM shops WHERE id=?", (sid,), one=True)
    if not shop:
        return jsonify(ok=False, msg="店铺不存在"), 404
    samples = q("SELECT ts, fetched, failed, note FROM channels_fetch_stats "
                "WHERE shop_id=? ORDER BY id DESC LIMIT 30", (sid,))
    samples.reverse()
    return jsonify(ok=True, shop={"id": shop["id"], "name": shop["name"], "code": shop["code"],
                                  "adapter": shop["adapter"]},
                   series=[s["fetched"] for s in samples],
                   samples=[{"time": time.strftime("%m-%d %H:%M:%S", time.localtime(s["ts"])),
                             "fetched": s["fetched"], "failed": s["failed"], "note": s["note"]}
                            for s in samples])


def _job_monitor():
    """抓单监控采样：对每个启用店铺记录一条统计（新增单量增量 + 凭证缺失记失败）。"""
    for s in q("SELECT * FROM shops WHERE enabled=1"):
        n = q("SELECT COUNT(*) n FROM orders WHERE shop_id=?", (s["id"],), one=True)["n"]
        last = q("SELECT SUM(fetched) f FROM channels_fetch_stats WHERE shop_id=?", (s["id"],), one=True)
        prev = (last and last["f"]) or 0
        delta = max(0, n - prev)
        st = _shop_selftest(s)
        failed = 1 if st["status"] == "pending" else 0
        x("INSERT INTO channels_fetch_stats(shop_id,ts,fetched,failed,note) VALUES(?,?,?,?,?)",
          (s["id"], now(), delta, failed, st["label"]))
    # 只保留每店最近 200 条采样
    x("DELETE FROM channels_fetch_stats WHERE id NOT IN "
      "(SELECT id FROM channels_fetch_stats ORDER BY id DESC LIMIT 2000)")


JOBS = [("渠道抓单监控采样", 20, _job_monitor)]


# ---------------- 4. API 限流配置 ----------------
@bp.get("/ratelimits")
def ratelimits():
    rows = q("SELECT * FROM channels_rate_limits ORDER BY platform")
    for r in rows:
        r["label"] = PLATFORMS.get(r["platform"], {}).get("label", r["platform"])
        r["updated"] = time.strftime("%m-%d %H:%M", time.localtime(r["updated_at"])) if r["updated_at"] else "-"
    return jsonify(rows=rows)


@bp.post("/ratelimits/<platform>")
def save_ratelimit(platform):
    if platform not in REGISTRY:
        return jsonify(ok=False, msg=f"未知平台: {platform}"), 400
    d = request.get_json(force=True) or {}
    try:
        qps = float(d.get("qps", 1))
        daily = int(d.get("daily_quota", 10000))
        burst = int(d.get("burst", max(1, int(qps * 2))))
        if qps <= 0 or daily <= 0 or burst <= 0:
            raise ValueError
    except (TypeError, ValueError):
        return jsonify(ok=False, msg="qps/daily_quota/burst 必须为正数"), 400
    x("INSERT INTO channels_rate_limits(platform,qps,daily_quota,burst,note,updated_at) VALUES(?,?,?,?,?,?) "
      "ON CONFLICT(platform) DO UPDATE SET qps=excluded.qps, daily_quota=excluded.daily_quota, "
      "burst=excluded.burst, note=excluded.note, updated_at=excluded.updated_at",
      (platform, qps, daily, burst, str(d.get("note") or ""), now()))
    log_event("system", f"渠道接入：更新 {platform} 限流配置 QPS={qps} 日配额={daily}")
    return jsonify(ok=True)


class _TokenBucket:
    """按平台维度的令牌桶（真实调用前的客户端限流，配置来自 channels_rate_limits）。"""

    def __init__(self):
        self.state = {}       # platform -> {"tokens": float, "ts": float}

    def allow(self, platform, qps, burst, at=None):
        t = at if at is not None else now()
        st = self.state.setdefault(platform, {"tokens": float(burst), "ts": t})
        st["tokens"] = min(float(burst), st["tokens"] + (t - st["ts"]) * qps)
        st["ts"] = t
        if st["tokens"] >= 1.0:
            st["tokens"] -= 1.0
            return True
        return False


RATE_BUCKET = _TokenBucket()


def rate_allow(platform, at=None):
    """供未来真实适配器调用的限流入口：按配置表放行/拒绝一次 API 调用。"""
    row = q("SELECT qps, burst FROM channels_rate_limits WHERE platform=?", (platform,), one=True)
    if not row:
        return True                       # 未配置限流则不拦截
    return RATE_BUCKET.allow(platform, row["qps"], row["burst"], at=at)


@bp.post("/ratelimits/<platform>/probe")
def ratelimit_probe(platform):
    """限流自测：模拟瞬时 N 连发，返回放行/拒绝计数，验证 QPS/突发配置是否符合预期。"""
    if platform not in REGISTRY:
        return jsonify(ok=False, msg=f"未知平台: {platform}"), 400
    d = request.get_json(force=True) or {}
    n = min(1000, max(1, int(d.get("calls", 10))))
    RATE_BUCKET.state.pop(platform, None)     # 满桶起测，结果可复现
    t0 = now()
    allowed = sum(1 for _ in range(n) if rate_allow(platform, at=t0))
    return jsonify(ok=True, calls=n, allowed=allowed, denied=n - allowed)


# ---------------- 签名联调工具（对照各平台官方签名验证工具排障） ----------------
@bp.post("/signtool")
def signtool():
    """输入测试凭证与参数，用真实签名实现计算 sign，与平台官方「签名验证工具」互验。

    联调时最常见的失败原因是签名不一致：本工具展示 待签名串规则 与 计算结果，
    便于和官方工具逐字符对照定位（排序/编码/大小写/时间戳格式问题一目了然）。
    """
    d = request.get_json(force=True) or {}
    platform, secret = d.get("platform"), str(d.get("secret") or "")
    params = d.get("params") or {}
    if not isinstance(params, dict):
        return jsonify(ok=False, msg="params 必须为对象"), 400
    try:
        if platform == "jd":
            from ..adapters.jd import jd_sign
            sign, algo = jd_sign(params, secret), "MD5(secret + k1v1k2v2升序 + secret) 大写"
        elif platform in ("pdd", "taobao"):
            from ..adapters.pdd import pdd_sign
            sign, algo = pdd_sign(params, secret), "MD5(secret + k1v1k2v2升序 + secret) 大写"
        elif platform == "douyin":
            from ..adapters.douyin import dy_sign, dy_marshal
            pj = dy_marshal(params.get("biz") or {})
            sign = dy_sign(str(params.get("app_key") or ""), str(params.get("method") or ""),
                           pj, str(params.get("timestamp") or ""), secret)
            algo = f"HMAC-SHA256(secret, app_key..method..param_json..timestamp..v) · marshal={pj}"
        elif platform == "shopee":
            from ..adapters.shopee import shopee_sign
            sign = shopee_sign(str(params.get("partner_id") or ""), str(params.get("path") or ""),
                               str(params.get("timestamp") or ""), secret,
                               str(params.get("access_token") or ""), str(params.get("shop_id") or ""))
            algo = "HMAC-SHA256(partner_key, partner_id+path+timestamp+token+shop_id) 小写"
        elif platform == "amazon":
            from ..adapters.amazon import sigv4_string_to_sign, sigv4_signature
            sts, _ = sigv4_string_to_sign(
                str(params.get("http_method") or "GET"), str(params.get("host") or ""),
                str(params.get("path") or "/"), params.get("query") or {},
                params.get("headers") or {"x-amz-date": params.get("amzdate", "")}, "",
                str(params.get("amzdate") or ""), str(params.get("region") or "us-east-1"),
                str(params.get("service") or "execute-api"))
            sign = sigv4_signature(secret, str(params.get("amzdate") or ""),
                                   str(params.get("region") or "us-east-1"),
                                   str(params.get("service") or "execute-api"), sts)
            algo = "AWS SigV4（CanonicalRequest→StringToSign→派生密钥→HMAC）"
        else:
            return jsonify(ok=False, msg=f"平台 {platform} 无签名工具（mock 无需签名）"), 400
    except Exception as e:
        return jsonify(ok=False, msg=f"计算失败: {e}"), 400
    return jsonify(ok=True, platform=platform, sign=sign, algo=algo)


# ---------------- 消息推送接收（抖店等推送式平台的落地点） ----------------
@bp.post("/push/douyin/<int:sid>")
def push_douyin(sid):
    """抖店消息推送接收端：验签 → 记录推送日志 → 返回平台要求的 {"code":0}。

    注：生产部署时此回调需暴露为免登录公网地址（网关白名单/独立回调服务），
    本模块内先提供验签与落库逻辑，联调用登录态模拟推送即可验证全流程。
    """
    from ..adapters.douyin import dy_verify_push
    shop = q("SELECT * FROM shops WHERE id=?", (sid,), one=True)
    if not shop:
        return jsonify(code=40004, msg="shop not found"), 404
    cfg = dec_config(shop["config_json"])
    body = request.get_data(as_text=True) or ""
    sign = request.headers.get("event-sign", "")
    ok = dy_verify_push(cfg.get("app_key", ""), cfg.get("app_secret", ""), body, sign)
    topic = ""
    try:
        msgs = json.loads(body)
        topic = str(msgs[0].get("tag", "")) if isinstance(msgs, list) and msgs else ""
    except (ValueError, AttributeError):
        pass
    x("INSERT INTO channels_push_log(shop_id,ts,platform,verified,topic,body) VALUES(?,?,?,?,?,?)",
      (sid, now(), "douyin", 1 if ok else 0, topic, body[:2000]))
    if not ok:
        log_event("system", f"渠道接入：店铺 {shop['name']} 收到验签失败的推送（已拒绝）")
        return jsonify(code=40001, msg="sign verify failed"), 400
    return jsonify(code=0, msg="success")


@bp.get("/push/log")
def push_log():
    rows = q("SELECT p.*, s.name shop_name FROM channels_push_log p "
             "LEFT JOIN shops s ON s.id=p.shop_id ORDER BY p.id DESC LIMIT 50")
    for r in rows:
        r["time"] = time.strftime("%m-%d %H:%M:%S", time.localtime(r["ts"]))
        r["body"] = (r["body"] or "")[:200]
    return jsonify(rows=rows)


# ---------------- 5. 接入文档 ----------------
@bp.get("/docs")
def docs():
    rows = []
    for key in REGISTRY:
        meta = PLATFORMS.get(key)
        if not meta:
            continue
        rl = q("SELECT qps, daily_quota, burst FROM channels_rate_limits WHERE platform=?",
               (key,), one=True) or {}
        rows.append({"key": key, "label": meta["label"], "apply_url": meta["apply_url"],
                     "apply_note": meta["apply_note"], "checklist": meta["checklist"],
                     "sign_algo": meta.get("sign_algo", "无签名（本地模拟）"),
                     "rate_limit": rl,
                     "fields": [f["key"] for f in meta["fields"] if f.get("required")]})
    return jsonify(rows=rows)


# ---------------- 演示数据（幂等） ----------------
def seed_demo():
    if not q("SELECT 1 FROM channels_rate_limits LIMIT 1", one=True):
        for pf, (qps, daily, burst, note) in DEFAULT_LIMITS.items():
            if pf in REGISTRY:
                x("INSERT INTO channels_rate_limits(platform,qps,daily_quota,burst,note,updated_at) "
                  "VALUES(?,?,?,?,?,?)", (pf, qps, daily, burst, note, now()))
    if not q("SELECT 1 FROM channels_fetch_stats LIMIT 1", one=True):
        _job_monitor()      # 首次采样一轮，让监控页立即有数据
