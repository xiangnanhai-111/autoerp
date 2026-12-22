"""商品多语言版本深化 + 店铺运营分析（SaaS 第四阶段剩余）。

- 多语言/平台版本：复用 workbench_product_content 资料版本表（已扩展
  bullets/category_id/attributes_json/images_json/source/status 列），
  按平台→语言映射（Ozon 俄语、Amazon 英语、TikTok/Shopee 按站点）管理
  标题/描述/卖点/类目模板/属性模板/素材图位，完整度按语言+平台分别评分，
  支持批量生成草稿、复制版本、铺货按平台选用指定语言版本
  （listing_publish 的 content_map）。
- 翻译来源诚实标注：配置了 LLM_API_KEY+LLM_BASE_URL 时走系统已有
  OpenAI 兼容 AI 通道生成草稿（source=llm，仍需人工校对）；未配置时只做
  词典式辅助草稿（source=dict-assist，标题带「待翻译」标记），
  不假装已自动翻译准确。
- 店铺运营分析：按店铺/平台汇总销售额、订单量、客单价、退款率、利润率、
  签收率（无流量数据，转化率不可得并明确标注）、日/周/月趋势、TOP 商品；
  异常店铺（退款率高/利润为负/订单骤降）进统一待办 + 告警。
  数据来自现有 orders/order_items/aftersale/profit 字段；演示/mock 店铺数据
  在页面标注，真实店铺需接平台凭证后才是真实经营数据。
- 批量任务扩展：批量铺货/批量改价复用 fin_batch_tasks 进度记录。
"""
import json
import os
import time
from datetime import datetime, timedelta

from flask import Blueprint, jsonify, request, session

from ..db import get_setting, log_event, now, q, x
from . import workflow as wf

MODULE = {"key": "growth", "label": "商品多语言", "icon": "🌐", "order": 25}
bp = Blueprint("m_growth", __name__, url_prefix="/api/growth")

SCHEMA = """
CREATE TABLE IF NOT EXISTS platform_templates(
  id INTEGER PRIMARY KEY, platform TEXT NOT NULL, locale TEXT NOT NULL,
  category_template TEXT DEFAULT '', attributes_json TEXT DEFAULT '[]',
  image_slots INTEGER DEFAULT 5, title_max INTEGER DEFAULT 200,
  bullet_min INTEGER DEFAULT 3, note TEXT DEFAULT '', updated_at REAL,
  UNIQUE(platform, locale));
CREATE TABLE IF NOT EXISTS fin_batch_tasks(
  id INTEGER PRIMARY KEY, kind TEXT, title TEXT, total INTEGER DEFAULT 0,
  done INTEGER DEFAULT 0, status TEXT DEFAULT 'DONE', detail TEXT DEFAULT '',
  operator TEXT DEFAULT '', created_at REAL, finished_at REAL);
"""

LOCALES = {
    "zh-CN": "中文", "en": "英语", "ru": "俄语", "es": "西班牙语",
    "pt": "葡萄牙语", "th": "泰语", "vi": "越南语", "id": "印尼语", "ms": "马来语",
}
# 平台 → 支持语言（首个为默认语言）：Ozon 俄语、Amazon 英语、TikTok/Shopee 按站点
PLATFORM_LOCALES = {
    "ozon": ["ru", "en"],
    "amazon": ["en", "es"],
    "tiktok": ["en", "th", "vi", "id", "ms", "es", "pt"],
    "shopee": ["en", "th", "vi", "id", "ms", "pt", "es"],
    "generic": ["zh-CN", "en"],
}
PLATFORM_LABEL = {"ozon": "Ozon", "amazon": "Amazon", "tiktok": "TikTok Shop",
                  "shopee": "Shopee", "generic": "通用"}
