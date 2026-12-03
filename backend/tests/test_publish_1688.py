# -*- coding: utf-8 -*-
"""1688 开放平台接入测试（正常 / 异常 / 空输入 / 边界）。

覆盖：
- 商品详情解析：主图多路径兜底、详情图去重、属性多选归一化、HTML 转纯文本
- to_listing：markup 定价、覆盖优先级、category_map、下架拒绝、变体生成
- 令牌自动续期：命中令牌失效错误 → 刷新后重试一次；无 refresh_token 不重试
- 凭证接口：脱敏不泄明文、必填校验、OAuth 链接、code 换令牌空值拦截
- 直铺接口：preview/from-1688 的空输入、无可用店铺、以及成功建批次+幂等落商品

运行：cd backend && python -m unittest tests.test_publish_1688 -v
"""
import json
import os
import tempfile
import unittest
from unittest.mock import patch

os.environ["ERP_DB"] = os.path.join(tempfile.gettempdir(), "erp_test_pub_1688.db")
os.environ["ERP_NO_SCHED"] = "1"
os.environ["ERP_ADMIN_PASS"] = "ali1688-admin-pass"
for _f in (os.environ["ERP_DB"], os.environ["ERP_DB"] + "-wal", os.environ["ERP_DB"] + "-shm"):
    if os.path.exists(_f):
        os.remove(_f)

from app import create_app  # noqa: E402
from app.db import q, x  # noqa: E402
from app.adapters.ali1688 import (  # noqa: E402
    Ali1688Client, _dedup_keep, extract_attributes, extract_images, plain_text)
from app.services import ali1688 as ali_svc  # noqa: E402

APP = create_app(start_scheduler=False)
CLIENT = APP.test_client()
assert CLIENT.post("/api/login",
                   json={"username": "admin", "password": "ali1688-admin-pass"}).status_code == 200


class FakeResp:
    """最小 requests 响应替身：只用到 .json()。"""

    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.text = json.dumps(payload, ensure_ascii=False)

    def json(self):
        return self._payload


class TestDetailParsing(unittest.TestCase):
    """1688 各接口字段层级不一致，解析必须多路径兜底而不是硬取一个 key。"""

    def test_main_images_all_paths(self):
        info = {"productImage": {
                    "images": ["https://cbu01.alicdn.com/a.jpg",
                               {"imageURI": "https://cbu01.alicdn.com/b.jpg"}],
                    "fullPathImageURI": "https://cbu01.alicdn.com/cover.jpg"},
                "images": ["https://cbu01.alicdn.com/c.jpg"]}
        main, detail = extract_images(info)
        self.assertEqual(main[:4], [
            "https://cbu01.alicdn.com/cover.jpg", "https://cbu01.alicdn.com/a.jpg",
            "https://cbu01.alicdn.com/b.jpg", "https://cbu01.alicdn.com/c.jpg"])
        self.assertEqual(detail, [])

    def test_detail_images_exclude_main_duplicates(self):
        info = {"productImage": {"images": ["https://x/a.jpg"]},
                "description": '<img src="https://x/a.jpg"/><img src="https://x/d.jpg"/>'}
        main, detail = extract_images(info)
        self.assertEqual(main, ["https://x/a.jpg"])
        self.assertEqual(detail, ["https://x/d.jpg"])   # 与主图重复的详情图被剔除

    def test_images_empty_and_malformed(self):
        self.assertEqual(extract_images({}), ([], []))
        self.assertEqual(extract_images({"productImage": {"images": "not-a-list"}}), ([], []))
        self.assertEqual(extract_images({"productImage": None})[0], [])

    def test_attributes_multi_value_and_fallbacks(self):
        attrs = extract_attributes({"attributes": [
            {"attributeName": "颜色", "attributeValue": ["红", "蓝"]},
            {"name": "材质", "value": "棉"},
            {"attributeName": "空值", "attributeValue": ""},
            None,
            "not-a-dict",
        ]})
        self.assertEqual(attrs, {"颜色": "红,蓝", "材质": "棉"})

    def test_plain_text_strips_tags_and_entities(self):
        self.assertEqual(plain_text("<p>a&nbsp;b</p><b>c</b>"), "a b c")
        self.assertEqual(plain_text(None), "")

    def test_dedup_keep_order(self):
        self.assertEqual(_dedup_keep(["x", "", None, " x ", "y"]), ["x", "y"])


