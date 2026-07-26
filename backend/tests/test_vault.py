"""阶段 0 验收测试：密钥加密存储（P1-2）+ 迁移机制（P1-3）。

vault：加解密回环、明文兼容、防篡改、UI 掩码；
migrations：存量库（无 must_change_pw 列、明文 config_json）跑迁移后结构与密文到位。

运行：cd backend && python -m unittest tests.test_vault -v
"""
import json
import os
import sqlite3
import unittest

os.environ["ERP_DB"] = "/tmp/erp_test_vault.db"
os.environ["ERP_NO_SCHED"] = "1"
if os.path.exists("/tmp/erp_test_vault.db"):
    os.remove("/tmp/erp_test_vault.db")

from app.vault import enc_config, dec_config, is_encrypted, mask_config  # noqa: E402


class TestVault(unittest.TestCase):
    def test_roundtrip(self):
        cfg = {"client_id": "12345", "api_key": "sk-abcdef-秘密", "warehouse_id": 777}
        s = enc_config(cfg)
        self.assertTrue(is_encrypted(s))
        self.assertNotIn("sk-abcdef", s, "密文中不得出现明文密钥")
        self.assertEqual(dec_config(s), cfg)

    def test_accepts_legacy_plaintext(self):
        self.assertEqual(dec_config('{"a": 1}'), {"a": 1})
        self.assertEqual(dec_config(""), {})
        self.assertEqual(dec_config(None), {})

    def test_tamper_detected(self):
        s = enc_config({"api_key": "topsecret"})
        head, ct, tag = s.rsplit(":", 2)
        flipped = format(int(ct[0], 16) ^ 1, "x") + ct[1:]
        with self.assertRaises(ValueError):
            dec_config(head + ":" + flipped + ":" + tag)

    def test_nonce_uniqueness(self):
        self.assertNotEqual(enc_config({"k": "v"}), enc_config({"k": "v"}))

    def test_mask(self):
        m = mask_config({"api_key": "sk-1234567890", "warehouse_id": 7, "pin": "123"})
        self.assertEqual(m["api_key"], "sk***90")
        self.assertEqual(m["warehouse_id"], 7)
        self.assertNotIn("1234567890", m["api_key"])


class TestMigrations(unittest.TestCase):
    def test_legacy_db_migrated(self):
        """构造旧结构库（rbac_users 无 must_change_pw、shops 存明文密钥）→ 跑迁移。"""
        path = os.environ["ERP_DB"]
        conn = sqlite3.connect(path)
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS rbac_users(
              id INTEGER PRIMARY KEY, username TEXT UNIQUE, pass_hash TEXT, salt TEXT,
              name TEXT, role TEXT DEFAULT 'viewer', enabled INTEGER DEFAULT 1,
              created_at REAL, last_login_at REAL);
            CREATE TABLE IF NOT EXISTS shops(
              id INTEGER PRIMARY KEY, code TEXT UNIQUE, name TEXT, platform TEXT,
              adapter TEXT, enabled INTEGER DEFAULT 1, config_json TEXT DEFAULT '{}');
            INSERT INTO shops(code,name,platform,adapter,config_json)
              VALUES('S1','旧店','Ozon','ozon','{"api_key":"plain-secret"}');
        """)
        conn.commit()
        conn.close()

        from app.migrations import run_migrations
        ran = run_migrations(stamp_only=False)
        self.assertIn("0001", ran)
        self.assertIn("0002", ran)

        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(rbac_users)")]
        self.assertIn("must_change_pw", cols)
        cj = conn.execute("SELECT config_json FROM shops WHERE code='S1'").fetchone()["config_json"]
        self.assertTrue(is_encrypted(cj))
        self.assertEqual(dec_config(cj), {"api_key": "plain-secret"})
        # 幂等：再跑一遍不重复执行
        self.assertEqual(run_migrations(stamp_only=False), [])
        conn.close()


if __name__ == "__main__":
    unittest.main()
