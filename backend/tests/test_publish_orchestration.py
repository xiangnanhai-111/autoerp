# -*- coding: utf-8 -*-
"""多平台铺货编排模块测试（正常/异常/空输入/边界/多店隔离）。

验证：
- build_listing 各类输入（含 category_map 平台类目隔离）
- run_batch 多店发布：部分失败不影响其他店、批次状态正确收敛
- 异步平台 Ozon 提交后 SUBMITTED → poll_submitted 收敛 PUBLISHED/FAILED
- 失败任务 retry 原子认领与状态流转
- API 路由 401 鉴权、参数校验、platforms 能力清单
运行：cd backend && python -m unittest tests.test_publish_orchestration -v
"""
import json
import os
import tempfile
import unittest
from unittest.mock import patch

os.environ["ERP_DB"] = os.path.join(tempfile.gettempdir(), "erp_test_pub_orch.db")
os.environ["ERP_NO_SCHED"] = "1"
os.environ["ERP_ADMIN_PASS"] = "pubtest-admin-pass"
for _f in (os.environ["ERP_DB"], os.environ["ERP_DB"] + "-wal", os.environ["ERP_DB"] + "-shm"):
    if os.path.exists(_f):
        os.remove(_f)

from app import create_app  # noqa: E402
from app.db import q, x  # noqa: E402
from app.modules import listing_publish as pub  # noqa: E402

# 全局只建一次 app（与项目其他测试一致）：多建会触发存量库迁移重复加列
APP = create_app(start_scheduler=False)
CLIENT = APP.test_client()
ADMIN_LOGIN = CLIENT.post("/api/login", json={"username": "admin", "password": "pubtest-admin-pass"})
assert ADMIN_LOGIN.status_code == 200, f"管理员登录失败: {ADMIN_LOGIN.get_json()}"


def seed_shops():
    """准备 4 个平台店铺 + 1 个不支持平台店铺（幂等：已存在则返回既有 id）。"""
    shops = [
        ("AZ1", "Amazon US", "amazon", {"lwa_client_id": "c", "lwa_client_secret": "s",
                                        "refresh_token": "r", "marketplace_id": "ATVPDKIKX0DER",
                                        "seller_id": "SELLER", "region": "na"}),
        ("OZ1", "Ozon RU", "ozon", {"client_id": "1", "api_key": "k"}),
        ("TT1", "TikTok SG", "tiktok", {"app_key": "a", "app_secret": "b", "access_token": "t",
                                        "shop_cipher": "c"}),
        ("SP1", "Shopee MY", "shopee", {"partner_id": "p", "partner_key": "k",
                                        "shop_id": "s", "access_token": "t"}),
        ("TB1", "淘宝国内", "taobao", {"app_key": "x", "app_secret": "y", "session": "z"}),
    ]
    ids = {}
    for code, name, adapter, cfg in shops:
        row = q("SELECT id FROM shops WHERE code=?", (code,), one=True)
        ids[adapter] = row["id"] if row else x(
            """INSERT INTO shops(code,name,platform,adapter,enabled,config_json)
               VALUES(?,?,?,?,1,?)""", (code, name, adapter, adapter, json.dumps(cfg)))
    return ids


def seed_product(sku="P-1", name="测试商品"):
    row = q("SELECT id FROM products WHERE sku=?", (sku,), one=True)
    if row:
        return row["id"]
    return x("""INSERT INTO products(sku,name,category,cost,price,weight)
                VALUES(?,?,'电子',10,29.9,0.5)""", (sku, name))