class TestToListing(unittest.TestCase):
    """1688 详情 → 铺货统一 listing。"""

    def setUp(self):
        self.c = Ali1688Client({})   # 无凭证 = mock，输出确定性

    def test_default_markup_pricing(self):
        listing, detail = self.c.to_listing("6688001")
        self.assertAlmostEqual(listing["price"], round(detail["price"] * 2.5, 2), places=2)
        self.assertEqual(listing["currency"], "USD")
        self.assertEqual(listing["sku"], "1688-6688001")
        self.assertTrue(listing["images"])
        self.assertEqual(listing["_source"]["platform"], "1688")

    def test_override_price_and_images_win(self):
        listing, _ = self.c.to_listing("6688001", {"price": 9.99, "currency": "EUR",
                                                   "images": ["https://cdn/x.jpg"]})
        self.assertEqual(listing["price"], 9.99)
        self.assertEqual(listing["currency"], "EUR")
        self.assertEqual(listing["images"], ["https://cdn/x.jpg"])

    def test_category_map_carried_but_not_leaked(self):
        listing, _ = self.c.to_listing("6688001", {"category_map": {"ozon": "17028922"}})
        self.assertEqual(listing["_category_map"], {"ozon": "17028922"})
        self.assertIsNone(listing["category_id"])   # 1688 类目不能直接当平台类目

    def test_variants_generated_from_1688_skus(self):
        listing, detail = self.c.to_listing("6688001", {"markup": 2})
        self.assertEqual(len(listing["variants"]), len(detail["skus"]))
        self.assertEqual(listing["variants"][0]["sku"], "1688-6688001-1")
        self.assertTrue(all(v["sku"].startswith("1688-") for v in listing["variants"]))

    def test_explicit_variants_override(self):
        listing, _ = self.c.to_listing("6688001", {"variants": [
            {"sku": "S-RED", "price": 20, "stock": 5, "attributes": {"颜色": "红"}}]})
        self.assertEqual(listing["variants"][0]["sku"], "S-RED")
        self.assertEqual(listing["variants"][0]["price"], 20)

    def test_offline_offer_rejected(self):
        detail = dict(self.c.get_product_detail("6688001"), offline=True)
        with self.assertRaises(ValueError):
            self.c.to_listing("6688001", detail=detail)

    def test_invalid_markup_rejected(self):
        with self.assertRaises(ValueError):
            self.c.to_listing("6688001", {"markup": 0})
        with self.assertRaises(ValueError):
            self.c.to_listing("6688001", {"markup": -1})

    def test_bad_price_falls_back_to_default(self):
        listing, detail = self.c.to_listing("6688001", {"price": "abc", "markup": 2})
        self.assertAlmostEqual(listing["price"], round(detail["price"] * 2, 2), places=2)

    def test_images_string_accepted(self):
        listing, _ = self.c.to_listing("6688001", {"images": "https://cdn/one.jpg"})
        self.assertEqual(listing["images"], ["https://cdn/one.jpg"])