# 平台模板默认值：类目提示 / 必填属性 / 素材图位 / 标题上限 / 卖点条数
TEMPLATE_DEFAULTS = {
    "ozon": dict(category_template="Ozon 类目 ID（后台类目树）",
                 attributes=["brand", "material", "color", "weight_g"],
                 image_slots=8, title_max=200, bullet_min=3,
                 note="俄语标题必填，属性缺失会被平台驳回"),
    "amazon": dict(category_template="Amazon 类目节点 ID",
                   attributes=["brand", "material", "color", "size"],
                   image_slots=7, title_max=200, bullet_min=5,
                   note="五点卖点必填，主图白底"),
    "tiktok": dict(category_template="TikTok Shop 类目 ID（按站点）",
                   attributes=["brand", "material", "color"],
                   image_slots=9, title_max=255, bullet_min=3,
                   note="按站点语言出标题，首图决定点击"),
    "shopee": dict(category_template="Shopee 类目 ID（按站点）",
                   attributes=["brand", "material", "color"],
                   image_slots=9, title_max=120, bullet_min=3,
                   note="标题上限较短，按站点语言"),
    "generic": dict(category_template="本地类目",
                    attributes=["brand", "material"],
                    image_slots=5, title_max=200, bullet_min=3, note=""),
}
# 词典式辅助：常见跨境词中→英/俄/西/葡（仅草稿辅助，未覆盖词保留原文并标待翻译）
DICT = {
    "纯棉": {"en": "cotton", "ru": "хлопок", "es": "algodón", "pt": "algodão"},
    "无线": {"en": "wireless", "ru": "беспроводной", "es": "inalámbrico", "pt": "sem fio"},
    "蓝牙": {"en": "Bluetooth", "ru": "Bluetooth", "es": "Bluetooth", "pt": "Bluetooth"},
    "耳机": {"en": "earbuds", "ru": "наушники", "es": "auriculares", "pt": "fones de ouvido"},
    "充电器": {"en": "charger", "ru": "зарядное устройство", "es": "cargador", "pt": "carregador"},
    "杯": {"en": "cup", "ru": "кружка", "es": "taza", "pt": "caneca"},
    "陶瓷": {"en": "ceramic", "ru": "керамическая", "es": "cerámica", "pt": "cerâmica"},
    "面膜": {"en": "face mask", "ru": "маска для лица", "es": "mascarilla facial", "pt": "máscara facial"},
    "卫衣": {"en": "hoodie", "ru": "толстовка", "es": "sudadera", "pt": "moletom"},
    "T恤": {"en": "T-shirt", "ru": "футболка", "es": "camiseta", "pt": "camiseta"},
    "白色": {"en": "white", "ru": "белый", "es": "blanco", "pt": "branco"},
    "黑色": {"en": "black", "ru": "чёрный", "es": "negro", "pt": "preto"},
    "防水": {"en": "waterproof", "ru": "водонепроницаемый", "es": "impermeable", "pt": "impermeável"},
    "便携": {"en": "portable", "ru": "портативный", "es": "portátil", "pt": "portátil"},
}


def _user():
    try:
        return session.get("user") or "admin"
    except RuntimeError:
        return "system"


def _llm_ready():
    return bool(os.environ.get("LLM_API_KEY") and os.environ.get("LLM_BASE_URL"))


def ensure_templates():
    for platform, locales in PLATFORM_LOCALES.items():
        d = TEMPLATE_DEFAULTS[platform]
        for locale in locales:
            x("""INSERT OR IGNORE INTO platform_templates
                 (platform,locale,category_template,attributes_json,image_slots,title_max,bullet_min,note,updated_at)
                 VALUES(?,?,?,?,?,?,?,?,?)""",
              (platform, locale, d["category_template"], json.dumps(d["attributes"]),
               d["image_slots"], d["title_max"], d["bullet_min"], d["note"], now()))


def _template(platform, locale):
    ensure_templates()
    row = q("SELECT * FROM platform_templates WHERE platform=? AND locale=?",
            (platform, locale), one=True)
    if not row:  # 非映射组合用平台默认语言模板
        row = q("SELECT * FROM platform_templates WHERE platform=? ORDER BY id LIMIT 1",
                (platform,), one=True)
    if row:
        row = dict(row)
        try:
            row["attributes"] = json.loads(row.pop("attributes_json") or "[]")
        except ValueError:
            row["attributes"] = []
    return row


def _parse_json_list(v):
    if isinstance(v, list):
        return v
    try:
        out = json.loads(v or "[]")
        return out if isinstance(out, list) else []
    except (ValueError, TypeError):
        return []


def _parse_json_dict(v):
    if isinstance(v, dict):
        return v
    try:
        out = json.loads(v or "{}")
        return out if isinstance(out, dict) else {}
    except (ValueError, TypeError):
        return {}


def score_version(row, tpl):
    """按语言+平台模板评分：标题/描述/卖点/类目/必填属性/素材图位。"""
    if not row:
        return 0, ["无版本"]
    bullets = _parse_json_list(row.get("bullets"))
    images = _parse_json_list(row.get("images_json"))
    attrs = _parse_json_dict(row.get("attributes_json"))
    checks = {
        "标题": bool(row.get("title")) and len(row["title"]) <= (tpl["title_max"] if tpl else 200),
        "描述": len(row.get("description") or "") >= 30,
        "卖点": len([b for b in bullets if str(b).strip()]) >= (tpl["bullet_min"] if tpl else 3),
        "类目": bool(row.get("category_id")),
        "必填属性": all(str(attrs.get(a, "")).strip() for a in (tpl["attributes"] if tpl else [])),
        "素材图位": len(images) >= (tpl["image_slots"] if tpl else 5),
    }
    score = round(sum(checks.values()) / len(checks) * 100)
    return score, [k for k, v in checks.items() if not v]