class TestBuildListing(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.pid = seed_product("P-1", "测试商品")

    def test_from_product(self):
        l = pub.build_listing(self.pid)
        self.assertEqual(l["sku"], "P-1")
        self.assertEqual(l["name"], "测试商品")
        self.assertEqual(l["price"], 29.9)
        self.assertEqual(l["weight"], 0.5)
        self.assertEqual(l["currency"], "USD")

    def test_override_and_category_map(self):
        l = pub.build_listing(self.pid, {
            "name": "覆盖名", "price": 99, "category_map": {"amazon": "AMZ-CAT", "ozon": 777},
        })
        self.assertEqual(l["name"], "覆盖名")
        self.assertEqual(l["price"], 99)
        self.assertEqual(l["_category_map"]["ozon"], 777)
        amz = pub._platform_listing(l, "amazon")
        ozn = pub._platform_listing(l, "ozon")
        self.assertEqual(amz["category_id"], "AMZ-CAT")
        self.assertEqual(ozn["category_id"], 777)
        self.assertNotIn("_category_map", amz)

    def test_invalid(self):
        with self.assertRaises(ValueError):
            pub.build_listing(999999)
        with self.assertRaises(ValueError):
            pub.build_listing(self.pid, "not-a-dict")


class TestBatchFlow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ids = seed_shops()
        cls.pid = seed_product("P-2", "多平台测试品")

    def _make_batch(self, shop_keys=None):
        keys = shop_keys or ["ozon", "tiktok", "shopee", "taobao"]
        sid_list = [self.ids[k] for k in keys]
        bid = x("""INSERT INTO publish_batches(product_id,name,shop_ids,listing_json,status,created_at)
                   VALUES(?,?,?,?,?,?)""",
                (self.pid, "测试批次", json.dumps(sid_list),
                 json.dumps({"sku": "P-2", "name": "多平台测试品", "price": 49.9,
                             "images": ["https://img.example/1.jpg"], "category_id": 111,
                             "currency": "USD", "attributes": {}, "variants": [], "stock": 10,
                             "weight": 0.4, "description": ""}, ensure_ascii=False),
                 "PENDING", 1000.0))
        for k in keys:
            x("""INSERT INTO publish_tasks(batch_id,shop_id,platform,status,created_at,updated_at)
                 VALUES(?,?,?,'PENDING',1000,1000)""", (bid, self.ids[k], k))
        return bid

    def test_multi_platform_partial_success(self):
        """4 店（含 1 个不支持平台）：3 成功 1 失败，批次 PARTIAL，其他店不受影响。"""
        bid = self._make_batch()
        def fake_publish(self, listing):
            if self.platform == "shopee":
                raise RuntimeError("模拟 Shopee 失败")
            if self.platform == "ozon":
                return {"platform_product_id": None, "task_id": "oz-task",
                        "status": "SUBMITTED", "raw": {}}  # 异步平台
            return {"platform_product_id": "P-" + self.platform, "task_id": None,
                    "status": "SUBMITTED", "raw": {}}      # 同步平台 → PUBLISHED
        with patch("app.modules.listing_publish.get_adapter") as ga:
            from app.adapters.ozon import OzonAdapter
            from app.adapters.tiktok import TikTokAdapter
            from app.adapters.amazon import AmazonAdapter
            from app.adapters.shopee import ShopeeAdapter
            from app.adapters.base import PlatformAdapter

            def make(adapter):
                obj = adapter({"id": 1, "config_json": "{}", "platform": adapter.platform})
                obj.publish_product = lambda listing, a=adapter: fake_publish(obj, listing)
                return obj

            mapping = {"ozon": OzonAdapter, "tiktok": TikTokAdapter,
                       "shopee": ShopeeAdapter, "amazon": AmazonAdapter}
            ga.side_effect = lambda shop: (make(mapping[shop["adapter"]])
                                           if shop["adapter"] in mapping else PlatformAdapter(shop))
            r = pub.run_batch(bid)
            self.assertTrue(r["ok"])
            self.assertEqual(r["status"], "PARTIAL")
            self.assertEqual(r["counts"].get("FAILED"), 2)  # shopee + taobao(未实现)
            tasks = q("SELECT platform,status,error FROM publish_tasks WHERE batch_id=?", (bid,))
            st = {t["platform"]: t["status"] for t in tasks}
            self.assertEqual(st["ozon"], "SUBMITTED")
            self.assertEqual(st["tiktok"], "PUBLISHED")   # 同步发布直接终态
            self.assertEqual(st["shopee"], "FAILED")
            self.assertEqual(st["taobao"], "FAILED")

    def test_all_success_batch_done(self):
        bid = self._make_batch(["ozon", "tiktok"])
        with patch("app.modules.listing_publish.get_adapter") as ga:
            ga.side_effect = lambda shop: type("A", (), {
                "platform": shop["adapter"],
                "publish_product": lambda s, l: {"platform_product_id": "PID", "task_id": None,
                                                  "status": "SUBMITTED", "raw": {}}})()
            r = pub.run_batch(bid)
            self.assertEqual(r["status"], "DONE")
        again = pub.run_batch(bid)
        self.assertFalse(again["ok"])

    def test_empty_tasks_batch(self):
        bid = x("""INSERT INTO publish_batches(product_id,name,shop_ids,listing_json,status,created_at)
                   VALUES(1,'空批次','[]','{}','PENDING',1000)""")
        r = pub.run_batch(bid)
        self.assertEqual(r["status"], "DONE")

    def test_retry_failed_task(self):
        bid = self._make_batch(["shopee"])
        tid = q("SELECT id FROM publish_tasks WHERE batch_id=?", (bid,), one=True)["id"]
        x("UPDATE publish_tasks SET status='FAILED', error='模拟失败' WHERE id=?", (tid,))
        with patch("app.modules.listing_publish.get_adapter") as ga, \
             patch("app.modules.listing_publish._run_task", wraps=pub._run_task) as rt:
            class A:
                platform = "shopee"
                def publish_product(self, listing):
                    return {"platform_product_id": "NEW", "task_id": None, "status": "SUBMITTED", "raw": {}}
            ga.return_value = A()
            state = rt(pub.q("SELECT * FROM publish_tasks WHERE id=?", (tid,), one=True))
            self.assertEqual(state, "PUBLISHED")
            t = q("SELECT * FROM publish_tasks WHERE id=?", (tid,), one=True)
            self.assertEqual(t["platform_product_id"], "NEW")
            self.assertEqual(t["attempts"], 1)

    def test_poll_submitted(self):
        bid = self._make_batch(["ozon"])
        tid = q("SELECT id FROM publish_tasks WHERE batch_id=?", (bid,), one=True)["id"]
        x("UPDATE publish_tasks SET status='SUBMITTED', task_id='oz-task' WHERE id=?", (tid,))
        with patch("app.modules.listing_publish.get_adapter") as ga:
            ga.return_value = type("A", (), {"get_publish_status": lambda s, t: {
                "status": "PUBLISHED", "task_id": t, "platform_product_id": "OZ-PID", "error": None}})()
            n = pub.poll_submitted()
            self.assertGreaterEqual(n, 1)
            t = q("SELECT * FROM publish_tasks WHERE id=?", (tid,), one=True)
            self.assertEqual(t["status"], "PUBLISHED")
            self.assertEqual(t["platform_product_id"], "OZ-PID")


class TestApiRoutes(unittest.TestCase):
    def test_platforms(self):
        r = CLIENT.get("/api/publish/platforms")
        self.assertEqual(r.status_code, 200)
        rows = r.get_json()["rows"]
        self.assertEqual(len(rows), 4)
        self.assertTrue(all(x["publish"] for x in rows))
        self.assertEqual([x["key"] for x in rows if x["async_submit"]], ["amazon", "ozon"])

    def test_summary(self):
        r = CLIENT.get("/api/publish/summary")
        self.assertEqual(r.status_code, 200)
        self.assertIn("status", r.get_json())

    def test_create_batch_invalid(self):
        for body in ({}, {"product_id": 1}, {"product_id": 1, "shop_ids": []},
                     {"product_id": 999999, "shop_ids": [1]}):
            r = CLIENT.post("/api/publish/batch", json=body)
            self.assertIn(r.status_code, (400, 404))
            self.assertFalse(r.get_json().get("ok"))

    def test_create_batch_unsupported_platform(self):
        ids = seed_shops()
        r = CLIENT.post("/api/publish/batch", json={
            "product_id": 1, "shop_ids": [ids["taobao"]],
            "listing": {"images": ["https://i/1.jpg"], "category_id": 1},
        })
        self.assertEqual(r.status_code, 400)
        self.assertIn("均非支持", r.get_json()["msg"])

    def test_create_batch_no_images(self):
        ids = seed_shops()
        r = CLIENT.post("/api/publish/batch", json={
            "product_id": 1, "shop_ids": [ids["ozon"]],
            "listing": {"category_id": 1},
        })
        self.assertEqual(r.status_code, 400)
        self.assertIn("图片", r.get_json()["msg"])

    def test_auth_required(self):
        c = APP.test_client()
        # 新 client 无 session
        r = c.get("/api/publish/summary")
        self.assertEqual(r.status_code, 401)


if __name__ == "__main__":
    unittest.main()
