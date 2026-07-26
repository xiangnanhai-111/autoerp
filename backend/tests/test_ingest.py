"""通道 B（浏览器插件 ingest 端点）测试。

覆盖：令牌认证（无 session 也必须有令牌，错令牌 401）、三平台标准化器
（Ozon posting / TikTok order / Amazon SP 形状 + generic 直传）、导入即走
审单/分仓流水线、幂等重放、未登记 SKU 跳过并回报、店铺路由、待回填运单
接口（token 认证）、令牌轮换权限、一盘货防超卖（B/C 通道同库存池）。

运行：cd backend && python -m unittest tests.test_ingest -v
"""
import os
import unittest

os.environ["ERP_DB"] = "/tmp/erp_test_ingest.db"
os.environ["ERP_NO_SCHED"] = "1"
os.environ.setdefault("ERP_ADMIN_PASS", "admin123")
os.environ.pop("ERP_INGEST_TOKEN", None)  # 走 settings 自动生成令牌路径
if os.path.exists("/tmp/erp_test_ingest.db"):
    os.remove("/tmp/erp_test_ingest.db")

from app import create_app  # noqa: E402
from app.db import q, x, now  # noqa: E402
from app.modules.ingest import get_token  # noqa: E402

OZON_PAYLOAD = {"result": {"postings": [
    {"posting_number": "ING-OZ-1", "customer": {"name": "Ivan"},
     "analytics_data": {"city": "Москва"},
     "products": [{"offer_id": "SKU-T001", "quantity": 2, "price": "49.9"},
                  {"offer_id": "SKU-H101", "quantity": 1, "price": "29.9"}]},
    {"posting_number": "ING-OZ-2", "customer": {"name": "Anna"},
     "products": [{"offer_id": "SKU-D201", "quantity": 1, "price": "199"}]},
]}}

TIKTOK_PAYLOAD = {"data": {"orders": [
    {"order_id": "ING-TT-1", "buyer_username": "tt_user",
     "recipient_address": {"full_address": "US CA Street 1"},
     "line_items": [{"seller_sku": "SKU-T002", "quantity": 1, "sale_price": 129}]},
]}}

AMAZON_PAYLOAD = {"payload": {"Orders": [
    {"AmazonOrderId": "ING-AMZ-1", "BuyerInfo": {"BuyerName": "John"},
     "ShippingAddress": {"AddressLine1": "1 Main St"},
     "OrderItems": [{"SellerSKU": "SKU-D202", "QuantityOrdered": 2,
                     "ItemPrice": {"Amount": "89.0"}}]},
]}}


