"""Amazon SP-API 适配器契约测试（全离线：拦截模块级 requests，不发生真实外呼）。
覆盖：SigV4 官方向量、LWA 缓存刷新、订单拉取（RDT/分页/映射）、Listings 库存 PATCH、
发货 Feed 三步流程、Feed XML 离线断言、结算归集、限流退避、FBA 库存、取消单、
结算报告下载、未配置守卫。
运行：cd backend && python -m unittest tests.test_amazon_adapter -v
"""
import gzip, json, os, time, unittest
from datetime import datetime

os.environ.setdefault("ERP_DB", "/tmp/erp_test_amazon_adapter.db")
os.environ.setdefault("ERP_NO_SCHED", "1")

import app.adapters.amazon as am  # noqa: E402
from app.adapters.amazon import (AmazonAdapter, AdapterError, _lwa_cache,  # noqa: E402
                                 refresh_lwa_token, sigv4_signature, sigv4_string_to_sign,
                                 sigv4_authorization_header, build_fulfillment_feed_xml,
                                 FEED_TYPES, CARRIER_CODES)


class FakeResp:
    def __init__(self, payload=None, status=200, headers=None, content=None):
        self.status_code, self._payload = status, payload
        self.headers = headers or {}
        self.text = json.dumps(payload) if payload is not None else ""
        self.content = content if content is not None else self.text.encode("utf-8")

    def json(self):
        if self._payload is None:
            raise ValueError("no json body")
        return self._payload


class FakeRequests:
    """按 (method, url片段) 注册响应；值为 list 时按序弹出（最后一个驻留），记录全部调用。"""

    def __init__(self):
        self.calls, self._routes = [], []

    def add(self, method, frag, resp):
        self._routes.append([method.upper(), frag, resp])

    def request(self, method, url, **kw):
        self.calls.append({"method": method.upper(), "url": url, **kw})
        for m, frag, resp in self._routes:
            if m in (method.upper(), "*") and frag in url:
                if isinstance(resp, list):
                    return resp.pop(0) if len(resp) > 1 else resp[0]
                return resp
        raise AssertionError(f"未注册的请求 {method} {url}")

    def post(self, url, **kw):
        return self.request("POST", url, **kw)

    def get(self, url, **kw):
        return self.request("GET", url, **kw)

    def put(self, url, **kw):
        return self.request("PUT", url, **kw)


CFG = {"lwa_client_id": "cid", "lwa_client_secret": "cs", "refresh_token": "rt-amz-test",
       "marketplace_id": "ATVPDKIKX0DER", "seller_id": "SELLER1", "region": "na",
       "backoff_base": 0, "lookback_sec": 1800}
LWA_OK = {"access_token": "Atza|LWA-T", "expires_in": 3600}
RDT_OK = {"restrictedDataToken": "Atz.sprdt|RDT-T", "expiresIn": 3600}


def _shop(cfg=None):
    return {"id": 1, "code": "AMZ01", "name": "Amazon 美国店", "adapter": "amazon",
            "config_json": json.dumps(CFG if cfg is None else cfg)}


