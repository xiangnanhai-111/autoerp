"""多平台铺货编排：1688 商品 → 标准化 listing → Amazon/Ozon/TikTok Shop/Shopee 一键多平台发布。

设计要点：
- 一个「铺货任务」(publish_batch) 对应一个本地商品 + 多个目标店铺，逐店生成子任务(publish_task)；
  单店失败不影响其他店，逐条落库结果，支持失败重试（幂等由适配器的 seller_sku/offer_id 保证）。
- 业务层只产统一 listing（见 adapters/base.py 的 LISTING_SCHEMA），平台字段映射封装在适配器内，
  新增平台只需：实现 publish_product + 在 adapters/__init__.py 注册，本模块零改动。
- 异步平台（Ozon/Amazon）提交后 status=SUBMITTED，由 JOBS 定时任务轮询 get_publish_status 收敛终态。
- 状态机：PENDING → SUBMITTED → PUBLISHED / FAILED；FAILED 可 RETRY 回到 PENDING。
- 合规：图片 URL 必须平台可公网访问、类目 ID 必须是平台真实类目；本模块不搬运品牌/侵权素材，
  attributes 里的 brand 由调用方负责合法性。
"""
import json
import time

from flask import Blueprint, request, jsonify

from ..db import q, x, xr, now, log_event
from ..adapters import get_adapter, REGISTRY
from ..services.ali1688 import build_client as build_ali1688

MODULE = {"key": "listing_publish", "label": "多平台铺货", "icon": "🚀", "order": 24}

SCHEMA = """
CREATE TABLE IF NOT EXISTS publish_batches(
  id INTEGER PRIMARY KEY, product_id INTEGER, name TEXT,
  shop_ids TEXT,                       -- JSON 数组：目标店铺 id
  listing_json TEXT,                   -- 标准化 listing 快照
  status TEXT DEFAULT 'PENDING',       -- PENDING/RUNNING/DONE/PARTIAL
  created_at REAL, finished_at REAL, operator TEXT DEFAULT 'admin');
CREATE INDEX IF NOT EXISTS idx_pub_batch_st ON publish_batches(status);

CREATE TABLE IF NOT EXISTS publish_tasks(
  id INTEGER PRIMARY KEY, batch_id INTEGER, shop_id INTEGER, platform TEXT,
  status TEXT DEFAULT 'PENDING',       -- PENDING/SUBMITTED/PUBLISHED/FAILED
  platform_product_id TEXT, task_id TEXT, error TEXT,
  attempts INTEGER DEFAULT 0, created_at REAL, updated_at REAL,
  raw_json TEXT,
  UNIQUE(batch_id, shop_id));
CREATE INDEX IF NOT EXISTS idx_pub_task_st ON publish_tasks(status);
CREATE INDEX IF NOT EXISTS idx_pub_task_shop ON publish_tasks(shop_id, status);
"""

bp = Blueprint("m_listing_publish", __name__, url_prefix="/api/publish")

TERMINAL = ("PUBLISHED", "FAILED")
NEXT_STATUS = {"PENDING": "SUBMITTED", "SUBMITTED": "PUBLISHED"}

# 支持铺货的境外平台（与适配器 REGISTRY 键一致）
SUPPORTED = ("amazon", "ozon", "tiktok", "shopee")
PLATFORM_LABEL = {"amazon": "Amazon", "ozon": "Ozon（俄罗斯）",
                  "tiktok": "TikTok Shop", "shopee": "Shopee"}
ASYNC_PLATFORMS = ("amazon", "ozon")


def _fmt(ts):
    return time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else ""


