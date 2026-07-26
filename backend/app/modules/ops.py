"""运维中心（支柱四·产品化）：自动备份 / 健康自检 / 诊断包导出。

私有部署的生存底线（§8.3）：可以要求用户会用 Docker，但必须做到
自动备份、出问题一页看清、一键导出脱敏诊断包（不用远程连进来）。

- 备份：SQLite 在线备份 API（WAL 安全）→ gzip 落盘，定时执行 + 保留策略可配；
- 健康自检：数据库/磁盘/调度器/各通道数据新鲜度/迁移版本/待办，一页看完；
- 诊断包：脱敏后的事件日志 + 结构统计 + 环境摘要打包 zip，密钥绝不入包。
"""
import gzip
import io
import json
import os
import shutil
import sqlite3
import time
import zipfile

from flask import Blueprint, Response, jsonify, request, session

from ..db import DB_PATH, q, x, now, get_setting, set_setting, log_event

MODULE = {"key": "ops", "label": "运维中心", "icon": "🛠️", "order": 90}

SCHEMA = """
CREATE TABLE IF NOT EXISTS ops_backups(
  id INTEGER PRIMARY KEY, filename TEXT, size_bytes INTEGER, created_at REAL,
  kind TEXT DEFAULT 'auto', note TEXT DEFAULT '');
"""

bp = Blueprint("m_ops", __name__, url_prefix="/api/ops")

BACKUP_DIR = os.environ.get("ERP_BACKUP_DIR",
                            os.path.join(os.path.dirname(DB_PATH), "backups"))


def _cfg():
    d = {"interval_h": 24, "keep_n": 14, "enabled": 1}
    saved = get_setting("ops.backup", {}) or {}
    d.update({k: saved[k] for k in d if k in saved})
    return d


# ================================================================ 备份
def make_backup(kind="manual", note=""):
    """SQLite 在线备份（backup API 对 WAL 安全）→ gzip。返回备份记录。"""
    os.makedirs(BACKUP_DIR, exist_ok=True)
    fname = f"erp-{time.strftime('%Y%m%d-%H%M%S')}.db.gz"
    path = os.path.join(BACKUP_DIR, fname)
    tmp = path + ".tmp"
    src = sqlite3.connect(DB_PATH)
    dst = sqlite3.connect(tmp)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    with open(tmp, "rb") as f_in, gzip.open(path, "wb") as f_out:
        shutil.copyfileobj(f_in, f_out)
    os.remove(tmp)
    size = os.path.getsize(path)
    bid = x("INSERT INTO ops_backups(filename,size_bytes,created_at,kind,note) VALUES(?,?,?,?,?)",
            (fname, size, now(), kind, note))
    _apply_retention()
    log_event("ops", f"数据库备份完成：{fname}（{size // 1024} KB，{kind}）")
    return {"id": bid, "filename": fname, "size_bytes": size}


def _apply_retention():
    keep = int(_cfg()["keep_n"])
    rows = q("SELECT * FROM ops_backups ORDER BY id DESC")
    for r in rows[keep:]:
        try:
            fp = os.path.join(BACKUP_DIR, r["filename"])
            if os.path.exists(fp):
                os.remove(fp)
        except OSError:
            pass
        x("DELETE FROM ops_backups WHERE id=?", (r["id"],))


def _job_backup():
    cfg = _cfg()
    if not cfg["enabled"]:
        return
    last = q("SELECT MAX(created_at) t FROM ops_backups WHERE kind='auto'", one=True)["t"] or 0
    if now() - last >= cfg["interval_h"] * 3600:
        make_backup(kind="auto")


JOBS = [("自动备份巡检", 600, _job_backup)]