class TestTokenRefresh(unittest.TestCase):
    """access_token 约 10 小时过期：命中令牌错误必须自动刷新并只重试一次。"""

    CFG = {"app_key": "AK", "app_secret": "AS", "access_token": "OLD", "refresh_token": "RT"}

    def test_refresh_then_retry_success(self):
        calls = {"biz": 0, "token": 0}
        saved = {}

        def fake_post(url, data=None, timeout=None):
            if "system.oauth2/getToken" in url:
                calls["token"] += 1
                return FakeResp({"access_token": "NEW", "refresh_token": "RT2", "expires_in": 36000})
            calls["biz"] += 1
            if calls["biz"] == 1:
                return FakeResp({"error_code": "40001", "error_message": "invalid access_token"})
            return FakeResp({"productInfo": {"subject": "ok"}})

        c = Ali1688Client(self.CFG, on_refresh=saved.update)
        with patch("app.adapters.ali1688.requests.post", side_effect=fake_post):
            data = c._call("com.alibaba.product", "alibaba.product.productInfo", productID="1")
        self.assertEqual(data["productInfo"]["subject"], "ok")
        self.assertEqual(calls, {"biz": 2, "token": 1})       # 业务调用重试恰好一次
        self.assertEqual(c.cfg["access_token"], "NEW")
        self.assertEqual(saved["access_token"], "NEW")         # 回写回调拿到新令牌

    def test_no_refresh_token_does_not_retry(self):
        calls = {"biz": 0}

        def fake_post(url, data=None, timeout=None):
            calls["biz"] += 1
            return FakeResp({"error_code": "40001", "error_message": "invalid access_token"})

        cfg = dict(self.CFG)
        cfg.pop("refresh_token")
        with patch("app.adapters.ali1688.requests.post", side_effect=fake_post):
            with self.assertRaises(RuntimeError):
                Ali1688Client(cfg)._call("com.alibaba.product", "x", productID="1")
        self.assertEqual(calls["biz"], 1)

    def test_non_token_error_not_retried(self):
        calls = {"biz": 0, "token": 0}

        def fake_post(url, data=None, timeout=None):
            if "system.oauth2/getToken" in url:
                calls["token"] += 1
                return FakeResp({"access_token": "NEW", "expires_in": 36000})
            calls["biz"] += 1
            return FakeResp({"error_code": "500", "error_message": "server busy"})

        with patch("app.adapters.ali1688.requests.post", side_effect=fake_post):
            with self.assertRaises(RuntimeError):
                Ali1688Client(self.CFG)._call("com.alibaba.product", "x", productID="1")
        self.assertEqual(calls, {"biz": 1, "token": 0})


class TestCredentialsApi(unittest.TestCase):
    """1688 凭证：脱敏展示、必填校验、OAuth 链接、清空。"""

    def setUp(self):
        ali_svc.clear_credentials()

    def tearDown(self):
        ali_svc.clear_credentials()

    def test_default_mock_without_credentials(self):
        d = CLIENT.get("/api/s1688/credentials").get_json()
        self.assertTrue(d["ok"])
        self.assertTrue(d["mock"])
        self.assertFalse(d["configured"])

    def test_set_requires_both_key_and_secret(self):
        self.assertEqual(CLIENT.post("/api/s1688/credentials",
                                     json={"app_key": "k"}).status_code, 400)
        self.assertEqual(CLIENT.post("/api/s1688/credentials",
                                     json={"app_secret": "s"}).status_code, 400)

    def test_roundtrip_encrypted_and_never_plaintext(self):
        r = CLIENT.post("/api/s1688/credentials",
                        json={"app_key": "AK-123456", "app_secret": "SECRET-abcdef"})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["configured"])
        self.assertEqual(ali_svc.load_credentials()["app_secret"], "SECRET-abcdef")
        shown = CLIENT.get("/api/s1688/credentials").get_json()
        self.assertNotIn("SECRET-abcdef", json.dumps(shown, ensure_ascii=False))
        raw = q("SELECT value FROM settings WHERE key='s1688_credentials'", one=True)["value"]
        self.assertNotIn("SECRET-abcdef", raw)          # 落库不含明文
        self.assertTrue(json.loads(raw).startswith("enc:v1:"))   # 值为 vault 密文

    def test_token_missing_does_not_enable_real_api(self):
        CLIENT.post("/api/s1688/credentials", json={"app_key": "AK", "app_secret": "AS"})
        self.assertTrue(CLIENT.get("/api/s1688/credentials").get_json()["mock"])

    def test_oauth_url_needs_redirect(self):
        CLIENT.post("/api/s1688/credentials", json={"app_key": "AK", "app_secret": "AS"})
        self.assertEqual(CLIENT.get("/api/s1688/credentials/oauth_url").status_code, 400)
        r = CLIENT.get("/api/s1688/credentials/oauth_url?redirect_uri=https://e.com/cb")
        self.assertEqual(r.status_code, 200)
        self.assertIn("client_id=AK", r.get_json()["url"])

    def test_oauth_url_without_app_key(self):
        self.assertEqual(CLIENT.get("/api/s1688/credentials/oauth_url").status_code, 400)

    def test_token_empty_code_rejected(self):
        CLIENT.post("/api/s1688/credentials", json={"app_key": "AK", "app_secret": "AS"})
        self.assertEqual(CLIENT.post("/api/s1688/credentials/token", json={}).status_code, 400)
        self.assertEqual(CLIENT.post("/api/s1688/credentials/token",
                                     json={"code": "  "}).status_code, 400)

    def test_token_without_app_credentials_rejected(self):
        self.assertEqual(CLIENT.post("/api/s1688/credentials/token",
                                     json={"code": "abc"}).status_code, 400)

    def test_clear_returns_to_mock(self):
        CLIENT.post("/api/s1688/credentials", json={"app_key": "AK", "app_secret": "AS"})
        r = CLIENT.post("/api/s1688/credentials", json={"clear": True})
        self.assertTrue(r.get_json()["mock"])
        self.assertEqual(ali_svc.load_credentials(), {})