# ---------------------------------------------------------------- 标准化 listing 构建
def build_listing(product_id, overrides=None):
    """从本地商品 + 可选覆盖参数构建统一 listing。
    
    数据源优先级：overrides 显式字段 > 商品表 > 默认值。
    1688 商品导入本系统后落在 products 表（sku/name/category/cost/price/weight），
    图片/类目/属性等跨境字段由调用方通过 overrides 提供（通常来自 1688 采集结果）。
    """
    p = q("SELECT * FROM products WHERE id=?", (product_id,), one=True)
    if not p:
        raise ValueError(f"商品 #{product_id} 不存在")
    o = overrides or {}
    if not isinstance(o, dict):
        raise ValueError("overrides 必须为 dict")
    content_id = o.get("content_id")
    if content_id:
        content = q("SELECT * FROM workbench_product_content WHERE id=? AND product_id=?",
                    (content_id, product_id), one=True)
        if not content:
            raise ValueError("商品资料版本不存在或不属于该商品")
        o = {**_content_overrides(content), **o}
    listing = {
        "sku": str(o.get("sku") or p["sku"]),
        "name": str(o.get("name") or p["name"]),
        "description": str(o.get("description") or ""),
        "category_id": o.get("category_id"),  # 平台类目 ID：须按目标平台分别提供
        "price": float(o.get("price") or p["price"] or 0),
        "currency": str(o.get("currency") or "USD"),
        "images": o.get("images") or [],
        "brand": str(o.get("brand") or ""),
        "weight": float(o.get("weight") or p["weight"] or 0.3),
        "attributes": o.get("attributes") or {},
        "variants": o.get("variants") or [],
        "stock": int(o.get("stock") or 0),
    }
    # 类目映射：不同平台类目 ID 不同，支持 category_map = {platform: id}
    cmap = o.get("category_map") or {}
    if isinstance(cmap, dict) and cmap:
        listing["_category_map"] = {str(k): v for k, v in cmap.items()}
    # 多语言版本映射：content_map = {platform: 资料版本 id}，铺货按平台选语言版本
    content_map = o.get("content_map") or {}
    if isinstance(content_map, dict) and content_map:
        listing["_content_map"] = {str(k): v for k, v in content_map.items()}
        listing["_product_id"] = product_id
    if o.get("bullets"):
        listing["bullets"] = o["bullets"]
    return listing


def _content_overrides(content):
    """资料版本 → listing 覆盖字段（标题/描述/卖点/类目/属性/素材图）。"""
    def _loads(v, default):
        try:
            out = json.loads(v or "")
            return out if isinstance(out, type(default)) else default
        except (ValueError, TypeError):
            return default
    out = {"name": content["title"], "description": content["description"] or ""}
    bullets = _loads(content.get("bullets"), [])
    if bullets:
        out["bullets"] = bullets
    if content.get("category_id"):
        out["category_id"] = content["category_id"]
    attrs = {k: v for k, v in _loads(content.get("attributes_json"), {}).items() if v}
    if attrs:
        out["attributes"] = attrs
    images = _loads(content.get("images_json"), [])
    if images:
        out["images"] = images
    return out


def _platform_listing(listing, platform):
    """按平台从 listing 派生一份平台专属副本（注入类目 ID 与该平台语言版本，剔除内部字段）。"""
    out = {k: v for k, v in listing.items() if not k.startswith("_")}
    cmap = listing.get("_category_map") or {}
    if platform in cmap:
        out["category_id"] = cmap[platform]
    content_id = (listing.get("_content_map") or {}).get(platform)
    if content_id and listing.get("_product_id"):
        content = q("SELECT * FROM workbench_product_content WHERE id=? AND product_id=?",
                    (content_id, listing["_product_id"]), one=True)
        if content:
            out.update(_content_overrides(content))
            if platform in cmap:  # 显式类目映射优先于版本类目
                out["category_id"] = cmap[platform]
    return out


