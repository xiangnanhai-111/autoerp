# -*- coding: utf-8 -*-
"""Ozon Seller API 适配器契约测试。

环境无外网：全部用 unittest.mock 拦截 app.adapters.ozon.requests.post，
用逼真的 Ozon 官方响应 JSON fixtures 验证——请求头凭证、URL/body 契约、
分页循环、字段映射、429 退避重试、FBS/FBO 切换、结算归集、取消单解析。
运行：cd backend && python -m unittest tests.test_ozon_adapter -v
"""
import json
import os
import unittest
from unittest.mock import patch

os.environ.setdefault("ERP_DB", "/tmp/erp_test_ozon.db")
os.environ.setdefault("ERP_NO_SCHED", "1")

from app.adapters.ozon import (  # noqa: E402
    OzonAdapter, AdapterError, OZON_API_BASE, OZON_MARKETS, PAGE_LIMIT,
    EP_FBS_UNFULFILLED, EP_FBS_LIST, EP_FBS_GET, EP_FBO_LIST, EP_STOCKS,
    EP_SHIP, EP_FINANCE, EP_WAREHOUSES, EP_LABEL, EP_RETURNS, EP_PRODUCT_LIST,
    OZON_STATUS_MAP, map_status, estimate_fbs_fees, _parse_iso, _iso,
)

API_KEY = "a1b2c3d4-e5f6-7890-abcd-ef0123456789"


def make_shop(**cfg_extra):
    cfg = {"client_id": "123456", "api_key": API_KEY, "warehouse_id": 22334455}
    cfg.update(cfg_extra)
    return {"id": 1, "code": "OZ01", "name": "Ozon跨境主店", "platform": "ozon",
            "adapter": "ozon", "enabled": 1, "config_json": json.dumps(cfg)}


class FakeResp:
    """requests.Response 替身：暴露适配器用到的 status_code/headers/json()/text/content。"""

    def __init__(self, payload=None, status=200, headers=None, content=None):
        self.status_code = status
        self._payload = {} if payload is None else payload
        self.headers = headers or {}
        self.text = json.dumps(self._payload, ensure_ascii=False)
        self.content = content if content is not None else self.text.encode("utf-8")

    def json(self):
        if isinstance(self.content, (bytes, bytearray)) and \
                self.content.startswith(b"%PDF"):
            raise ValueError("binary body is not JSON")
        return self._payload


class PostRecorder:
    """按序回放响应队列，并完整记录每次 requests.post 的 url/body/headers。"""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, url, json=None, headers=None, timeout=None):
        self.calls.append({"url": url, "body": json, "headers": headers,
                           "timeout": timeout})
        if not self.responses:
            raise AssertionError("适配器发起了超出预期的 HTTP 调用: " + url)
        return self.responses.pop(0)


# ---------------------------------------------------------------------------
# 逼真 fixtures（字段结构对齐 Ozon Seller API 官方响应示例）
# ---------------------------------------------------------------------------
FBS_POSTING = {
    "posting_number": "57195475-0050-3",
    "order_id": 559293114,
    "order_number": "57195475-0050",
    "status": "awaiting_packaging",
    "delivery_method": {"id": 21321684811000,
                        "name": "Ozon Логистика курьеру, Москва",
                        "warehouse_id": 22334455, "warehouse": "Основной склад",
                        "tpl_provider": "Ozon Логистика"},
    "tracking_number": "",
    "in_process_at": "2026-07-24T08:15:30Z",
    "shipment_date": "2026-07-27T10:00:00Z",
    "addressee": {"name": "Иванов Иван Петрович", "phone": ""},
    "customer": {
        "customer_id": 67098383, "name": "Иванов Иван Петрович",
        "address": {"country": "Россия", "region": "Московская область",
                    "city": "Москва", "district": "ЦАО",
                    "address_tail": "ул. Ленина, д. 10, кв. 5",
                    "zip_code": "101000", "latitude": 55.7558, "longitude": 37.6173},
    },
    "analytics_data": {"region": "Московская область", "city": "Москва",
                       "delivery_type": "PVZ", "is_premium": False,
                       "payment_type_group_name": "Карты оплаты",
                       "warehouse_id": 22334455, "warehouse": "Основной склад"},
    "products": [
        {"price": "1490.00", "offer_id": "SKU-USB-C-01",
         "name": "Кабель USB Type-C 2m", "sku": 185479045,
         "quantity": 2, "mandatory_mark": [], "currency_code": "RUB"},
        {"price": "990.00", "offer_id": "SKU-MOUSE-02",
         "name": "Мышь беспроводная", "sku": 185479099,
         "quantity": 1, "mandatory_mark": [], "currency_code": "RUB"},
    ],
    "financial_data": {"cluster_from": "Москва", "cluster_to": "Москва"},
    "requirements": {"products_requiring_gtd": [],
                     "products_requiring_country": []},
}

