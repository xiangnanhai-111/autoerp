"""文件摆渡（通道 C）：平台后台导出文件 ⇄ ERP 的零门槛数据通道。

用户流程（不需要任何 API 授权，永不失效的兜底通道）：
1. 平台后台导出订单 Excel/CSV → 粘贴/上传到本页 → 逐行校验 → 立即走完抓单→审单→分仓流水线
2. 系统发货后 → 本页导出「平台批量发货模板」→ 回传平台后台完成单号回填
3. 平台账单导出 → 上传 → 自动勾对生成订单级利润
4. 列名映射存 settings，新平台加一套映射即可，无需改代码

界面诚实显示每个店铺当前的通道与数据新鲜度（§5.1：用户不需要知道走的哪条通道）。
"""
import csv
import io
import time

from flask import Blueprint, Response, jsonify, request

from ..adapters.csv_file import (DEFAULT_MAPPINGS, SHIPMENT_TEMPLATES, ferry_platform,
                                 get_mapping, parse_orders)
from ..db import q, x, xr, now, get_setting, set_setting, log_event
from ..services import orders as ordersvc
from ..services import finance as finsvc

MODULE = {"key": "ferry", "label": "文件摆渡", "icon": "📁", "order": 16}

SCHEMA = """
CREATE TABLE IF NOT EXISTS ferry_files(
  id INTEGER PRIMARY KEY, shop_id INTEGER, kind TEXT, filename TEXT,
  content TEXT, status TEXT DEFAULT 'PENDING', note TEXT DEFAULT '',
  rows_ok INTEGER DEFAULT 0, uploaded_at REAL, consumed_at REAL);
CREATE INDEX IF NOT EXISTS idx_ferry_files_shop ON ferry_files(shop_id, kind, status);
CREATE TABLE IF NOT EXISTS ferry_outbox(
  id INTEGER PRIMARY KEY, shop_id INTEGER, platform_no TEXT, waybill TEXT,
  carrier TEXT DEFAULT 'ZTO', created_at REAL, exported_at REAL);
CREATE INDEX IF NOT EXISTS idx_ferry_outbox_shop ON ferry_outbox(shop_id, exported_at);
"""

bp = Blueprint("m_ferry", __name__, url_prefix="/api/ferry")

KINDS = {"orders": "订单", "cancel": "取消", "settlement": "结算账单"}
MAX_FILE_CHARS = 2_000_000  # 单文件上限（约 2MB 文本，日单万级以内绰绰有余）


def _fmt(ts):
    return time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else "-"


# ---------------- 总览：通道状态 + 数据新鲜度 ----------------
@bp.get("/overview")
def overview():
    shops = q("SELECT * FROM shops WHERE adapter='csv' ORDER BY id")
    rows = []
    for s in shops:
        last = q("SELECT MAX(consumed_at) t FROM ferry_files WHERE shop_id=? AND status='CONSUMED'",
                 (s["id"],), one=True)["t"]
        pending_out = q("SELECT COUNT(*) n FROM ferry_outbox WHERE shop_id=? AND exported_at IS NULL",
                        (s["id"],), one=True)["n"]
        files = q("SELECT kind, status, COUNT(*) n FROM ferry_files WHERE shop_id=? "
                  "GROUP BY kind, status", (s["id"],))
        orders_n = q("SELECT COUNT(*) n FROM orders WHERE shop_id=?", (s["id"],), one=True)["n"]
        age_h = round((now() - last) / 3600, 1) if last else None
        rows.append({
            "id": s["id"], "code": s["code"], "name": s["name"],
            "platform": ferry_platform(s), "enabled": s["enabled"],
            "channel": "C·文件摆渡", "last_import": _fmt(last),
            "freshness": ("从未导入" if not last else
                          f"{age_h} 小时前" if age_h >= 1 else "1 小时内"),
            "stale": bool(last and age_h > 24) or not last,
            "pending_shipments": pending_out, "orders_total": orders_n,
            "files": files,
        })
    other = q("SELECT id, code, name, adapter FROM shops WHERE adapter!='csv' ORDER BY id")
    return jsonify(rows=rows, other_shops=other, kinds=KINDS,
                   platforms=sorted(DEFAULT_MAPPINGS))