# ---------------------------------------------------------------- 发布执行
def _run_task(task):
    """执行单个铺货子任务：调适配器 publish_product，按结果落库。返回最终状态。"""
    shop = q("SELECT * FROM shops WHERE id=?", (task["shop_id"],), one=True)
    if not shop:
        return _fail(task, "店铺不存在")
    if not shop["enabled"]:
        return _fail(task, "店铺已禁用")
    batch = q("SELECT * FROM publish_batches WHERE id=?", (task["batch_id"],), one=True)
    if not batch:
        return _fail(task, "铺货批次不存在")
    try:
        listing = json.loads(batch["listing_json"] or "{}")
    except (ValueError, TypeError):
        return _fail(task, "listing 快照损坏")
    plist = _platform_listing(listing, task["platform"])
    try:
        adapter = get_adapter(shop)
        result = adapter.publish_product(plist)
        if not isinstance(result, dict) or not result.get("platform_product_id") and not result.get("task_id"):
            return _fail(task, "适配器返回结果缺少 platform_product_id/task_id")
        status = "SUBMITTED" if result.get("task_id") else "PUBLISHED"
        x("""UPDATE publish_tasks SET status=?, platform_product_id=?, task_id=?, raw_json=?,
             error=NULL, attempts=attempts+1, updated_at=? WHERE id=?""",
          (status, result.get("platform_product_id"), result.get("task_id"),
           json.dumps(result.get("raw") or {}, ensure_ascii=False), now(), task["id"]))
        log_event("publish", f"铺货成功 {task['platform']} 店铺#{task['shop_id']} "
                             f"sku={plist.get('sku')} status={status}")
        return status
    except NotImplementedError as e:
        # 项目既有约定：适配器用 NotImplementedError 表示「缺凭证」和「未实现铺货」两类可跳过情形。
        # 这里直接透传适配器原文，避免把「没配凭证」误报成「平台不支持铺货」误导排障。
        return _fail(task, str(e) or "该平台未实现铺货")
    except Exception as e:
        # 适配器异常（网络/签名/业务拒绝）统一落 error，交重试/告警
        return _fail(task, f"{type(e).__name__}: {e}")


def _fail(task, error):
    x("""UPDATE publish_tasks SET status='FAILED', error=?, attempts=attempts+1,
         updated_at=? WHERE id=?""", (str(error)[:1000], now(), task["id"]))
    log_event("publish", f"铺货失败 {task['platform']} 店铺#{task['shop_id']}: {str(error)[:200]}")
    return "FAILED"


def run_batch(batch_id):
    """执行一个批次的全部子任务，返回统计。供 API 同步调用与定时任务共用。"""
    batch = q("SELECT * FROM publish_batches WHERE id=?", (batch_id,), one=True)
    if not batch:
        return {"ok": False, "msg": "批次不存在"}
    if batch["status"] in ("RUNNING", "DONE"):
        return {"ok": False, "msg": f"批次状态为 {batch['status']}，不可重复执行"}
    x("UPDATE publish_batches SET status='RUNNING' WHERE id=?", (batch_id,))
    tasks = q("SELECT * FROM publish_tasks WHERE batch_id=? AND status IN ('PENDING','FAILED')",
              (batch_id,))
    counts = {"SUBMITTED": 0, "PUBLISHED": 0, "FAILED": 0}
    for t in tasks:
        # 原子认领：仅当仍是 PENDING/FAILED 才执行，防并发重复提交
        claimed = xr("UPDATE publish_tasks SET status='PENDING', updated_at=? "
                     "WHERE id=? AND status IN ('PENDING','FAILED')", (now(), t["id"]))
        if not claimed:
            continue
        st = _run_task(t)
        counts[st] = counts.get(st, 0) + 1
    final = "DONE" if not counts.get("FAILED") else (
        "PARTIAL" if counts.get("PUBLISHED") or counts.get("SUBMITTED") else "FAILED")
    x("UPDATE publish_batches SET status=?, finished_at=? WHERE id=?", (final, now(), batch_id))
    return {"ok": True, "batch_id": batch_id, "status": final, "counts": counts}