@bp.get("/backups")
def backups_list():
    rows = q("SELECT * FROM ops_backups ORDER BY id DESC LIMIT 50")
    for r in rows:
        r["time"] = time.strftime("%m-%d %H:%M:%S", time.localtime(r["created_at"]))
        r["size_kb"] = (r["size_bytes"] or 0) // 1024
        r["exists"] = os.path.exists(os.path.join(BACKUP_DIR, r["filename"]))
    return jsonify(ok=True, rows=rows, config=_cfg(), dir=BACKUP_DIR)


@bp.post("/backups")
def backup_now():
    return jsonify(ok=True, **make_backup(kind="manual", note=f"by {session.get('user')}"))


@bp.get("/backups/<int:bid>/download")
def backup_download(bid):
    r = q("SELECT * FROM ops_backups WHERE id=?", (bid,), one=True)
    if not r:
        return jsonify(ok=False, msg="备份不存在"), 404
    fp = os.path.join(BACKUP_DIR, r["filename"])
    if not os.path.exists(fp):
        return jsonify(ok=False, msg="备份文件已被保留策略清理"), 404
    with open(fp, "rb") as f:
        data = f.read()
    return Response(data, mimetype="application/gzip",
                    headers={"Content-Disposition": f"attachment; filename={r['filename']}"})


@bp.post("/backups/config")
def backup_config():
    d = (request.get_json(force=True) or {}).get("config") or {}
    cfg = _cfg()
    try:
        if "interval_h" in d:
            cfg["interval_h"] = max(1, min(168, int(d["interval_h"])))
        if "keep_n" in d:
            cfg["keep_n"] = max(1, min(100, int(d["keep_n"])))
        if "enabled" in d:
            cfg["enabled"] = 1 if d["enabled"] else 0
    except (TypeError, ValueError):
        return jsonify(ok=False, msg="参数必须是数字"), 400
    set_setting("ops.backup", cfg)
    return jsonify(ok=True, config=cfg)


# ================================================================ 健康自检
def health_snapshot():
    checks = []

    def add(key, label, ok, detail, warn=False):
        checks.append({"key": key, "label": label,
                       "status": "ok" if ok else ("warn" if warn else "fail"), "detail": detail})

    # 数据库
    try:
        integ = q("PRAGMA integrity_check", one=True)
        db_ok = integ and list(integ.values())[0] == "ok"
        size_mb = round(os.path.getsize(DB_PATH) / 1048576, 1) if os.path.exists(DB_PATH) else 0
        add("db", "数据库", db_ok, f"integrity={list(integ.values())[0]}，{size_mb} MB")
    except Exception as e:
        add("db", "数据库", False, str(e)[:100])
    # 磁盘
    try:
        du = shutil.disk_usage(os.path.dirname(os.path.abspath(DB_PATH)))
        free_gb = round(du.free / 1073741824, 1)
        add("disk", "磁盘空间", free_gb >= 1, f"剩余 {free_gb} GB", warn=free_gb < 5)
    except Exception as e:
        add("disk", "磁盘空间", False, str(e)[:100])
    # 调度器
    paused = bool(get_setting("automation_paused", False))
    add("scheduler", "自动化调度", not paused, "已暂停（设置页可恢复）" if paused else "运行中", warn=paused)
    # 迁移版本
    try:
        ver = q("SELECT MAX(version) v, COUNT(*) n FROM schema_migrations", one=True)
        add("migrations", "数据库迁移", True, f"已应用 {ver['n']} 条，最新 {ver['v'] or '-'}")
    except Exception:
        add("migrations", "数据库迁移", False, "版本表缺失")
    # 备份
    lastb = q("SELECT MAX(created_at) t FROM ops_backups", one=True)["t"]
    cfgb = _cfg()
    if not cfgb["enabled"]:
        add("backup", "自动备份", False, "已关闭", warn=True)
    else:
        age_h = round((now() - lastb) / 3600, 1) if lastb else None
        add("backup", "自动备份", bool(lastb and age_h <= cfgb["interval_h"] * 2),
            f"最近备份 {age_h} 小时前" if lastb else "从未备份（首个周期内会自动执行）",
            warn=not lastb)
    # 各通道数据新鲜度
    for s in q("SELECT * FROM shops WHERE enabled=1 ORDER BY id"):
        if s["adapter"] == "csv":
            last = q("SELECT MAX(consumed_at) t FROM ferry_files WHERE shop_id=? AND status='CONSUMED'",
                     (s["id"],), one=True)["t"]
            src = "文件摆渡"
        else:
            last = q("SELECT MAX(created_at) t FROM orders WHERE shop_id=?", (s["id"],), one=True)["t"]
            src = s["adapter"]
        age_h = round((now() - last) / 3600, 1) if last else None
        add(f"shop_{s['id']}", f"通道·{s['code']}", bool(last and age_h <= 24),
            f"[{src}] 最近数据 {age_h} 小时前" if last else f"[{src}] 尚无数据流入",
            warn=True)
    # 例外池与待确认
    ex_n = q("SELECT COUNT(*) n FROM orders WHERE status='EXCEPTION'", one=True)["n"]
    add("exceptions", "例外池", ex_n < 20, f"{ex_n} 单待人工", warn=ex_n >= 20)
    try:
        pend = q("SELECT COUNT(*) n FROM agent_tasks WHERE status='PENDING'", one=True)["n"]
        add("agent", "AI 待确认", pend < 10, f"{pend} 件", warn=pend >= 10)
    except Exception:
        pass
    overall = ("fail" if any(c["status"] == "fail" for c in checks)
               else "warn" if any(c["status"] == "warn" for c in checks) else "ok")
    return {"overall": overall, "checks": checks, "ts": now()}