# ---------------- 上传导入：暂存 → 触发完整流水线 → 逐行结果 ----------------
@bp.post("/upload")
def upload():
    d = request.get_json(force=True) or {}
    shop_id = int(d.get("shop_id") or 0)
    kind = d.get("kind") or "orders"
    text = (d.get("csv") or "").strip()
    filename = (d.get("filename") or f"paste-{time.strftime('%H%M%S')}.csv").strip()
    if kind not in KINDS:
        return jsonify(ok=False, msg=f"kind 只能是 {'/'.join(KINDS)}"), 400
    if not text:
        return jsonify(ok=False, msg="文件内容为空"), 400
    if len(text) > MAX_FILE_CHARS:
        return jsonify(ok=False, msg=f"文件过大（>{MAX_FILE_CHARS // 1000}K 字符），请拆分后分批导入"), 400
    shop = q("SELECT * FROM shops WHERE id=?", (shop_id,), one=True)
    if not shop:
        return jsonify(ok=False, msg="店铺不存在"), 404
    if shop["adapter"] != "csv":
        return jsonify(ok=False, msg=f"店铺 {shop['code']} 当前通道是 {shop['adapter']}，"
                       "文件摆渡仅用于 csv 通道店铺（可在渠道接入中切换）"), 400

    results, parsed_pnos = [], []
    if kind == "orders":
        # 先逐行校验给出结果（照抄 products.import_csv 范式），有效订单才入摆渡区
        mapping = get_mapping(ferry_platform(shop))
        orders, errors = parse_orders(text, mapping)
        results.extend(errors)
        if not orders and errors:
            return jsonify(ok=True, staged=False, results=results, ok_n=0,
                           total=len(results), msg="没有可导入的有效订单行")
        parsed_pnos = [o["platform_no"] for o in orders]

    fid = x("INSERT INTO ferry_files(shop_id,kind,filename,content,uploaded_at) VALUES(?,?,?,?,?)",
            (shop_id, kind, filename, text, now()))

    # 导入即触发流水线：抓单入库 → 审单 → 分仓锁库存（发货/签收由调度器按时序推进）
    imported = ordersvc.pull_shop_orders(shop)
    if kind == "orders":
        ordersvc.audit_new()
        ordersvc.route_audited()
        for pno in parsed_pnos:
            o = q("SELECT id,status,exception_reason FROM orders WHERE platform_no=?", (pno,), one=True)
            if not o:
                results.append({"platform_no": pno, "ok": False, "msg": "未入库（解析后被适配器拒绝）"})
            elif o["status"] == "EXCEPTION":
                results.append({"platform_no": pno, "ok": True, "status": o["status"],
                                "msg": f"已入库→例外池：{o['exception_reason']}"})
            else:
                results.append({"platform_no": pno, "ok": True, "status": o["status"],
                                "msg": "已入库并走完审单/分仓" if imported else "此前已存在（幂等跳过）"})
    elif kind == "settlement":
        n_bills = finsvc.pull_and_reconcile()
        results.append({"ok": True, "msg": f"结算文件已入摆渡区，本次勾对生成 {n_bills} 张账单"})
    else:
        results.append({"ok": True, "msg": "取消文件已处理（仅发货前订单会被关闭）"})

    f = q("SELECT status, rows_ok, note FROM ferry_files WHERE id=?", (fid,), one=True)
    ok_n = sum(1 for r in results if r.get("ok"))
    log_event("ferry", f"文件摆渡导入[{KINDS[kind]}] {filename}：{ok_n}/{len(results)} 行有效，"
              f"新增订单 {imported} 笔（店铺 {shop['code']}）")
    return jsonify(ok=True, staged=True, file_id=fid, file_status=f["status"],
                   imported=imported, results=results, ok_n=ok_n, total=len(results))


# ---------------- 摆渡区文件列表 ----------------
@bp.get("/files")
def files_list():
    shop_id = request.args.get("shop_id")
    where, args = "1=1", []
    if shop_id:
        where, args = "f.shop_id=?", [int(shop_id)]
    rows = q(f"""SELECT f.id,f.shop_id,f.kind,f.filename,f.status,f.note,f.rows_ok,
                 f.uploaded_at,f.consumed_at,s.code shop_code FROM ferry_files f
                 LEFT JOIN shops s ON s.id=f.shop_id WHERE {where}
                 ORDER BY f.id DESC LIMIT 50""", args)
    for r in rows:
        r["uploaded"] = _fmt(r["uploaded_at"])
        r["consumed"] = _fmt(r["consumed_at"])
        r["kind_label"] = KINDS.get(r["kind"], r["kind"])
    return jsonify(rows=rows)


# ---------------- 列名映射配置 ----------------
@bp.get("/mappings")
def mappings_get():
    out = {}
    for p in DEFAULT_MAPPINGS:
        saved = get_setting(f"ferry.mapping.{p}")
        out[p] = {"mapping": get_mapping(p), "customized": bool(saved),
                  "default": DEFAULT_MAPPINGS[p]}
    return jsonify(ok=True, platforms=out)