# ---------------------------------------------------------------- 异步状态轮询
def poll_submitted():
    """定时轮询 SUBMITTED 子任务，收敛到 PUBLISHED/FAILED。返回处理条数。"""
    tasks = q("SELECT * FROM publish_tasks WHERE status='SUBMITTED' AND task_id IS NOT NULL")
    n = 0
    for t in tasks:
        shop = q("SELECT * FROM shops WHERE id=?", (t["shop_id"],), one=True)
        if not shop:
            continue
        try:
            res = get_adapter(shop).get_publish_status(t["task_id"])
            st = str(res.get("status") or "PROCESSING")
            if st in ("PUBLISHED", "FAILED"):
                x("""UPDATE publish_tasks SET status=?, platform_product_id=COALESCE(?,platform_product_id),
                     error=?, updated_at=? WHERE id=?""",
                  (st, res.get("platform_product_id"),
                   str(res.get("error") or "")[:1000] or None, now(), t["id"]))
                n += 1
        except Exception as e:
            # 查询失败不推进状态，下轮再试（避免误标 FAILED）
            log_event("publish", f"铺货状态查询失败 task#{t['id']}: {str(e)[:150]}")
    return n


JOBS = [("铺货状态轮询", 60, poll_submitted)]  # 调度器约定：(name, interval_sec, fn)


# ---------------------------------------------------------------- 批次创建（共用）
def _create_and_run(product_id, name, listing, shop_ids):
    """建批次 + 按店铺平台生成子任务 + 立即执行。

    返回 (payload, err)：err 非空表示无法建批次（无可用店铺等），payload 含
    batch_id / targets / missing_category / result。本地商品和 1688 直铺共用本函数，
    保证两条入口的状态机、幂等认领、类目缺失校验行为完全一致。
    """
    shops = q(f"SELECT * FROM shops WHERE id IN ({','.join('?' * len(shop_ids))})", shop_ids)
    targets = [s for s in shops if s["adapter"] in SUPPORTED]
    if not targets:
        return None, "所选店铺均非支持的铺货平台（amazon/ozon/tiktok/shopee）"

    bid = x("""INSERT INTO publish_batches(product_id,name,shop_ids,listing_json,status,
               created_at,operator) VALUES(?,?,?,?,?,?,?)""",
            (product_id, str(name or listing.get("name") or ""),
             json.dumps([s["id"] for s in targets]),
             json.dumps(listing, ensure_ascii=False), "PENDING", now(), "admin"))
    for s in targets:
        x("""INSERT OR IGNORE INTO publish_tasks(batch_id,shop_id,platform,status,created_at,updated_at)
             VALUES(?,?,?,?,?,?)""", (bid, s["id"], s["adapter"], "PENDING", now(), now()))
    # 类目缺失只提示不阻断（batch 内各平台独立子任务，缺类目的那家会后置失败，可单独补映射重试）
    cmap = listing.get("_category_map") or {}
    missing = [s["adapter"] for s in targets
               if not cmap.get(s["adapter"]) and not listing.get("category_id")]
    return {"batch_id": bid, "targets": [s["adapter"] for s in targets],
            "missing_category": missing, "result": run_batch(bid)}, None


# ---------------------------------------------------------------- 1688 货源直铺
def _detail_public(detail):
    """1688 详情裁剪成前端展示用（不返回整段详情 HTML）。"""
    return {"offer_id": detail.get("offerId"), "subject": detail.get("subject"),
            "supplier": detail.get("supplier"), "price": detail.get("price"),
            "moq": detail.get("moq"), "stock": detail.get("stock"),
            "images": detail.get("images") or [],
            "detail_images": detail.get("detail_images") or [],
            "attributes": detail.get("attributes") or {},
            "skus": detail.get("skus") or [],
            "mock": bool(detail.get("mock"))}


def _missing_fields(listing):
    """铺货前置检查：缺什么就直接告诉调用方，不做「悄悄发布失败」。"""
    miss = []
    if not listing.get("images"):
        miss.append("images：无主图，平台无法发布")
    if not (listing.get("_category_map") or listing.get("category_id")):
        miss.append("category_map：各平台类目 ID 必填（{amazon/ozon/tiktok/shopee: 类目ID}）")
    if not listing.get("price"):
        miss.append("price：售价为 0，请设 markup 或直接给 price")
    return miss


