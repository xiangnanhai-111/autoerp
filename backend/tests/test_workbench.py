"""业务工作台的单据、待办及采购匹配回归。"""
import os
import tempfile
import unittest

_temp = tempfile.TemporaryDirectory(prefix="erp-workbench-test-", ignore_cleanup_errors=True)
os.environ["ERP_DB"] = os.path.join(_temp.name, "test.db")
os.environ["ERP_NO_SCHED"] = "1"
os.environ["ERP_ADMIN_PASS"] = "workbench-test-pass"

from app import create_app
from app.db import q, x, now


class WorkbenchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.client = create_app(start_scheduler=False).test_client()
        cls.client.post("/api/login", json={"username": "admin", "password": "workbench-test-pass"})
    def setUp(self):
        product = q("SELECT id FROM products ORDER BY id LIMIT 1", one=True)["id"]
        supplier = q("SELECT id FROM suppliers ORDER BY id LIMIT 1", one=True)["id"]
        self.po = x("INSERT INTO purchase_orders(supplier_id,status,created_at,total_cost) VALUES(?,'PLACED',?,20)", (supplier, now()))
        self.item = x("INSERT INTO purchase_items(po_id,product_id,qty,cost) VALUES(?,?,2,10)", (self.po, product))

    def test_01_tasks_and_assignment(self):
        po = x("INSERT INTO purchase_orders(status,created_at) VALUES('SUGGESTED',?)", (now(),))
        rows = self.client.get("/api/workbench/tasks").json["rows"]
        self.assertTrue(any(r["source"] == "purchase" and r["id"] == po for r in rows))
        r = self.client.post(f"/api/workbench/tasks/purchase/{po}", json={"assignee": "采购员", "note": "核对交期"})
        self.assertTrue(r.json["ok"])
        rows = self.client.get("/api/workbench/tasks").json["rows"]
        self.assertEqual(next(r for r in rows if r["source"] == "purchase" and r["id"] == po)["assignee"], "采购员")

    def test_02_document(self):
        r = self.client.get(f"/api/workbench/documents/purchase/{self.po}").json
        self.assertTrue(r["ok"])
        self.assertEqual(r["items"][0]["qty"], 2)

    def test_03_partial_receipt(self):
        url = f"/api/workbench/matching/{self.po}"
        r = self.client.post(url + "/receipts", json={"reference": "R1", "lines": [{"item_id": self.item, "qty": 1}]})
        self.assertTrue(r.json["ok"])
        self.assertEqual(self.client.get(url).json["status"], "PENDING")

    def test_04_duplicate_receipt(self):
        self.client.post(f"/api/workbench/matching/{self.po}/receipts", json={"reference": "R1", "lines": [{"item_id": self.item, "qty": 1}]})
        r = self.client.post(f"/api/workbench/matching/{self.po}/receipts", json={"reference": "R1", "lines": [{"item_id": self.item, "qty": 1}]})
        self.assertEqual(r.status_code, 409)

    def test_05_match(self):
        url = f"/api/workbench/matching/{self.po}"
        self.client.post(url + "/receipts", json={"reference": "R1", "lines": [{"item_id": self.item, "qty": 1}]})
        self.client.post(url + "/receipts", json={"reference": "R2", "lines": [{"item_id": self.item, "qty": 1}]})
        self.client.post(url + "/invoices", json={"reference": "I1", "lines": [{"item_id": self.item, "qty": 2, "unit_price": 10}]})
        self.assertEqual(self.client.get(url).json["status"], "MATCHED")

    def test_06_invalid_lines(self):
        r = self.client.post(f"/api/workbench/matching/{self.po}/invoices", json={"reference": "bad", "lines": [{"item_id": -1, "qty": 1, "unit_price": 10}]})
        self.assertEqual(r.status_code, 400)

    def test_07_price_difference(self):
        url = f"/api/workbench/matching/{self.po}"
        self.client.post(url + "/invoices", json={"reference": "I2", "lines": [{"item_id": self.item, "qty": 1, "unit_price": 11}]})
        self.assertEqual(self.client.get(url).json["status"], "DIFFERENCE")

    def test_08_plan_draft(self):
        product = q("SELECT id FROM products ORDER BY id LIMIT 1", one=True)["id"]
        supplier = q("SELECT id FROM suppliers ORDER BY id LIMIT 1", one=True)["id"]
        x("UPDATE products SET safety_stock=100000 WHERE id=?", (product,))
        plan = self.client.get("/api/workbench/plan").json
        self.assertTrue(any(r["id"] == product for r in plan["rows"]))
        r = self.client.post("/api/workbench/plan/draft", json={"product_id": product, "supplier_id": supplier})
        self.assertTrue(r.json["ok"])
        self.assertFalse(any(r["id"] == product for r in self.client.get("/api/workbench/plan").json["rows"]))

    def test_09_content_versions(self):
        product = q("SELECT id FROM products ORDER BY id LIMIT 1", one=True)["id"]
        url = f"/api/workbench/content/{product}"
        data = {"locale": "en-US", "platform": "amazon", "title": "Sample", "description": "Details"}
        self.assertEqual(self.client.post(url, json=data).json["version"], 1)
        self.assertEqual(self.client.post(url, json=data).json["version"], 2)
        versions = self.client.get(url).json["rows"]
        from app.modules.listing_publish import build_listing
        listing = build_listing(product, {"content_id": versions[0]["id"]})
        self.assertEqual(listing["name"], "Sample")
        self.assertEqual(listing["description"], "Details")

    def test_10_purchase_review(self):
        supplier = q("SELECT id FROM suppliers ORDER BY id LIMIT 1", one=True)["id"]
        po = x("INSERT INTO purchase_orders(supplier_id,status,created_at) VALUES(?,'SUGGESTED',?)", (supplier, now()))
        url = f"/api/workbench/purchase/{po}/review"
        self.assertTrue(self.client.post(url, json={"decision": "approve", "note": "核对"}).json["ok"])
        self.assertEqual(q("SELECT status FROM purchase_orders WHERE id=?", (po,), one=True)["status"], "PLACED")
        self.assertEqual(self.client.post(url, json={"decision": "approve"}).status_code, 409)


if __name__ == "__main__":
    unittest.main()
