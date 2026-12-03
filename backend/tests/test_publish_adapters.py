# -*- coding: utf-8 -*-
"""4 个境外平台 publish_product 契约测试（正常/异常/空输入/边界）。

全部用 unittest.mock 拦截 HTTP，不发真实请求；验证：
- 统一 listing → 各平台 body 字段映射与签名
- 幂等键（offer_id / seller_sku / model_sku）
- 异步任务（Ozon task_id / Amazon feedId）与同步商品 ID（TikTok/Shopee）
- 空输入/非法价格/缺类目/无图片拒绝
- 状态查询 get_publish_status 的终态映射
运行：cd backend && python -m unittest tests.test_publish_adapters -v
"""
import json
import os
import unittest
from unittest.mock import patch, MagicMock

os.environ.setdefault("ERP_DB", "/tmp/erp_test_publish.db")
os.environ.setdefault("ERP_NO_SCHED", "1")

from app.adapters.ozon import OzonAdapter, AdapterError as OzonErr
from app.adapters.amazon import AmazonAdapter, AdapterError as AmazonErr
from app.adapters.tiktok import TikTokAdapter, AdapterError as TikTokErr
from app.adapters import shopee as shopee_mod
from app.adapters.shopee import ShopeeAdapter


def shop(adapter, cfg):
    return {"id": 1, "code": "T1", "name": "测试店", "platform": adapter,
            "adapter": adapter, "enabled": 1, "config_json": json.dumps(cfg)}


def base_listing(**over):
    d = {
        "sku": "SKU-001", "name": "测试商品 USB-C 线", "description": "高品质数据线",
        "category_id": 12345, "price": 19.9, "currency": "USD",
        "images": ["https://img.example.com/1.jpg", "https://img.example.com/2.jpg"],
        "brand": "TestBrand", "weight": 0.3, "stock": 50,
        "attributes": {"color": "red"},
    }
    d.update(over)
    return d


class FakeResp:
    def __init__(self, payload=None, status=200, headers=None, content=None):
        self.status_code = status
        self._payload = {} if payload is None else payload
        self.headers = headers or {}
        self.text = json.dumps(self._payload)
        self.content = content if content is not None else self.text.encode()

    def json(self):
        return self._payload


# ============================================================ Ozon
class TestOzonPublish(unittest.TestCase):
    def setUp(self):
        self.ad = OzonAdapter(shop("ozon", {"client_id": "123", "api_key": "key"}))

    def test_publish_success(self):
        with patch.object(self.ad, "_call", return_value={"result": {"task_id": "task-9"}}) as m:
            r = self.ad.publish_product(base_listing(currency="RUB"))
        self.assertEqual(r["status"], "SUBMITTED")
        self.assertEqual(r["task_id"], "task-9")
        path, body = m.call_args[0]
        self.assertEqual(path, "/v2/products/import")
        item = body["items"][0]
        self.assertEqual(item["offer_id"], "SKU-001")       # 幂等键
        self.assertEqual(item["category_id"], 12345)
        self.assertEqual(item["currency_code"], "RUB")
        self.assertEqual(len(item["images"]), 2)            # file_name + index
        self.assertEqual(item["images"][1]["index"], 1)
        self.assertEqual(item["skus"][0]["stock"], 50)

    def test_publish_rejected_sync_error(self):
        with patch.object(self.ad, "_call", return_value={
                "result": {"errors": [{"code": "InvalidCategory", "message": "类目不存在"}]}}):
            with self.assertRaises(OzonErr):
                self.ad.publish_product(base_listing())

    def test_publish_empty_listing(self):
        for bad in ({}, {"sku": "X"}, {"name": "X"}, {"sku": "X", "name": "N"}):
            with self.assertRaises(OzonErr, msg=f"应拒绝 {bad}"):
                self.ad.publish_product(bad)

    def test_publish_bad_price_and_missing_category(self):
        with self.assertRaises(OzonErr):
            self.ad.publish_product(base_listing(price=-1))
        with self.assertRaises(OzonErr):
            self.ad.publish_product(base_listing(price="abc"))
        with self.assertRaises(OzonErr):
            self.ad.publish_product(base_listing(category_id=0))

    def test_publish_multi_variant(self):
        listing = base_listing(variants=[
            {"sku": "SKU-R", "price": 20, "stock": 10, "attributes": {"color": "red"}},
            {"sku": "SKU-B", "price": 21, "stock": 5, "attributes": {"color": "blue"}},
        ])
        with patch.object(self.ad, "_call", return_value={"result": {"task_id": "t"}}) as m:
            self.ad.publish_product(listing)
        item = m.call_args[0][1]["items"][0]
        self.assertEqual(len(item["skus"]), 2)
        self.assertEqual(item["skus"][1]["sku"], "SKU-B")

    def test_status_mapping(self):
        for state, expect in (("finished", "PUBLISHED"), ("failed", "FAILED"),
                              ("running", "PROCESSING")):
            with patch.object(self.ad, "_call", return_value={"result": {"state": state}}):
                r = self.ad.get_publish_status("t")
            self.assertEqual(r["status"], expect)


