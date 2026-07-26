"""TikTok Shop 适配器契约测试（全离线：拦截模块级 requests，不发生真实外呼）。
覆盖：签名固定向量、请求结构（签名/头/排序 body）、订单映射与分页、库存推送、
发货回传、结算归集、限流退避重试、不可重试错误、未配置守卫。
运行：cd backend && python -m unittest tests.test_tiktok_adapter -v
"""
import json, os, time, unittest

os.environ.setdefault("ERP_DB", "/tmp/erp_test_tiktok_adapter.db")
os.environ.setdefault("ERP_NO_SCHED", "1")

import app.adapters.tiktok as tk  # noqa: E402
from app.adapters.tiktok import (TikTokAdapter, AdapterError, tiktok_sign,  # noqa: E402
                                 tiktok_verify_webhook, HOST, AUTH_HOST, SHIPPING_PROVIDERS)


class FakeResp:
    def __init__(self, payload=None, status=200, headers=None):
        self.status_code, self._payload = status, payload
        self.headers = headers or {}
        self.text = json.dumps(payload) if payload is not None else ""
        self.content = self.text.encode("utf-8")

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


CFG = {"app_key": "ak123", "app_secret": "ts_secret", "access_token": "tok",
       "shop_cipher": "CIPHER1", "lookback_sec": 900, "backoff_base": 0}

OK_EMPTY_SEARCH = FakeResp({"code": 0, "message": "Success",
                            "data": {"orders": [], "next_page_token": ""}})


def _order(oid, sku_prices, **over):
    o = {"id": oid, "status": "AWAITING_SHIPMENT",
         "buyer_email": "buyer@ttshop.example", "paid_time": 1760000100,
         "payment": {"currency": "USD",
                     "total_amount": f"{sum(p for _, p in sku_prices):.2f}"},
         "recipient_address": {
             "name": "John Smith", "address_line1": "123 Main St", "address_line2": "Apt 4",
             "district_info": [{"address_name": "Los Angeles"}, {"address_name": "California"}],
             "postal_code": "90001", "region_code": "US"},
         "line_items": [{"seller_sku": s, "sale_price": f"{p:.2f}"} for s, p in sku_prices]}
    o.update(over)
    return o