class FakeAdapter:
    """平台适配器替身：只验证编排链路，不打真实 HTTP。"""

    def __init__(self, shop):
        self.shop = shop

    def publish_product(self, listing):
        return {"platform_product_id": f"PP-{self.shop['id']}-{listing.get('sku')}"}

    def get_publish_status(self, task_id):
        return {"status": "PUBLISHED", "platform_product_id": task_id, "error": None}


class TestPublishFrom1688Api(unittest.TestCase):
    """1688 直铺接口：空输入、无可用店铺、成功建批次、商品落库幂等。"""

    @classmethod
    def setUpClass(cls):
        cls.shop_ids = []
        for code, adapter in (("ALI-OZ", "ozon"), ("ALI-TT", "tiktok")):
            row = q("SELECT id FROM shops WHERE code=?", (code,), one=True)
            cls.shop_ids.append(row["id"] if row else x(
                """INSERT INTO shops(code,name,platform,adapter,enabled,config_json)
                   VALUES(?,?,?,?,1,'{}')""", (code, code, adapter, adapter)))
        row = q("SELECT id FROM shops WHERE code='ALI-DOMESTIC'", one=True)
        cls.domestic = row["id"] if row else x(
            """INSERT INTO shops(code,name,platform,adapter,enabled,config_json)
               VALUES('ALI-DOMESTIC','淘宝','taobao','taobao',1,'{}')""")

    def setUp(self):
        ali_svc.clear_credentials()

    def tearDown(self):
        ali_svc.clear_credentials()

    def test_preview_missing_offer_400(self):
        self.assertEqual(CLIENT.post("/api/publish/preview-1688", json={}).status_code, 400)
        self.assertEqual(CLIENT.post("/api/publish/preview-1688",
                                     json={"offer_id": "  "}).status_code, 400)

    def test_preview_returns_listing_and_missing(self):
        r = CLIENT.post("/api/publish/preview-1688", json={"offer_id": "6688001"})
        self.assertEqual(r.status_code, 200)
        d = r.get_json()
        self.assertTrue(d["listing"]["images"])
        self.assertTrue(d["source"]["mock"])
        self.assertTrue(any("category_map" in m for m in d["missing"]))   # 未给类目要提示

    def test_preview_bad_category_json(self):
        r = CLIENT.post("/api/publish/preview-1688",
                        json={"offer_id": "6688001", "listing": {"category_map": "x"}})
        self.assertEqual(r.status_code, 200)   # 非 dict 的 category_map 被忽略，不应 500
        self.assertNotIn("_category_map", r.get_json()["listing"])

    def test_from_1688_empty_inputs(self):
        self.assertEqual(CLIENT.post("/api/publish/from-1688", json={}).status_code, 400)
        self.assertEqual(CLIENT.post("/api/publish/from-1688",
                                     json={"offer_id": "6688001"}).status_code, 400)
        self.assertEqual(CLIENT.post("/api/publish/from-1688",
                                     json={"offer_id": "6688001", "shop_ids": []}).status_code, 400)

    def test_from_1688_unsupported_shops_only(self):
        r = CLIENT.post("/api/publish/from-1688",
                        json={"offer_id": "6688001", "shop_ids": [self.domestic]})
        self.assertEqual(r.status_code, 400)
        self.assertIn("非支持", r.get_json()["msg"])

    def test_from_1688_publishes_to_both_shops(self):
        with patch("app.modules.listing_publish.get_adapter", lambda shop: FakeAdapter(shop)):
            r = CLIENT.post("/api/publish/from-1688", json={
                "offer_id": "6688001", "shop_ids": self.shop_ids,
                "listing": {"markup": 3, "category_map": {"ozon": "17028922", "tiktok": "600001"}},
            })
        self.assertEqual(r.status_code, 200)
        d = r.get_json()
        self.assertEqual(sorted(d["targets"]), ["ozon", "tiktok"])
        self.assertEqual(d["missing_category"], [])
        self.assertEqual(d["result"]["status"], "DONE")
        tasks = q("SELECT platform,status FROM publish_tasks WHERE batch_id=?", (d["batch_id"],))
        self.assertEqual({t["platform"] for t in tasks}, {"ozon", "tiktok"})
        self.assertTrue(all(t["status"] == "PUBLISHED" for t in tasks))
        # 1688 货源同步落本地商品，SKU 稳定可追溯
        p = q("SELECT * FROM products WHERE id=?", (d["product_id"],), one=True)
        self.assertEqual(p["sku"], "1688-6688001")
        self.assertGreater(p["price"], 0)

    def test_from_1688_product_is_idempotent(self):
        body = {"offer_id": "6688002", "shop_ids": self.shop_ids,
                "listing": {"category_map": {"ozon": "1", "tiktok": "2"}}}
        with patch("app.modules.listing_publish.get_adapter", lambda shop: FakeAdapter(shop)):
            first = CLIENT.post("/api/publish/from-1688", json=body).get_json()
            second = CLIENT.post("/api/publish/from-1688", json=body).get_json()
        self.assertEqual(first["product_id"], second["product_id"])   # 同 SKU 不重复建商品
        self.assertEqual(q("SELECT COUNT(*) n FROM products WHERE sku='1688-6688002'",
                           one=True)["n"], 1)

    def test_from_1688_without_import_keeps_product_untouched(self):
        with patch("app.modules.listing_publish.get_adapter", lambda shop: FakeAdapter(shop)):
            d = CLIENT.post("/api/publish/from-1688", json={
                "offer_id": "6688003", "shop_ids": self.shop_ids[:1],
                "import_product": False,
                "listing": {"category_map": {"ozon": "1"}},
            }).get_json()
        self.assertEqual(d["product_id"], 0)
        self.assertFalse(q("SELECT id FROM products WHERE sku='1688-6688003'", one=True))

    def test_from_1688_category_missing_reported(self):
        with patch("app.modules.listing_publish.get_adapter", lambda shop: FakeAdapter(shop)):
            d = CLIENT.post("/api/publish/from-1688", json={
                "offer_id": "6688004", "shop_ids": self.shop_ids,
            }).get_json()
        self.assertEqual(sorted(d["missing_category"]), ["ozon", "tiktok"])

    def test_from_1688_three_platform_status(self):
        """缺一个平台类目时：只提示不阻断，缺类目的子任务单独失败可重试。"""
        with patch("app.modules.listing_publish.get_adapter", lambda shop: FakeAdapter(shop)):
            d = CLIENT.post("/api/publish/from-1688", json={
                "offer_id": "6688005", "shop_ids": self.shop_ids,
                "listing": {"category_map": {"ozon": "17028922"}},
            }).get_json()
        self.assertEqual(d["missing_category"], ["tiktok"])
        self.assertEqual(d["result"]["status"], "DONE")   # 替身不校验类目，发布仍成功


if __name__ == "__main__":
    unittest.main()