# ============================================================ Amazon
class TestAmazonPublish(unittest.TestCase):
    def setUp(self):
        self.ad = AmazonAdapter(shop("amazon", {
            "lwa_client_id": "cid", "lwa_client_secret": "sec", "refresh_token": "rt",
            "marketplace_id": "ATVPDKIKX0DER", "seller_id": "SELLER1", "region": "na",
        }))

    def test_publish_success(self):
        feed_resp = {"feedId": "feed-1", "uploadDocument": {
            "uploadDocumentId": "doc-1", "url": "https://s3.example.com/upload"}}
        with patch.object(self.ad, "_call", return_value=feed_resp) as call, \
             patch("app.adapters.amazon.requests.put", return_value=FakeResp(status=200)) as put:
            r = self.ad.publish_product(base_listing())
        self.assertEqual(r["status"], "SUBMITTED")
        self.assertEqual(r["task_id"], "feed-1")
        self.assertEqual(call.call_args[0][0], "POST")
        self.assertEqual(call.call_args[0][1], "/feeds/2021-06-30/feeds")
        body = call.call_args[1]["body"]
        self.assertEqual(body["feedType"], "JSON_LISTINGS_FEED")
        self.assertEqual(body["marketplaceIds"], ["ATVPDKIKX0DER"])
        # 上传正文验证
        payload = json.loads(put.call_args[1]["data"])
        self.assertEqual(payload["messages"][0]["attributes"]["sku"], "SKU-001")
        self.assertEqual(payload["messages"][0]["attributes"]["item_name"][0]["value"], "测试商品 USB-C 线")

    def test_publish_upload_failure(self):
        feed_resp = {"feedId": "f", "uploadDocument": {"url": "https://s3.example.com/u"}}
        with patch.object(self.ad, "_call", return_value=feed_resp), \
             patch("app.adapters.amazon.requests.put", return_value=FakeResp(status=500)):
            with self.assertRaises(AmazonErr):
                self.ad.publish_product(base_listing())

    def test_publish_empty_and_invalid(self):
        for bad in ({}, {"sku": "X"}, {"name": "N"}, base_listing(price=0), base_listing(price="x")):
            with self.assertRaises(AmazonErr):
                self.ad.publish_product(bad)

    def test_status_mapping(self):
        for st, expect in (("DONE", "PUBLISHED"), ("FATAL", "FAILED"),
                           ("CANCELLED", "FAILED"), ("IN_PROGRESS", "PROCESSING")):
            with patch.object(self.ad, "_call", return_value={"processingStatus": st}):
                r = self.ad.get_publish_status("f")
            self.assertEqual(r["status"], expect)


