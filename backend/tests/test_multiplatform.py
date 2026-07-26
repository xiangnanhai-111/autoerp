"""阶段 4 验收：三平台同管 + 一盘货防超卖。

同一 SKU 库存有限，Ozon(通道B捕获)/Amazon(通道B)/TikTok(通道C文件) 三路订单
同时打进来：库存够的 ROUTED 并锁中央库存，超出的转 EXCEPTION，可用量永不为负。

运行：cd backend && python -m unittest tests.test_multiplatform -v
"""
import os
import unittest

os.environ["ERP_DB"] = "/tmp/erp_test_multi.db"
os.environ["ERP_NO_SCHED"] = "1"
os.environ.setdefault("ERP_ADMIN_PASS", "admin123")
os.environ.pop("ERP_INGEST_TOKEN", None)
if os.path.exists("/tmp/erp_test_multi.db"):
    os.remove("/tmp/erp_test_multi.db")

from app import create_app  # noqa: E402
from app.db import q, x  # noqa: E402
from app.modules.ingest import get_token  # noqa: E402


class TestMultiPlatform(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(start_scheduler=False)
        cls.c = cls.app.test_client()
        cls.c.post("/api/login", json={"username": "admin", "password": "admin123"})
        cls.anon = cls.app.test_client()
        cls.token = get_token()
        # 专用 SKU：全网只有 5 件（两仓 3+2）
        cls.pid = x("INSERT INTO products(sku,name,category,cost,price,safety_stock) "
                    "VALUES('SKU-ONLY5','限量品','测试',10,100,0)")
        x("INSERT INTO stocks(product_id,warehouse_id,qty) VALUES(?,1,3)", (cls.pid,))
        x("INSERT INTO stocks(product_id,warehouse_id,qty) VALUES(?,2,2)", (cls.pid,))

    def test_01_three_platform_shops_ready(self):
        codes = {s["code"] for s in q("SELECT code FROM shops WHERE adapter='csv'")}
        self.assertTrue({"OZ-CSV", "AMZ-CSV", "TT-CSV"}.issubset(codes),
                        "三平台文件摆渡演示店铺必须齐（阶段4：三平台同管）")

    def test_02_oversell_blocked_across_platforms(self):
        # Ozon 通道B：2 件
        r = self.anon.post("/api/ingest/ozon", headers={"X-ERP-Token": self.token}, json={
            "payload": {"result": {"postings": [
                {"posting_number": "MP-OZ-1", "customer": {"name": "Ivan"},
                 "products": [{"offer_id": "SKU-ONLY5", "quantity": 2, "price": "100"}]}]}}})
        self.assertEqual(r.get_json()["imported"], 1)
        # Amazon 通道B：2 件
        r = self.anon.post("/api/ingest/amazon", headers={"X-ERP-Token": self.token}, json={
            "payload": {"payload": {"Orders": [
                {"AmazonOrderId": "MP-AMZ-1",
                 "OrderItems": [{"SellerSKU": "SKU-ONLY5", "QuantityOrdered": 2,
                                 "ItemPrice": {"Amount": "100"}}]}]}}})
        self.assertEqual(r.get_json()["imported"], 1)
        # TikTok 通道C：3 件 —— 全网只剩 1 件，必须拦下
        shop = q("SELECT id FROM shops WHERE code='TT-CSV'", one=True)
        d = self.c.post("/api/ferry/upload", json={
            "shop_id": shop["id"], "kind": "orders", "filename": "tt.csv",
            "csv": "Order ID,Seller SKU,Quantity,SKU Unit Original Price\nMP-TT-1,SKU-ONLY5,3,100\n"}).get_json()
        self.assertTrue(d["ok"])

        st = {o["platform_no"]: o for o in q(
            "SELECT platform_no,status,exception_reason FROM orders WHERE platform_no LIKE 'MP-%'")}
        self.assertEqual(st["MP-OZ-1"]["status"], "ROUTED")
        self.assertEqual(st["MP-AMZ-1"]["status"], "ROUTED")
        self.assertEqual(st["MP-TT-1"]["status"], "EXCEPTION", "超卖单必须进例外池而不是硬锁")
        self.assertIn("库存不足", st["MP-TT-1"]["exception_reason"])

    def test_03_central_pool_never_negative(self):
        rows = q("SELECT qty, locked FROM stocks WHERE product_id=?", (self.pid,))
        total_locked = sum(r["locked"] for r in rows)
        self.assertEqual(total_locked, 4, "只锁了成功路由的 2+2 件")
        for r in rows:
            self.assertGreaterEqual(r["qty"] - r["locked"], 0, "可用量永不为负（一盘货防超卖）")

    def test_04_release_on_manual_close(self):
        """例外单人工关闭后不占任何库存；剩余 1 件可被后续订单正常使用。"""
        o = q("SELECT id FROM orders WHERE platform_no='MP-TT-1'", one=True)
        r = self.c.post(f"/api/orders/{o['id']}/resolve", json={"action": "cancel", "note": "缺货关闭"})
        self.assertTrue(r.get_json()["ok"])
        r = self.anon.post("/api/ingest/tiktok", headers={"X-ERP-Token": self.token}, json={
            "payload": {"data": {"orders": [
                {"order_id": "MP-TT-2", "buyer_username": "tt2",
                 "line_items": [{"seller_sku": "SKU-ONLY5", "quantity": 1, "sale_price": 100}]}]}}})
        self.assertEqual(r.get_json()["imported"], 1)
        o = q("SELECT status FROM orders WHERE platform_no='MP-TT-2'", one=True)
        self.assertEqual(o["status"], "ROUTED", "最后 1 件必须还能正常卖")


if __name__ == "__main__":
    unittest.main()
