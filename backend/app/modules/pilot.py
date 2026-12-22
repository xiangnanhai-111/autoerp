"""真实店铺联调准备（SaaS 商业化第五阶段：试点联调）。

五平台接入向导（Ozon / Shopee / TikTok Shop / Amazon / 1688）：
- 需要什么凭证、去哪拿（复用 channels 平台目录，1688 单独补）
- 凭证填入后加密存储（vault enc_config / 1688 凭证服务），页面只显示脱敏值，
  密钥绝不进仓库、绝不写日志、绝不回传明文
- 连接测试：无凭证明确显示「未配置/模拟」不外呼；有凭证走已有适配器做
  只读探活（拉订单/查仓库/搜货源，只计数不落库不回写平台）
- 联调验收清单：发布/订单同步/发货/售后/结算逐项勾选记录，
  每项标注模拟还是真实结果，模拟通过不等于真实上线
"""
from flask import Blueprint, jsonify, request, session

from ..adapters import get_adapter
from ..db import log_event, now, q, x
from ..vault import dec_config, enc_config, mask_config
from .channels import PLATFORMS

MODULE = {"key": "pilot", "label": "接入联调", "icon": "🔗", "order": 21}

SCHEMA = """
CREATE TABLE IF NOT EXISTS pilot_checks(
  id INTEGER PRIMARY KEY, platform TEXT, shop_id INTEGER DEFAULT 0,
  item TEXT, mode TEXT DEFAULT 'mock', status TEXT DEFAULT 'pending',
  note TEXT DEFAULT '', checked_by TEXT DEFAULT '', checked_at REAL,
  UNIQUE(platform, shop_id, item));
CREATE TABLE IF NOT EXISTS pilot_test_log(
  id INTEGER PRIMARY KEY, platform TEXT, shop_id INTEGER DEFAULT 0,
  result TEXT, detail TEXT DEFAULT '', tested_by TEXT DEFAULT '', tested_at REAL);
"""

bp = Blueprint("m_pilot", __name__, url_prefix="/api/pilot")

ALI1688_META = {
    "label": "1688 货源", "apply_url": "https://open.1688.com",
    "fields": [
        {"key": "app_key", "label": "AppKey", "hint": "1688 开放平台应用 Key", "required": True},
        {"key": "app_secret", "label": "AppSecret", "hint": "应用密钥，仅服务端加密保存", "required": True},
        {"key": "access_token", "label": "access_token", "hint": "店铺/买家账号 OAuth 授权后获得（约10小时，自动刷新）", "required": True},
        {"key": "refresh_token", "label": "refresh_token", "hint": "半年有效，自动刷新 access_token 用", "required": False},
    ],
    "apply_note": "1688 开放平台创建应用，买家账号 OAuth 授权后换 access_token；"
                  "无凭证时货源搜索/采购走内置模拟。",
    "checklist": ["开放平台创建应用拿 AppKey/AppSecret", "买家账号授权换 access_token",
                  "只读搜货源验证连通", "小额真实采购单验证下单与状态回查"],
}
PILOT_PLATFORMS = ["ozon", "shopee", "tiktok", "amazon", "ali1688"]
CHECK_ITEMS = [
    ("credentials", "凭证配置"),
    ("connection", "连接测试（只读探活）"),
    ("publish", "商品发布"),
    ("order_sync", "订单同步"),
    ("shipment", "发货回传"),
    ("aftersale", "售后/退款"),
    ("settlement", "结算对账"),
]


def _user():
    try:
        return session.get("user") or "admin"
    except RuntimeError:
        return "system"


def _meta(platform):
    return ALI1688_META if platform == "ali1688" else PLATFORMS.get(platform, {})


def _required(platform):
    return [f["key"] for f in _meta(platform).get("fields", []) if f.get("required")]


def _shop_status(shop):
    try:
        cfg = dec_config(shop.get("config_json"))
    except ValueError:
        cfg = {}
    missing = [k for k in _required(shop["adapter"]) if not str(cfg.get(k) or "").strip()]
    return {"id": shop["id"], "name": shop["name"], "platform": shop["platform"],
            "adapter": shop["adapter"], "enabled": shop["enabled"],
            "configured": not missing, "missing": missing,
            "credentials_masked": mask_config(cfg)}


def _ali1688_status():
    from ..services.ali1688 import load_credentials, masked_credentials
    cfg = load_credentials()
    missing = [k for k in _required("ali1688") if not str(cfg.get(k) or "").strip()]
    return {"configured": not missing, "missing": missing,
            "credentials_masked": masked_credentials()}


