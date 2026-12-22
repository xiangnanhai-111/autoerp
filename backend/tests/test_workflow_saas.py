"""待办审批/单据链路/三单匹配 + SaaS 套餐骨架测试（商业化第一、二阶段）。
运行：cd backend && python -m unittest tests.test_workflow_saas -v
"""
import os, unittest

os.environ["ERP_DB"] = "/tmp/erp_test_workflow.db"
os.environ["ERP_NO_SCHED"] = "1"
os.environ.setdefault("ERP_ADMIN_PASS", "admin123")
if os.path.exists("/tmp/erp_test_workflow.db"):
    os.remove("/tmp/erp_test_workflow.db")

from app import create_app  # noqa: E402
from app.db import q, x, now  # noqa: E402


class TestWorkflowSaas(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(start_scheduler=False)
        cls.c = cls.app.test_client()
        cls.c.post("/api/login", json={"username": "admin", "password": "admin123"})

    def test_01_todo_assign_history_delegate(self):
        r = self.c.post("/api/workflow/todos", json={"title": "核对采购", "assignee": "ops1"}).get_json()
        self.assertTrue(r["ok"])
        tid = r["id"]
        self.c.post(f"/api/workflow/todos/{tid}/assign", json={"assignee": "fin1"})
        hist = self.c.get(f"/api/workflow/todos/{tid}/history").get_json()["rows"]
        self.assertGreaterEqual(len(hist), 2)  # 创建 + 转派
        r = self.c.post("/api/workflow/delegates", json={"delegate": "ops1", "days": 3}).get_json()
        self.assertTrue(r["ok"])
        r = self.c.post(f"/api/workflow/todos/{tid}/done", json={}).get_json()
        self.assertTrue(r["ok"])

    def test_02_plan_approval_receive_match_payable_trace(self):
        # 造一个低库存商品 + 近30天销量，触发采购计划
        pid = x("INSERT INTO products(sku,name,category,cost,price,safety_stock) VALUES('WF-1','测试品','x',100,200,50)")
        oid = x("INSERT INTO orders(shop_id,platform_no,amount,status,created_at) VALUES(1,'WF-ORD-1',2000,'DELIVERED',?)",
                (now() - 86400,))
        x("INSERT INTO order_items(order_id,product_id,qty,price) VALUES(?,?,10,200)", (oid, pid))
        r = self.c.post("/api/workflow/plans/suggest", json={}).get_json()
        self.assertTrue(r["id"], r)
        plan_id = r["id"]
        r = self.c.post(f"/api/workflow/plans/{plan_id}/confirm", json={}).get_json()
        self.assertTrue(r["ok"], r)
        po_id, aid = r["po_id"], r["approval_id"]
        po = q("SELECT * FROM purchase_orders WHERE id=?", (po_id,), one=True)
        self.assertEqual(po["status"], "SUGGESTED")  # 审批前不下单
        # 金额 50*100=5000 <=10000 单级审批；admin 可处理
        r = self.c.post(f"/api/workflow/approvals/{aid}/decide", json={"action": "approve"}).get_json()
        self.assertEqual(r["status"], "APPROVED")
        self.assertEqual(q("SELECT status FROM purchase_orders WHERE id=?", (po_id,), one=True)["status"], "PLACED")
        # 分批收货：先收 20，再超收应拦截
        r = self.c.post(f"/api/workflow/pos/{po_id}/receive",
                        json={"items": [{"product_id": pid, "qty": 20}]}).get_json()
        self.assertEqual(r["status"], "PARTIAL")
        r = self.c.post(f"/api/workflow/pos/{po_id}/receive",
                        json={"items": [{"product_id": pid, "qty": 999}]})
        self.assertEqual(r.status_code, 400)
        # 账单数量超过已收货 → 三单匹配异常进待办
        r = self.c.post(f"/api/workflow/pos/{po_id}/supplier_bill",
                        json={"items": [{"product_id": pid, "qty": 50, "price": 100}]}).get_json()
        self.assertEqual(r["match"]["status"], "EXCEPTION")
        todo = q("SELECT * FROM wf_todos WHERE source='match' AND status='OPEN'", one=True)
        self.assertIsNotNone(todo)
        self.assertEqual(todo["role"], "finance")
        # 收齐剩余 30 后，财务接受差异 → 生成应付
        self.c.post(f"/api/workflow/pos/{po_id}/receive", json={"items": [{"product_id": pid, "qty": 30}]})
        self.assertEqual(q("SELECT status FROM purchase_orders WHERE id=?", (po_id,), one=True)["status"], "RECEIVED")
        mid = r["match"]["id"]
        r = self.c.post(f"/api/workflow/matches/{mid}/resolve", json={"action": "accept"}).get_json()
        self.assertTrue(r["payable_id"])
        # 追踪全链路
        tr = self.c.get(f"/api/workflow/trace/po/{po_id}").get_json()
        self.assertIsNotNone(tr["plan"])
        self.assertEqual(len(tr["receipts"]), 2)
        self.assertEqual(len(tr["bills"]), 1)
        self.assertEqual(len(tr["payables"]), 1)
        self.assertTrue(tr["approvals"][0]["history"])
        # 应付登记付款
        r = self.c.post(f"/api/workflow/payables/{r['payable_id']}/pay", json={}).get_json()
        self.assertTrue(r["ok"])

    def test_03_match_ok_direct_payable(self):
        sup = q("SELECT id FROM suppliers ORDER BY id LIMIT 1", one=True)["id"]
        prod = q("SELECT id, cost FROM products WHERE sku='WF-1'", one=True)
        po = x("INSERT INTO purchase_orders(supplier_id,status,created_at,total_cost) VALUES(?,'PLACED',?,1000)",
               (sup, now()))
        x("INSERT INTO purchase_items(po_id,product_id,qty,cost) VALUES(?,?,10,?)", (po, prod["id"], prod["cost"]))
        self.c.post(f"/api/workflow/pos/{po}/receive", json={"items": [{"product_id": prod["id"], "qty": 10}]})
        r = self.c.post(f"/api/workflow/pos/{po}/supplier_bill",
                        json={"items": [{"product_id": prod["id"], "qty": 10, "price": prod["cost"]}]}).get_json()
        self.assertEqual(r["match"]["status"], "OK")
        self.assertIsNotNone(q("SELECT id FROM wf_payables WHERE po_id=?", (po,), one=True))

    def test_04_saas_trial_subscribe_metering(self):
        d = self.c.get("/api/saas/overview").get_json()
        self.assertEqual(d["subscription"]["status"], "TRIAL")
        self.assertIn("orders_month", d["usage"])
        self.assertEqual(len(d["plans"]), 3)
        r = self.c.post("/api/saas/subscribe", json={"plan_code": "starter", "months": 1}).get_json()
        self.assertTrue(r["bill_id"])
        r = self.c.post(f"/api/saas/bills/{r['bill_id']}/pay", json={"months": 1}).get_json()
        self.assertTrue(r["ok"])
        d = self.c.get("/api/saas/overview").get_json()
        self.assertEqual(d["subscription"]["status"], "ACTIVE")
        self.assertEqual(d["plan"]["code"], "starter")

    def test_05_sync_idempotent(self):
        self.c.post("/api/workflow/sync", json={})
        n1 = q("SELECT COUNT(*) n FROM wf_todos WHERE status='OPEN'", one=True)["n"]
        self.c.post("/api/workflow/sync", json={})
        n2 = q("SELECT COUNT(*) n FROM wf_todos WHERE status='OPEN'", one=True)["n"]
        self.assertEqual(n1, n2)


if __name__ == "__main__":
    unittest.main()