class TestAmazonAdapter(unittest.TestCase):
    def setUp(self):
        self.fake = FakeRequests()
        self._orig = am.requests
        am.requests = self.fake
        _lwa_cache.clear()
        self.fake.add("POST", "auth/o2/token", FakeResp(LWA_OK))
        self.adp = AmazonAdapter(_shop())

    def tearDown(self):
        am.requests = self._orig
        _lwa_cache.clear()

    def _token_calls(self):
        return [c for c in self.fake.calls if "auth/o2/token" in c["url"]]

    # ---------- 1. SigV4 签名正确性（AWS 官方文档测试向量，离线断言） ----------
    def test_01_sigv4_official_vector(self):
        sts, signed = sigv4_string_to_sign(
            "GET", "iam.amazonaws.com", "/", {"Action": "ListUsers", "Version": "2010-05-08"},
            {"content-type": "application/x-www-form-urlencoded; charset=utf-8",
             "x-amz-date": "20150830T123600Z"},
            "", "20150830T123600Z", "us-east-1", "iam")
        self.assertEqual(signed, "content-type;host;x-amz-date")
        sig = sigv4_signature("wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY",
                              "20150830T123600Z", "us-east-1", "iam", sts)
        self.assertEqual(sig, "5d672d79c15b13162d9279b0855cfba6789a8edb4c82c400e06b5924a6f2b5d7")
        hdr = sigv4_authorization_header(
            "AKIDEXAMPLE", "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY",
            "GET", "iam.amazonaws.com", "/", {"Action": "ListUsers", "Version": "2010-05-08"},
            {"content-type": "application/x-www-form-urlencoded; charset=utf-8",
             "x-amz-date": "20150830T123600Z"},
            "", "20150830T123600Z", "us-east-1", "iam")
        self.assertIn("Credential=AKIDEXAMPLE/20150830/us-east-1/iam/aws4_request", hdr)
        self.assertTrue(hdr.endswith(f"Signature={sig}"))

    # ---------- 2. LWA 刷新：缓存命中 / 过期重取 / 失败抛错 ----------
    def test_02_lwa_cache_refresh(self):
        t1 = refresh_lwa_token("cid", "cs", "rt-amz-test", session=self.fake)
        t2 = refresh_lwa_token("cid", "cs", "rt-amz-test", session=self.fake)
        self.assertEqual((t1, t2), ("Atza|LWA-T", "Atza|LWA-T"))
        self.assertEqual(len(self._token_calls()), 1)         # 第二次命中缓存
        _lwa_cache["rt-amz-test"]["exp"] = time.time() - 1    # 人为过期 → 重取
        refresh_lwa_token("cid", "cs", "rt-amz-test", session=self.fake)
        self.assertEqual(len(self._token_calls()), 2)
        self.fake._routes.insert(0, ["POST", "auth/o2/token",
                                     FakeResp({"error": "invalid_grant"})])
        _lwa_cache.clear()
        with self.assertRaises(RuntimeError):
            refresh_lwa_token("cid", "cs", "rt-bad", session=self.fake)

    # ---------- 3. 抓单：RDT 换取 / NextToken 分页 / 字段映射 ----------
    def test_03_fetch_orders_rdt_pagination_mapping(self):
        order = {"AmazonOrderId": "114-0001-0001",
                 "PurchaseDate": "2026-07-01T10:00:00Z",
                 "OrderTotal": {"Amount": "49.98", "CurrencyCode": "USD"},
                 "BuyerInfo": {"BuyerEmail": "x9y8@marketplace.amazon.com"},
                 "ShippingAddress": {"Name": "Jane Doe", "AddressLine1": "1 Elm Street",
                                     "AddressLine2": "Suite 5", "City": "Seattle",
                                     "StateOrRegion": "WA", "PostalCode": "98101",
                                     "CountryCode": "US"}}
        order2 = {"AmazonOrderId": "114-0001-0002", "PurchaseDate": "2026-07-01T11:00:00Z",
                  "OrderTotal": {"Amount": "10.00", "CurrencyCode": "USD"}}
        self.fake.add("POST", "restrictedDataToken", FakeResp(RDT_OK))
        self.fake.add("GET", "orderItems", FakeResp({"payload": {"OrderItems": [
            {"SellerSKU": "US-SKU-1", "QuantityOrdered": 2,
             "ItemPrice": {"Amount": "39.98", "CurrencyCode": "USD"}},
            {"SellerSKU": "US-SKU-2", "QuantityOrdered": 1,
             "ItemPrice": {"Amount": "10.00", "CurrencyCode": "USD"}}]}}))
        self.fake.add("GET", "/orders/v0/orders",
                      [FakeResp({"payload": {"Orders": [order], "NextToken": "NT1"}}),
                       FakeResp({"payload": {"Orders": [order2]}})])
        rows = self.adp.fetch_new_orders()
        self.assertEqual(len(rows), 2)
        r = rows[0]
        self.assertEqual(r["platform_no"], "114-0001-0001")
        self.assertEqual(r["buyer"], "x9y8@marketplace.amazon.com")
        self.assertEqual(r["receiver"], "Jane Doe")
        self.assertEqual(r["address"], "1 Elm Street, Suite 5, Seattle, WA, 98101, US")
        self.assertEqual(r["region"], "WA")
        self.assertEqual(r["paid_at"],
                         datetime.fromisoformat("2026-07-01T10:00:00+00:00").timestamp())
        self.assertEqual(r["amount"], 49.98)
        self.assertEqual(r["items"], [{"sku": "US-SKU-1", "qty": 2, "price": 19.99},
                                      {"sku": "US-SKU-2", "qty": 1, "price": 10.0}])
        # 请求结构：RDT 作为受限令牌调订单接口；首页带筛选参数，翻页只带 NextToken
        rdt_call = next(c for c in self.fake.calls if "restrictedDataToken" in c["url"])
        self.assertEqual(rdt_call["json"]["restrictedResources"][0]["dataElements"],
                         ["shippingAddress", "buyerInfo"])
        pages = [c for c in self.fake.calls
                 if c["url"].endswith("/orders/v0/orders") and c["method"] == "GET"]
        self.assertEqual(pages[0]["headers"]["x-amz-access-token"], "Atz.sprdt|RDT-T")
        self.assertEqual(pages[0]["params"]["OrderStatuses"], "Unshipped,PartiallyShipped")
        self.assertEqual(pages[0]["params"]["MarketplaceIds"], "ATVPDKIKX0DER")
        self.assertIn("LastUpdatedAfter", pages[0]["params"])
        self.assertEqual(pages[1]["params"].get("NextToken"), "NT1")

    # ---------- 4. RDT 无权限（403）自动降级为普通令牌 ----------
    def test_04_rdt_fallback(self):
        self.fake.add("POST", "restrictedDataToken",
                      FakeResp({"errors": [{"code": "Unauthorized",
                                            "message": "no PII role"}]}, status=403))
        self.fake.add("GET", "orderItems", FakeResp({"payload": {"OrderItems": []}}))
        self.fake.add("GET", "/orders/v0/orders", FakeResp({"payload": {"Orders": [
            {"AmazonOrderId": "114-0002-0001", "PurchaseDate": "2026-07-02T00:00:00Z",
             "OrderTotal": {"Amount": "5.00", "CurrencyCode": "USD"}}]}}))
        rows = self.adp.fetch_new_orders()
        self.assertEqual(rows[0]["buyer"], "amazon-buyer")   # 无 PII → 占位
        self.assertEqual(rows[0]["address"], "")
        page = next(c for c in self.fake.calls if c["url"].endswith("/orders/v0/orders"))
        self.assertEqual(page["headers"]["x-amz-access-token"], "Atza|LWA-T")  # 降级 LWA

    # ---------- 5. FBM 库存：Listings PATCH 请求结构 / FBA 名单跳过 ----------
    def test_05_push_inventory_listings_patch(self):
        self.fake.add("PATCH", "/listings/2021-08-01/items/", FakeResp({"status": "ACCEPTED"}))
        adp = AmazonAdapter(_shop(dict(CFG, fba_skus=["FBA-1"])))
        r = adp.push_inventory({"US-SKU-1": 30, "US SKU/2": 0, "FBA-1": 99})
        self.assertEqual(r, {"ok": True, "count": 2, "failed": [], "skipped": ["FBA-1"]})
        patches = [c for c in self.fake.calls if c["method"] == "PATCH"]
        self.assertEqual(len(patches), 2)                    # FBA SKU 不推送
        c0 = next(c for c in patches if "US-SKU-1" in c["url"])
        self.assertIn("/listings/2021-08-01/items/SELLER1/US-SKU-1", c0["url"])
        self.assertEqual(c0["params"]["marketplaceIds"], "ATVPDKIKX0DER")
        patch = c0["json"]["patches"][0]
        self.assertEqual(patch["op"], "replace")
        self.assertEqual(patch["path"], "/attributes/fulfillment_availability")
        self.assertEqual(patch["value"],
                         [{"fulfillment_channel_code": "DEFAULT", "quantity": 30}])
        # 特殊字符 SKU 必须 URL 编码
        c1 = next(c for c in patches if "US%20SKU%2F2" in c["url"])
        self.assertEqual(c1["json"]["patches"][0]["value"][0]["quantity"], 0)
        # 缺 seller_id → 明确报错
        adp2 = AmazonAdapter(_shop({k: v for k, v in CFG.items() if k != "seller_id"}))
        with self.assertRaises(AdapterError) as ctx:
            adp2.push_inventory({"A": 1})
        self.assertEqual(ctx.exception.code, "MissingSellerId")

    # ---------- 6. 库存推送部分失败：不阻断整体，failed 列表返回 ----------
    def test_06_push_inventory_partial_failure(self):
        self.fake.add("PATCH", "BAD-SKU",
                      FakeResp({"errors": [{"code": "InvalidInput",
                                            "message": "unknown sku"}]}, status=400))
        self.fake.add("PATCH", "/listings/2021-08-01/items/", FakeResp({"status": "ACCEPTED"}))
        r = self.adp.push_inventory({"GOOD-1": 5, "BAD-SKU": 7, "GOOD-2": 9})
        self.assertFalse(r["ok"])
        self.assertEqual(r["count"], 2)
        self.assertEqual(r["failed"], ["BAD-SKU"])

    # ---------- 7. 发货回传：Feed 三步（createDocument → PUT 上传 → createFeed） ----------
    def test_07_notify_shipment_feed_three_steps(self):
        self.fake.add("POST", "/feeds/2021-06-30/documents",
                      FakeResp({"feedDocumentId": "FD-1",
                                "url": "https://upload.example/presigned-put"}))
        self.fake.add("PUT", "upload.example", FakeResp(status=200))
        self.fake.add("POST", "/feeds/2021-06-30/feeds", FakeResp({"feedId": "FEED-9"}))
        r = self.adp.notify_shipment("114-0001-0001", "SF1234567", carrier="SF")
        self.assertEqual(r, {"ok": True, "feed_id": "FEED-9", "document_id": "FD-1"})
        put = next(c for c in self.fake.calls if c["method"] == "PUT")
        xml = put["data"].decode("utf-8")
        self.assertIn("<AmazonOrderID>114-0001-0001</AmazonOrderID>", xml)
        self.assertIn("<ShipperTrackingNumber>SF1234567</ShipperTrackingNumber>", xml)
        self.assertIn("<CarrierCode>SF Express</CarrierCode>", xml)   # 本地码 SF → 官方码
        self.assertEqual(put["headers"]["Content-Type"], "text/xml; charset=UTF-8")
        feed = next(c for c in self.fake.calls
                    if c["url"].endswith("/feeds/2021-06-30/feeds"))
        self.assertEqual(feed["json"], {"feedType": "POST_ORDER_FULFILLMENT_DATA",
                                        "marketplaceIds": ["ATVPDKIKX0DER"],
                                        "inputFeedDocumentId": "FD-1"})
        # 上传失败（预签名 url 过期等）→ 可重试错误
        self.fake._routes = [r_ for r_ in self.fake._routes if r_[1] != "upload.example"]
        self.fake.add("PUT", "upload.example", FakeResp(status=403))
        with self.assertRaises(AdapterError) as ctx:
            self.adp.notify_shipment("114-0001-0002", "WB2")
        self.assertEqual(ctx.exception.code, "UploadFailed")
        self.assertTrue(ctx.exception.retryable)

    # ---------- 8. Feed XML 离线断言（固定输入 → 固定输出 + 转义 + 自定义承运商） ----------
    def test_08_fulfillment_feed_xml(self):
        xml = build_fulfillment_feed_xml("MID1", "114-000-111", "SF123<&>", "SF Express",
                                         ship_date="2026-07-01T00:00:00Z")
        self.assertIn("<MerchantIdentifier>MID1</MerchantIdentifier>", xml)
        self.assertIn("<FulfillmentDate>2026-07-01T00:00:00Z</FulfillmentDate>", xml)
        self.assertIn("<ShipperTrackingNumber>SF123&lt;&amp;&gt;</ShipperTrackingNumber>", xml)
        self.assertIn("<CarrierCode>SF Express</CarrierCode>", xml)
        self.assertTrue(xml.startswith('<?xml version="1.0" encoding="UTF-8"?>'))
        self.assertIn("<MessageType>OrderFulfillment</MessageType>", xml)
        # 非官方承运商走 CarrierName 自定义
        xml2 = build_fulfillment_feed_xml("MID1", "114-000-112", "WB", "极兔速递",
                                          ship_date="2026-07-01T00:00:00Z")
        self.assertIn("<CarrierName>极兔速递</CarrierName>", xml2)
        self.assertNotIn("<CarrierCode>", xml2)
        self.assertEqual(CARRIER_CODES["YANWEN"], "Yanwen")

    # ---------- 9. 结算归集：Principal/Commission/FBA 费拆分 + 退款冲减 + 广告费 ----------
    def test_09_settlement_aggregation(self):
        def money(v):
            return {"CurrencyAmount": v, "CurrencyCode": "USD"}
        ship1 = {"AmazonOrderId": "114-0001-0001", "ShipmentItemList": [{
            "ItemChargeList": [{"ChargeType": "Principal", "ChargeAmount": money(100.0)},
                               {"ChargeType": "Tax", "ChargeAmount": money(8.25)}],
            "ItemFeeList": [{"FeeType": "Commission", "FeeAmount": money(-15.0)},
                            {"FeeType": "FBAPerUnitFulfillmentFee", "FeeAmount": money(-3.5)},
                            {"FeeType": "ShippingChargeback", "FeeAmount": money(-1.5)}]}]}
        ship2 = {"AmazonOrderId": "114-0001-0002", "ShipmentItemList": [{
            "ItemChargeList": [{"ChargeType": "Principal", "ChargeAmount": money(20.0)}],
            "ItemFeeList": [{"FeeType": "Commission", "FeeAmount": money(-3.0)}]}]}
        refund1 = {"AmazonOrderId": "114-0001-0001", "ShipmentItemAdjustmentList": [{
            "ItemChargeAdjustmentList": [{"ChargeType": "Principal",
                                          "ChargeAmount": money(-20.0)}],
            "ItemFeeAdjustmentList": [{"FeeType": "Commission", "FeeAmount": money(3.0)}]}]}
        self.fake.add("GET", "/finances/v0/financialEvents", [
            FakeResp({"payload": {"FinancialEvents": {
                "ShipmentEventList": [ship1],
                "ProductAdsPaymentEventList": [{"transactionValue": money(-12.34)}]},
                "NextToken": "FNT"}}),
            FakeResp({"payload": {"FinancialEvents": {
                "ShipmentEventList": [ship2], "RefundEventList": [refund1]}}})])
        bill = self.adp.fetch_settlement([])
        self.assertEqual(bill["ad_fee"], 12.34)
        lines = {l["platform_no"]: l for l in bill["lines"]}
        # ord1：Principal 100 - 退款 20 = 80；佣金 15 + 退款调整 |3| = 18；FBA 3.5 + 1.5 = 5
        self.assertEqual(lines["114-0001-0001"],
                         {"platform_no": "114-0001-0001", "amount": 80.0,
                          "commission": 18.0, "fee": 5.0})
        self.assertEqual(lines["114-0001-0002"],
                         {"platform_no": "114-0001-0002", "amount": 20.0,
                          "commission": 3.0, "fee": 0.0})
        # 分页请求结构：首页 PostedAfter 窗口，翻页只带 NextToken
        pages = [c for c in self.fake.calls if "financialEvents" in c["url"]]
        self.assertIn("PostedAfter", pages[0]["params"])
        self.assertEqual(pages[1]["params"], {"NextToken": "FNT"})

    # ---------- 10. 限流退避：429 Retry-After 重试成功 / 耗尽抛可重试错误 ----------
    def test_10_retry_backoff(self):
        ok = FakeResp({"payload": {"Orders": []}})
        self.fake.add("GET", "/orders/v0/orders",
                      [FakeResp(status=429, headers={"Retry-After": "0",
                                                     "x-amzn-RateLimit-Limit": "0.0167"}),
                       FakeResp(status=503), ok])
        self.assertEqual(self.adp.fetch_cancellations(), [])
        orders_calls = [c for c in self.fake.calls if "/orders/v0/orders" in c["url"]]
        self.assertEqual(len(orders_calls), 3)               # 429 → 503 → 成功
        # 重试耗尽
        adp = AmazonAdapter(_shop(dict(CFG, max_retries=1)))
        self.fake._routes = [r for r in self.fake._routes if "financialEvents" not in r[1]]
        self.fake.add("GET", "/finances/v0/financialEvents", FakeResp(status=429))
        with self.assertRaises(AdapterError) as ctx:
            adp.fetch_settlement([])
        self.assertTrue(ctx.exception.retryable)
        self.assertEqual(ctx.exception.code, "QuotaExceeded")
        self.assertIsInstance(ctx.exception, RuntimeError)
        # 4xx 业务错误不重试、不可重试
        self.fake.add("GET", "/tokens/x", None)  # 占位保持路由表非空
        self.fake.add("GET", "/fba/inventory/v1/summaries",
                      FakeResp({"errors": [{"code": "InvalidInput",
                                            "message": "bad marketplace"}]}, status=400))
        n0 = len(self.fake.calls)
        with self.assertRaises(AdapterError) as ctx2:
            self.adp.get_fba_inventory()
        self.assertFalse(ctx2.exception.retryable)
        self.assertEqual(ctx2.exception.code, "InvalidInput")
        self.assertEqual(len([c for c in self.fake.calls[n0:]
                              if "summaries" in c["url"]]), 1)

    # ---------- 11. FBA 库存扩展方法：summaries 分页归集 ----------
    def test_11_get_fba_inventory(self):
        self.fake.add("GET", "/fba/inventory/v1/summaries", [
            FakeResp({"payload": {"inventorySummaries": [
                {"sellerSku": "FBA-1", "totalQuantity": 120, "inventoryDetails": {
                    "fulfillableQuantity": 100, "inboundShippedQuantity": 15,
                    "reservedQuantity": {"totalReservedQuantity": 5}}}]},
                "pagination": {"nextToken": "PGT"}}),
            FakeResp({"payload": {"inventorySummaries": [
                {"sellerSku": "FBA-2", "totalQuantity": 8}]}})])
        inv = self.adp.get_fba_inventory()
        self.assertEqual(inv["FBA-1"], {"fulfillable": 100, "inbound": 15,
                                        "reserved": 5, "total": 120})
        self.assertEqual(inv["FBA-2"], {"fulfillable": 0, "inbound": 0,
                                        "reserved": 0, "total": 8})
        pages = [c for c in self.fake.calls if "summaries" in c["url"]]
        self.assertEqual(pages[0]["params"]["granularityType"], "Marketplace")
        self.assertEqual(pages[0]["params"]["granularityId"], "ATVPDKIKX0DER")
        self.assertEqual(pages[1]["params"]["nextToken"], "PGT")

    # ---------- 12. 取消单：OrderStatuses=Canceled 窗口拉取 ----------
    def test_12_fetch_cancellations(self):
        self.fake.add("GET", "/orders/v0/orders", FakeResp({"payload": {"Orders": [
            {"AmazonOrderId": "114-0009-0001"}, {"AmazonOrderId": "114-0009-0002"}]}}))
        self.assertEqual(self.adp.fetch_cancellations(),
                         ["114-0009-0001", "114-0009-0002"])
        call = self.fake.calls[-1]
        self.assertEqual(call["params"]["OrderStatuses"], "Canceled")
        self.assertIn("LastUpdatedAfter", call["params"])
        # 未配置凭证 → 静默空列表（渠道监控探活约定）
        self.assertEqual(AmazonAdapter(_shop({})).fetch_cancellations(), [])

    # ---------- 13. 结算报告：列取已生成报告 → 下载 → GZIP 解压 ----------
    def test_13_fetch_report_settlement(self):
        self.fake.add("GET", "/reports/2021-06-30/documents/RD-1",
                      FakeResp({"reportDocumentId": "RD-1", "url": "https://doc.example/d1",
                                "compressionAlgorithm": "GZIP"}))
        self.fake.add("GET", "/reports/2021-06-30/reports",
                      FakeResp({"reports": [{"reportId": "R-1",
                                             "reportDocumentId": "RD-1"}]}))
        self.fake.add("GET", "doc.example",
                      FakeResp(content=gzip.compress("settlement-id\tamount\n123\t9.99\n"
                                                     .encode("utf-8"))))
        r = self.adp.fetch_report("settlement", "", "")
        self.assertEqual(r["document_id"], "RD-1")
        self.assertIn("123\t9.99", r["content"])
        listing = next(c for c in self.fake.calls
                       if c["url"].endswith("/reports/2021-06-30/reports"))
        self.assertEqual(listing["params"]["reportTypes"],
                         "GET_V2_SETTLEMENT_REPORT_DATA_FLAT_FILE_V2")
        # 平台尚未生成结算报告 → content=None 不报错
        self.fake._routes = [r_ for r_ in self.fake._routes
                             if r_[1] != "/reports/2021-06-30/reports"]
        self.fake.add("GET", "/reports/2021-06-30/reports", FakeResp({"reports": []}))
        self.assertEqual(self.adp.fetch_report("settlement", "", ""),
                         {"document_id": None, "content": None})

    # ---------- 14. 未配置守卫 + 官方常量（与渠道模块/共享测试约定一致） ----------
    def test_14_unconfigured_guard_and_constants(self):
        adp = AmazonAdapter(_shop({}))
        with self.assertRaises(NotImplementedError):
            adp.fetch_new_orders()
        with self.assertRaises(NotImplementedError):
            adp.push_inventory({})
        with self.assertRaises(NotImplementedError):
            adp.fetch_settlement([])
        with self.assertRaises(NotImplementedError):
            adp.fetch_report("settlement", "", "")
        with self.assertRaises(NotImplementedError):
            adp.get_fba_inventory()
        self.assertEqual(adp.fetch_cancellations(), [])
        self.assertEqual(len(self.fake.calls), 0)            # 守卫先于任何外呼
        self.assertEqual(FEED_TYPES["fulfillment"], "POST_ORDER_FULFILLMENT_DATA")
        self.assertEqual(AmazonAdapter.REQUIRED_KEYS,
                         ("lwa_client_id", "lwa_client_secret", "refresh_token", "marketplace_id"))

    # ---------- 15. 普通报表：createReport → 轮询 DONE → 下载；FATAL 报错 ----------
    def test_15_fetch_report_create_poll_download(self):
        self.fake.add("POST", "/reports/2021-06-30/reports", FakeResp({"reportId": "R-9"}))
        self.fake.add("GET", "/reports/2021-06-30/reports/R-9",
                      [FakeResp({"processingStatus": "IN_QUEUE"}),
                       FakeResp({"processingStatus": "IN_PROGRESS"}),
                       FakeResp({"processingStatus": "DONE", "reportDocumentId": "RD-9"})])
        self.fake.add("GET", "/reports/2021-06-30/documents/RD-9",
                      FakeResp({"reportDocumentId": "RD-9", "url": "https://doc.example/d9"}))
        self.fake.add("GET", "doc.example", FakeResp(content=b"sku\tqty\nUS-SKU-1\t3\n"))
        r = self.adp.fetch_report("orders", "2026-07-01T00:00:00Z", "2026-07-02T00:00:00Z")
        self.assertEqual(r["document_id"], "RD-9")
        self.assertIn("US-SKU-1\t3", r["content"])           # 无 GZIP 时原文返回
        create = next(c for c in self.fake.calls
                      if c["method"] == "POST" and c["url"].endswith("/reports"))
        self.assertEqual(create["json"]["reportType"],
                         "GET_FLAT_FILE_ALL_ORDERS_DATA_BY_LAST_UPDATE_GENERAL")
        self.assertEqual(create["json"]["marketplaceIds"], ["ATVPDKIKX0DER"])
        self.assertEqual(create["json"]["dataStartTime"], "2026-07-01T00:00:00Z")
        polls = [c for c in self.fake.calls if c["url"].endswith("/reports/R-9")]
        self.assertEqual(len(polls), 3)                      # IN_QUEUE → IN_PROGRESS → DONE
        # 平台生成失败 → 不可重试错误
        self.fake._routes = [r_ for r_ in self.fake._routes if "R-9" not in r_[1]]
        self.fake.add("GET", "/reports/2021-06-30/reports/R-9",
                      FakeResp({"processingStatus": "FATAL"}))
        with self.assertRaises(AdapterError) as ctx:
            self.adp.fetch_report("orders", "", "")
        self.assertEqual(ctx.exception.code, "FATAL")
        self.assertFalse(ctx.exception.retryable)

    # ---------- 16. 时间转换工具：ISO8601 ↔ epoch（多格式/往返一致） ----------
    def test_16_time_helpers(self):
        from app.adapters.amazon import _iso_to_epoch, _epoch_to_iso
        self.assertEqual(_iso_to_epoch("2026-07-01T10:00:00Z"),
                         datetime.fromisoformat("2026-07-01T10:00:00+00:00").timestamp())
        # 带时区偏移（日本站 PurchaseDate 常见 +09:00）
        self.assertEqual(_iso_to_epoch("2026-07-01T19:00:00+09:00"),
                         _iso_to_epoch("2026-07-01T10:00:00Z"))
        self.assertEqual(_epoch_to_iso(0), "1970-01-01T00:00:00Z")
        ts = 1760000000
        self.assertEqual(_iso_to_epoch(_epoch_to_iso(ts)), float(ts))   # 往返一致
        self.assertAlmostEqual(_iso_to_epoch(""), time.time(), delta=5) # 空值兜底当前时间
        self.assertAlmostEqual(_iso_to_epoch("not-a-date"), time.time(), delta=5)


if __name__ == "__main__":
    unittest.main()