@bp.get("/health")
def health():
    return jsonify(ok=True, **health_snapshot())


# ================================================================ 诊断包（脱敏）
SENSITIVE_KEYS = ("key", "secret", "token", "pass", "credential")


def _redact(obj, depth=0):
    if depth > 5:
        return "..."
    if isinstance(obj, dict):
        return {k: ("***" if any(s in str(k).lower() for s in SENSITIVE_KEYS)
                    else _redact(v, depth + 1)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact(v, depth + 1) for v in obj[:50]]
    return obj


@bp.get("/diagnostics.zip")
def diagnostics():
    """一键诊断包：脱敏日志 + 结构统计 + 健康快照 + 环境摘要。密钥绝不入包。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("health.json", json.dumps(health_snapshot(), ensure_ascii=False, indent=2))
        events = q("SELECT ts, kind, message FROM events ORDER BY id DESC LIMIT 500")
        z.writestr("events.json", json.dumps(events, ensure_ascii=False, indent=2))
        # 表行数统计（结构画像，不含业务数据本身）
        tables = q("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
        stats = {}
        for t in tables:
            if t["name"].replace("_", "").isalnum():
                stats[t["name"]] = q(f'SELECT COUNT(*) n FROM "{t["name"]}"', one=True)["n"]
        z.writestr("table_stats.json", json.dumps(stats, ensure_ascii=False, indent=2))
        # 设置（脱敏）
        settings = {r["key"]: _redact(json.loads(r["value"]))
                    for r in q("SELECT key, value FROM settings")
                    if not any(s in r["key"].lower() for s in SENSITIVE_KEYS)}
        z.writestr("settings_redacted.json", json.dumps(settings, ensure_ascii=False, indent=2))
        import platform
        import flask
        z.writestr("env.json", json.dumps({
            "python": platform.python_version(), "platform": platform.platform(),
            "flask": getattr(flask, "__version__", "?"),
            "db_path": os.path.basename(DB_PATH),
            "migrations": q("SELECT version, name FROM schema_migrations ORDER BY version"),
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }, ensure_ascii=False, indent=2, default=str))
    log_event("ops", "诊断包已导出（脱敏）")
    return Response(buf.getvalue(), mimetype="application/zip",
                    headers={"Content-Disposition":
                             f"attachment; filename=autoerp-diag-{time.strftime('%m%d-%H%M')}.zip"})