def _ensure_product(offer_id, listing):
    """把 1688 货源落成本地商品（幂等：SKU 默认 1688-{offer_id}）。
    已存在时只同步成本/售价，不覆盖名称（避免冲掉人工润色过的标题）。"""
    sku = listing["sku"]
    cost = float((listing.get("_source") or {}).get("cost") or 0)
    p = q("SELECT id FROM products WHERE sku=?", (sku,), one=True)
    if p:
        x("UPDATE products SET cost=?, price=? WHERE id=?", (cost, listing["price"], p["id"]))
        return p["id"]
    return x("""INSERT INTO products(sku,name,category,cost,price,weight) VALUES(?,?,?,?,?,?)""",
             (sku, listing["name"], str(listing.get("category_id") or ""),
              cost, listing["price"], listing.get("weight") or 0.3))


@bp.post("/preview-1688")
def preview_1688():
    """预览：1688 货源 → 统一 listing（不发布、不落库），用于先看图片/定价/类目缺口。
    body: {offer_id, listing: {markup/price/currency/category_map/images/...}}"""
    d = request.get_json(force=True) or {}
    offer_id = str(d.get("offer_id") or "").strip()
    if not offer_id:
        return jsonify(ok=False, msg="offer_id 必填"), 400
    try:
        listing, detail = build_ali1688().to_listing(offer_id, d.get("listing") or {})
    except ValueError as e:
        return jsonify(ok=False, msg=str(e)), 400
    except Exception as e:
        return jsonify(ok=False, msg=f"拉取 1688 详情失败：{type(e).__name__}: {e}"), 502
    return jsonify(ok=True, listing=listing, source=_detail_public(detail),
                   missing=_missing_fields(listing))


@bp.post("/from-1688")
def publish_from_1688():
    """1688 货源一键多平台铺货：拉详情 → 转 listing → 落本地商品 → 建批次 → 发布。

    body: {
      offer_id: "6688001",          # 必填，1688 商品 ID（详情页 URL 里的数字）
      shop_ids: [1, 2],             # 必填，目标店铺；平台由店铺 adapter 决定
      listing: {markup, price, currency, category_map, images, name, description, ...},
      import_product: true          # 默认 true：同步落 products 表（幂等）
    }
    """
    d = request.get_json(force=True) or {}
    offer_id = str(d.get("offer_id") or "").strip()
    shop_ids = d.get("shop_ids") or []
    if not offer_id:
        return jsonify(ok=False, msg="offer_id 必填"), 400
    if not isinstance(shop_ids, list) or not shop_ids:
        return jsonify(ok=False, msg="shop_ids 必填且为非空数组"), 400
    overrides = d.get("listing") or {}
    try:
        listing, detail = build_ali1688().to_listing(offer_id, overrides)
    except ValueError as e:
        return jsonify(ok=False, msg=str(e)), 400
    except Exception as e:
        return jsonify(ok=False, msg=f"拉取 1688 详情失败：{type(e).__name__}: {e}"), 502
    if not listing.get("images"):
        return jsonify(ok=False, msg="1688 商品无主图，无法发布（可用 listing.images 手动提供）"), 400

    pid = _ensure_product(offer_id, listing) if d.get("import_product", True) else 0
    payload, err = _create_and_run(pid, str(d.get("name") or listing["name"]), listing, shop_ids)
    if err:
        return jsonify(ok=False, msg=err), 400
    log_event("publish", f"1688 货源 #{offer_id} 铺货批次#{payload['batch_id']} "
                         f"目标 {payload['targets']}（{'mock' if detail.get('mock') else 'real'}）")
    return jsonify(ok=True, offer_id=offer_id, product_id=pid,
                   source=_detail_public(detail), listing=listing,
                   missing=_missing_fields(listing), **payload)


# ---------------------------------------------------------------- API 路由
@bp.post("/batch")
def create_batch():
    """创建铺货批次：product_id + shop_ids + 可选 listing 覆盖字段。
    自动按店铺所在平台生成子任务；仅登记支持铺货的境外 4 平台。"""
    d = request.get_json(force=True) or {}
    pid = int(d.get("product_id") or 0)
    shop_ids = d.get("shop_ids") or []
    if not pid or not isinstance(shop_ids, list) or not shop_ids:
        return jsonify(ok=False, msg="product_id 与 shop_ids 必填"), 400
    overrides = d.get("listing") or {}
    try:
        listing = build_listing(pid, overrides)
    except ValueError as e:
        return jsonify(ok=False, msg=str(e)), 400
    if not listing["images"]:
        return jsonify(ok=False, msg="缺少图片：请在 listing.images 提供平台可访问的图片 URL"), 400

    payload, err = _create_and_run(pid, d.get("name") or listing["name"], listing, shop_ids)
    if err:
        return jsonify(ok=False, msg=err), 400
    return jsonify(ok=True, **payload)