@bp.post("/mappings/<platform>")
def mappings_save(platform):
    if not platform.replace("_", "").isalnum():
        return jsonify(ok=False, msg="平台 key 只能是字母数字下划线"), 400
    m = (request.get_json(force=True) or {}).get("mapping")
    if m is None:  # 传 null 恢复默认
        set_setting(f"ferry.mapping.{platform}", None)
        log_event("ferry", f"列名映射 {platform} 已恢复默认")
        return jsonify(ok=True, mapping=get_mapping(platform))
    if not isinstance(m, dict) or not m.get("platform_no"):
        return jsonify(ok=False, msg="mapping 必须是 {逻辑字段: [别名,...]}，且至少含 platform_no"), 400
    clean = {}
    for k, v in m.items():
        if not isinstance(v, list) or not all(isinstance(a, str) for a in v):
            return jsonify(ok=False, msg=f"字段 {k} 的别名必须是字符串数组"), 400
        clean[str(k)] = [a.strip() for a in v if a.strip()]
    set_setting(f"ferry.mapping.{platform}", clean)
    log_event("ferry", f"列名映射 {platform} 已更新（{len(clean)} 个字段）")
    return jsonify(ok=True, mapping=clean)


# ---------------- 导出：平台批量发货模板 / 库存表 / 导入模板 ----------------
def _csv_response(header, rows, fname):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows(rows)
    return Response("﻿" + buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": f"attachment; filename={fname}"})


@bp.get("/export/shipments.csv")
def export_shipments():
    """出箱队列 → 平台批量发货模板（回传平台后台完成单号回填）。"""
    shop_id = int(request.args.get("shop_id") or 0)
    shop = q("SELECT * FROM shops WHERE id=?", (shop_id,), one=True)
    if not shop:
        return jsonify(ok=False, msg="店铺不存在"), 404
    platform = request.args.get("platform") or ferry_platform(shop)
    header, fields = SHIPMENT_TEMPLATES.get(platform, SHIPMENT_TEMPLATES["generic"])
    rows_db = q("SELECT * FROM ferry_outbox WHERE shop_id=? AND exported_at IS NULL ORDER BY id",
                (shop_id,))
    if request.args.get("all") == "1":  # 重导历史
        rows_db = q("SELECT * FROM ferry_outbox WHERE shop_id=? ORDER BY id DESC LIMIT 500", (shop_id,))
    ship_date = time.strftime("%Y-%m-%d")
    rows = [[(dict(r, ship_date=ship_date)).get(f, "") for f in fields] for r in rows_db]
    x("UPDATE ferry_outbox SET exported_at=? WHERE shop_id=? AND exported_at IS NULL", (now(), shop_id))
    log_event("ferry", f"导出发货单模板[{platform}] {len(rows)} 行（店铺 {shop['code']}）")
    return _csv_response(header, rows, f"shipments_{shop['code']}_{time.strftime('%m%d_%H%M')}.csv")


@bp.get("/export/inventory.csv")
def export_inventory():
    """可售库存表（文件通道的 push_inventory 替代：导出后上传平台后台）。"""
    rows = q("""SELECT p.sku, p.name, COALESCE(SUM(s.qty - s.locked), 0) sellable
                FROM products p LEFT JOIN stocks s ON s.product_id=p.id
                GROUP BY p.id ORDER BY p.sku""")
    return _csv_response(["sku", "name", "sellable_qty"],
                         [[r["sku"], r["name"], r["sellable"]] for r in rows],
                         f"inventory_{time.strftime('%m%d_%H%M')}.csv")


@bp.get("/template/<kind>.csv")
def import_template(kind):
    """给用户下载的导入模板：表头 = 当前映射每个字段的第一别名。"""
    platform = request.args.get("platform") or "generic"
    if kind == "orders":
        m = get_mapping(platform)
        header = [v[0] for v in m.values() if v]
        sample = []
    elif kind == "cancel":
        header, sample = ["platform_no"], [["ORD-123456"]]
    elif kind == "settlement":
        header, sample = ["platform_no", "amount", "commission", "fee"], []
    else:
        return jsonify(ok=False, msg="kind 只能是 orders/cancel/settlement"), 404
    return _csv_response(header, sample, f"template_{kind}_{platform}.csv")


# ---------------- 演示数据 ----------------
def seed_demo():
    """三大平台各一家文件摆渡店铺：同一个中央库存池（一盘货防超卖）。幂等。"""
    from ..vault import enc_config
    demo = [("OZ-CSV", "Ozon 主店（文件摆渡）", "Ozon", "ozon", 0.08),
            ("AMZ-CSV", "Amazon 店（文件摆渡）", "Amazon", "amazon", 0.15),
            ("TT-CSV", "TikTok Shop（文件摆渡）", "TikTok", "tiktok", 0.06)]
    added = []
    for code, name, platform, preset, cr in demo:
        if q("SELECT 1 FROM shops WHERE code=? LIMIT 1", (code,), one=True):
            continue
        x("""INSERT INTO shops(code,name,platform,adapter,enabled,config_json)
             VALUES(?,?,?,'csv',1,?)""",
          (code, name, platform, enc_config({"ferry_platform": preset, "commission_rate": cr})))
        added.append(code)
    if added:
        log_event("ferry", f"通道C演示店铺就绪：{'/'.join(added)}（三平台共用一盘货，防超卖）")