class TestTikTokAdapter(unittest.TestCase):
    def setUp(self):
        self.fake = FakeRequests()
        self._orig = tk.requests
        tk.requests = self.fake
        self.adp = TikTokAdapter({"id": 1, "code": "TT01", "name": "TikTok 美区店",
                                  "adapter": "tiktok", "config_json": json.dumps(CFG)})

    def tearDown(self):
        tk.requests = self._orig

    # ---------- 1. 签名正确性（固定输入 → 固定输出，离线断言） ----------
    def test_01_sign_fixed_vector(self):
        params = {"app_key": "ak123", "timestamp": 1760000000,
                  "shop_cipher": "CIPHER1", "page_size": 50}
        body = '{"order_status":"AWAITING_SHIPMENT"}'
        sig = tiktok_sign("ts_secret", "/order/202309/orders/search", params, body)
        self.assertEqual(sig, "08924046aa7abbb9f32cc3caccd1074d4e7bba8c17c7b570b195e8a277dd8661")
        # sign 与 access_token 不参与签名
        self.assertEqual(tiktok_sign("ts_secret", "/order/202309/orders/search",
                                     {**params, "sign": "X", "access_token": "Y"}, body), sig)
        # 密钥不同 → 结果不同；十六进制小写 64 位
        other = tiktok_sign("other", "/order/202309/orders/search", params, body)
        self.assertEqual(other, "729606be0a0ee6e416215583ad4091287b57b9c6e49737816f19aaed1036ebb6")
        self.assertNotEqual(sig, other)
        self.assertEqual(sig, sig.lower())
        self.assertEqual(len(sig), 64)

    # ---------- 2. 请求结构：URL/公共参数/token 头/排序 body/签名自洽 ----------
    def test_02_request_structure(self):
        self.fake.add("POST", "/order/202309/orders/search", OK_EMPTY_SEARCH)
        self.adp.fetch_new_orders()
        call = self.fake.calls[0]
        self.assertEqual(call["url"], HOST + "/order/202309/orders/search")
        p = call["params"]
        for k in ("app_key", "timestamp", "shop_cipher", "sign"):
            self.assertIn(k, p)
        self.assertEqual(p["app_key"], "ak123")
        self.assertEqual(p["shop_cipher"], "CIPHER1")
        self.assertEqual(call["headers"]["x-tts-access-token"], "tok")
        body = call["data"].decode("utf-8")
        # body JSON 按 key 排序且无空格（与签名原文一致）
        self.assertEqual(body, json.dumps(json.loads(body), separators=(",", ":"), sort_keys=True))
        self.assertIn('"order_status":"AWAITING_SHIPMENT"', body)
        self.assertIn('"update_time_ge":', body)
        # 用请求中的参数重算签名必须与发送的 sign 一致（契约自洽）
        self.assertEqual(p["sign"], tiktok_sign("ts_secret", "/order/202309/orders/search", p, body))

    # ---------- 3. 订单字段映射（国际地址 / line_items 聚合 / 币种） ----------
    def test_03_order_mapping(self):
        o = _order("576461413038785752", [("SKU-A", 19.99), ("SKU-A", 19.99), ("SKU-B", 20.00)])
        self.fake.add("POST", "/order/202309/orders/search",
                      FakeResp({"code": 0, "data": {"orders": [o], "next_page_token": ""}}))
        rows = self.adp.fetch_new_orders()
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r["platform_no"], "576461413038785752")
        self.assertEqual(r["buyer"], "buyer@ttshop.example")
        self.assertEqual(r["receiver"], "John Smith")
        self.assertEqual(r["address"],
                         "123 Main St, Apt 4, Los Angeles, California, 90001, US")
        self.assertEqual(r["region"], "US")
        self.assertEqual(r["paid_at"], 1760000100.0)
        self.assertEqual(r["currency"], "USD")
        self.assertEqual(r["amount"], 59.98)
        items = {i["sku"]: i for i in r["items"]}
        self.assertEqual(items["SKU-A"]["qty"], 2)          # 一件一行 → 按 sku 聚合
        self.assertEqual(items["SKU-A"]["price"], 19.99)
        self.assertEqual(items["SKU-B"]["qty"], 1)
        # full_address 存在时优先整体使用
        o2 = _order("1", [("S", 1.0)])
        o2["recipient_address"]["full_address"] = "Unit 7, 88 Orchard Rd, Singapore 238801"
        self.fake._routes.clear()
        self.fake.add("POST", "/order/202309/orders/search",
                      FakeResp({"code": 0, "data": {"orders": [o2], "next_page_token": ""}}))
        self.assertEqual(self.adp.fetch_new_orders()[0]["address"],
                         "Unit 7, 88 Orchard Rd, Singapore 238801")

    # ---------- 4. page_token 分页拉全 ----------
    def test_04_pagination(self):
        p1 = FakeResp({"code": 0, "data": {"orders": [_order("A1", [("S", 1.0)]),
                                                      _order("A2", [("S", 1.0)])],
                                           "next_page_token": "PT2"}})
        p2 = FakeResp({"code": 0, "data": {"orders": [_order("A3", [("S", 1.0)])],
                                           "next_page_token": ""}})
        self.fake.add("POST", "/order/202309/orders/search", [p1, p2])
        rows = self.adp.fetch_new_orders()
        self.assertEqual([r["platform_no"] for r in rows], ["A1", "A2", "A3"])
        self.assertEqual(len(self.fake.calls), 2)
        self.assertNotIn("page_token", self.fake.calls[0]["params"])   # 首页不带
        self.assertEqual(self.fake.calls[1]["params"]["page_token"], "PT2")

    # ---------- 5. 库存推送：sku 反查索引 + 按商品分组 update + 未知 sku 跳过 ----------
    def test_05_push_inventory(self):
        idx1 = FakeResp({"code": 0, "data": {
            "products": [{"id": "P100", "skus": [{"id": "S100", "seller_sku": "ERP-A"}]}],
            "next_page_token": "NX"}})
        idx2 = FakeResp({"code": 0, "data": {
            "products": [{"id": "P200", "skus": [{"id": "S200", "seller_sku": "ERP-B"},
                                                 {"id": "S201", "seller_sku": "ERP-C"}]}],
            "next_page_token": ""}})
        self.fake.add("POST", "/product/202309/products/search", [idx1, idx2])
        self.fake.add("POST", "/inventory/update", FakeResp({"code": 0, "data": {}}))
        r = self.adp.push_inventory({"ERP-A": 5, "ERP-B": 0, "ERP-C": 12, "NOPE": 3})
        self.assertEqual(r, {"ok": True, "count": 3, "skipped": ["NOPE"]})
        upd = [c for c in self.fake.calls if "/inventory/update" in c["url"]]
        self.assertEqual(len(upd), 2)                        # 按 product_id 分组批量
        by_pid = {c["url"].split("/products/")[1].split("/")[0]:
                  json.loads(c["data"].decode()) for c in upd}
        self.assertEqual(by_pid["P100"]["skus"],
                         [{"id": "S100", "inventory": [{"quantity": 5}]}])
        self.assertEqual({s["id"] for s in by_pid["P200"]["skus"]}, {"S200", "S201"})
        self.assertIn({"id": "S200", "inventory": [{"quantity": 0}]}, by_pid["P200"]["skus"])

    # ---------- 6. 发货回传：取 package → ship（tracking + provider）；无包裹报错 ----------
    def test_06_notify_shipment(self):
        self.fake.add("GET", "/fulfillment/202309/orders/TT-9/packages",
                      FakeResp({"code": 0, "data": {"packages": [{"id": "PKG777"}]}}))
        self.fake.add("POST", "/packages/PKG777/ship", FakeResp({"code": 0, "data": {}}))
        r = self.adp.notify_shipment("TT-9", "SF1234567890", carrier="SF")
        self.assertEqual(r, {"ok": True, "package_id": "PKG777",
                             "tracking_number": "SF1234567890"})
        ship = self.fake.calls[-1]
        self.assertIn("/fulfillment/202309/packages/PKG777/ship", ship["url"])
        body = json.loads(ship["data"].decode())
        self.assertEqual(body["handover_method"], "PICKUP")
        self.assertEqual(body["self_shipment"]["tracking_number"], "SF1234567890")
        self.assertEqual(body["self_shipment"]["shipping_provider_id"], SHIPPING_PROVIDERS["SF"])
        # 平台尚未生成包裹 → 可重试的 AdapterError
        self.fake.add("GET", "/fulfillment/202309/orders/TT-0/packages",
                      FakeResp({"code": 0, "data": {"packages": []}}))
        with self.assertRaises(AdapterError) as ctx:
            self.adp.notify_shipment("TT-0", "WB1")
        self.assertEqual(ctx.exception.code, "NO_PACKAGE")
        self.assertTrue(ctx.exception.retryable)

    # ---------- 7. 结算归集：statements 定周期 + 逐单交易费拆分 ----------
    def test_07_settlement(self):
        self.fake.add("GET", "/orders/TT1/statement_transactions", FakeResp({"code": 0, "data": {
            "statement_transactions": [
                {"type": "ORDER", "revenue_amount": "25.99", "platform_commission": "-3.90",
                 "transaction_fee": "-0.78"},
                {"type": "ORDER", "revenue_amount": "10.00", "platform_commission": "-1.10",
                 "credit_card_handling_fee": "-0.30"}]}}))
        self.fake.add("GET", "/orders/TT2/statement_transactions",
                      FakeResp({"code": 0, "data": {"statement_transactions": []}}))
        self.fake.add("GET", "/finance/202309/statements", FakeResp({"code": 0, "data": {
            "statements": [{"id": "st1", "statement_time": 1760000000,
                            "settlement_amount": "100.00", "currency": "USD"}],
            "next_page_token": ""}}))
        bill = self.adp.fetch_settlement([{"platform_no": "TT1", "amount": 35.99},
                                          {"platform_no": "TT2", "amount": 9.99}])
        self.assertEqual(bill["period"],
                         time.strftime("%Y-%m-%d", time.localtime(1760000000)))
        self.assertEqual(len(bill["lines"]), 1)              # 未出账订单 TT2 跳过
        line = bill["lines"][0]
        self.assertEqual(line["platform_no"], "TT1")
        self.assertEqual(line["amount"], 35.99)
        self.assertEqual(line["commission"], 5.0)            # 3.90 + 1.10（负值取绝对值）
        self.assertEqual(line["fee"], 1.08)                  # 0.78 + 0.30
        self.assertEqual(bill["ad_fee"], 0.0)                # TikTok 广告费走 Ads API 独立归集

    # ---------- 8. 限流退避：HTTP 429 / 业务限流码重试后成功 ----------
    def test_08_retry_then_success(self):
        cancelled = FakeResp({"code": 0, "data": {
            "orders": [{"id": "C1", "status": "CANCELLED"}], "next_page_token": ""}})
        self.fake.add("POST", "/order/202309/orders/search",
                      [FakeResp(status=429, headers={"Retry-After": "0"}),
                       FakeResp({"code": 36009001, "message": "throttled"}),
                       cancelled])
        self.assertEqual(self.adp.fetch_cancellations(), ["C1"])
        self.assertEqual(len(self.fake.calls), 3)            # 429 → 业务限流码 → 成功
        # 每次重试重新取 timestamp 并重签
        self.assertIn("sign", self.fake.calls[2]["params"])

    # ---------- 9. 退避耗尽：抛 retryable=True 的 AdapterError ----------
    def test_09_retry_exhausted(self):
        adp = TikTokAdapter({"id": 1, "code": "T", "name": "t", "adapter": "tiktok",
                             "config_json": json.dumps(dict(CFG, max_retries=1))})
        self.fake.add("POST", "/order/202309/orders/search", FakeResp(status=503))
        with self.assertRaises(AdapterError) as ctx:
            adp.fetch_new_orders()
        self.assertTrue(ctx.exception.retryable)
        self.assertEqual(ctx.exception.code, 503)
        self.assertEqual(len(self.fake.calls), 2)            # 首发 + 1 次重试
        self.assertIsInstance(ctx.exception, RuntimeError)   # 与全局错误处理兼容

    # ---------- 10. 不可重试业务错误：单次调用立即抛错并附排障提示 ----------
    def test_10_nonretryable_error(self):
        self.fake.add("POST", "/order/202309/orders/search",
                      FakeResp({"code": 105001, "message": "sign check failed"}))
        with self.assertRaises(AdapterError) as ctx:
            self.adp.fetch_new_orders()
        self.assertFalse(ctx.exception.retryable)
        self.assertEqual(ctx.exception.code, 105001)
        self.assertIn("签名错误", str(ctx.exception))
        self.assertEqual(len(self.fake.calls), 1)            # 不重试

    # ---------- 11. 未配置守卫：与渠道接入模块自检约定一致 ----------
    def test_11_unconfigured_guard(self):
        adp = TikTokAdapter({"id": 2, "code": "T2", "name": "t2", "adapter": "tiktok",
                             "config_json": "{}"})
        with self.assertRaises(NotImplementedError):
            adp.fetch_new_orders()
        with self.assertRaises(NotImplementedError):
            adp.push_inventory({"A": 1})
        with self.assertRaises(NotImplementedError):
            adp.notify_shipment("X", "WB")
        self.assertEqual(adp.fetch_cancellations(), [])      # 监控探活不抛错
        self.assertEqual(adp.platform, "tiktok")
        self.assertEqual(TikTokAdapter.REQUIRED_KEYS, ("app_key", "app_secret", "access_token"))
        self.assertEqual(len(self.fake.calls), 0)            # 守卫先于任何外呼

    # ---------- 12. token 刷新：授权域名 / 成功轮换 / 失败抛错 ----------
    def test_12_refresh_token(self):
        adp = TikTokAdapter({"id": 1, "code": "TT01", "name": "t", "adapter": "tiktok",
                             "config_json": json.dumps(dict(CFG, refresh_token="OLD-RT"))})
        self.fake.add("GET", "/api/v2/token/refresh", FakeResp({"code": 0, "data": {
            "access_token": "NEW-AT", "refresh_token": "NEW-RT",
            "access_token_expire_in": 1760604800}}))
        r = adp.refresh_token()
        self.assertEqual(r, {"access_token": "NEW-AT", "refresh_token": "NEW-RT",
                             "expire_at": 1760604800})
        call = self.fake.calls[0]
        self.assertTrue(call["url"].startswith(AUTH_HOST))   # 授权域名，不走业务网关
        self.assertEqual(call["params"]["grant_type"], "refresh_token")
        self.assertEqual(call["params"]["app_key"], "ak123")
        self.assertNotIn("sign", call["params"])             # 授权接口无需业务签名
        # 刷新失败（refresh_token 已过期/被撤销）→ 不可重试错误
        self.fake._routes.clear()
        self.fake.add("GET", "/api/v2/token/refresh",
                      FakeResp({"code": 36004003, "message": "refresh_token expired"}))
        with self.assertRaises(AdapterError) as ctx:
            adp.refresh_token()
        self.assertFalse(ctx.exception.retryable)
        # 凭证缺失 → NotImplementedError 守卫
        with self.assertRaises(NotImplementedError):
            TikTokAdapter({"id": 3, "code": "T3", "name": "t", "adapter": "tiktok",
                           "config_json": "{}"}).refresh_token()

    # ---------- 13. Webhook 验签：HMAC(app_secret, app_key + body) ----------
    def test_13_webhook_verify(self):
        import hashlib as h, hmac as hm
        body = '{"type":1,"shop_id":"7495","data":{"order_id":"5766","order_status":"CANCELLED"}}'
        good = hm.new(b"ts_secret", ("ak123" + body).encode(), h.sha256).hexdigest()
        self.assertTrue(tiktok_verify_webhook("ak123", "ts_secret", body, good))
        self.assertFalse(tiktok_verify_webhook("ak123", "ts_secret", body, good[:-1] + "0"))
        self.assertFalse(tiktok_verify_webhook("ak123", "wrong", body, good))
        self.assertFalse(tiktok_verify_webhook("ak123", "ts_secret", body, None))
        self.assertFalse(tiktok_verify_webhook("ak123", "ts_secret", body + " ", good))

    # ---------- 14. 非 JSON 响应（网关 HTML 报错页等）→ 不可重试错误 ----------
    def test_14_non_json_response(self):
        self.fake.add("POST", "/order/202309/orders/search", FakeResp(payload=None, status=200))
        with self.assertRaises(AdapterError) as ctx:
            self.adp.fetch_new_orders()
        self.assertFalse(ctx.exception.retryable)
        self.assertIn("非 JSON", str(ctx.exception))
        # AdapterError 同时携带 ozon 风格的 retriable 兼容别名
        self.assertEqual(ctx.exception.retriable, ctx.exception.retryable)


if __name__ == "__main__":
    unittest.main()