FBS_POSTING_DELIVER = dict(FBS_POSTING, posting_number="61003111-0001-1",
                           status="awaiting_deliver")
FBS_POSTING_SHIPPED = dict(FBS_POSTING, posting_number="61003111-0002-1",
                           status="delivering")   # 已在途，抓单必须排除

FBO_POSTING = {
    "posting_number": "16965409-0014-1",
    "order_id": 254665467,
    "order_number": "16965409-0014",
    "status": "awaiting_packaging",
    "created_at": "2026-07-23T11:38:48Z",
    "in_process_at": "2026-07-23T11:39:10Z",
    "analytics_data": {"region": "Санкт-Петербург", "city": "Санкт-Петербург",
                       "delivery_type": "Courier", "warehouse_name": "ХОРУГВИНО",
                       "warehouse_id": 17717042026000},
    "products": [
        {"price": "2590.00", "offer_id": "SKU-LAMP-07",
         "name": "Лампа настольная LED", "sku": 254665467,
         "quantity": 1, "currency_code": "RUB"},
    ],
    "financial_data": {},
}

FINANCE_PAGE_1 = {"result": {
    "operations": [
        {   # 销售应计：货款 + 佣金(负) + 物流服务费(负)
            "operation_id": 11401182187840,
            "operation_type": "OperationAgentDeliveredToCustomer",
            "operation_date": "2026-07-20 14:22:11",
            "operation_type_name": "Доставка покупателю",
            "type": "orders",
            "accruals_for_sale": 1500.0,
            "sale_commission": -225.0,
            "amount": 1168.5,
            "delivery_charge": 0, "return_delivery_charge": 0,
            "posting": {"delivery_schema": "FBS",
                        "posting_number": "57195475-0050-3",
                        "order_date": "2026-07-18 09:10:00",
                        "warehouse_id": 22334455},
            "items": [{"name": "Кабель USB Type-C 2m", "sku": 185479045}],
            "services": [
                {"name": "MarketplaceServiceItemDirectFlowTrans", "price": -76.5},
                {"name": "MarketplaceServiceItemDelivToCustomer", "price": -30.0},
            ],
        },
        {   # 整店营销扣费：无票号 → 归集 ad_fee
            "operation_id": 11401182187841,
            "operation_type": "OperationMarketplaceMarketingActionCost",
            "operation_type_name": "Услуги продвижения товаров",
            "type": "services",
            "accruals_for_sale": 0, "sale_commission": 0, "amount": -120.0,
            "posting": {"delivery_schema": "", "posting_number": "",
                        "order_date": ""},
            "items": [], "services": [],
        },
        {   # 不在本次对账订单集合内的票 → 必须被过滤
            "operation_id": 11401182187842,
            "operation_type": "OperationAgentDeliveredToCustomer",
            "type": "orders",
            "accruals_for_sale": 9999.0, "sale_commission": -999.0, "amount": 9000.0,
            "posting": {"delivery_schema": "FBS",
                        "posting_number": "99999999-0001-1"},
            "items": [], "services": [],
        },
    ],
    "page_count": 2, "row_count": 4,
}}

FINANCE_PAGE_2 = {"result": {
    "operations": [
        {
            "operation_id": 11401182187900,
            "operation_type": "OperationAgentDeliveredToCustomer",
            "type": "orders",
            "accruals_for_sale": 800.0, "sale_commission": -96.0, "amount": 684.0,
            "posting": {"delivery_schema": "FBS",
                        "posting_number": "61003111-0001-1"},
            "items": [],
            "services": [{"name": "MarketplaceServiceItemDropoffPVZ",
                          "price": -20.0}],
        },
    ],
    "page_count": 2, "row_count": 4,
}}


def unfulfilled_page(postings):
    return {"result": {"postings": postings, "count": len(postings)}}