@bp.get("/batches")
def list_batches():
    rows = q("SELECT * FROM publish_batches ORDER BY id DESC LIMIT 50")
    for r in rows:
        r["created"] = _fmt(r["created_at"])
        r["finished"] = _fmt(r["finished_at"])
        r["shop_ids"] = json.loads(r["shop_ids"] or "[]")
        r["tasks"] = q("""SELECT id,shop_id,platform,status,platform_product_id,task_id,error,attempts
                          FROM publish_tasks WHERE batch_id=?""", (r["id"],))
    return jsonify(rows=rows)


@bp.get("/tasks")
def list_tasks():
    status = request.args.get("status")
    where, args = ("1=1", []) if not status else ("status=?", [status])
    rows = q(f"""SELECT t.*, s.name shop_name, s.code shop_code FROM publish_tasks t
                 LEFT JOIN shops s ON s.id=t.shop_id WHERE {where}
                 ORDER BY t.id DESC LIMIT 100""", args)
    for r in rows:
        r["created"] = _fmt(r["created_at"])
        r["updated"] = _fmt(r["updated_at"])
    return jsonify(rows=rows)


@bp.post("/tasks/<int:tid>/retry")
def retry_task(tid):
    """重试失败子任务：复用原 listing 快照，原子认领后重跑。"""
    t = q("SELECT * FROM publish_tasks WHERE id=?", (tid,), one=True)
    if not t:
        return jsonify(ok=False, msg="任务不存在"), 404
    if t["status"] != "FAILED":
        return jsonify(ok=False, msg=f"仅 FAILED 任务可重试（当前 {t['status']}）"), 400
    claimed = xr("UPDATE publish_tasks SET status='PENDING', error=NULL, updated_at=? "
                 "WHERE id=? AND status='FAILED'", (now(), tid))
    if not claimed:
        return jsonify(ok=False, msg="任务已被其他进程认领"), 409
    st = _run_task(t)
    # 收敛批次状态
    batch_id = t["batch_id"]
    pending = q("SELECT COUNT(*) n FROM publish_tasks WHERE batch_id=? AND status IN ('PENDING','SUBMITTED')",
                (batch_id,), one=True)["n"]
    failed = q("SELECT COUNT(*) n FROM publish_tasks WHERE batch_id=? AND status='FAILED'",
               (batch_id,), one=True)["n"]
    final = "PARTIAL" if failed else ("DONE" if not pending else "RUNNING")
    x("UPDATE publish_batches SET status=?, finished_at=? WHERE id=?", (final, now(), batch_id))
    return jsonify(ok=True, status=st, batch_status=final)


@bp.get("/platforms")
def platforms():
    """返回当前支持铺货的平台及能力（供前端下拉），附带 1688 货源接入模式。"""
    out = []
    for key in SUPPORTED:
        cls = REGISTRY.get(key)
        out.append({
            "key": key,
            "label": PLATFORM_LABEL[key],
            "publish": bool(cls and "publish_product" in cls.__dict__),
            "async_submit": key in ASYNC_PLATFORMS,
        })
    return jsonify(rows=out, ali1688_mock=build_ali1688().is_mock)


@bp.get("/summary")
def summary():
    rows = q("""SELECT status, COUNT(*) n FROM publish_tasks GROUP BY status""")
    return jsonify(status={r["status"]: r["n"] for r in rows},
                   batches=q("SELECT COUNT(*) n FROM publish_batches", one=True)["n"],
                   ali1688_mock=build_ali1688().is_mock)