class TestIngest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(start_scheduler=False)
        cls.c = cls.app.test_client()  # 无 session：插件视角
        cls.token = get_token()
        cls.admin = cls.app.test_client()
        cls.admin.post("/api/login", json={"username": "admin", "password": "admin123"})

    def post(self, platform, payload, token=None, **extra):
        return self.c.post(f"/api/ingest/{platform}",
                           headers={"X-ERP-Token": token or self.token},
                           json={"payload": payload, **extra})

    # ---------- 认证 ----------
    def test_01_token_required(self):
        r = self.c.post("/api/ingest/ozon", json={"payload": {}})
        self.assertEqual(r.status_code, 401)
        r = self.post("ozon", {}, token="wrong-token")
        self.assertEqual(r.status_code, 401)
        self.assertEqual(self.post("hackplatform", {}).status_code, 401)  # 未知平台不被门接管 → 落回未登录 401

    # ---------- Ozon 捕获入库 → 流水线 ----------
    def test_02_ozon_ingest_pipeline(self):
        r = self.post("ozon", OZON_PAYLOAD)
        self.assertEqual(r.status_code, 200, r.get_json())
        d = r.get_json()
        self.assertEqual(d["imported"], 2)
        o = q("SELECT * FROM orders WHERE platform_no='ING-OZ-1'", one=True)
        self.assertIsNotNone(o)
        self.assertEqual(o["status"], "ROUTED", "ingest 后必须走完审单/分仓")
        items = q("SELECT * FROM order_items WHERE order_id=?", (o["id"],))
        self.assertEqual(len(items), 2)
        self.assertAlmostEqual(o["amount"], 49.9 * 2 + 29.9, places=2)
        self.assertEqual(q("SELECT COUNT(*) n FROM ingest_log", one=True)["n"], 1)

    def test_03_idempotent_replay(self):
        d = self.post("ozon", OZON_PAYLOAD).get_json()
        self.assertEqual(d["imported"], 0, "重复捕获必须幂等")
        self.assertEqual(q("SELECT COUNT(*) n FROM orders WHERE platform_no='ING-OZ-1'",
                           one=True)["n"], 1)

    def test_04_tiktok_and_amazon_normalizers(self):
        d = self.post("tiktok", TIKTOK_PAYLOAD).get_json()
        self.assertEqual(d["imported"], 1)
        d = self.post("amazon", AMAZON_PAYLOAD).get_json()
        self.assertEqual(d["imported"], 1)
        o = q("SELECT * FROM orders WHERE platform_no='ING-AMZ-1'", one=True)
        self.assertAlmostEqual(o["amount"], 178.0, places=2)

    def test_05_generic_and_unknown_sku(self):
        payload = [
            {"platform_no": "ING-GEN-1", "buyer": "买家甲",
             "items": [{"sku": "SKU-B301", "qty": 1, "price": 59.9}]},
            {"platform_no": "ING-GEN-2", "buyer": "买家乙",
             "items": [{"sku": "SKU-GHOST", "qty": 1, "price": 9.9}]},
        ]
        d = self.post("generic", payload).get_json()
        self.assertEqual(d["imported"], 1)
        self.assertEqual(d["skipped_unknown_sku"], 1)
        self.assertIn("SKU-GHOST", d["unknown_skus"])
        self.assertIsNone(q("SELECT id FROM orders WHERE platform_no='ING-GEN-2'", one=True))

    def test_06_shop_routing(self):
        """ozon → 优先路由到 ferry_platform=ozon 的 csv 店铺（OZ-CSV）。"""
        o = q("""SELECT s.code FROM orders o JOIN shops s ON s.id=o.shop_id
                 WHERE o.platform_no='ING-OZ-1'""", one=True)
        self.assertEqual(o["code"], "OZ-CSV")
        # 指定 shop_id 优先
        sid = q("SELECT id FROM shops WHERE code='TB01'", one=True)["id"]
        d = self.post("generic", [{"platform_no": "ING-GEN-3",
                                   "items": [{"sku": "SKU-T001", "qty": 1, "price": 49.9}]}],
                      shop_id=sid).get_json()
        self.assertEqual(d["shop"], "TB01")

    # ---------- 一盘货防超卖：B 通道进的单锁的是同一个中央库存池 ----------
    def test_07_shared_stock_pool(self):
        p = q("SELECT id FROM products WHERE sku='SKU-T001'", one=True)
        locked = q("SELECT COALESCE(SUM(locked),0) v FROM stocks WHERE product_id=?",
                   (p["id"],), one=True)["v"]
        self.assertGreaterEqual(locked, 3, "ingest 订单必须锁中央库存（ING-OZ-1 两件 + ING-GEN-3 一件）")

    # ---------- 待回填运单 ----------
    def test_10_shipments_feed(self):
        from app.adapters import get_adapter
        shop = q("SELECT * FROM shops WHERE code='OZ-CSV'", one=True)
        get_adapter(shop).notify_shipment("ING-OZ-1", "SF999888777666")
        r = self.c.get("/api/ingest/shipments", headers={"X-ERP-Token": self.token})
        self.assertEqual(r.status_code, 200)
        rows = r.get_json()["rows"]
        self.assertTrue(any(x["waybill"] == "SF999888777666" for x in rows))
        # 无令牌拒绝
        self.assertEqual(self.c.get("/api/ingest/shipments").status_code, 401)

    # ---------- 管理端 ----------
    def test_20_status_and_rotate(self):
        d = self.admin.get("/api/ingest/status").get_json()
        self.assertEqual(d["token"], self.token, "admin 可见完整令牌")
        self.assertGreaterEqual(d["captures"], 4)
        # viewer 只见掩码，且不能轮换
        v = self.app.test_client()
        v.post("/api/login", json={"username": "view1", "password": "view123456"})
        d = v.get("/api/ingest/status").get_json()
        self.assertIn("****", d["token"])
        self.assertEqual(v.post("/api/ingest/token/rotate", json={}).status_code, 403)
        # admin 轮换后旧令牌失效
        newt = self.admin.post("/api/ingest/token/rotate", json={}).get_json()["token"]
        self.assertNotEqual(newt, self.token)
        self.assertEqual(self.post("ozon", OZON_PAYLOAD).status_code, 401)
        self.assertEqual(self.post("ozon", OZON_PAYLOAD, token=newt).status_code, 200)

    def test_21_bad_payload(self):
        t = q("SELECT value FROM settings WHERE key='ingest.token'", one=True)
        import json as _j
        tok = _j.loads(t["value"])
        r = self.c.post("/api/ingest/ozon", headers={"X-ERP-Token": tok}, json={})
        self.assertEqual(r.status_code, 400)


if __name__ == "__main__":
    unittest.main()
