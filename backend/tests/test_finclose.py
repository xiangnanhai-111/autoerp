"""财务闭环（第三阶段）+ 双轨统一 + 第四阶段批量/完整度测试。
运行：cd backend && python -m unittest tests.test_finclose -v
"""
import os, unittest

os.environ["ERP_DB"] = "/tmp/erp_test_finclose.db"
os.environ["ERP_NO_SCHED"] = "1"
os.environ.setdefault("ERP_ADMIN_PASS", "admin123")
if os.path.exists("/tmp/erp_test_finclose.db"):
    os.remove("/tmp/erp_test_finclose.db")

from app import create_app  # noqa: E402
from app.db import q, x, now  # noqa: E402


class TestFinClose(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = create_app(start_scheduler=False).test_client()
        cls.c.post("/api/login", json={"username": "admin", "password": "admin123"})
        cls.sup = q("SELECT id FROM suppliers ORDER BY id LIMIT 1", one=True)["id"]
        cls.pid = x("INSERT INTO products(sku,name,category,cost,price,weight,safety_stock) "
                    "VALUES('FC-1','财务测试品','家居',100,300,0.5,10)")
        cls.pid2 = x("INSERT INTO products(sku,name,category,cost,price,weight,safety_stock) "
                     "VALUES('FC-2','财务测试品2','',50,150,1.0,5)")

    def test_01_settlement_diff_todo_collect_resolve(self):
        oid = x("INSERT INTO orders(shop_id,platform_no,amount,fee,status,created_at) "
                "VALUES(1,'FC-ORD-1',1000,50,'DELIVERED',?)", (now(),))
        # 平台结算少 80 → 差异进财务待办
        r = self.c.post("/api/finclose/settlements/register",
                        json={"platform_no": "FC-ORD-1", "settled": 870, "fee": 50}).get_json()
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["status"], "DIFF")
        self.assertEqual(r["diff"], -80)
        todo = q("SELECT * FROM wf_todos WHERE source='fin_diff' AND status='OPEN'", one=True)
        self.assertIsNotNone(todo)
        self.assertEqual(todo["role"], "finance")
        rid = r["receivable_id"]
        # 回款登记（差异未处理时状态保持 DIFF）
        r = self.c.post(f"/api/finclose/receivables/{rid}/collect",
                        json={"amount": 870}).get_json()
        self.assertEqual(r["status"], "DIFF")
        # 财务接受差异 → 已回款 + 待办关闭
        r = self.c.post(f"/api/finclose/receivables/{rid}/resolve",
                        json={"action": "accept"}).get_json()
        self.assertEqual(r["status"], "RECEIVED")
        self.assertIsNone(q("SELECT id FROM wf_todos WHERE source='fin_diff' AND status='OPEN'",
                            one=True))

    def test_02_refund_link(self):
        oid = q("SELECT id FROM orders WHERE platform_no='FC-ORD-1'", one=True)["id"]
        tid = x("INSERT INTO aftersale_tickets(rma_no,order_id,atype,status,amount,created_at) "
                "VALUES('FC-RMA-1',?,'REFUND_ONLY','REFUNDED',100,?)", (oid, now()))
        x("INSERT INTO aftersale_refunds(ticket_id,ts,amount,method) VALUES(?,?,100,'原路退回')",
          (tid, now()))
        rows = self.c.get("/api/finclose/refunds").get_json()["rows"]
        row = next(r for r in rows if r["rma_no"] == "FC-RMA-1")
        self.assertEqual(row["platform_no"], "FC-ORD-1")
        self.assertIsNotNone(row["receivable_id"])  # 关联到应收/结算记录

    def test_03_landed_allocation_profit(self):
        po = x("INSERT INTO purchase_orders(supplier_id,status,created_at,total_cost) "
               "VALUES(?,'RECEIVED',?,1500)", (self.sup, now()))
        x("INSERT INTO purchase_items(po_id,product_id,qty,cost) VALUES(?,?,10,100)", (po, self.pid))
        x("INSERT INTO purchase_items(po_id,product_id,qty,cost) VALUES(?,?,10,50)", (po, self.pid2))
        before = self.c.get("/api/profit/overview?days=3650").get_json()
        r = self.c.post("/api/finclose/landed", json={
            "po_id": po, "batch_no": "FC-LANDED-1", "freight": 200, "duty": 100,
            "method": "value"}).get_json()
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["total"], 300)
        items = {i["sku"]: i for i in r["items"]}
        self.assertEqual(items["FC-1"]["allocated"], 200)   # 金额占比 1000/1500
        self.assertEqual(items["FC-2"]["allocated"], 100)
        self.assertEqual(items["FC-1"]["unit_extra"], 20)
        # 利润引擎已吃到分摊（freight 成本出现/增加），依据含批次号
        after = self.c.get("/api/profit/overview?days=3650").get_json()
        self.assertGreaterEqual(after["cost_breakdown"].get("freight", 0),
                                before["cost_breakdown"].get("freight", 0))
        from app.modules.profit import _sku_freight_unit
        unit, basis = _sku_freight_unit("FC-1")
        self.assertGreater(unit, 0)
        self.assertIn("FC-LANDED-1", basis)
        # 重复批次拦截
        r = self.c.post("/api/finclose/landed", json={
            "po_id": po, "batch_no": "FC-LANDED-1", "freight": 10})
        self.assertEqual(r.status_code, 409)

    def test_04_supplier_profile_quote_perf(self):
        r = self.c.post(f"/api/finclose/suppliers/{self.sup}/profile",
                        json={"lead_days": 12, "moq": 20, "contact": "张三"}).get_json()
        self.assertTrue(r["ok"])
        r = self.c.post(f"/api/finclose/suppliers/{self.sup}/quotes",
                        json={"sku": "FC-1", "price": 95, "moq": 20, "lead_days": 12}).get_json()
        self.assertTrue(r["ok"], r)
        rows = self.c.get("/api/finclose/suppliers").get_json()["rows"]
        sup = next(s for s in rows if s["id"] == self.sup)
        self.assertEqual(sup["lead_days"], 12)
        self.assertEqual(sup["moq"], 20)
        self.assertIn("ontime_pct", sup["perf"])
        self.assertTrue(any(qt["sku"] == "FC-1" for qt in sup["quotes"]))

    def test_05_workbench_unified_chain(self):
        # workbench 登记收货 → workflow 单据链有收货单且真入库；登记发票 → 三单匹配+应付
        po = x("INSERT INTO purchase_orders(supplier_id,status,created_at,total_cost) "
               "VALUES(?,'PLACED',?,1000)", (self.sup, now()))
        item = x("INSERT INTO purchase_items(po_id,product_id,qty,cost) VALUES(?,?,10,100)",
                 (po, self.pid))
        stock0 = q("SELECT COALESCE(SUM(qty),0) v FROM stocks WHERE product_id=?",
                   (self.pid,), one=True)["v"]
        r = self.c.post(f"/api/workbench/matching/{po}/receipts",
                        json={"reference": "FC-R1", "lines": [{"item_id": item, "qty": 10}]})
        self.assertTrue(r.get_json()["ok"], r.get_json())
        self.assertIsNotNone(q("SELECT id FROM wf_receipts WHERE po_id=?", (po,), one=True))
        stock1 = q("SELECT COALESCE(SUM(qty),0) v FROM stocks WHERE product_id=?",
                   (self.pid,), one=True)["v"]
        self.assertEqual(stock1 - stock0, 10)  # 真入库，不再只是登记
        r = self.c.post(f"/api/workbench/matching/{po}/invoices",
                        json={"reference": "FC-I1",
                              "lines": [{"item_id": item, "qty": 10, "unit_price": 100}]})
        self.assertEqual(r.get_json()["match"]["status"], "OK")
        self.assertIsNotNone(q("SELECT id FROM wf_payables WHERE po_id=?", (po,), one=True))
        self.assertEqual(self.c.get(f"/api/workbench/matching/{po}").get_json()["status"],
                         "MATCHED")
        # 重复编号仍拦截
        r = self.c.post(f"/api/workbench/matching/{po}/receipts",
                        json={"reference": "FC-R1", "lines": [{"item_id": item, "qty": 1}]})
        self.assertEqual(r.status_code, 409)

    def test_06_legacy_workbench_sync(self):
        # 历史登记（只有 workbench 表）同步后并入单据链且幂等
        po = x("INSERT INTO purchase_orders(supplier_id,status,created_at,total_cost) "
               "VALUES(?,'RECEIVED',?,500)", (self.sup, now()))
        item = x("INSERT INTO purchase_items(po_id,product_id,qty,cost) VALUES(?,?,5,100)",
                 (po, self.pid))
        rid = x("INSERT INTO workbench_receipts(po_id,reference,created_at,operator) "
                "VALUES(?,'OLD-R1',?,'admin')", (po, now()))
        x("INSERT INTO workbench_receipt_lines VALUES(?,?,5)", (rid, item))
        iid = x("INSERT INTO workbench_invoices(po_id,supplier_id,reference,created_at,operator) "
                "VALUES(?,?,'OLD-I1',?,'admin')", (po, self.sup, now()))
        x("INSERT INTO workbench_invoice_lines VALUES(?,?,5,10000)", (iid, item))
        self.c.post("/api/workflow/sync", json={})
        self.assertIsNotNone(q("SELECT id FROM wf_receipts WHERE po_id=? AND note='WB:OLD-R1'",
                               (po,), one=True))
        self.assertIsNotNone(q("SELECT id FROM wf_payables WHERE po_id=?", (po,), one=True))
        n1 = q("SELECT COUNT(*) n FROM wf_receipts WHERE po_id=?", (po,), one=True)["n"]
        self.c.post("/api/workflow/sync", json={})
        n2 = q("SELECT COUNT(*) n FROM wf_receipts WHERE po_id=?", (po,), one=True)["n"]
        self.assertEqual(n1, n2)  # 幂等

    def test_07_completeness_batch(self):
        d = self.c.get("/api/finclose/products/completeness").get_json()
        row = next(r for r in d["rows"] if r["sku"] == "FC-2")
        self.assertIn("类目", row["missing"])
        r = self.c.post("/api/finclose/products/batch",
                        json={"ids": [self.pid2], "category": "家居", "safety_stock": 30}).get_json()
        self.assertEqual(r["done"], 1)
        p = q("SELECT * FROM products WHERE id=?", (self.pid2,), one=True)
        self.assertEqual(p["category"], "家居")
        self.assertEqual(p["safety_stock"], 30)
        tasks = self.c.get("/api/finclose/batch_tasks").get_json()["rows"]
        self.assertTrue(any(t["status"] == "DONE" and t["done"] == 1 for t in tasks))


if __name__ == "__main__":
    unittest.main()