# ============================================================ TikTok
class TestTikTokPublish(unittest.TestCase):
    def setUp(self):
        self.ad = TikTokAdapter(shop("tiktok", {
            "app_key": "ak", "app_secret": "as", "access_token": "tk", "shop_cipher": "cipher",
        }))

    def test_publish_success_without_image_upload(self):
        # 传非 http 的 uri（已上传过）跳过 upload
        listing = base_listing(images=["uri-already-uploaded"])
        with patch.object(self.ad, "_call", return_value={"data": {"product_id": "P-123"}}) as m:
            r = self.ad.publish_product(listing)
        self.assertEqual(r["platform_product_id"], "P-123")
        self.assertEqual(r["status"], "SUBMITTED")
        path, body = m.call_args[0][1], m.call_args[1]["body"]
        self.assertEqual(path, "/product/202309/products")
        self.assertEqual(body["skus"][0]["seller_sku"], "SKU-001")   # 幂等键
        self.assertEqual(body["images"][0]["uri"], "uri-already-uploaded")
        self.assertEqual(body["skus"][0]["price"]["tax_exclusive_price"], 19.9)

    def test_publish_uploads_http_images(self):
        def side(method, path, body=None, **kw):
            if "images" in path and "upload" in path:
                return {"data": {"images": [{"uri": "uploaded-uri"}]}}
            return {"data": {"product_id": "P-2"}}
        with patch.object(self.ad, "_call", side_effect=side) as m:
            r = self.ad.publish_product(base_listing())
        self.assertEqual(r["platform_product_id"], "P-2")
        self.assertTrue(any("upload" in c[0][1] for c in m.call_args_list))

    def test_publish_empty_and_invalid(self):
        for bad in ({}, {"sku": "X"}, {"name": "N"}, base_listing(category_id=0),
                    base_listing(images=[]), base_listing(price=-1)):
            with self.assertRaises(TikTokErr):
                self.ad.publish_product(bad)

    def test_publish_no_product_id(self):
        with patch.object(self.ad, "_call", return_value={"code": 105001, "message": "签名错误"}):
            with self.assertRaises(TikTokErr):
                self.ad.publish_product(base_listing(images=["uri-x"]))


# ============================================================ Shopee
class TestShopeePublish(unittest.TestCase):
    def setUp(self):
        self.ad = ShopeeAdapter(shop("shopee", {
            "partner_id": "pid", "partner_key": "pkey", "shop_id": "sid", "access_token": "tok",
        }))

    def test_publish_success(self):
        with patch.object(self.ad, "_call", return_value={"item_id": 99001}) as m:
            r = self.ad.publish_product(base_listing(currency="MYR"))
        self.assertEqual(r["platform_product_id"], "99001")
        self.assertEqual(r["status"], "SUBMITTED")
        path = m.call_args[0][0]
        body = m.call_args[1]["body"]
        self.assertEqual(path, "/api/v2/product/add")
        self.assertEqual(body["item_sku"], "SKU-001")     # 幂等键
        self.assertEqual(body["model_list"][0]["model_sku"], "SKU-001")
        self.assertEqual(body["weight"], 300)              # kg → g
        self.assertEqual(body["category_id"], 12345)

    def test_publish_multi_variant_quantity(self):
        listing = base_listing(variants=[
            {"sku": "SKU-R", "price": 20, "stock": 8},
            {"sku": "SKU-B", "price": 21, "stock": 7},
        ])
        with patch.object(self.ad, "_call", return_value={"item_id": 1}) as m:
            self.ad.publish_product(listing)
        body = m.call_args[1]["body"]
        self.assertEqual(body["quantity"], 15)
        self.assertEqual(len(body["model_list"]), 2)

    def test_publish_empty_and_invalid(self):
        for bad in ({}, {"sku": "X"}, {"name": "N"}, base_listing(category_id=0),
                    base_listing(images=[]), base_listing(price=-2)):
            with self.assertRaises(RuntimeError):
                self.ad.publish_product(bad)

    def test_sign_real(self):
        # 固定输入 → 固定输出，确保签名不是占位符
        sig = shopee_mod.shopee_sign("123", "/api/v2/product/add", 1700000000, "secret", "tok", "456")
        self.assertEqual(len(sig), 64)
        self.assertEqual(sig, shopee_mod.shopee_sign("123", "/api/v2/product/add", 1700000000, "secret", "tok", "456"))
        self.assertNotEqual(sig, "GENERATE_SIGN_HERE")


if __name__ == "__main__":
    unittest.main()