def _latest(pid, locale, platform):
    return q("""SELECT * FROM workbench_product_content
                WHERE product_id=? AND locale=? AND platform=?
                ORDER BY version DESC LIMIT 1""", (pid, locale, platform), one=True)


def _save_version(pid, locale, platform, title, description="", bullets=None,
                  category_id="", attributes=None, images=None,
                  source="manual", status="DRAFT"):
    ver = q("""SELECT COALESCE(MAX(version),0)+1 v FROM workbench_product_content
               WHERE product_id=? AND locale=? AND platform=?""",
            (pid, locale, platform), one=True)["v"]
    cid = x("""INSERT INTO workbench_product_content
               (product_id,locale,platform,version,title,description,bullets,category_id,
                attributes_json,images_json,source,status,updated_by,created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (pid, locale, platform, ver, title, description,
             json.dumps(bullets or [], ensure_ascii=False), category_id or "",
             json.dumps(attributes or {}, ensure_ascii=False),
             json.dumps(images or [], ensure_ascii=False),
             source, status, _user(), now()))
    return cid, ver


def _version_public(row, tpl=None):
    if not row:
        return None
    r = dict(row)
    r["bullets"] = _parse_json_list(r.get("bullets"))
    r["attributes"] = _parse_json_dict(r.pop("attributes_json", "{}"))
    r["images"] = _parse_json_list(r.pop("images_json", "[]"))
    r["score"], r["missing"] = score_version(row, tpl or _template(r["platform"], r["locale"]))
    return r


# ---------------------------------------------------------------- 元数据/模板
@bp.get("/meta")
def meta():
    ensure_templates()
    return jsonify(
        locales=LOCALES, platform_locales=PLATFORM_LOCALES, platform_label=PLATFORM_LABEL,
        llm_ready=_llm_ready(),
        translation_note=("已配置 AI 通道，可生成翻译草稿（仍需人工校对）" if _llm_ready()
                          else "未配置翻译/AI 通道：仅词典式辅助草稿，标「待翻译」，需人工补全"),
        templates=[{**t, "attributes": _parse_json_list(t["attributes_json"])}
                   for t in q("SELECT * FROM platform_templates ORDER BY platform,locale")])


@bp.post("/templates")
def save_template():
    d = request.get_json(force=True) or {}
    platform, locale = str(d.get("platform") or ""), str(d.get("locale") or "")
    if platform not in PLATFORM_LOCALES or locale not in LOCALES:
        return jsonify(ok=False, msg="平台或语言无效"), 400
    ensure_templates()
    attrs = d.get("attributes") if isinstance(d.get("attributes"), list) else []
    x("""INSERT INTO platform_templates(platform,locale,category_template,attributes_json,
           image_slots,title_max,bullet_min,note,updated_at) VALUES(?,?,?,?,?,?,?,?,?)
         ON CONFLICT(platform,locale) DO UPDATE SET category_template=excluded.category_template,
           attributes_json=excluded.attributes_json, image_slots=excluded.image_slots,
           title_max=excluded.title_max, bullet_min=excluded.bullet_min,
           note=excluded.note, updated_at=excluded.updated_at""",
      (platform, locale, str(d.get("category_template") or "")[:200],
       json.dumps([str(a)[:50] for a in attrs][:20]),
       max(1, min(20, int(d.get("image_slots") or 5))),
       max(20, min(1000, int(d.get("title_max") or 200))),
       max(0, min(10, int(d.get("bullet_min") or 3))),
       str(d.get("note") or "")[:500], now()))
    return jsonify(ok=True, template=_template(platform, locale))


# ---------------------------------------------------------------- 商品多语言
@bp.get("/catalog")
def catalog():
    ensure_templates()
    term = "%" + request.args.get("q", "").strip()[:100] + "%"
    products = q("""SELECT * FROM products WHERE sku LIKE ? OR name LIKE ?
                    ORDER BY id LIMIT 100""", (term, term))
    rows = []
    for p in products:
        matrix, scores = {}, []
        for platform, locales in PLATFORM_LOCALES.items():
            if platform == "generic":
                continue
            locale = locales[0]
            latest = _latest(p["id"], locale, platform)
            score, missing = score_version(latest, _template(platform, locale))
            matrix[platform] = {"locale": locale, "score": score, "missing": missing,
                                "version": latest["version"] if latest else None,
                                "status": latest.get("status") if latest else None,
                                "content_id": latest["id"] if latest else None}
            scores.append(score)
        rows.append({**p, "matrix": matrix,
                     "avg_score": round(sum(scores) / len(scores)) if scores else 0,
                     "version_count": q("""SELECT COUNT(*) n FROM workbench_product_content
                                           WHERE product_id=?""", (p["id"],), one=True)["n"]})
    return jsonify(rows=rows, platform_locales=PLATFORM_LOCALES,
                   platform_label=PLATFORM_LABEL, locales=LOCALES, llm_ready=_llm_ready())


@bp.get("/catalog/<int:pid>")
def catalog_detail(pid):
    p = q("SELECT * FROM products WHERE id=?", (pid,), one=True)
    if not p:
        return jsonify(ok=False, msg="商品不存在"), 404
    versions = [_version_public(r) for r in q(
        "SELECT * FROM workbench_product_content WHERE product_id=? ORDER BY id DESC LIMIT 100",
        (pid,))]
    matrix = {}
    for platform, locales in PLATFORM_LOCALES.items():
        matrix[platform] = {}
        for locale in locales:
            latest = _latest(pid, locale, platform)
            matrix[platform][locale] = _version_public(latest, _template(platform, locale))
    return jsonify(ok=True, product=p, versions=versions, matrix=matrix,
                   platform_locales=PLATFORM_LOCALES, locales=LOCALES)


@bp.post("/catalog/<int:pid>/versions")
def save_version(pid):
    if not q("SELECT id FROM products WHERE id=?", (pid,), one=True):
        return jsonify(ok=False, msg="商品不存在"), 404
    d = request.get_json(force=True) or {}
    locale, platform = str(d.get("locale") or ""), str(d.get("platform") or "")
    title = str(d.get("title") or "").strip()
    if locale not in LOCALES or platform not in PLATFORM_LOCALES or not title or len(title) > 1000:
        return jsonify(ok=False, msg="请选择语言、平台并填写标题"), 400
    bullets = d.get("bullets")
    if isinstance(bullets, str):
        bullets = [b.strip() for b in bullets.splitlines() if b.strip()]
    images = d.get("images")
    if isinstance(images, str):
        images = [i.strip() for i in images.splitlines() if i.strip()]
    status = d.get("status") if d.get("status") in ("DRAFT", "READY") else "DRAFT"
    cid, ver = _save_version(
        pid, locale, platform, title, str(d.get("description") or "")[:20000],
        bullets if isinstance(bullets, list) else [],
        str(d.get("category_id") or "")[:100],
        d.get("attributes") if isinstance(d.get("attributes"), dict) else {},
        images if isinstance(images, list) else [],
        source="manual", status=status)
    log_event("catalog", f"商品 #{pid} 保存 {PLATFORM_LABEL[platform]}/{LOCALES[locale]} 版本 v{ver}")
    row = q("SELECT * FROM workbench_product_content WHERE id=?", (cid,), one=True)
    return jsonify(ok=True, id=cid, version=ver, row=_version_public(row))


@bp.post("/catalog/<int:pid>/copy")
def copy_version(pid):
    d = request.get_json(force=True) or {}
    src = q("SELECT * FROM workbench_product_content WHERE id=? AND product_id=?",
            (d.get("from_id"), pid), one=True)
    targets = d.get("targets") or []
    if not src or not isinstance(targets, list) or not targets:
        return jsonify(ok=False, msg="请选择源版本和目标语言/平台"), 400
    created = []
    for t in targets[:20]:
        locale, platform = str(t.get("locale") or ""), str(t.get("platform") or "")
        if locale not in LOCALES or platform not in PLATFORM_LOCALES:
            continue
        cid, ver = _save_version(
            pid, locale, platform, src["title"], src["description"],
            _parse_json_list(src.get("bullets")), src.get("category_id") or "",
            _parse_json_dict(src.get("attributes_json")),
            _parse_json_list(src.get("images_json")),
            source="copy", status="DRAFT")
        created.append({"id": cid, "locale": locale, "platform": platform, "version": ver})
    if not created:
        return jsonify(ok=False, msg="目标语言/平台无效"), 400
    return jsonify(ok=True, created=created)


def _dict_assist(text, locale):
    """词典式辅助：命中的词替换，未覆盖保留原文。返回 (文本, 命中数)。"""
    out, hits = text or "", 0
    for zh, trans in DICT.items():
        if zh in out and locale in trans:
            out = out.replace(zh, " " + trans[locale] + " ")
            hits += 1
    return " ".join(out.split()), hits


def _scaffold(pid, locale, platform):
    """生成草稿骨架：优先用中文/通用版本作源，词典辅助 + 待翻译标记。"""
    p = q("SELECT * FROM products WHERE id=?", (pid,), one=True)
    # 源只取中文版，避免批量生成时把刚生成的其他语言草稿链式当源（待翻译叠加）
    src = _latest(pid, "zh-CN", "generic") or _latest(pid, "zh-CN", platform)
    base_title = src["title"] if src else p["name"]
    base_desc = src["description"] if src else ""
    bullets = _parse_json_list(src.get("bullets")) if src else []
    if locale == "zh-CN":
        title, source = base_title, "scaffold"
    else:
        assisted, hits = _dict_assist(base_title, locale)
        title = f"[待翻译] {assisted}"
        source = "dict-assist" if hits else "scaffold"
    tpl = _template(platform, locale)
    attrs = {a: "" for a in (tpl["attributes"] if tpl else [])}
    if src:
        attrs.update({k: v for k, v in _parse_json_dict(src.get("attributes_json")).items() if v})
    return _save_version(pid, locale, platform, title,
                         (f"[待翻译] {base_desc}" if locale != "zh-CN" and base_desc else base_desc),
                         bullets, (src.get("category_id") if src else "") or "",
                         attrs, _parse_json_list(src.get("images_json")) if src else [],
                         source=source, status="DRAFT")


@bp.post("/catalog/batch_generate")
def batch_generate():
    d = request.get_json(force=True) or {}
    ids = [int(i) for i in (d.get("product_ids") or []) if str(i).isdigit()]
    targets = d.get("targets") or []
    if not ids or not isinstance(targets, list) or not targets:
        return jsonify(ok=False, msg="请选择商品和目标语言/平台"), 400
    targets = [t for t in targets if str(t.get("locale")) in LOCALES
               and str(t.get("platform")) in PLATFORM_LOCALES][:20]
    if not targets:
        return jsonify(ok=False, msg="目标语言/平台无效"), 400
    total = len(ids) * len(targets)
    task_id = x("""INSERT INTO fin_batch_tasks(kind,title,total,done,status,operator,created_at)
                   VALUES('content_generate',?,?,0,'RUNNING',?,?)""",
                (f"批量生成多语言版本 {len(ids)} 商品 × {len(targets)} 目标", total, _user(), now()))
    done, created = 0, []
    for pid in ids:
        if not q("SELECT id FROM products WHERE id=?", (pid,), one=True):
            continue
        for t in targets:
            if d.get("skip_existing") and _latest(pid, t["locale"], t["platform"]):
                done += 1
                continue
            cid, ver = _scaffold(pid, t["locale"], t["platform"])
            created.append({"id": cid, "product_id": pid, "locale": t["locale"],
                            "platform": t["platform"], "version": ver})
            done += 1
        x("UPDATE fin_batch_tasks SET done=? WHERE id=?", (done, task_id))
    x("""UPDATE fin_batch_tasks SET status='DONE',done=?,detail=?,finished_at=? WHERE id=?""",
      (done, f"生成 {len(created)} 个草稿版本（待翻译/待补全）", now(), task_id))
    log_event("catalog", f"批量生成多语言草稿 {len(created)} 个（任务 #{task_id}）")
    return jsonify(ok=True, task_id=task_id, created=created, done=done, total=total,
                   note="草稿含「待翻译」标记，需人工校对补全后改 READY")


@bp.post("/catalog/<int:pid>/translate")
def translate(pid):
    """翻译草稿：有 AI 通道走 LLM，无则词典辅助骨架。结果均为 DRAFT 待校对。"""
    d = request.get_json(force=True) or {}
    locale, platform = str(d.get("locale") or ""), str(d.get("platform") or "")
    if locale not in LOCALES or platform not in PLATFORM_LOCALES:
        return jsonify(ok=False, msg="请选择目标语言和平台"), 400
    if not q("SELECT id FROM products WHERE id=?", (pid,), one=True):
        return jsonify(ok=False, msg="商品不存在"), 404
    if _llm_ready():
        src = _latest(pid, "zh-CN", "generic") or _latest(pid, "zh-CN", platform)
        p = q("SELECT * FROM products WHERE id=?", (pid,), one=True)
        base = (src["title"] if src else p["name"]) + "\n" + (src["description"] if src else "")
        try:
            import requests
            resp = requests.post(
                f"{os.environ['LLM_BASE_URL'].rstrip('/')}/chat/completions",
                headers={"Authorization": f"Bearer {os.environ['LLM_API_KEY']}"},
                json={"model": os.environ.get("LLM_MODEL", "gpt-4o-mini"),
                      "messages": [{"role": "user", "content":
                                    f"把以下电商商品标题和描述翻译成{LOCALES[locale]}，"
                                    f"只输出译文，标题一行、描述一段：\n{base}"}]},
                timeout=30)
            text = resp.json()["choices"][0]["message"]["content"].strip()
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            cid, ver = _save_version(pid, locale, platform, lines[0][:1000],
                                     "\n".join(lines[1:]), [], "", {}, [],
                                     source="llm", status="DRAFT")
            return jsonify(ok=True, id=cid, version=ver, source="llm",
                           note="AI 翻译草稿，需人工校对后改 READY")
        except Exception as e:
            return jsonify(ok=False, msg=f"AI 翻译失败：{type(e).__name__}，可改用词典辅助草稿"), 502
    cid, ver = _scaffold(pid, locale, platform)
    return jsonify(ok=True, id=cid, version=ver, source="dict-assist",
                   note="未配置翻译/AI 通道：词典辅助草稿，标「待翻译」，需人工补全")


@bp.post("/catalog/<int:pid>/publish_preview")
def publish_preview(pid):
    """铺货选用预览：按平台选指定语言版本（content_map），看将发布的 listing。"""
    from . import listing_publish as lp
    d = request.get_json(force=True) or {}
    content_map = d.get("content_map") or {}
    platforms = d.get("platforms") or list(PLATFORM_LOCALES.keys())
    out = []
    for platform in platforms:
        if platform not in PLATFORM_LOCALES or platform == "generic":
            continue
        cid = content_map.get(platform)
        row = (q("SELECT * FROM workbench_product_content WHERE id=? AND product_id=?",
                 (cid, pid), one=True) if cid else
               _latest(pid, PLATFORM_LOCALES[platform][0], platform))
        if not row:
            out.append({"platform": platform, "ok": False, "msg": "无该平台默认语言版本"})
            continue
        try:
            listing = lp.build_listing(pid, {"content_id": row["id"]})
            plist = lp._platform_listing(
                {**listing, "_content_map": {platform: row["id"]}, "_product_id": pid}, platform)
            score, missing = score_version(row, _template(platform, row["locale"]))
            out.append({"platform": platform, "ok": True, "content_id": row["id"],
                        "locale": row["locale"], "version": row["version"],
                        "status": row.get("status"), "score": score, "missing": missing,
                        "title": plist.get("name"), "bullets": plist.get("bullets") or [],
                        "category_id": plist.get("category_id"),
                        "images": len(plist.get("images") or [])})
        except ValueError as e:
            out.append({"platform": platform, "ok": False, "msg": str(e)})
    return jsonify(ok=True, rows=out)


# ---------------------------------------------------------------- 店铺运营分析
def _bucket(ts, gran):
    dt = datetime.fromtimestamp(ts)
    if gran == "month":
        return dt.strftime("%Y-%m")
    if gran == "week":
        monday = dt - timedelta(days=dt.weekday())
        return monday.strftime("%Y-%m-%d")
    return dt.strftime("%Y-%m-%d")


def _shop_metrics(days, gran="day"):
    since = now() - days * 86400
    shops = q("SELECT * FROM shops ORDER BY id")
    rows = []
    for s in shops:
        o = q("""SELECT COUNT(*) n, COALESCE(SUM(amount),0) gmv,
                   COALESCE(SUM(profit),0) profit, SUM(profit IS NOT NULL) profit_n,
                   SUM(status='DELIVERED') delivered, SUM(status='EXCEPTION') exceptions,
                   SUM(status='CANCELLED') cancelled
                 FROM orders WHERE shop_id=? AND created_at>=? AND status!='CANCELLED'""",
              (s["id"], since), one=True)
        refund = q("""SELECT COALESCE(SUM(r.amount),0) amt, COUNT(*) n
                      FROM aftersale_refunds r JOIN aftersale_tickets t ON t.id=r.ticket_id
                      WHERE t.shop_id=? AND r.ts>=?""", (s["id"], since), one=True)
        series_map = {}
        for r in q("""SELECT created_at, amount FROM orders
                      WHERE shop_id=? AND created_at>=? AND status!='CANCELLED'""",
                   (s["id"], since)):
            b = _bucket(r["created_at"], gran)
            cur = series_map.setdefault(b, {"bucket": b, "orders": 0, "gmv": 0.0})
            cur["orders"] += 1
            cur["gmv"] = round(cur["gmv"] + (r["amount"] or 0), 2)
        top = q("""SELECT p.sku, p.name, SUM(i.qty) qty, ROUND(SUM(i.qty*i.price),2) amount
                   FROM order_items i JOIN orders o ON o.id=i.order_id
                   JOIN products p ON p.id=i.product_id
                   WHERE o.shop_id=? AND o.created_at>=? AND o.status!='CANCELLED'
                   GROUP BY p.id ORDER BY amount DESC LIMIT 5""", (s["id"], since))
        n, gmv = o["n"] or 0, round(o["gmv"] or 0, 2)
        profit = round(o["profit"] or 0, 2)
        rows.append({
            "shop_id": s["id"], "code": s["code"], "name": s["name"],
            "platform": s["platform"], "adapter": s["adapter"], "enabled": s["enabled"],
            "mock": s["adapter"] == "mock",
            "orders": n, "gmv": gmv, "aov": round(gmv / n, 2) if n else 0,
            "refund_amt": round(refund["amt"] or 0, 2), "refund_n": refund["n"] or 0,
            "refund_rate": round((refund["amt"] or 0) / gmv * 100, 1) if gmv else 0,
            "profit": profit, "margin": round(profit / gmv * 100, 1) if gmv else 0,
            "profit_coverage": round((o["profit_n"] or 0) / n * 100) if n else 0,
            "delivered_rate": round((o["delivered"] or 0) / n * 100, 1) if n else 0,
            "exception_rate": round((o["exceptions"] or 0) / n * 100, 1) if n else 0,
            "series": [series_map[k] for k in sorted(series_map)],
            "top_products": top,
        })
    return rows


def _anomalies(rows, days):
    th = get_setting("growth_alert_thresholds", {}) or {}
    refund_max = float(th.get("refund_rate_max", 15))
    drop_max = float(th.get("order_drop_pct", 50))
    out = []
    for r in rows:
        if r["gmv"] > 0 and r["refund_rate"] > refund_max:
            out.append({**{k: r[k] for k in ("shop_id", "name", "platform")},
                        "type": "refund_high", "label": "退款率高",
                        "detail": f"近{days}天退款率 {r['refund_rate']}%（阈值 {refund_max}%），退款 ¥{r['refund_amt']}"})
        if r["gmv"] > 0 and r["profit"] < 0:
            out.append({**{k: r[k] for k in ("shop_id", "name", "platform")},
                        "type": "profit_negative", "label": "利润为负",
                        "detail": f"近{days}天利润 ¥{r['profit']}，利润率 {r['margin']}%"})
        recent = q("""SELECT COUNT(*) n FROM orders WHERE shop_id=? AND created_at>=?
                      AND status!='CANCELLED'""", (r["shop_id"], now() - 7 * 86400), one=True)["n"]
        prev = q("""SELECT COUNT(*) n FROM orders WHERE shop_id=? AND created_at>=? AND created_at<?
                    AND status!='CANCELLED'""",
                 (r["shop_id"], now() - 14 * 86400, now() - 7 * 86400), one=True)["n"]
        if prev >= 5 and recent < prev * (1 - drop_max / 100):
            out.append({**{k: r[k] for k in ("shop_id", "name", "platform")},
                        "type": "order_drop", "label": "订单骤降",
                        "detail": f"近7天 {recent} 单，前7天 {prev} 单，降幅超 {drop_max}%"})
    return out


@bp.get("/shops")
def shops_analysis():
    try:
        days = max(1, min(365, int(request.args.get("days", 30))))
    except ValueError:
        days = 30
    gran = request.args.get("granularity", "day")
    if gran not in ("day", "week", "month"):
        gran = "day"
    rows = _shop_metrics(days, gran)
    platforms = {}
    for r in rows:
        p = platforms.setdefault(r["platform"], {"platform": r["platform"], "shops": 0,
                                                 "orders": 0, "gmv": 0.0, "profit": 0.0,
                                                 "refund_amt": 0.0})
        p["shops"] += 1
        p["orders"] += r["orders"]
        p["gmv"] = round(p["gmv"] + r["gmv"], 2)
        p["profit"] = round(p["profit"] + r["profit"], 2)
        p["refund_amt"] = round(p["refund_amt"] + r["refund_amt"], 2)
    for p in platforms.values():
        p["aov"] = round(p["gmv"] / p["orders"], 2) if p["orders"] else 0
        p["margin"] = round(p["profit"] / p["gmv"] * 100, 1) if p["gmv"] else 0
        p["refund_rate"] = round(p["refund_amt"] / p["gmv"] * 100, 1) if p["gmv"] else 0
    top_all = q("""SELECT p.sku, p.name, SUM(i.qty) qty, ROUND(SUM(i.qty*i.price),2) amount
                   FROM order_items i JOIN orders o ON o.id=i.order_id
                   JOIN products p ON p.id=i.product_id
                   WHERE o.created_at>=? AND o.status!='CANCELLED'
                   GROUP BY p.id ORDER BY amount DESC LIMIT 10""", (now() - days * 86400,))
    return jsonify(days=days, granularity=gran, rows=rows,
                   platforms=list(platforms.values()), top_products=top_all,
                   anomalies=_anomalies(rows, days),
                   note="无平台流量数据，转化率不可得；以签收率/异常率代替。mock 店铺为演示数据")


@bp.post("/shops/scan_alerts")
def scan_alerts():
    d = request.get_json(force=True) or {}
    days = max(1, min(365, int(d.get("days") or 30)))
    anomalies = _anomalies(_shop_metrics(days), days)
    created = 0
    for a in anomalies:
        before = q("""SELECT id FROM wf_todos WHERE source=? AND source_id=? AND status='OPEN'""",
                   (f"shop_alert:{a['type']}", a["shop_id"]), one=True)
        wf.create_todo(f"店铺异常：{a['name']} {a['label']}", a["detail"],
                       kind="shop_alert", source=f"shop_alert:{a['type']}",
                       source_id=a["shop_id"], role="ops", priority="high")
        if not before:
            created += 1
            x("INSERT INTO alerts(ts,level,atype,title,detail) VALUES(?,?,?,?,?)",
              (now(), "HIGH", f"shop_{a['type']}", f"{a['name']} {a['label']}", a["detail"]))
    log_event("shopops", f"店铺异常扫描：{len(anomalies)} 个异常，新建待办 {created} 个")
    return jsonify(ok=True, anomalies=anomalies, todos_created=created)


# ---------------------------------------------------------------- 批量任务扩展
@bp.post("/batch/publish")
def batch_publish():
    """批量铺货：多商品 × 店铺，逐个建批次，进度记 fin_batch_tasks。"""
    from . import listing_publish as lp
    d = request.get_json(force=True) or {}
    items = d.get("items") or []
    if not isinstance(items, list) or not items:
        return jsonify(ok=False, msg="请提供 items[{product_id,shop_ids,content_map}]"), 400
    task_id = x("""INSERT INTO fin_batch_tasks(kind,title,total,done,status,operator,created_at)
                   VALUES('batch_publish',?,?,0,'RUNNING',?,?)""",
                (f"批量铺货 {len(items)} 个商品", len(items), _user(), now()))
    done, results = 0, []
    for it in items[:50]:
        pid, shop_ids = it.get("product_id"), it.get("shop_ids") or []
        try:
            overrides = dict(it.get("listing") or {})
            if it.get("content_map"):
                overrides["content_map"] = it["content_map"]
            listing = lp.build_listing(int(pid), overrides)
            if not listing["images"]:
                raise ValueError("缺少图片（版本素材图位或 listing.images）")
            payload, err = lp._create_and_run(int(pid), listing["name"], listing, shop_ids)
            if err:
                raise ValueError(err)
            results.append({"product_id": pid, "ok": True, **payload})
        except (ValueError, TypeError) as e:
            results.append({"product_id": pid, "ok": False, "msg": str(e)})
        done += 1
        x("UPDATE fin_batch_tasks SET done=? WHERE id=?", (done, task_id))
    ok_n = sum(1 for r in results if r["ok"])
    x("""UPDATE fin_batch_tasks SET status='DONE',done=?,detail=?,finished_at=? WHERE id=?""",
      (done, f"成功 {ok_n}/{len(results)}", now(), task_id))
    return jsonify(ok=True, task_id=task_id, results=results)


@bp.post("/batch/price")
def batch_price():
    """批量改价：按百分比或固定价，进度记 fin_batch_tasks。"""
    d = request.get_json(force=True) or {}
    ids = [int(i) for i in (d.get("product_ids") or []) if str(i).isdigit()]
    if not ids or (d.get("price_pct") in (None, "") and d.get("price") in (None, "")):
        return jsonify(ok=False, msg="请选择商品并填写调价百分比或固定价"), 400
    task_id = x("""INSERT INTO fin_batch_tasks(kind,title,total,done,status,operator,created_at)
                   VALUES('batch_price',?,?,0,'RUNNING',?,?)""",
                (f"批量改价 {len(ids)} 个商品", len(ids), _user(), now()))
    done = 0
    for pid in ids:
        p = q("SELECT price FROM products WHERE id=?", (pid,), one=True)
        if not p:
            continue
        new = (round(float(d["price"]), 2) if d.get("price") not in (None, "")
               else round((p["price"] or 0) * (1 + float(d["price_pct"]) / 100), 2))
        if new > 0:
            x("UPDATE products SET price=? WHERE id=?", (new, pid))
            done += 1
        x("UPDATE fin_batch_tasks SET done=? WHERE id=?", (done, task_id))
    x("""UPDATE fin_batch_tasks SET status='DONE',done=?,detail=?,finished_at=? WHERE id=?""",
      (done, f"已改价 {done} 个商品", now(), task_id))
    log_event("product", f"批量改价完成：{done}/{len(ids)} 个商品")
    return jsonify(ok=True, task_id=task_id, done=done, total=len(ids))


@bp.get("/batch_tasks")
def batch_tasks():
    return jsonify(rows=q("SELECT * FROM fin_batch_tasks ORDER BY id DESC LIMIT 50"))
