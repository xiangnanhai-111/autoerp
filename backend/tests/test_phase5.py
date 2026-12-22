"""第五阶段：支持工单 + 续费到期只读 + 接入联调向导 + 多租户预留列测试。
运行：cd backend && python -m unittest tests.test_phase5 -v
"""
import os, unittest

os.environ["ERP_DB"] = "/tmp/erp_test_phase5.db"
os.environ["ERP_NO_SCHED"] = "1"
os.environ.setdefault("ERP_ADMIN_PASS", "admin123")
for suffix in ("", "-wal", "-shm"):
    if os.path.exists("/tmp/erp_test_phase5.db" + suffix):
        os.remove("/tmp/erp_test_phase5.db" + suffix)

from app import create_app  # noqa: E402
from app.db import q, x, now, current_workspace_id  # noqa: E402


class TestPhase5(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(start_scheduler=False)
        cls.c = cls.app.test_client()
        cls.c.post("/api/login", json={"username": "admin", "password": "admin123"})

    def test_01_ticket_full_flow(self):
        r = self.c.post("/api/support/tickets", json={
            "title": "订单同步延迟", "category": "平台接入", "priority": "high",
            "detail": "Ozon 新单没进来"}).get_json()
        self.assertTrue(r["ok"], r)
        tid = r["id"]
        # 自动进统一待办（运营角色）
        todo = q("SELECT * FROM wf_todos WHERE source='support_ticket' AND source_id=?",
                 (tid,), one=True)
        self.assertIsNotNone(todo)
        self.assertEqual(todo["role"], "ops")
        self.assertTrue(self.c.post(f"/api/support/tickets/{tid}/assign",
                                    json={"assignee": "ops1"}).get_json()["ok"])
        self.assertTrue(self.c.post(f"/api/support/tickets/{tid}/reply",
                                    json={"note": "已在排查同步任务"}).get_json()["ok"])
        self.assertTrue(self.c.post(f"/api/support/tickets/{tid}/resolve",
                                    json={"note": "同步恢复"}).get_json()["ok"])
        self.assertTrue(self.c.post(f"/api/support/tickets/{tid}/close",
                                    json={"satisfaction": 5}).get_json()["ok"])
        d = self.c.get(f"/api/support/tickets/{tid}").get_json()
        self.assertEqual(d["row"]["status"], "CLOSED")
        self.assertEqual(d["row"]["satisfaction"], 5)
        actions = [h["action"] for h in d["history"]]
        self.assertEqual(actions, ["提交", "分派", "回复", "已解决", "关闭"])
        # 待办随解决关闭
        self.assertEqual(q("SELECT status FROM wf_todos WHERE id=?",
                           (todo["id"],), one=True)["status"], "DONE")

    def test_02_ticket_overdue_remind_idempotent(self):
        r = self.c.post("/api/support/tickets", json={
            "title": "超时工单", "priority": "urgent"}).get_json()
        x("UPDATE support_tickets SET sla_due_at=? WHERE id=?", (now() - 3600, r["id"]))
        self.assertEqual(self.c.post("/api/support/remind_overdue").get_json()["reminded"], 1)
        # 同一天内重复提醒被节流
        self.assertEqual(self.c.post("/api/support/remind_overdue").get_json()["reminded"], 0)
        ov = self.c.get("/api/support/overview").get_json()
        self.assertGreaterEqual(ov["overdue"], 1)

    def test_03_pilot_unconfigured_and_checklist(self):
        d = self.c.get("/api/pilot/overview").get_json()
        plats = {r["platform"]: r for r in d["rows"]}
        self.assertEqual(set(plats), {"ozon", "shopee", "tiktok", "amazon", "ali1688"})
        for r in d["rows"]:
            if r["state"] == "unconfigured":
                self.assertIn("模拟", r["state_label"])
        # 未配置连接测试不外呼，明确返回 unconfigured
        r = self.c.post("/api/pilot/test", json={"platform": "ozon"}).get_json()
        self.assertIn(r["result"], ("unconfigured", "ok", "fail"))
        if plats["ozon"]["state"] == "unconfigured":
            self.assertEqual(r["result"], "unconfigured")
        # 验收清单区分模拟/真实
        self.c.post("/api/pilot/checks", json={
            "platform": "ozon", "item": "publish", "mode": "mock",
            "status": "pass", "note": "模拟发布通过"})
        d2 = self.c.get("/api/pilot/overview").get_json()
        ozon = next(r for r in d2["rows"] if r["platform"] == "ozon")
        self.assertEqual(ozon["mock_passed"], 1)
        self.assertEqual(ozon["real_passed"], 0)

    def test_04_pilot_credentials_encrypted_masked(self):
        sid = self.c.post("/api/pilot/shops", json={
            "platform": "ozon", "name": "Ozon试点店"}).get_json()["shop_id"]
        r = self.c.post(f"/api/pilot/shops/{sid}/credentials", json={
            "credentials": {"client_id": "123456", "api_key": "secret-key-abcdef"}}).get_json()
        self.assertTrue(r["ok"], r)
        self.assertTrue(r["status"]["configured"])
        # 页面只见脱敏值，库里是密文
        self.assertNotIn("secret-key-abcdef", str(r))
        raw = q("SELECT config_json FROM shops WHERE id=?", (sid,), one=True)["config_json"]
        self.assertTrue(raw.startswith("enc:v1:"))
        self.assertNotIn("secret-key-abcdef", raw)

    def test_05_renewal_remind_expire_readonly_restore(self):
        # 到期前 3 天：提醒生成待办（幂等）
        sub = q("SELECT * FROM saas_subscription ORDER BY id DESC LIMIT 1", one=True)
        x("UPDATE saas_subscription SET end_at=?, status='ACTIVE' WHERE id=?",
          (now() + 3 * 86400, sub["id"]))
        r = self.c.post("/api/saas/renewal_check").get_json()
        self.assertEqual(r["reminded"], 1)
        self.assertEqual(self.c.post("/api/saas/renewal_check").get_json()["reminded"], 0)
        # 续费账单生成
        bill = self.c.post("/api/saas/renew", json={"months": 1}).get_json()
        self.assertTrue(bill["ok"], bill)
        # 到期：只读拦截非管理员写操作，管理员豁免，导出可用
        x("UPDATE saas_subscription SET end_at=? WHERE id=?", (now() - 3600, sub["id"]))
        self.c.post("/api/saas/renewal_check")
        ov = self.c.get("/api/saas/overview").get_json()
        self.assertTrue(ov["expired"] and ov["readonly"])
        self.assertEqual(self.c.get("/api/saas/export.csv").status_code, 200)
        # 非管理员会话写操作被拦（直接测钩子逻辑）
        from app.modules.saas import _readonly_guard
        class Req:
            method, path = "POST", "/api/products"
        class TicketReq:
            method, path = "POST", "/api/support/tickets"
        with self.app.app_context():
            resp = _readonly_guard(Req(), {"user": "ops1", "role": "ops"})
            self.assertIsNotNone(resp)
            self.assertEqual(resp[1], 403)
            self.assertIsNone(_readonly_guard(Req(), {"user": "admin", "role": "admin"}))
            self.assertIsNone(_readonly_guard(TicketReq(), {"user": "ops1", "role": "ops"}))
        # 登记支付续费 → 恢复
        self.assertTrue(self.c.post(f"/api/saas/bills/{bill['bill_id']}/pay",
                                    json={"months": 1}).get_json()["ok"])
        ov2 = self.c.get("/api/saas/overview").get_json()
        self.assertFalse(ov2["expired"])
        self.assertGreater(ov2["days_left"], 20)

    def test_06_admin_extend_and_workspace_id(self):
        r = self.c.post("/api/saas/extend", json={"days": 30}).get_json()
        self.assertTrue(r["ok"], r)
        self.assertEqual(current_workspace_id(), 1)
        for tbl in ("shops", "products", "orders", "suppliers"):
            cols = {row["name"] for row in q(f"PRAGMA table_info({tbl})")}
            self.assertIn("workspace_id", cols, tbl)
        # 存量/新数据默认归工作空间 1
        self.assertEqual(q("SELECT COUNT(*) n FROM shops WHERE workspace_id IS NULL",
                           one=True)["n"], 0)


if __name__ == "__main__":
    unittest.main()