def _checks(platform, shop_id=0):
    saved = {(r["item"]): r for r in q(
        "SELECT * FROM pilot_checks WHERE platform=? AND shop_id=?", (platform, shop_id))}
    return [{"item": k, "label": label,
             "mode": saved[k]["mode"] if k in saved else "mock",
             "status": saved[k]["status"] if k in saved else "pending",
             "note": saved[k]["note"] if k in saved else "",
             "checked_by": saved[k]["checked_by"] if k in saved else "",
             "checked_at": saved[k]["checked_at"] if k in saved else None}
            for k, label in CHECK_ITEMS]


@bp.get("/overview")
def overview():
    rows = []
    for platform in PILOT_PLATFORMS:
        meta = _meta(platform)
        if platform == "ali1688":
            st = _ali1688_status()
            shops, configured = [], st["configured"]
            missing, masked = st["missing"], st["credentials_masked"]
        else:
            shops = [_shop_status(s) for s in q(
                "SELECT * FROM shops WHERE adapter=? ORDER BY id", (platform,))]
            configured = any(s["configured"] for s in shops)
            missing = [] if configured else _required(platform)
            masked = shops[0]["credentials_masked"] if shops else {}
        checks = _checks(platform)
        rows.append({
            "platform": platform, "label": meta.get("label", platform),
            "apply_url": meta.get("apply_url", "-"), "apply_note": meta.get("apply_note", ""),
            "fields": meta.get("fields", []), "guide": meta.get("checklist", []),
            "state": "configured" if configured else "unconfigured",
            "state_label": "已配置凭证（待真实验证）" if configured else "未配置 · 当前为模拟数据",
            "missing": missing, "credentials_masked": masked, "shops": shops,
            "checks": checks,
            "real_passed": sum(1 for c in checks if c["status"] == "pass" and c["mode"] == "real"),
            "mock_passed": sum(1 for c in checks if c["status"] == "pass" and c["mode"] == "mock"),
        })
    return jsonify(rows=rows, check_items=[{"item": k, "label": v} for k, v in CHECK_ITEMS],
                   note="模拟通过不等于真实上线；真实联调需试点店铺凭证并逐项记录真实结果")


@bp.post("/shops")
def create_shop():
    """为某平台新建店铺并加密保存凭证（凭证可后填）。"""
    d = request.get_json(force=True) or {}
    platform = d.get("platform")
    if platform not in PILOT_PLATFORMS or platform == "ali1688":
        return jsonify(ok=False, msg="1688 凭证在向导里直接保存，其余平台选店铺平台"), 400
    name = (d.get("name") or "").strip() or f"{_meta(platform)['label']}试点店"
    code = f"{platform}-{int(now())}"
    creds = {k: v for k, v in (d.get("credentials") or {}).items()
             if k in {f["key"] for f in _meta(platform)["fields"]} and str(v).strip()}
    sid = x("INSERT INTO shops(code,name,platform,adapter,enabled,config_json) VALUES(?,?,?,?,1,?)",
            (code, name, _meta(platform)["label"], platform, enc_config(creds)))
    log_event("pilot", f"新建试点店铺 {name}（{platform}），凭证字段 {len(creds)} 项已加密保存")
    return jsonify(ok=True, shop_id=sid)


@bp.post("/shops/<int:sid>/credentials")
def save_shop_credentials(sid):
    shop = q("SELECT * FROM shops WHERE id=?", (sid,), one=True)
    if not shop:
        return jsonify(ok=False, msg="店铺不存在"), 404
    d = request.get_json(force=True) or {}
    allowed = {f["key"] for f in _meta(shop["adapter"]).get("fields", [])}
    try:
        cfg = dec_config(shop.get("config_json"))
    except ValueError:
        cfg = {}
    saved = []
    for k, v in (d.get("credentials") or {}).items():
        if k in allowed and str(v).strip():
            cfg[k] = str(v).strip()
            saved.append(k)
    x("UPDATE shops SET config_json=? WHERE id=?", (enc_config(cfg), sid))
    log_event("pilot", f"店铺 #{sid} 凭证更新：{', '.join(saved)}（加密保存）")
    return jsonify(ok=True, saved=saved, status=_shop_status(
        q("SELECT * FROM shops WHERE id=?", (sid,), one=True)))


@bp.post("/ali1688/credentials")
def save_ali1688_credentials():
    from ..services.ali1688 import load_credentials, save_credentials
    d = request.get_json(force=True) or {}
    allowed = {f["key"] for f in ALI1688_META["fields"]}
    cfg = load_credentials()
    saved = []
    for k, v in (d.get("credentials") or {}).items():
        if k in allowed and str(v).strip():
            cfg[k] = str(v).strip()
            saved.append(k)
    save_credentials(cfg)
    log_event("pilot", f"1688 凭证更新：{', '.join(saved)}（加密保存）")
    return jsonify(ok=True, saved=saved, status=_ali1688_status())


