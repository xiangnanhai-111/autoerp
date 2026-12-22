"""第四阶段剩余：商品多语言版本深化 + 店铺运营分析 + 批量任务扩展测试。
运行：cd backend && python -m unittest tests.test_growth -v
"""
import os, unittest

os.environ["ERP_DB"] = "/tmp/erp_test_growth.db"
os.environ["ERP_NO_SCHED"] = "1"
os.environ.setdefault("ERP_ADMIN_PASS", "admin123")
for suffix in ("", "-wal", "-shm"):
    if os.path.exists("/tmp/erp_test_growth.db" + suffix):
        os.remove("/tmp/erp_test_growth.db" + suffix)

from app import create_app  # noqa: E402
from app.db import q, x, now  # noqa: E402
from app.modules import listing_publish as lp  # noqa: E402


class TestGrowth(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.c = create_app(start_scheduler=False).test_client()
        cls.c.post("/api/login", json={"username": "admin", "password": "admin123"})
        cls.pid = x("INSERT INTO products(sku,name,category,cost,price,weight,safety_stock) "
                    "VALUES('GR-1','无线蓝牙耳机 Pro','数码',68,199,0.3,10)")

    def test_01_save_version_score_by_platform(self):
        # Ozon 俄语完整版：标题/描述/3卖点/类目/必填属性/8图 → 100 分
        r = self.c.post(f"/api/growth/catalog/{self.pid}/versions", json={
            "locale": "ru", "platform": "ozon",
            "title": "Беспроводные наушники Bluetooth Pro",
            "description": "Качественный звук, долгое время работы, удобная посадка для спорта и работы каждый день.",
            "bullets": ["Bluetooth 5.3", "30 часов работы", "Водонепроницаемые"],
            "category_id": "ozon-cat-1",
            "attributes": {"brand": "GR", "material": "plastic", "color": "white", "weight_g": "50"},
            "images": [f"https://img.example/{i}.jpg" for i in range(8)],
            "status": "READY"}).get_json()
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["row"]["score"], 100)
        self.assertEqual(r["row"]["missing"], [])
        # Amazon 英语残缺版（无卖点/类目/图）→ 低分且缺项明确
        r2 = self.c.post(f"/api/growth/catalog/{self.pid}/versions", json={
            "locale": "en", "platform": "amazon", "title": "Wireless earbuds"}).get_json()
        self.assertLess(r2["row"]["score"], 50)
        self.assertIn("卖点", r2["row"]["missing"])
        # 矩阵按平台默认语言评分
        rows = self.c.get("/api/growth/catalog").get_json()["rows"]
        row = next(p for p in rows if p["id"] == self.pid)
        self.assertEqual(row["matrix"]["ozon"]["score"], 100)
        self.assertEqual(row["matrix"]["ozon"]["locale"], "ru")

    def test_02_batch_generate_dict_assist_and_copy(self):
        r = self.c.post("/api/growth/catalog/batch_generate", json={
            "product_ids": [self.pid],
            "targets": [{"locale": "es", "platform": "amazon"},
                        {"locale": "th", "platform": "shopee"}]}).get_json()
        self.assertTrue(r["ok"], r)
        self.assertEqual(len(r["created"]), 2)
        es = q("""SELECT * FROM workbench_product_content
                  WHERE product_id=? AND locale='es' AND platform='amazon'
                  ORDER BY version DESC LIMIT 1""", (self.pid,), one=True)
        self.assertIn("待翻译", es["title"])  # 未接翻译通道，诚实标记
        self.assertEqual(es["title"].count("待翻译"), 1)  # 不链式叠加其他语言草稿
        task = q("SELECT * FROM fin_batch_tasks WHERE id=?", (r["task_id"],), one=True)
        self.assertEqual(task["kind"], "content_generate")
        self.assertEqual(task["status"], "DONE")
        # 复制 Ozon 版到 TikTok
        src = q("""SELECT id FROM workbench_product_content
                   WHERE product_id=? AND platform='ozon' ORDER BY version DESC LIMIT 1""",
                (self.pid,), one=True)
        r2 = self.c.post(f"/api/growth/catalog/{self.pid}/copy", json={
            "from_id": src["id"],
            "targets": [{"locale": "en", "platform": "tiktok"}]}).get_json()
        self.assertTrue(r2["ok"], r2)
        copied = q("SELECT * FROM workbench_product_content WHERE id=?",
                   (r2["created"][0]["id"],), one=True)
        self.assertEqual(copied["source"], "copy")
        self.assertEqual(copied["status"], "DRAFT")

    def test_03_publish_preview_and_content_map(self):
        ozon = q("""SELECT id FROM workbench_product_content
                    WHERE product_id=? AND platform='ozon' ORDER BY version DESC LIMIT 1""",
                 (self.pid,), one=True)
        r = self.c.post(f"/api/growth/catalog/{self.pid}/publish_preview",
                        json={"platforms": ["ozon", "amazon"]}).get_json()
        oz = next(x for x in r["rows"] if x["platform"] == "ozon")
        self.assertTrue(oz["ok"])
        self.assertEqual(oz["locale"], "ru")
        self.assertIn("наушники", oz["title"])
        # 铺货 content_map：按平台派生语言版本 listing
        listing = lp.build_listing(self.pid, {"content_map": {"ozon": ozon["id"]}})
        plist = lp._platform_listing(listing, "ozon")
        self.assertIn("наушники", plist["name"])
        self.assertEqual(len(plist["bullets"]), 3)
        self.assertEqual(plist["category_id"], "ozon-cat-1")
        self.assertEqual(len(plist["images"]), 8)

    def test_04_shop_analysis_and_anomaly_todo(self):
        shop = x("INSERT INTO shops(code,name,platform,adapter) VALUES('GR01','增长测试店','Amazon','amazon')")
        # 近 30 天：10 单共 1000 元，利润 -100；退款 200 → 退款率 20% + 利润为负
        for i in range(10):
            oid = x("""INSERT INTO orders(shop_id,platform_no,amount,profit,status,created_at)
                       VALUES(?,?,?,?,?,?)""",
                    (shop, f"GR-ORD-{i}", 100, -10, "DELIVERED", now() - i * 3600))
            x("INSERT INTO order_items(order_id,product_id,qty,price) VALUES(?,?,1,100)",
              (oid, self.pid))
        tid = x("""INSERT INTO aftersale_tickets(rma_no,order_id,shop_id,atype,status,amount,created_at)
                   VALUES('GR-RMA-1',?,?,'REFUND_ONLY','REFUNDED',200,?)""",
                (oid, shop, now()))
        x("INSERT INTO aftersale_refunds(ticket_id,ts,amount,method) VALUES(?,?,200,'原路退回')",
          (tid, now()))
        d = self.c.get("/api/growth/shops?days=30&granularity=day").get_json()
        row = next(r for r in d["rows"] if r["shop_id"] == shop)
        self.assertEqual(row["orders"], 10)
        self.assertEqual(row["gmv"], 1000)
        self.assertEqual(row["aov"], 100)
        self.assertEqual(row["refund_rate"], 20.0)
        self.assertEqual(row["margin"], -10.0)
        self.assertTrue(row["series"])
        self.assertEqual(row["top_products"][0]["sku"], "GR-1")
        types = {a["type"] for a in d["anomalies"] if a["shop_id"] == shop}
        self.assertIn("refund_high", types)
        self.assertIn("profit_negative", types)
        # 异常进待办，重复扫描幂等
        r = self.c.post("/api/growth/shops/scan_alerts", json={"days": 30}).get_json()
        self.assertGreaterEqual(r["todos_created"], 2)
        r2 = self.c.post("/api/growth/shops/scan_alerts", json={"days": 30}).get_json()
        self.assertEqual(r2["todos_created"], 0)
        todo = q("""SELECT * FROM wf_todos WHERE source='shop_alert:refund_high'
                    AND source_id=? AND status='OPEN'""", (shop,), one=True)
        self.assertIsNotNone(todo)

    def test_05_batch_price_and_tasks(self):
        r = self.c.post("/api/growth/batch/price",
                        json={"product_ids": [self.pid], "price_pct": 10}).get_json()
        self.assertTrue(r["ok"], r)
        self.assertEqual(q("SELECT price FROM products WHERE id=?", (self.pid,), one=True)["price"],
                         218.9)
        tasks = self.c.get("/api/growth/batch_tasks").get_json()["rows"]
        kinds = {t["kind"] for t in tasks}
        self.assertIn("batch_price", kinds)
        self.assertIn("content_generate", kinds)


if __name__ == "__main__":
    unittest.main()
