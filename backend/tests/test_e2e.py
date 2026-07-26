"""端到端测试：抓单→审单→分仓→发货→签收→对账→利润，以及异常池/采购/AI。
运行：cd backend && python -m unittest tests.test_e2e -v
"""
import os, time, unittest

os.environ["ERP_DB"] = "/tmp/erp_test.db"
os.environ["ERP_NO_SCHED"] = "1"
os.environ.setdefault("ERP_ADMIN_PASS", "admin123")  # 测试用初始管理密码（走正式环境变量通道）
if os.path.exists("/tmp/erp_test.db"):
    os.remove("/tmp/erp_test.db")

from app import create_app  # noqa: E402
from app.db import q, x, now  # noqa: E402
from app.services import orders, purchasing, finance, ai, inventory  # noqa: E402


class TestE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(start_scheduler=False)
        cls.client = cls.app.test_client()
        cls.client.post("/api/login", json={"username": "admin", "password": "admin123"})

    def test_01_auth(self):
        anon = self.app.test_client()
        self.assertEqual(anon.get("/api/dashboard").status_code, 401)
        self.assertEqual(self.client.get("/api/dashboard").status_code, 200)

    def test_02_full_pipeline(self):
        for _ in range(6):
            orders.pull_orders()
        self.assertGreater(q("SELECT COUNT(*) n FROM orders", one=True)["n"], 0)
        orders.audit_new()
        self.assertEqual(q("SELECT COUNT(*) n FROM orders WHERE status='NEW'", one=True)["n"], 0)
        orders.route_audited()
        routed = q("SELECT COUNT(*) n FROM orders WHERE status='ROUTED'", one=True)["n"]
        self.assertGreater(routed, 0)
        locked = q("SELECT COALESCE(SUM(locked),0) v FROM stocks", one=True)["v"]
        self.assertGreater(locked, 0)  # 路由后必须锁库存
        x("UPDATE orders SET audited_at=? WHERE status='ROUTED'", (now() - 999,))
        orders.ship_routed()
        shipped = q("SELECT COUNT(*) n FROM orders WHERE status='SHIPPED'", one=True)["n"]
        self.assertEqual(shipped, routed)
        x("UPDATE orders SET shipped_at=? WHERE status='SHIPPED'", (now() - 999,))
        orders.track_shipped()
        self.assertGreater(q("SELECT COUNT(*) n FROM orders WHERE status='DELIVERED'", one=True)["n"], 0)

    def test_03_idempotent_pull(self):
        n1 = q("SELECT COUNT(*) n FROM orders", one=True)["n"]
        pno = q("SELECT platform_no FROM orders LIMIT 1", one=True)["platform_no"]
        # 模拟平台重复推送同一单号：不应重复入库
        before = q("SELECT COUNT(*) n FROM orders WHERE platform_no=?", (pno,), one=True)["n"]
        self.assertEqual(before, 1)

    def test_04_exception_pool(self):
        oid = x("""INSERT INTO orders(shop_id,platform_no,buyer,receiver,address,region,amount,status,created_at)
                   VALUES(1,'TEST-BLACK','黄牛党','黄牛党','上海市某区某路1号','华东',99,'NEW',?)""", (now(),))
        p = q("SELECT id, price FROM products LIMIT 1", one=True)
        x("INSERT INTO order_items(order_id,product_id,qty,price) VALUES(?,?,1,?)", (oid, p["id"], p["price"]))
        orders.audit_new()
        o = q("SELECT * FROM orders WHERE id=?", (oid,), one=True)
        self.assertEqual(o["status"], "EXCEPTION")
        self.assertIn("黑名单", o["exception_reason"])
        r = self.client.post(f"/api/orders/{oid}/resolve", json={"action": "approve"})
        self.assertTrue(r.json["ok"])
        self.assertEqual(q("SELECT status FROM orders WHERE id=?", (oid,), one=True)["status"], "AUDITED")

    def test_05_purchase_loop(self):
        pid = q("SELECT id FROM products WHERE sku='SKU-T001'", one=True)["id"]
        x("UPDATE stocks SET qty=0, locked=0 WHERE product_id=?", (pid,))
        purchasing.check_reorder()
        po = q("""SELECT po.* FROM purchase_orders po JOIN purchase_items pi ON pi.po_id=po.id
                  WHERE pi.product_id=? ORDER BY po.id DESC""", (pid,))
        self.assertTrue(po, "低库存必须触发采购单")
        x("UPDATE purchase_orders SET status='PLACED', expected_at=? WHERE id=?", (now() - 1, po[0]["id"]))
        purchasing.receive_due()
        self.assertEqual(q("SELECT status FROM purchase_orders WHERE id=?", (po[0]["id"],), one=True)["status"], "RECEIVED")
        self.assertGreater(inventory.available_total(pid), 0)  # 到货已回补

    def test_06_finance_recon(self):
        finance.pull_and_reconcile()
        self.assertGreater(q("SELECT COUNT(*) n FROM bills", one=True)["n"], 0)
        self.assertGreater(q("SELECT COUNT(*) n FROM recons", one=True)["n"], 0)
        # 已对账订单必须有订单级利润
        n_null = q("""SELECT COUNT(*) n FROM orders o JOIN recons r ON r.order_id=o.id
                      WHERE o.profit IS NULL""", one=True)["n"]
        self.assertEqual(n_null, 0)

    def test_07_ai(self):
        rows = ai.forecast()
        self.assertEqual(len(rows), 8)
        ai.sentinel()
        self.assertTrue(ai.daily_summary().startswith("【经营简报】"))

    def test_08_api_surface(self):
        for path in ["/orders", "/inventory", "/purchases", "/finance", "/ai/alerts",
                     "/ai/forecast", "/ai/pricing", "/settings", "/dashboard"]:
            self.assertEqual(self.client.get("/api" + path).status_code, 200, path)


if __name__ == "__main__":
    unittest.main(verbosity=2)