def _readonly_probe(platform, shop):
    """只读探活：只拉取计数，不落库、不回写平台。返回 detail 文案。"""
    if platform == "ali1688":
        from ..services.ali1688 import build_client
        rows = build_client().search_product("耳机", page=1, page_size=1)
        n = len(rows) if isinstance(rows, (list, tuple)) else 0
        return f"1688 只读搜货源返回 {n} 条"
    adp = get_adapter(shop)
    if platform == "ozon" and hasattr(adp, "list_warehouses"):
        rows = adp.list_warehouses()
        return f"Ozon 只读查仓库返回 {len(rows) if isinstance(rows, (list, tuple)) else 0} 个"
    rows = adp.fetch_new_orders()
    return f"{platform} 只读拉订单返回 {len(rows) if isinstance(rows, (list, tuple)) else 0} 单（未落库）"


@bp.post("/test")
def connection_test():
    """连接测试：未配置不外呼；已配置做只读探活并记录结果。"""
    d = request.get_json(force=True) or {}
    platform = d.get("platform")
    if platform not in PILOT_PLATFORMS:
        return jsonify(ok=False, msg="平台不支持"), 400
    shop = None
    if platform == "ali1688":
        st = _ali1688_status()
        configured, missing = st["configured"], st["missing"]
    else:
        sid = d.get("shop_id")
        shop = (q("SELECT * FROM shops WHERE id=?", (sid,), one=True) if sid else
                q("SELECT * FROM shops WHERE adapter=? ORDER BY id LIMIT 1",
                  (platform,), one=True))
        if not shop:
            return jsonify(ok=True, result="unconfigured",
                           detail="还没有这个平台的店铺，先在向导里新建店铺并填凭证")
        st = _shop_status(shop)
        configured, missing = st["configured"], st["missing"]
    if not configured:
        detail = f"未配置凭证（缺 {', '.join(missing)}），当前为模拟数据，未发起真实连接"
        x("INSERT INTO pilot_test_log(platform,shop_id,result,detail,tested_by,tested_at) "
          "VALUES(?,?,?,?,?,?)", (platform, shop["id"] if shop else 0,
                                 "unconfigured", detail, _user(), now()))
        return jsonify(ok=True, result="unconfigured", detail=detail)
    try:
        detail = _readonly_probe(platform, shop)
        result = "ok"
    except Exception as e:  # 适配器错误信息可能含平台返回，截断且不带凭证
        result, detail = "fail", f"只读探活失败：{type(e).__name__}: {str(e)[:200]}"
    x("INSERT INTO pilot_test_log(platform,shop_id,result,detail,tested_by,tested_at) "
      "VALUES(?,?,?,?,?,?)", (platform, shop["id"] if shop else 0, result, detail,
                             _user(), now()))
    if result == "ok":
        _save_check(platform, shop["id"] if shop else 0, "connection", "real", "pass", detail)
    log_event("pilot", f"{platform} 连接测试：{result}")
    return jsonify(ok=True, result=result, detail=detail)


def _save_check(platform, shop_id, item, mode, status, note):
    x("""INSERT INTO pilot_checks(platform,shop_id,item,mode,status,note,checked_by,checked_at)
         VALUES(?,?,?,?,?,?,?,?)
         ON CONFLICT(platform,shop_id,item) DO UPDATE SET
           mode=excluded.mode, status=excluded.status, note=excluded.note,
           checked_by=excluded.checked_by, checked_at=excluded.checked_at""",
      (platform, shop_id or 0, item, mode, status, note, _user(), now()))


@bp.post("/checks")
def save_check():
    d = request.get_json(force=True) or {}
    platform, item = d.get("platform"), d.get("item")
    if platform not in PILOT_PLATFORMS or item not in dict(CHECK_ITEMS):
        return jsonify(ok=False, msg="平台或验收项不支持"), 400
    mode = d.get("mode") if d.get("mode") in ("mock", "real") else "mock"
    status = d.get("status") if d.get("status") in ("pending", "pass", "fail") else "pending"
    _save_check(platform, d.get("shop_id") or 0, item, mode, status, d.get("note", ""))
    return jsonify(ok=True, checks=_checks(platform, d.get("shop_id") or 0))


@bp.get("/test_log")
def test_log():
    return jsonify(rows=q("SELECT * FROM pilot_test_log ORDER BY id DESC LIMIT 30"))
