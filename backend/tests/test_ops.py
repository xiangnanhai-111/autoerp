"""运维中心测试：备份（在线备份/保留策略/下载）、健康自检、诊断包脱敏。

运行：cd backend && python -m unittest tests.test_ops -v
"""
import gzip
import io
import json
import os
import sqlite3
import unittest
import zipfile

os.environ["ERP_DB"] = "/tmp/erp_test_ops.db"
os.environ["ERP_NO_SCHED"] = "1"
os.environ["ERP_BACKUP_DIR"] = "/tmp/erp_test_ops_backups"
os.environ.setdefault("ERP_ADMIN_PASS", "admin123")
if os.path.exists("/tmp/erp_test_ops.db"):
    os.remove("/tmp/erp_test_ops.db")
import shutil  # noqa: E402

shutil.rmtree("/tmp/erp_test_ops_backups", ignore_errors=True)

from app import create_app  # noqa: E402
from app.db import q, x  # noqa: E402
from app.modules import ops  # noqa: E402


class TestOps(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(start_scheduler=False)
        cls.c = cls.app.test_client()
        cls.c.post("/api/login", json={"username": "admin", "password": "admin123"})

    # ---------- 备份 ----------
    def test_01_backup_roundtrip(self):
        d = self.c.post("/api/ops/backups", json={}).get_json()
        self.assertTrue(d["ok"])
        fp = os.path.join("/tmp/erp_test_ops_backups", d["filename"])
        self.assertTrue(os.path.exists(fp))
        # 备份可解压且是合法 SQLite 库，核心表在
        raw = gzip.open(fp, "rb").read()
        tmp = "/tmp/erp_test_ops_restore.db"
        with open(tmp, "wb") as f:
            f.write(raw)
        conn = sqlite3.connect(tmp)
        n = conn.execute("SELECT COUNT(*) FROM shops").fetchone()[0]
        conn.close()
        os.remove(tmp)
        self.assertGreater(n, 0, "备份必须包含业务数据（可恢复性验证）")
        # 下载：返回的是 gz 文件原字节
        r = self.c.get(f"/api/ops/backups/{d['id']}/download")
        self.assertEqual(r.status_code, 200)
        with open(fp, "rb") as f:
            self.assertEqual(r.data, f.read())

    def test_02_retention(self):
        self.c.post("/api/ops/backups/config", json={"config": {"keep_n": 2}})
        for _ in range(3):
            self.c.post("/api/ops/backups", json={})
        rows = q("SELECT * FROM ops_backups")
        self.assertLessEqual(len(rows), 2, "保留策略必须裁剪旧备份")
        files = os.listdir("/tmp/erp_test_ops_backups")
        self.assertLessEqual(len(files), 2)
        self.c.post("/api/ops/backups/config", json={"config": {"keep_n": 14}})

    def test_03_auto_backup_job(self):
        x("DELETE FROM ops_backups")
        ops._job_backup()
        self.assertEqual(q("SELECT COUNT(*) n FROM ops_backups WHERE kind='auto'", one=True)["n"], 1)
        ops._job_backup()  # 周期未到不重复备份
        self.assertEqual(q("SELECT COUNT(*) n FROM ops_backups WHERE kind='auto'", one=True)["n"], 1)

    # ---------- 健康自检 ----------
    def test_10_health(self):
        d = self.c.get("/api/ops/health").get_json()
        keys = {c["key"] for c in d["checks"]}
        for need in ("db", "disk", "scheduler", "migrations", "backup", "exceptions"):
            self.assertIn(need, keys)
        self.assertTrue(any(k.startswith("shop_") for k in keys), "每个启用店铺都要有通道新鲜度检查")
        db_check = next(c for c in d["checks"] if c["key"] == "db")
        self.assertEqual(db_check["status"], "ok")

    # ---------- 诊断包 ----------
    def test_20_diagnostics_redacted(self):
        # 埋一个含密钥的设置，验证脱敏
        from app.db import set_setting
        set_setting("test.webhook", {"url": "https://x.com", "api_key": "SUPER-SECRET-123"})
        r = self.c.get("/api/ops/diagnostics.zip")
        self.assertEqual(r.status_code, 200)
        z = zipfile.ZipFile(io.BytesIO(r.data))
        names = set(z.namelist())
        for need in ("health.json", "events.json", "table_stats.json",
                     "settings_redacted.json", "env.json"):
            self.assertIn(need, names)
        blob = b"".join(z.read(n) for n in names).decode("utf-8", "ignore")
        self.assertNotIn("SUPER-SECRET-123", blob, "诊断包绝不允许出现明文密钥")
        self.assertNotIn("admin123", blob)
        settings = json.loads(z.read("settings_redacted.json"))
        self.assertEqual(settings["test.webhook"]["api_key"], "***")
        self.assertNotIn("ingest.token", settings, "令牌类设置整个键都不入包")

    def test_30_viewer_permissions(self):
        v = self.app.test_client()
        v.post("/api/login", json={"username": "view1", "password": "view123456"})
        self.assertEqual(v.get("/api/ops/health").status_code, 200)
        self.assertEqual(v.post("/api/ops/backups", json={}).status_code, 403)


if __name__ == "__main__":
    unittest.main()