class TestOzonAdapter(unittest.TestCase):

    # ------------------------- 认证与凭证 -------------------------
    def test_auth_headers_and_base_url(self):
        """每个请求都必须带 Client-Id / Api-Key 头，URL 打到官方基址。"""
        rec = PostRecorder([FakeResp(unfulfilled_page([FBS_POSTING]))])
        with patch("app.adapters.ozon.requests.post", rec):
            OzonAdapter(make_shop()).fetch_new_orders()
        call = rec.calls[0]
        self.assertEqual(call["url"], OZON_API_BASE + EP_FBS_UNFULFILLED)
        self.assertTrue(call["url"].startswith("https://api-seller.ozon.ru"))
        self.assertEqual(call["headers"]["Client-Id"], "123456")
        self.assertEqual(call["headers"]["Api-Key"], API_KEY)
        self.assertEqual(call["headers"]["Content-Type"], "application/json")

    def test_missing_credentials_raises_not_implemented(self):
        """缺 client_id/api_key 必须在发起 HTTP 前抛 NotImplementedError（生态契约：核心静默跳过未配置店铺）。"""
        shop = make_shop()
        shop["config_json"] = json.dumps({"client_id": "", "api_key": ""})
        rec = PostRecorder([])       # 队列为空：一旦发请求即断言失败
        with patch("app.adapters.ozon.requests.post", rec):
            with self.assertRaises(NotImplementedError) as ctx:
                OzonAdapter(shop).fetch_new_orders()
        self.assertIn("client_id", str(ctx.exception))
        self.assertEqual(rec.calls, [])

    # ------------------------- FBS 抓单 -------------------------
    def test_fbs_order_field_mapping(self):
        """posting_number→platform_no、addressee→买家、国际地址拼接、
        products→items[sku,qty,price]、币种 RUB、in_process_at→paid_at。"""
        rec = PostRecorder([FakeResp(unfulfilled_page([FBS_POSTING]))])
        with patch("app.adapters.ozon.requests.post", rec):
            orders = OzonAdapter(make_shop()).fetch_new_orders()
        self.assertEqual(len(orders), 1)
        o = orders[0]
        self.assertEqual(o["platform_no"], "57195475-0050-3")
        self.assertEqual(o["buyer"], "Иванов Иван Петрович")
        self.assertEqual(o["receiver"], "Иванов Иван Петрович")
        self.assertEqual(o["address"], "Россия, Московская область, Москва, "
                                       "ул. Ленина, д. 10, кв. 5, 101000")
        self.assertEqual(o["region"], "Московская область")
        self.assertEqual(o["currency"], "RUB")
        self.assertEqual(o["fulfillment"], "fbs")
        self.assertEqual(o["paid_at"], _parse_iso("2026-07-24T08:15:30Z"))
        self.assertGreater(o["paid_at"], 1_700_000_000)     # 确认真的转成了 epoch 秒
        self.assertEqual(o["amount"], 3970.0)               # 1490*2 + 990
        self.assertEqual(o["items"], [
            {"sku": "SKU-USB-C-01", "qty": 2, "price": 1490.0, "ozon_sku": 185479045},
            {"sku": "SKU-MOUSE-02", "qty": 1, "price": 990.0, "ozon_sku": 185479099},
        ])
        # body 契约：dir=ASC、limit、cutoff 窗口、with 附加块
        body = rec.calls[0]["body"]
        self.assertEqual(body["dir"], "ASC")
        self.assertEqual(body["limit"], PAGE_LIMIT)
        self.assertIn("cutoff_from", body["filter"])
        self.assertIn("cutoff_to", body["filter"])
        self.assertTrue(body["with"]["analytics_data"])

    def test_fbs_status_filter(self):
        """仅保留 awaiting_packaging / awaiting_deliver，排除 delivering 等在途状态。"""
        page = unfulfilled_page([FBS_POSTING, FBS_POSTING_DELIVER, FBS_POSTING_SHIPPED])
        rec = PostRecorder([FakeResp(page)])
        with patch("app.adapters.ozon.requests.post", rec):
            orders = OzonAdapter(make_shop()).fetch_new_orders()
        self.assertEqual([o["platform_no"] for o in orders],
                         ["57195475-0050-3", "61003111-0001-1"])
        self.assertEqual({o["raw_status"] for o in orders},
                         {"awaiting_packaging", "awaiting_deliver"})

    def test_fbs_pagination_offset_loop(self):
        """满页(=limit)则 offset 递增续拉，不满页停止；分页参数逐页正确。"""
        full = [dict(FBS_POSTING, posting_number=f"P-{i:05d}-1")
                for i in range(PAGE_LIMIT)]
        tail = [dict(FBS_POSTING, posting_number="P-TAIL-1")]
        rec = PostRecorder([FakeResp(unfulfilled_page(full)),
                            FakeResp(unfulfilled_page(tail))])
        with patch("app.adapters.ozon.requests.post", rec):
            orders = OzonAdapter(make_shop()).fetch_new_orders()
        self.assertEqual(len(rec.calls), 2)
        self.assertEqual(rec.calls[0]["body"]["offset"], 0)
        self.assertEqual(rec.calls[1]["body"]["offset"], PAGE_LIMIT)
        self.assertEqual(rec.calls[1]["body"]["dir"], "ASC")
        self.assertEqual(len(orders), PAGE_LIMIT + 1)
        self.assertEqual(orders[-1]["platform_no"], "P-TAIL-1")

    # ------------------------- FBO 切换 -------------------------
    def test_fbo_endpoint_switch_and_mapping(self):
        """config fulfillment=fbo 时改走 /v2/posting/fbo/list（result 直接是数组），
        地址无 PII 时回落 analytics_data 的 region/city。"""
        rec = PostRecorder([FakeResp({"result": [FBO_POSTING]})])
        with patch("app.adapters.ozon.requests.post", rec):
            orders = OzonAdapter(make_shop(fulfillment="fbo")).fetch_new_orders()
        self.assertEqual(rec.calls[0]["url"], OZON_API_BASE + EP_FBO_LIST)
        body = rec.calls[0]["body"]
        self.assertEqual(body["dir"], "ASC")
        self.assertIn("since", body["filter"])
        self.assertIn("to", body["filter"])
        self.assertEqual(len(orders), 1)
        o = orders[0]
        self.assertEqual(o["platform_no"], "16965409-0014-1")
        self.assertEqual(o["fulfillment"], "fbo")
        self.assertEqual(o["address"], "Санкт-Петербург, Санкт-Петербург")
        self.assertEqual(o["items"], [{"sku": "SKU-LAMP-07", "qty": 1,
                                       "price": 2590.0, "ozon_sku": 254665467}])
        self.assertEqual(o["amount"], 2590.0)
        self.assertEqual(o["currency"], "RUB")

    # ------------------------- 库存推送 -------------------------
    def test_push_inventory_body_and_batching(self):
        """/v2/products/stocks：offer_id+stock+warehouse_id；>100 条按批拆分。"""
        skus = {f"SKU-{i:03d}": i for i in range(150)}       # 150 条 → 2 批
        ok_batch = lambda n: FakeResp({"result": [
            {"offer_id": f"SKU-{i:03d}", "product_id": 1000 + i,
             "updated": True, "errors": []} for i in range(n)]})
        rec = PostRecorder([ok_batch(100), ok_batch(50)])
        with patch("app.adapters.ozon.requests.post", rec):
            ret = OzonAdapter(make_shop()).push_inventory(skus)
        self.assertEqual(len(rec.calls), 2)
        self.assertEqual(rec.calls[0]["url"], OZON_API_BASE + EP_STOCKS)
        b1, b2 = rec.calls[0]["body"]["stocks"], rec.calls[1]["body"]["stocks"]
        self.assertEqual((len(b1), len(b2)), (100, 50))
        self.assertEqual(b1[0], {"offer_id": "SKU-000", "stock": 0,
                                 "warehouse_id": 22334455})
        self.assertTrue(all(e["warehouse_id"] == 22334455 for e in b1 + b2))
        self.assertEqual(ret["count"], 150)
        self.assertEqual(ret["updated"], 150)
        self.assertTrue(ret["ok"])

    def test_push_inventory_collects_item_errors(self):
        """单品级失败（如 2 分钟内重复更新 TOO_MANY_REQUESTS）要收敛进 errors。"""
        rec = PostRecorder([FakeResp({"result": [
            {"offer_id": "SKU-A", "updated": True, "errors": []},
            {"offer_id": "SKU-B", "updated": False,
             "errors": [{"code": "TOO_MANY_REQUESTS",
                         "message": "too many requests"}]},
        ]})])
        with patch("app.adapters.ozon.requests.post", rec):
            ret = OzonAdapter(make_shop()).push_inventory({"SKU-A": 5, "SKU-B": 7})
        self.assertFalse(ret["ok"])
        self.assertEqual(ret["updated"], 1)
        self.assertEqual(ret["errors"][0]["offer_id"], "SKU-B")

    def test_push_inventory_fbo_skips_and_fbs_requires_warehouse(self):
        """FBO 模式不推库存（零 HTTP 调用）；FBS 缺 warehouse_id 结构化报错。"""
        rec = PostRecorder([])
        with patch("app.adapters.ozon.requests.post", rec):
            ret = OzonAdapter(make_shop(fulfillment="fbo")).push_inventory({"S": 1})
            self.assertTrue(ret["ok"])
            self.assertIn("FBO", ret["skipped"])
            with self.assertRaises(NotImplementedError) as ctx:
                OzonAdapter(make_shop(warehouse_id=0)).push_inventory({"S": 1})
        self.assertIn("warehouse_id", str(ctx.exception))
        self.assertEqual(rec.calls, [])

    # ------------------------- 发货回传 -------------------------
    def test_notify_shipment_two_step_flow(self):
        """先 /v3/posting/fbs/get 取商品行，再 /v4/posting/fbs/ship 组包发货；
        packages 用 Ozon 数字 sku（product_id）+quantity，posting_number 正确。"""
        get_resp = FakeResp({"result": {
            "posting_number": "57195475-0050-3", "status": "awaiting_packaging",
            "products": [
                {"sku": 185479045, "offer_id": "SKU-USB-C-01",
                 "quantity": 2, "price": "1490.00"},
                {"sku": 185479099, "offer_id": "SKU-MOUSE-02",
                 "quantity": 1, "price": "990.00"},
            ]}})
        ship_resp = FakeResp({"result": ["57195475-0050-3"],
                              "additional_data": []})
        rec = PostRecorder([get_resp, ship_resp])
        with patch("app.adapters.ozon.requests.post", rec):
            ret = OzonAdapter(make_shop()).notify_shipment(
                "57195475-0050-3", "OZN123456789RU", carrier="OzonLogistics")
        self.assertEqual(rec.calls[0]["url"], OZON_API_BASE + EP_FBS_GET)
        self.assertEqual(rec.calls[0]["body"]["posting_number"], "57195475-0050-3")
        self.assertEqual(rec.calls[1]["url"], OZON_API_BASE + EP_SHIP)
        ship_body = rec.calls[1]["body"]
        self.assertEqual(ship_body["posting_number"], "57195475-0050-3")
        self.assertEqual(ship_body["packages"], [{"products": [
            {"product_id": 185479045, "quantity": 2},
            {"product_id": 185479099, "quantity": 1},
        ]}])
        self.assertTrue(ret["ok"])
        self.assertEqual(ret["postings"], ["57195475-0050-3"])
        self.assertEqual(ret["waybill"], "OZN123456789RU")

    def test_notify_shipment_empty_posting_raises(self):
        """票号查无商品行（单号错/已发）：结构化报错且绝不调用 ship 端点。"""
        rec = PostRecorder([FakeResp({"result": {"posting_number": "X-1",
                                                 "products": []}})])
        with patch("app.adapters.ozon.requests.post", rec):
            with self.assertRaises(AdapterError) as ctx:
                OzonAdapter(make_shop()).notify_shipment("X-1", "WB1")
        self.assertEqual(ctx.exception.code, "empty_posting")
        self.assertEqual(len(rec.calls), 1)              # 只调了 get，没调 ship
        self.assertEqual(rec.calls[0]["url"], OZON_API_BASE + EP_FBS_GET)

    def test_fbo_pagination_offset_loop(self):
        """FBO 列表同样满页续拉：offset 逐页递增，result 数组直接消费。"""
        full = [dict(FBO_POSTING, posting_number=f"F-{i:05d}-1")
                for i in range(PAGE_LIMIT)]
        rec = PostRecorder([FakeResp({"result": full}),
                            FakeResp({"result": [FBO_POSTING]})])
        with patch("app.adapters.ozon.requests.post", rec):
            orders = OzonAdapter(make_shop(fulfillment="fbo")).fetch_new_orders()
        self.assertEqual(len(rec.calls), 2)
        self.assertEqual(rec.calls[0]["body"]["offset"], 0)
        self.assertEqual(rec.calls[1]["body"]["offset"], PAGE_LIMIT)
        self.assertEqual(len(orders), PAGE_LIMIT + 1)

    # ------------------------- 限流退避与错误 -------------------------
    def test_retry_429_exponential_backoff_then_success(self):
        """429×2 后 200：自动重试成功；退避 1s→2s 且 honor Retry-After 头。"""
        rec = PostRecorder([
            FakeResp({"code": 8, "message": "rate limited"}, status=429,
                     headers={"Retry-After": "3"}),
            FakeResp({"code": 8, "message": "rate limited"}, status=429),
            FakeResp(unfulfilled_page([FBS_POSTING])),
        ])
        with patch("app.adapters.ozon.requests.post", rec), \
                patch("time.sleep") as sleep:
            orders = OzonAdapter(make_shop()).fetch_new_orders()
        self.assertEqual(len(orders), 1)
        self.assertEqual(len(rec.calls), 3)
        delays = [c.args[0] for c in sleep.call_args_list]
        self.assertEqual(delays, [3.0, 2.0])     # max(1,RetryAfter=3) → 2^1=2

    def test_retry_exhausted_raises_retriable_error(self):
        """5xx 连续失败：共尝试 1+3 次后抛 AdapterError(retriable=True)。"""
        rec = PostRecorder([FakeResp({"message": "boom"}, status=503)] * 4)
        with patch("app.adapters.ozon.requests.post", rec), \
                patch("time.sleep") as sleep:
            with self.assertRaises(AdapterError) as ctx:
                OzonAdapter(make_shop()).fetch_new_orders()
        self.assertEqual(len(rec.calls), 4)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [1.0, 2.0, 4.0])
        self.assertTrue(ctx.exception.retriable)
        self.assertEqual(ctx.exception.http_status, 503)

    def test_business_error_400_no_retry(self):
        """4xx 业务错误（Ozon 标准错误体）：不重试、code/message 结构化透出。"""
        rec = PostRecorder([FakeResp(
            {"code": 5, "message": "POSTING_NOT_FOUND", "details": []}, status=400)])
        with patch("app.adapters.ozon.requests.post", rec), \
                patch("time.sleep") as sleep:
            with self.assertRaises(AdapterError) as ctx:
                OzonAdapter(make_shop()).notify_shipment("BAD-NO-1", "WB1")
        self.assertEqual(len(rec.calls), 1)          # 绝不重试
        sleep.assert_not_called()
        self.assertEqual(ctx.exception.code, 5)
        self.assertEqual(ctx.exception.http_status, 400)
        self.assertFalse(ctx.exception.retriable)
        self.assertIn("POSTING_NOT_FOUND", str(ctx.exception))

    # ------------------------- 结算归集 -------------------------
    def test_settlement_aggregation_and_pagination(self):
        """/v3/finance/transaction/list：跨页归集 accruals_for_sale/|sale_commission|/
        |services.price|，无票号营销费入 ad_fee，非对账集合票号被过滤。"""
        rec = PostRecorder([FakeResp(FINANCE_PAGE_1), FakeResp(FINANCE_PAGE_2)])
        order_rows = [
            {"platform_no": "57195475-0050-3", "amount": 1500.0,
             "paid_at": _parse_iso("2026-07-18T09:10:00Z")},
            {"platform_no": "61003111-0001-1", "amount": 800.0,
             "paid_at": _parse_iso("2026-07-19T12:00:00Z")},
        ]
        with patch("app.adapters.ozon.requests.post", rec):
            bill = OzonAdapter(make_shop()).fetch_settlement(order_rows)
        # 请求契约：端点、transaction_type=all、date 窗口、page 递增
        self.assertEqual(rec.calls[0]["url"], OZON_API_BASE + EP_FINANCE)
        self.assertEqual(rec.calls[0]["body"]["filter"]["transaction_type"], "all")
        self.assertIn("from", rec.calls[0]["body"]["filter"]["date"])
        self.assertEqual(rec.calls[0]["body"]["page"], 1)
        self.assertEqual(rec.calls[1]["body"]["page"], 2)
        # 归集金额
        lines = {ln["platform_no"]: ln for ln in bill["lines"]}
        self.assertEqual(set(lines), {"57195475-0050-3", "61003111-0001-1"})
        a = lines["57195475-0050-3"]
        self.assertEqual(a["amount"], 1500.0)
        self.assertEqual(a["commission"], 225.0)     # |-225|
        self.assertEqual(a["fee"], 106.5)            # |-76.5| + |-30|
        b = lines["61003111-0001-1"]
        self.assertEqual((b["amount"], b["commission"], b["fee"]),
                         (800.0, 96.0, 20.0))
        self.assertEqual(bill["ad_fee"], 120.0)      # 营销扣费 |-120|
        self.assertIn("~", bill["period"])

    def test_settlement_without_order_rows_collects_all_postings(self):
        """不传对账订单集合（全店拉账模式）：所有带票号流水均归集，不做过滤。"""
        page = {"result": {"operations":
                           FINANCE_PAGE_1["result"]["operations"],
                           "page_count": 1, "row_count": 3}}
        rec = PostRecorder([FakeResp(page)])
        with patch("app.adapters.ozon.requests.post", rec):
            bill = OzonAdapter(make_shop()).fetch_settlement([])
        pns = {ln["platform_no"] for ln in bill["lines"]}
        # 之前被过滤的 99999999-0001-1 在全店模式下必须出现
        self.assertEqual(pns, {"57195475-0050-3", "99999999-0001-1"})
        other = [ln for ln in bill["lines"]
                 if ln["platform_no"] == "99999999-0001-1"][0]
        self.assertEqual((other["amount"], other["commission"]), (9999.0, 999.0))
        self.assertEqual(bill["ad_fee"], 120.0)

    # ------------------------- 取消单 -------------------------
    def test_fetch_cancellations_filter_and_has_next(self):
        """/v3/posting/fbs/list：filter.status=cancelled；has_next 驱动 offset 翻页。"""
        page1 = FakeResp({"result": {"postings": [
            {"posting_number": "70001111-0001-1", "status": "cancelled",
             "cancellation": {"cancel_reason_id": 352,
                              "cancel_reason": "Покупатель отменил заказ",
                              "cancellation_initiator": "Клиент"}},
            {"posting_number": "70001111-0002-1", "status": "cancelled",
             "cancellation": {"cancel_reason_id": 401,
                              "cancellation_initiator": "Ozon"}},
        ], "has_next": True}})
        page2 = FakeResp({"result": {"postings": [
            {"posting_number": "70001111-0003-1", "status": "cancelled"},
        ], "has_next": False}})
        rec = PostRecorder([page1, page2])
        with patch("app.adapters.ozon.requests.post", rec):
            cancels = OzonAdapter(make_shop()).fetch_cancellations()
        self.assertEqual(rec.calls[0]["url"], OZON_API_BASE + EP_FBS_LIST)
        self.assertEqual(rec.calls[0]["body"]["filter"]["status"], "cancelled")
        self.assertEqual(rec.calls[0]["body"]["dir"], "ASC")
        self.assertEqual(rec.calls[0]["body"]["offset"], 0)
        self.assertEqual(rec.calls[1]["body"]["offset"], PAGE_LIMIT)
        self.assertEqual(cancels, ["70001111-0001-1", "70001111-0002-1",
                                   "70001111-0003-1"])

    # ------------------------- 市场常量与试算 -------------------------
    def test_ozon_markets_constant_and_fee_estimator(self):
        """OZON_MARKETS 结构完备；estimate_fbs_fees 佣金区间/尾程上下限计算正确。"""
        self.assertEqual(OZON_MARKETS["currency"], "RUB")
        comm = OZON_MARKETS["fbs_commission"]
        self.assertIn("default", comm)
        for cat, (lo, hi) in comm.items():
            self.assertTrue(0 < lo <= hi <= 30, f"{cat} 佣金区间异常")
        self.assertIn("fbs", OZON_MARKETS["warehouse_concept"])
        self.assertIn("fbo", OZON_MARKETS["warehouse_concept"])
        est = estimate_fbs_fees("electronics", 1000.0)   # 4~9.5% 佣金
        self.assertEqual((est["commission_min"], est["commission_max"]), (40.0, 95.0))
        self.assertEqual(est["acquiring"], 15.0)          # 1.5%
        self.assertEqual(est["last_mile"], 55.0)          # 5.5%，介于 20~500 之间
        self.assertEqual(est["total_min"], 110.0)
        # 尾程下限：低货值按最低 20 RUB 收
        self.assertEqual(estimate_fbs_fees("books", 100.0)["last_mile"], 20.0)
        # 尾程上限：高货值封顶 500 RUB
        self.assertEqual(estimate_fbs_fees("appliances", 100000.0)["last_mile"], 500.0)
        # 未知类目回落 default 区间
        d = estimate_fbs_fees("unknown-cat", 200.0)
        self.assertEqual((d["commission_min"], d["commission_max"]), (20.0, 34.0))

    # ------------------------- 扩展能力 -------------------------
    def test_list_warehouses(self):
        """/v1/warehouse/list：仓列表映射 + can_use 可用性判断（配置向导选仓用）。"""
        rec = PostRecorder([FakeResp({"result": [
            {"warehouse_id": 22334455, "name": "Основной склад Гуанчжоу",
             "is_rfbs": False, "status": "created", "has_postings_limit": False},
            {"warehouse_id": 99887766, "name": "rFBS-склад",
             "is_rfbs": True, "status": "blocked"},
        ]})])
        with patch("app.adapters.ozon.requests.post", rec):
            whs = OzonAdapter(make_shop()).list_warehouses()
        self.assertEqual(rec.calls[0]["url"], OZON_API_BASE + EP_WAREHOUSES)
        self.assertEqual(whs[0], {"warehouse_id": 22334455,
                                  "name": "Основной склад Гуанчжоу",
                                  "is_rfbs": False, "status": "created",
                                  "can_use": True})
        self.assertFalse(whs[1]["can_use"])
        self.assertTrue(whs[1]["is_rfbs"])

    def test_get_label_pdf_binary_and_bad_label(self):
        """/v2/posting/fbs/package-label：二进制 PDF 原样返回；非 PDF 结构化报错。"""
        pdf = b"%PDF-1.7\n...ozon label binary..."
        rec = PostRecorder([FakeResp(content=pdf)])
        with patch("app.adapters.ozon.requests.post", rec):
            data = OzonAdapter(make_shop()).get_label("57195475-0050-3")
        self.assertEqual(data, pdf)
        self.assertEqual(rec.calls[0]["url"], OZON_API_BASE + EP_LABEL)
        # body 契约：posting_number 必须是数组
        self.assertEqual(rec.calls[0]["body"], {"posting_number": ["57195475-0050-3"]})
        rec2 = PostRecorder([FakeResp(content=b"<html>not a pdf</html>")])
        with patch("app.adapters.ozon.requests.post", rec2):
            with self.assertRaises(AdapterError) as ctx:
                OzonAdapter(make_shop()).get_label("57195475-0050-3")
        self.assertEqual(ctx.exception.code, "bad_label")

    def test_fetch_returns_last_id_cursor_pagination(self):
        """/v1/returns/list：last_id 游标翻页（非 offset），售后字段映射正确。"""
        page1 = FakeResp({"returns": [
            {"id": 5001, "posting_number": "57195475-0050-3",
             "return_reason_name": "Не подошёл размер",
             "product": {"offer_id": "SKU-USB-C-01", "quantity": 1,
                         "price": {"price": "1490.00", "currency_code": "RUB"}},
             "visual": {"status": {"sys_name": "ReturnedToOzon",
                                   "display_name": "Возврат на склад Ozon"}}},
            {"id": 5002, "posting_number": "61003111-0001-1",
             "return_reason_name": "Брак",
             "product": {"offer_id": "SKU-MOUSE-02", "quantity": 2,
                         "price": {"price": "990.00", "currency_code": "RUB"}},
             "visual": {"status": {"sys_name": "MovingToOzon"}}},
        ], "has_next": True})
        page2 = FakeResp({"returns": [
            {"id": 5003, "posting_number": "70001111-0001-1",
             "return_reason_name": "Отказ при получении",
             "product": {"offer_id": "SKU-LAMP-07", "quantity": 1,
                         "price": {"price": "2590.00"}},
             "visual": {"status": {"sys_name": "Cancelled"}}},
        ], "has_next": False})
        rec = PostRecorder([page1, page2])
        with patch("app.adapters.ozon.requests.post", rec):
            rets = OzonAdapter(make_shop()).fetch_returns()
        self.assertEqual(rec.calls[0]["url"], OZON_API_BASE + EP_RETURNS)
        self.assertEqual(rec.calls[0]["body"]["last_id"], 0)
        self.assertEqual(rec.calls[1]["body"]["last_id"], 5002)   # 游标=上页末条 id
        self.assertIn("logistic_return_date", rec.calls[0]["body"]["filter"])
        self.assertEqual(len(rets), 3)
        self.assertEqual(rets[0], {"return_id": 5001,
                                   "platform_no": "57195475-0050-3",
                                   "sku": "SKU-USB-C-01", "qty": 1, "price": 1490.0,
                                   "status": "ReturnedToOzon",
                                   "reason": "Не подошёл размер"})
        self.assertEqual(rets[1]["qty"], 2)
        self.assertEqual(rets[2]["status"], "Cancelled")

    def test_list_products_last_id_cursor(self):
        """/v2/product/list：last_id 空串停止；offer_id↔product_id 映射正确。"""
        page1 = FakeResp({"result": {"items": [
            {"product_id": 185479045, "offer_id": "SKU-USB-C-01", "archived": False},
            {"product_id": 185479099, "offer_id": "SKU-MOUSE-02", "archived": False},
        ], "total": 3, "last_id": "WyJjdXJzb3IiXQ=="}})
        page2 = FakeResp({"result": {"items": [
            {"product_id": 254665467, "offer_id": "SKU-LAMP-07", "archived": True},
        ], "total": 3, "last_id": ""}})
        rec = PostRecorder([page1, page2])
        with patch("app.adapters.ozon.requests.post", rec):
            mapping = OzonAdapter(make_shop()).list_products()
        self.assertEqual(rec.calls[0]["url"], OZON_API_BASE + EP_PRODUCT_LIST)
        self.assertEqual(rec.calls[0]["body"]["last_id"], "")
        self.assertEqual(rec.calls[0]["body"]["filter"], {"visibility": "ALL"})
        self.assertEqual(rec.calls[1]["body"]["last_id"], "WyJjdXJzb3IiXQ==")
        self.assertEqual(mapping["SKU-USB-C-01"],
                         {"product_id": 185479045, "archived": False})
        self.assertEqual(mapping["SKU-LAMP-07"],
                         {"product_id": 254665467, "archived": True})
        self.assertEqual(len(mapping), 3)

    def test_status_map(self):
        """Ozon posting 状态 → 本地订单状态映射；未知状态兜底 EXCEPTION。"""
        self.assertEqual(map_status("awaiting_packaging"), "NEW")
        self.assertEqual(map_status("awaiting_deliver"), "AUDITED")
        self.assertEqual(map_status("delivering"), "SHIPPED")
        self.assertEqual(map_status("DELIVERED"), "DELIVERED")   # 大小写不敏感
        self.assertEqual(map_status("cancelled"), "CANCELLED")
        self.assertEqual(map_status("arbitration"), "EXCEPTION")
        self.assertEqual(map_status("something_new"), "EXCEPTION")
        self.assertEqual(map_status(None), "EXCEPTION")
        # 映射表值域必须全部落在本地合法状态集合内
        self.assertTrue(set(OZON_STATUS_MAP.values()) <= {
            "NEW", "AUDITED", "SHIPPED", "DELIVERED", "CANCELLED", "EXCEPTION"})

    def test_parse_iso_variants(self):
        """时间解析健壮性：带/不带毫秒、往返一致、空值与坏值返回 0。"""
        ts = _parse_iso("2026-07-24T08:15:30Z")
        self.assertEqual(_parse_iso("2026-07-24T08:15:30.123456Z"), ts)
        self.assertEqual(_iso(ts), "2026-07-24T08:15:30Z")       # 往返一致
        self.assertEqual(_parse_iso(""), 0)
        self.assertEqual(_parse_iso(None), 0)
        self.assertEqual(_parse_iso("not-a-date"), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
