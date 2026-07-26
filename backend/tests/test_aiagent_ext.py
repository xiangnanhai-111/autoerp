"""AI 员工扩展场景测试：异常单 / 改价 / 调拨 / 售后 + 全场景巡检。

运行：cd backend && python -m unittest tests.test_aiagent_ext -v
"""
import json
import os
import unittest

os.environ["ERP_DB"] = "/tmp/erp_test_agent_ext.db"
os.environ["ERP_NO_SCHED"] = "1"
os.environ.setdefault("ERP_ADMIN_PASS", "admin123")
os.environ.pop("ANTHROPIC_API_KEY", None)
if os.path.exists("/tmp/erp_test_agent_ext.db"):
    os.remove("/tmp/erp_test_agent_ext.db")

from app import create_app  # noqa: E402
from app.db import q, x, now  # noqa: E402


class TestAgentExt(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(start_scheduler=False)
        cls.c = cls.app.test_client()
        cls.c.post("/api/login", json={"username": "admin", "password": "admin123"})
        # 库存抬满避免 restock 场景干扰；清在途
        for prod in q("SELECT id FROM products"):
            x("UPDATE stocks SET qty=9999, locked=0 WHERE product_id=?", (prod["id"],))
        x("UPDATE purchase_orders SET status='RECEIVED'")
        cls.pid = q("SELECT id, price, cost FROM products WHERE sku='SKU-T001'", one=True)

    def run_scenario(self, s):
        return self.c.post("/api/aiagent/run", json={"scenario": s}).get_json()

    # ---------- 异常单 ----------
    def test_01_exception_address_fix_from_history(self):
        # 买家有历史好地址 → 修地址自动放行
        x("""INSERT INTO orders(shop_id,platform_no,buyer,receiver,address,region,amount,status,
             created_at,delivered_at) VALUES(1,'EX-HIST-1','陈小明','陈小明',
             '上海市浦东新区张江路 100 号 5 栋 302','华东',100,'DELIVERED',?,?)""", (now(), now()))
        oid = x("""INSERT INTO orders(shop_id,platform_no,buyer,receiver,address,region,amount,
                   status,exception_reason,created_at) VALUES(1,'EX-FIX-1','陈小明','陈小明',
                   '详见备注','华东',100,'EXCEPTION','收货地址过短/不完整',?)""", (now(),))
        p = q("SELECT id, price FROM products WHERE sku='SKU-T001'", one=True)
        x("INSERT INTO order_items(order_id,product_id,qty,price) VALUES(?,?,1,?)", (oid, p["id"], p["price"]))
        r = self.run_scenario("exceptions")
        step = next(s for s in r["steps"] if s["order"] == "EX-FIX-1")
        self.assertEqual(step["action"], "fixed_address")
        o = q("SELECT * FROM orders WHERE id=?", (oid,), one=True)
        self.assertEqual(o["status"], "AUDITED")
        self.assertIn("张江路", o["address"], "地址必须已被历史地址修复")

    def test_02_exception_blacklist_never_auto(self):
        oid = x("""INSERT INTO orders(shop_id,platform_no,buyer,amount,status,exception_reason,
                   created_at) VALUES(1,'EX-BLK-1','黄牛党',99,'EXCEPTION',
                   '命中黑名单买家[黄牛党]',?)""", (now(),))
        r = self.run_scenario("exceptions")
        step = next(s for s in r["steps"] if s["order"] == "EX-BLK-1")
        self.assertEqual(step["action"], "need_confirm")
        self.assertEqual(q("SELECT status FROM orders WHERE id=?", (oid,), one=True)["status"],
                         "EXCEPTION", "黑名单单永不自主放行")
        t = q("SELECT * FROM agent_tasks WHERE status='PENDING' AND title LIKE '%EX-BLK-1%'", one=True)
        self.assertIsNotNone(t)
        # 人工批准（建议是 cancel）→ 订单关闭
        self.c.post(f"/api/aiagent/tasks/{t['id']}/approve", json={})
        self.assertEqual(q("SELECT status FROM orders WHERE id=?", (oid,), one=True)["status"],
                         "CANCELLED")

    def test_03_exception_trusted_buyer_release(self):
        for i in range(2):
            x("""INSERT INTO orders(shop_id,platform_no,buyer,address,amount,status,created_at)
                 VALUES(1,?,'老客户甲','北京市朝阳区建国路 88 号',500,'DELIVERED',?)""",
              (f"EX-OLD-{i}", now()))
        oid = x("""INSERT INTO orders(shop_id,platform_no,buyer,address,amount,status,
                   exception_reason,created_at) VALUES(1,'EX-BIG-1','老客户甲',
                   '北京市朝阳区建国路 88 号',3000,'EXCEPTION','订单金额 3000 超过阈值 2000',?)""",
                (now(),))
        r = self.run_scenario("exceptions")
        step = next(s for s in r["steps"] if s["order"] == "EX-BIG-1")
        self.assertEqual(step["action"], "trusted_release")
        self.assertEqual(q("SELECT status FROM orders WHERE id=?", (oid,), one=True)["status"],
                         "AUDITED")

    # ---------- 改价 ----------
    def test_10_pricing_within_rules_applied(self):
        p = self.pid
        # 49.9 → 51.9：变动 4%，毛利 (51.9-18)/51.9=65% → 规则内自动应用
        sid = x("""INSERT INTO price_suggestions(ts,product_id,current_price,suggested,competitor,
                   reason,status) VALUES(?,?,?,?,?,?,'PENDING')""",
                (now(), p["id"], 49.9, 51.9, 52.5, "竞品涨价，跟随上调", ))
        r = self.run_scenario("pricing")
        step = next(s for s in r["steps"] if s["sku"] == "SKU-T001")
        self.assertEqual(step["action"], "applied")
        self.assertEqual(q("SELECT status FROM price_suggestions WHERE id=?", (sid,), one=True)["status"],
                         "APPLIED")
        self.assertAlmostEqual(q("SELECT price FROM products WHERE id=?", (p["id"],), one=True)["price"],
                               51.9, places=2)

    def test_11_pricing_over_change_needs_confirm(self):
        p = self.pid
        # 51.9 → 30：变动 42% 超上限 10% → 转人工
        sid = x("""INSERT INTO price_suggestions(ts,product_id,current_price,suggested,competitor,
                   reason,status) VALUES(?,?,?,?,?,?,'PENDING')""",
                (now(), p["id"], 51.9, 30.0, 29.0, "竞品大降价"))
        r = self.run_scenario("pricing")
        step = next(s for s in r["steps"] if s.get("suggested") == 30.0)
        self.assertEqual(step["action"], "need_confirm")
        self.assertEqual(q("SELECT status FROM price_suggestions WHERE id=?", (sid,), one=True)["status"],
                         "PENDING", "越界改价必须等人工")
        t = q("SELECT * FROM agent_tasks WHERE action_type='apply_price' AND status='PENDING'",
              one=True)
        self.c.post(f"/api/aiagent/tasks/{t['id']}/approve", json={})
        self.assertEqual(q("SELECT status FROM price_suggestions WHERE id=?", (sid,), one=True)["status"],
                         "APPLIED", "人工批准后才应用")

    # ---------- 调拨 ----------
    def test_20_rebalance_auto_transfer(self):
        p = q("SELECT id FROM products WHERE sku='SKU-D202'", one=True)
        x("UPDATE stocks SET qty=600, locked=0 WHERE product_id=? AND warehouse_id=1", (p["id"],))
        x("UPDATE stocks SET qty=0, locked=0 WHERE product_id=? AND warehouse_id=2", (p["id"],))
        r = self.run_scenario("rebalance")
        step = next(s for s in r["steps"] if s["sku"] == "SKU-D202")
        self.assertEqual(step["action"], "transfer_created")
        tr = q("SELECT * FROM wms_transfers ORDER BY id DESC LIMIT 1", one=True)
        self.assertEqual(tr["qty"], 200)  # (600-0)/3
        x("UPDATE stocks SET qty=9999 WHERE product_id=?", (p["id"],))

    def test_21_rebalance_big_needs_confirm(self):
        p = q("SELECT id FROM products WHERE sku='SKU-B302'", one=True)
        x("UPDATE stocks SET qty=2000, locked=0 WHERE product_id=? AND warehouse_id=1", (p["id"],))
        x("UPDATE stocks SET qty=0, locked=0 WHERE product_id=? AND warehouse_id=2", (p["id"],))
        r = self.run_scenario("rebalance")
        step = next(s for s in r["steps"] if s["sku"] == "SKU-B302")
        self.assertEqual(step["action"], "need_confirm")  # 建议 666 > 上限 200
        t = q("SELECT * FROM agent_tasks WHERE action_type='create_transfer' AND status='PENDING'",
              one=True)
        d = self.c.post(f"/api/aiagent/tasks/{t['id']}/approve", json={}).get_json()
        self.assertTrue(d["ok"])
        tr = q("SELECT * FROM wms_transfers ORDER BY id DESC LIMIT 1", one=True)
        self.assertEqual(tr["qty"], 666)
        x("UPDATE stocks SET qty=9999 WHERE product_id=?", (p["id"],))

    # ---------- 售后 ----------
    def test_30_aftersale_small_approve_big_confirm(self):
        oid = x("""INSERT INTO orders(shop_id,platform_no,buyer,amount,status,created_at)
                   VALUES(1,'AS-ORD-1','买家乙',500,'DELIVERED',?)""", (now(),))
        t1 = x("""INSERT INTO aftersale_tickets(order_id,shop_id,atype,reason,status,amount,buyer,
                  created_at,updated_at) VALUES(?,1,'RETURN_REFUND','不想要了','PENDING',49,'买家乙',?,?)""",
               (oid, now(), now()))
        x("UPDATE aftersale_tickets SET rma_no=? WHERE id=?", (f"RMA-{t1:05d}", t1))
        t2 = x("""INSERT INTO aftersale_tickets(order_id,shop_id,atype,reason,status,amount,buyer,
                  created_at,updated_at) VALUES(?,1,'RETURN_REFUND','质量问题','PENDING',450,'买家乙',?,?)""",
               (oid, now(), now()))
        x("UPDATE aftersale_tickets SET rma_no=? WHERE id=?", (f"RMA-{t2:05d}", t2))
        r = self.run_scenario("aftersale")
        s1 = next(s for s in r["steps"] if s["amount"] == 49)
        s2 = next(s for s in r["steps"] if s["amount"] == 450)
        self.assertEqual(s1["action"], "approved")
        self.assertEqual(s2["action"], "need_confirm")
        self.assertEqual(q("SELECT status FROM aftersale_tickets WHERE id=?", (t1,), one=True)["status"],
                         "APPROVED")
        self.assertEqual(q("SELECT status FROM aftersale_tickets WHERE id=?", (t2,), one=True)["status"],
                         "PENDING")

    def test_31_aftersale_repeat_returner_flagged(self):
        oid = q("SELECT id FROM orders WHERE platform_no='AS-ORD-1'", one=True)["id"]
        for i in range(3):
            tid = x("""INSERT INTO aftersale_tickets(order_id,shop_id,atype,reason,status,amount,
                       buyer,created_at,updated_at)
                       VALUES(?,1,'REFUND_ONLY','历史工单','CLOSED',10,'退货狂人',?,?)""",
                    (oid, now(), now()))
            x("UPDATE aftersale_tickets SET rma_no=? WHERE id=?", (f"RMA-{tid:05d}", tid))
        tid = x("""INSERT INTO aftersale_tickets(order_id,shop_id,atype,reason,status,amount,buyer,
                   created_at,updated_at) VALUES(?,1,'REFUND_ONLY','又退','PENDING',20,'退货狂人',?,?)""",
                (oid, now(), now()))
        x("UPDATE aftersale_tickets SET rma_no=? WHERE id=?", (f"RMA-{tid:05d}", tid))
        r = self.run_scenario("aftersale")
        step = next(s for s in r["steps"] if s["buyer"] == "退货狂人")
        self.assertEqual(step["action"], "need_confirm", "高频售后买家即使小额也不自动同意")
        self.assertIn("高频", step["note"])

    # ---------- 全场景 + 指标 ----------
    def test_40_run_all_and_metrics(self):
        r = self.c.post("/api/aiagent/run", json={"scenario": "all"}).get_json()
        self.assertTrue(r["ok"])
        self.assertEqual(len(r["scenarios"]), 5)
        d = self.c.get("/api/aiagent/overview").get_json()
        self.assertIn("auto_rate", d)
        self.assertEqual(len(d["scenarios"]), 5)
        self.assertEqual(self.c.post("/api/aiagent/run",
                                     json={"scenario": "hack"}).status_code, 400)


if __name__ == "__main__":
    unittest.main()
