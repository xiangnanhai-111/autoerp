"""Amazon SP-API（Selling Partner API）适配器 —— 完整实现。

接入步骤（拿到店铺后）：
1. Seller Central → Partner Network → Develop Apps 注册开发者并创建 SP-API 应用，
   获得 LWA（Login with Amazon）凭证：lwa_client_id / lwa_client_secret
2. 店铺自授权（自研应用 Self Authorization）生成 refresh_token；第三方应用走 OAuth 授权流程
3. 按站点选择区域端点：北美 NA / 欧洲 EU / 远东 FE，marketplace_id 如 ATVPDKIKX0DER（US）
4. PII（收件人地址）需通过 Restricted Data Token（RDT，Tokens API）获取受限访问令牌

认证体系（两层）：
A. LWA token 刷新（refresh_lwa_token，真实实现 + 60 秒提前量缓存）：
   POST https://api.amazon.com/auth/o2/token
   body: grant_type=refresh_token & refresh_token & client_id & client_secret
   → {"access_token":"Atza|...","expires_in":3600}；每次调用带头 x-amz-access-token
B. AWS Signature V4（真实可测实现 sigv4_*）：
   2023-10 起 SP-API 已【不再要求】SigV4（仅 LWA token 即可），但 grantless 老应用/
   部分托管场景仍会用到，故保留完整实现：
   1) CanonicalRequest = METHOD\nURI\nQuery(按key排序&URL编码)\nCanonicalHeaders\n
      SignedHeaders\nHEX(SHA256(payload))
   2) StringToSign = AWS4-HMAC-SHA256\n{amzdate}\n{date}/{region}/{service}/aws4_request\n
      HEX(SHA256(CanonicalRequest))
   3) 派生签名密钥 kSigning = HMAC链("AWS4"+secret → date → region → service → "aws4_request")
   4) signature = HEX(HMAC-SHA256(kSigning, StringToSign))

限流退避（与 TikTok 适配器统一风格）：429/5xx 指数退避重试（遵循 Retry-After /
x-amzn-RateLimit-Limit），耗尽后抛 retryable=True 的 AdapterError（RuntimeError 子类）。
"""
import gzip, hashlib, hmac, time, json, urllib.parse, requests
from xml.sax.saxutils import escape as _xml_escape
from .base import PlatformAdapter
from ..vault import dec_config

LWA_ENDPOINT = "https://api.amazon.com/auth/o2/token"
SP_ENDPOINTS = {
    "na": "https://sellingpartnerapi-na.amazon.com",   # 北美（US/CA/MX/BR）
    "eu": "https://sellingpartnerapi-eu.amazon.com",   # 欧洲（UK/DE/FR/IT/ES...）
    "fe": "https://sellingpartnerapi-fe.amazon.com",   # 远东（JP/AU/SG）
}
# 常用 Feed / Report 类型（官方常量，Feeds/Reports API 直接引用）
FEED_TYPES = {
    "inventory": "POST_INVENTORY_AVAILABILITY_DATA",       # XML 库存
    "listings_json": "JSON_LISTINGS_FEED",                 # 新 JSON 商品/库存 patch
    "fulfillment": "POST_ORDER_FULFILLMENT_DATA",          # 发货回传
    "price": "POST_PRODUCT_PRICING_DATA",                  # 改价
}
REPORT_TYPES = {
    "settlement": "GET_V2_SETTLEMENT_REPORT_DATA_FLAT_FILE_V2",   # 结算（平台自动生成，只能列取）
    "orders": "GET_FLAT_FILE_ALL_ORDERS_DATA_BY_LAST_UPDATE_GENERAL",
    "inventory": "GET_MERCHANT_LISTINGS_ALL_DATA",
    "returns": "GET_XML_RETURNS_DATA_BY_RETURN_DATE",
}
# 站点 Marketplace ID（官方常量表，配置向导下拉可用）
MARKETPLACE_IDS = {
    "US": "ATVPDKIKX0DER", "CA": "A2EUQ1WTGCTBG2", "MX": "A1AM78C64UM0Y8", "BR": "A2Q3Y263D00KWC",
    "UK": "A1F83G8C2ARO7P", "DE": "A1PA6795UKMFR9", "FR": "A13V1IB3VIYZZH", "IT": "APJ6JRA9NG5V4",
    "ES": "A1RKKUPIHCS9HS", "NL": "A1805IZSGTT6HS", "JP": "A1VC38T7YXB528", "AU": "A39IBJ37TRP1C6",
    "SG": "A19VAU5U5O7RUS",
}
# 本地承运商码 → Amazon CarrierCode（无匹配时用原值作为 CarrierName 自定义承运商）
CARRIER_CODES = {
    "SF": "SF Express", "YANWEN": "Yanwen", "CAINIAO": "China Post", "EMS": "China Post",
    "ZTO": "ZTO Express", "YTO": "YTO Express", "YUNDA": "Yunda Express",
    "USPS": "USPS", "UPS": "UPS", "FEDEX": "FedEx", "DHL": "DHL",
}
# ShipmentEvent 中归入 lines[].fee 的费用科目（Commission 单独归 commission）
FEE_TYPES_AS_FEE = ("FBAPerUnitFulfillmentFee", "FBAPerOrderFulfillmentFee",
                    "FBAWeightBasedFee", "ShippingChargeback", "VariableClosingFee",
                    "FixedClosedFee", "GiftwrapChargeback", "SalesTaxCollectionFee",
                    "DigitalServicesFee")
_lwa_cache = {}   # refresh_token -> {"access_token":..., "exp": epoch}


class AdapterError(RuntimeError):
    """SP-API 调用错误（与 TikTok 等跨境适配器统一的错误风格）。

    code: 平台业务错误码或 HTTP 状态；retryable: 调用方可按退避策略重试。
    """

    def __init__(self, message, code=None, retryable=False, platform="amazon"):
        super().__init__(f"[{platform}] {message} (code={code}, retryable={retryable})")
        self.platform, self.code, self.retryable = platform, code, retryable
        self.retriable = retryable   # 兼容别名：与 ozon.py 的 AdapterError 属性拼写一致


def refresh_lwa_token(client_id, client_secret, refresh_token, session=None):
    """LWA token 刷新真实实现：POST 到 LWA 端点换 access_token，带 60 秒提前量缓存。

    返回 access_token 字符串；HTTP/业务错误抛 RuntimeError（调用方按退避重试）。
    """
    cached = _lwa_cache.get(refresh_token)
    if cached and cached["exp"] > time.time() + 60:
        return cached["access_token"]
    resp = (session or requests).post(LWA_ENDPOINT, data={
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
        "client_secret": client_secret,
    }, headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=15)
    data = resp.json()
    if "access_token" not in data:
        raise RuntimeError(f"LWA refresh failed: {data.get('error')}: {data.get('error_description')}")
    _lwa_cache[refresh_token] = {"access_token": data["access_token"],
                                 "exp": time.time() + int(data.get("expires_in", 3600))}
    return data["access_token"]


def _hmac(key, msg):
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def sigv4_signature(secret_key, amzdate, region, service, string_source):
    """AWS SigV4 第 3/4 步：派生签名密钥并对 StringToSign 求签名（十六进制小写）。

    真实可测：用 AWS 官方文档测试向量（AKIDEXAMPLE / iam ListUsers 示例）可断言输出。
    """
    date = amzdate[:8]
    k = _hmac(("AWS4" + secret_key).encode("utf-8"), date)
    k = _hmac(k, region)
    k = _hmac(k, service)
    k_signing = _hmac(k, "aws4_request")
    return hmac.new(k_signing, string_source.encode("utf-8"), hashlib.sha256).hexdigest()


def sigv4_string_to_sign(method, host, path, query_params, headers, payload, amzdate, region, service):
    """AWS SigV4 第 1/2 步：构造 CanonicalRequest 并得到 StringToSign。

    query_params: dict；headers: dict（必须含 host）；payload: bytes/str。
    返回 (string_to_sign, signed_headers)。
    """
    qs = "&".join(f"{urllib.parse.quote(k, safe='-_.~')}={urllib.parse.quote(str(v), safe='-_.~')}"
                  for k, v in sorted(query_params.items()))
    hdr = {**{k.lower(): str(v).strip() for k, v in headers.items()}, "host": host}
    signed_headers = ";".join(sorted(hdr))
    canonical_headers = "".join(f"{k}:{hdr[k]}\n" for k in sorted(hdr))
    body = payload if isinstance(payload, bytes) else (payload or "").encode("utf-8")
    canonical = "\n".join([method.upper(), path, qs, canonical_headers, signed_headers,
                           hashlib.sha256(body).hexdigest()])
    scope = f"{amzdate[:8]}/{region}/{service}/aws4_request"
    sts = "\n".join(["AWS4-HMAC-SHA256", amzdate, scope,
                     hashlib.sha256(canonical.encode("utf-8")).hexdigest()])
    return sts, signed_headers


def sigv4_authorization_header(access_key, secret_key, method, host, path, query_params,
                               headers, payload, amzdate, region, service):
    """SigV4 完整 Authorization 头构造（1~4 步串联，真实可测，可与 AWS 文档示例互验）。

    返回形如：AWS4-HMAC-SHA256 Credential=AK/date/region/service/aws4_request,
              SignedHeaders=..., Signature=hex
    """
    sts, signed_headers = sigv4_string_to_sign(method, host, path, query_params,
                                               headers, payload, amzdate, region, service)
    sig = sigv4_signature(secret_key, amzdate, region, service, sts)
    scope = f"{amzdate[:8]}/{region}/{service}/aws4_request"
    return (f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
            f"SignedHeaders={signed_headers}, Signature={sig}")


def _iso_to_epoch(s):
    """ISO8601（2026-07-01T12:00:00Z / +08:00 偏移）→ epoch 秒；解析失败返回当前时间。"""
    if not s:
        return time.time()
    try:
        from datetime import datetime
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return time.time()


def _epoch_to_iso(epoch):
    """epoch 秒 → SP-API 要求的 UTC ISO8601（2026-07-01T12:00:00Z）。"""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def build_fulfillment_feed_xml(merchant_id, platform_no, waybill, carrier_code, ship_date=None):
    """POST_ORDER_FULFILLMENT_DATA Feed XML 构造（离线可测：固定输入 → 固定输出）。

    CARRIER_CODES 内的标准承运商走 <CarrierCode>；自定义承运商走 <CarrierName>。
    """
    ship_date = ship_date or _epoch_to_iso(time.time())
    known = carrier_code in CARRIER_CODES.values()
    carrier_tag = ("<CarrierCode>%s</CarrierCode>" if known else
                   "<CarrierName>%s</CarrierName>") % _xml_escape(str(carrier_code))
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<AmazonEnvelope xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">\n'
        "<Header><DocumentVersion>1.01</DocumentVersion>"
        f"<MerchantIdentifier>{_xml_escape(str(merchant_id))}</MerchantIdentifier></Header>\n"
        "<MessageType>OrderFulfillment</MessageType>\n"
        "<Message><MessageID>1</MessageID><OrderFulfillment>"
        f"<AmazonOrderID>{_xml_escape(str(platform_no))}</AmazonOrderID>"
        f"<FulfillmentDate>{ship_date}</FulfillmentDate>"
        f"<FulfillmentData>{carrier_tag}"
        f"<ShippingMethod>Standard</ShippingMethod>"
        f"<ShipperTrackingNumber>{_xml_escape(str(waybill))}</ShipperTrackingNumber>"
        "</FulfillmentData></OrderFulfillment></Message>\n"
        "</AmazonEnvelope>"
    )


class AmazonAdapter(PlatformAdapter):
    platform = "amazon"
    # 凭证字段（渠道接入向导按此清单收集）；seller_id 供 Listings/Feeds 使用
    REQUIRED_KEYS = ("lwa_client_id", "lwa_client_secret", "refresh_token", "marketplace_id")
    OPTIONAL_KEYS = ("region", "seller_id", "use_rdt", "lookback_sec", "settle_lookback_sec",
                     "max_retries", "backoff_base", "product_type", "fba_skus")

    def _cfg(self):
        return dec_config(self.shop.get("config_json"))

    def _require_cfg(self):
        cfg = self._cfg()
        missing = [k for k in self.REQUIRED_KEYS if not cfg.get(k)]
        if missing:
            raise NotImplementedError(
                f"Amazon: 缺少凭证 {'/'.join(missing)}，请在渠道接入向导填入 LWA 凭证后启用")
        return cfg

    # ---------------- 调用框架（LWA 认证 + 区域端点 + 限流退避） ----------------
    def _call(self, method, path, query=None, body=None, token=None):
        """统一请求入口。token 传入 RDT 时以受限令牌访问 PII 接口。

        退避策略：429（QuotaExceeded）与 5xx 指数退避重试，遵循 Retry-After 头；
        真实限流额度见响应头 x-amzn-RateLimit-Limit（rate;burst），生产建议按
        渠道接入模块的令牌桶配置预限流，避免打到平台 429。
        """
        cfg = self._require_cfg()
        attempts = int(cfg.get("max_retries", 3))
        backoff = float(cfg.get("backoff_base", 0.5))
        base = SP_ENDPOINTS.get(cfg.get("region", "na"), SP_ENDPOINTS["na"])
        last_err = None
        for attempt in range(attempts + 1):
            tok = token or refresh_lwa_token(cfg["lwa_client_id"], cfg["lwa_client_secret"],
                                             cfg["refresh_token"])
            resp = requests.request(method, base + path, params=query or {}, json=body,
                                    headers={"x-amz-access-token": tok,
                                             "Content-Type": "application/json"}, timeout=30)
            if resp.status_code == 429 or resp.status_code >= 500:
                code = "QuotaExceeded" if resp.status_code == 429 else str(resp.status_code)
                last_err = AdapterError(f"SP-API 限流/服务端错误 HTTP {resp.status_code} {path}",
                                        code=code, retryable=True)
                if attempt < attempts:
                    ra = resp.headers.get("Retry-After")
                    time.sleep(float(ra) if ra else min(backoff * (2 ** attempt), 30))
                    continue
                raise last_err
            try:
                data = resp.json()
            except ValueError:
                data = {}
            if resp.status_code >= 400 or (isinstance(data, dict) and data.get("errors")):
                errs = (data.get("errors") or [{}]) if isinstance(data, dict) else [{}]
                raise AdapterError(
                    f"SP-API error {resp.status_code}: {errs[0].get('code')} {errs[0].get('message')}",
                    code=errs[0].get("code") or str(resp.status_code), retryable=False)
            return data
        raise last_err  # pragma: no cover（循环内必 return/raise，防御性兜底）

    # ---------------- Tokens API（RDT，访问收件人 PII 的前置步骤） ----------------
    def _get_rdt(self, restricted_resources):
        """POST /tokens/2021-03-01/restrictedDataToken → 受限令牌（约 1 小时有效，勿久缓存）。

        用返回的 RDT 替换 x-amz-access-token 去调受限接口（订单地址/买家信息）。
        应用未获 PII 权限（Restricted Role）时平台返回 403 Unauthorized。
        """
        data = self._call("POST", "/tokens/2021-03-01/restrictedDataToken",
                          body={"restrictedResources": restricted_resources})
        tok = data.get("restrictedDataToken")
        if not tok:
            raise AdapterError("RDT 获取失败：响应缺少 restrictedDataToken",
                               code="RDTMissing", retryable=False)
        return tok

    # ---------------- Orders API ----------------
    def _order_items(self, order_id, token=None):
        """GET /orders/v0/orders/{orderId}/orderItems（NextToken 翻页）→ items[]。

        映射：SellerSKU -> sku；QuantityOrdered -> qty；
        ItemPrice.Amount 为行总价，除以 qty 得单价。
        """
        items, query = [], {}
        while True:
            p = self._call("GET", f"/orders/v0/orders/{order_id}/orderItems",
                           query=query, token=token).get("payload", {})
            for it in p.get("OrderItems") or []:
                qty = int(it.get("QuantityOrdered", 0)) or 1
                total = float((it.get("ItemPrice") or {}).get("Amount", 0))
                items.append({"sku": it.get("SellerSKU"), "qty": qty,
                              "price": round(total / qty, 2)})
            nt = p.get("NextToken")
            if not nt:
                break
            query = {"NextToken": nt}
        return items

    def _map_order(self, o, token=None):
        """字段映射（Amazon → 标准订单结构）：
          AmazonOrderId              -> platform_no（形如 114-1234567-1234567）
          BuyerInfo.BuyerEmail       -> buyer（脱敏转发邮箱，需 RDT/受限权限）
          ShippingAddress.Name       -> receiver（需 RDT）
          AddressLine1/2 + City + StateOrRegion + PostalCode + CountryCode -> address
          ShippingAddress.StateOrRegion（缺省 CountryCode）-> region
          PurchaseDate               -> paid_at（ISO8601 → epoch 秒）
          OrderTotal.Amount          -> amount（CurrencyCode 多币种，记账需汇率折算）
          orderItems[]: SellerSKU/QuantityOrdered/ItemPrice -> items[].sku/qty/price
        """
        addr = o.get("ShippingAddress") or {}
        total = o.get("OrderTotal") or {}
        address = ", ".join(str(p) for p in (
            addr.get("AddressLine1"), addr.get("AddressLine2"), addr.get("City"),
            addr.get("StateOrRegion"), addr.get("PostalCode"), addr.get("CountryCode")) if p)
        return {
            "platform_no": o.get("AmazonOrderId"),
            "buyer": (o.get("BuyerInfo") or {}).get("BuyerEmail") or "amazon-buyer",
            "receiver": addr.get("Name") or "",
            "address": address,
            "region": addr.get("StateOrRegion") or addr.get("CountryCode") or "",
            "paid_at": _iso_to_epoch(o.get("PurchaseDate")),
            "amount": round(float(total.get("Amount", 0)), 2),
            "currency": total.get("CurrencyCode") or "USD",
            "items": self._order_items(o.get("AmazonOrderId"), token=token),
        }

    def fetch_new_orders(self):
        """拉取待发货订单：GET /orders/v0/orders?OrderStatuses=Unshipped,PartiallyShipped。

        RDT 说明：订单列表默认不含收件人 PII。先向 Tokens API 申请对
        GET /orders/v0/orders 的 RDT（dataElements=shippingAddress,buyerInfo），
        用 RDT 作为 x-amz-access-token 调用时响应才携带 ShippingAddress/BuyerInfo；
        应用无 PII 权限（403）时自动降级为普通令牌拉取（地址留空，仅供备货）。
        LastUpdatedAfter 取 lookback_sec 滑动窗口，NextToken 翻页拉全。
        """
        cfg = self._require_cfg()
        token = None
        if cfg.get("use_rdt", True):
            try:
                token = self._get_rdt([{"method": "GET", "path": "/orders/v0/orders",
                                        "dataElements": ["shippingAddress", "buyerInfo"]}])
            except AdapterError:
                token = None                      # 未获 Restricted Role 时降级
        query = {"MarketplaceIds": cfg["marketplace_id"],
                 "OrderStatuses": "Unshipped,PartiallyShipped",
                 "LastUpdatedAfter": _epoch_to_iso(time.time() - float(cfg.get("lookback_sec", 1800))),
                 "MaxResultsPerPage": 100}
        out = []
        while True:
            payload = self._call("GET", "/orders/v0/orders", query=query,
                                 token=token).get("payload", {})
            out.extend(self._map_order(o, token=token) for o in payload.get("Orders") or [])
            nt = payload.get("NextToken")
            if not nt:
                break
            query = {"MarketplaceIds": cfg["marketplace_id"], "NextToken": nt}
        return out

    def fetch_cancellations(self):
        """GET /orders/v0/orders?OrderStatuses=Canceled 滑动窗口 → platform_no 列表。

        买家在发货前请求取消时订单仍为 Unshipped，需另按 BuyerRequestedCancel
        （orderItems 的 BuyerRequestedCancel.IsBuyerRequestedCancel）人工审核。
        未配置凭证时静默返回空（供渠道监控探活）。
        """
        cfg = self._cfg()
        if any(not cfg.get(k) for k in self.REQUIRED_KEYS):
            return []
        query = {"MarketplaceIds": cfg["marketplace_id"], "OrderStatuses": "Canceled",
                 "LastUpdatedAfter": _epoch_to_iso(time.time() - float(cfg.get("lookback_sec", 1800))),
                 "MaxResultsPerPage": 100}
        out = []
        while True:
            payload = self._call("GET", "/orders/v0/orders", query=query).get("payload", {})
            out.extend(o.get("AmazonOrderId") for o in payload.get("Orders") or [])
            nt = payload.get("NextToken")
            if not nt:
                break
            query = {"MarketplaceIds": cfg["marketplace_id"], "NextToken": nt}
        return out

    # ---------------- Listings API（FBM 库存直连推送） ----------------
    def push_inventory(self, sku_qty_map):
        """FBM(MFN) 自发货库存推送：PATCH /listings/2021-08-01/items/{sellerId}/{sku}。

        patch fulfillment_availability（fulfillment_channel_code=DEFAULT 即 FBM），
        逐 SKU 直连生效，替代旧 XML 库存 Feed。FBA SKU 由亚马逊托管【不得推送】，
        通过 cfg.fba_skus 名单跳过；失败 SKU 记入 failed 不阻断整体。
        """
        cfg = self._require_cfg()
        seller_id = cfg.get("seller_id") or ""
        if not seller_id:
            raise AdapterError("push_inventory 需要 seller_id（Seller Central 卖家编号）",
                               code="MissingSellerId", retryable=False)
        fba_skus = set(cfg.get("fba_skus") or [])
        accepted, failed, skipped = [], [], []
        for sku, qty in sku_qty_map.items():
            if sku in fba_skus:
                skipped.append(sku)
                continue
            body = {"productType": cfg.get("product_type", "PRODUCT"),
                    "patches": [{"op": "replace", "path": "/attributes/fulfillment_availability",
                                 "value": [{"fulfillment_channel_code": "DEFAULT",
                                            "quantity": int(qty)}]}]}
            try:
                r = self._call("PATCH",
                               f"/listings/2021-08-01/items/{seller_id}/{urllib.parse.quote(str(sku), safe='')}",
                               query={"marketplaceIds": cfg["marketplace_id"]}, body=body)
                (accepted if r.get("status") in (None, "ACCEPTED", "VALID") else failed).append(sku)
            except AdapterError as e:
                if e.retryable:
                    raise                          # 限流耗尽向上抛，整批下轮重推
                failed.append(sku)
        return {"ok": not failed, "count": len(accepted), "failed": failed, "skipped": skipped}

    # ---------------- Feeds API（发货回传，三步流程） ----------------
    def notify_shipment(self, platform_no, waybill, carrier="ZTO"):
        """发货回传：Feeds API 提交 POST_ORDER_FULFILLMENT_DATA（三步）：
        1) POST /feeds/2021-06-30/documents → feedDocumentId + 预签名上传 url
        2) PUT 上传 Feed XML 到预签名 url（Content-Type 必须与第 1 步声明一致）
        3) POST /feeds/2021-06-30/feeds（feedType + marketplaceIds + inputFeedDocumentId）
        生产建议异步轮询 GET /feeds/2021-06-30/feeds/{feedId} 至 DONE 并下载
        resultFeedDocument 核对逐行错误（本方法返回 feed_id 供轮询任务使用）。
        """
        cfg = self._require_cfg()
        doc = self._call("POST", "/feeds/2021-06-30/documents",
                         body={"contentType": "text/xml; charset=UTF-8"})
        xml = build_fulfillment_feed_xml(cfg.get("seller_id", ""), platform_no, waybill,
                                         CARRIER_CODES.get(str(carrier).upper(), str(carrier)))
        up = requests.put(doc["url"], data=xml.encode("utf-8"),
                          headers={"Content-Type": "text/xml; charset=UTF-8"}, timeout=30)
        if up.status_code not in (200, 201):
            raise AdapterError(f"Feed 文档上传失败 HTTP {up.status_code}",
                               code="UploadFailed", retryable=True)
        feed = self._call("POST", "/feeds/2021-06-30/feeds",
                          body={"feedType": FEED_TYPES["fulfillment"],
                                "marketplaceIds": [cfg["marketplace_id"]],
                                "inputFeedDocumentId": doc["feedDocumentId"]})
        return {"ok": True, "feed_id": feed.get("feedId"),
                "document_id": doc["feedDocumentId"]}

    # ---------------- Finances API（结算归集） ----------------
    @staticmethod
    def _acc_event(bucket, event, sign, item_key, charge_key, fee_key):
        """单个 Shipment/Refund 事件归集进 bucket[platform_no]。

        金额统一取绝对值再乘方向 sign（Shipment=+1 / Refund=-1），不依赖平台
        原始正负号约定（RefundEvent 的 Adjustment 金额本身即为负数）；
        Commission 取绝对值计入 commission；FEE_TYPES_AS_FEE 科目取绝对值计入 fee。
        """
        pn = event.get("AmazonOrderId")
        if not pn:
            return
        acc = bucket.setdefault(pn, {"amount": 0.0, "commission": 0.0, "fee": 0.0})
        for item in event.get(item_key) or []:
            for c in item.get(charge_key) or []:
                if c.get("ChargeType") == "Principal":
                    acc["amount"] += sign * abs(float((c.get("ChargeAmount") or {}).get("CurrencyAmount", 0)))
            for f in item.get(fee_key) or []:
                amt = abs(float((f.get("FeeAmount") or {}).get("CurrencyAmount", 0)))
                if f.get("FeeType") == "Commission":
                    acc["commission"] += amt
                elif f.get("FeeType") in FEE_TYPES_AS_FEE:
                    acc["fee"] += amt

    def fetch_settlement(self, order_rows):
        """结算归集：GET /finances/v0/financialEvents（PostedAfter 窗口 + NextToken 翻页）。

        字段映射（→ 标准结算结构）：
          ShipmentEventList[].AmazonOrderId                        -> lines[].platform_no
          ShipmentItemList[].ItemChargeList[Principal]             -> lines[].amount
          ItemFeeList[Commission]（负值取绝对值）                   -> lines[].commission
          ItemFeeList[FBAPerUnitFulfillmentFee/ShippingChargeback...] -> lines[].fee
          RefundEventList（Adjustment 系列字段）                    -> 负数冲减同单
          ProductAdsPaymentEventList.transactionValue              -> ad_fee
        多币种 CurrencyCode 需按记账币种折算（此处原币归集，财务模块折算）。
        另一条对账路径：Reports API GET_V2_SETTLEMENT_REPORT_DATA_FLAT_FILE_V2
        （两周结算周期平台自动生成，走 fetch_report("settlement")）。
        """
        cfg = self._require_cfg()
        query = {"PostedAfter": _epoch_to_iso(time.time() - float(cfg.get("settle_lookback_sec", 14 * 86400))),
                 "MaxResultsPerPage": 100}
        bucket, ad_fee = {}, 0.0
        while True:
            payload = self._call("GET", "/finances/v0/financialEvents", query=query).get("payload", {})
            ev = payload.get("FinancialEvents") or {}
            for se in ev.get("ShipmentEventList") or []:
                self._acc_event(bucket, se, +1, "ShipmentItemList", "ItemChargeList", "ItemFeeList")
            for re_ in ev.get("RefundEventList") or []:
                self._acc_event(bucket, re_, -1, "ShipmentItemAdjustmentList",
                                "ItemChargeAdjustmentList", "ItemFeeAdjustmentList")
            for ad in ev.get("ProductAdsPaymentEventList") or []:
                ad_fee += abs(float((ad.get("transactionValue") or {}).get("CurrencyAmount", 0)))
            nt = payload.get("NextToken")
            if not nt:
                break
            query = {"NextToken": nt}
        lines = [{"platform_no": pn, "amount": round(a["amount"], 2),
                  "commission": round(a["commission"], 2), "fee": round(a["fee"], 2)}
                 for pn, a in bucket.items()]
        return {"period": time.strftime("%Y-%m-%d %H:%M"), "lines": lines,
                "ad_fee": round(ad_fee, 2)}

    # ---------------- FBA Inventory API（扩展方法） ----------------
    def get_fba_inventory(self):
        """FBA 库存快照：GET /fba/inventory/v1/summaries（pagination.nextToken 翻页）。

        返回 {seller_sku: {fulfillable, inbound, reserved, total}}。
        FBA 库存由亚马逊仓托管，本方法只读用于本地库存看板/补货计算，不做推送。
        """
        cfg = self._require_cfg()
        base_query = {"granularityType": "Marketplace", "granularityId": cfg["marketplace_id"],
                      "marketplaceIds": cfg["marketplace_id"], "details": "true"}
        query, out = dict(base_query), {}
        while True:
            data = self._call("GET", "/fba/inventory/v1/summaries", query=query)
            for s in (data.get("payload") or {}).get("inventorySummaries") or []:
                det = s.get("inventoryDetails") or {}
                out[s.get("sellerSku")] = {
                    "fulfillable": int(det.get("fulfillableQuantity", 0)),
                    "inbound": int(det.get("inboundShippedQuantity", 0)),
                    "reserved": int((det.get("reservedQuantity") or {}).get("totalReservedQuantity", 0)),
                    "total": int(s.get("totalQuantity", 0)),
                }
            nt = (data.get("pagination") or {}).get("nextToken")
            if not nt:
                break
            query = dict(base_query, nextToken=nt)
        return out

    # ---------------- Reports API ----------------
    def fetch_report(self, report_key, start_iso, end_iso):
        """Reports API 拉取（结算报告特殊：平台每两周自动生成，只能列取不能 create）。

        普通报表三步：POST createReport → 轮询 processingStatus=DONE → 下载文档
        （按 compressionAlgorithm=GZIP 解压）；结算报表直接 GET 列取已生成报告。
        返回 {"document_id", "content"}；无可用报告返回 content=None。
        """
        cfg = self._require_cfg()
        rtype = REPORT_TYPES.get(report_key, report_key)
        if rtype == REPORT_TYPES["settlement"]:
            got = self._call("GET", "/reports/2021-06-30/reports",
                             query={"reportTypes": rtype, "pageSize": 10})
            reports = got.get("reports") or []
            if not reports:
                return {"document_id": None, "content": None}
            doc_id = reports[0].get("reportDocumentId")
        else:
            created = self._call("POST", "/reports/2021-06-30/reports",
                                 body={"reportType": rtype,
                                       "marketplaceIds": [cfg["marketplace_id"]],
                                       "dataStartTime": start_iso, "dataEndTime": end_iso})
            rid = created.get("reportId")
            for _ in range(int(cfg.get("report_poll_max", 20))):
                st = self._call("GET", f"/reports/2021-06-30/reports/{rid}")
                status = st.get("processingStatus")
                if status == "DONE":
                    doc_id = st.get("reportDocumentId")
                    break
                if status in ("CANCELLED", "FATAL"):
                    raise AdapterError(f"报表 {rid} 生成失败: {status}",
                                       code=status, retryable=False)
                time.sleep(float(cfg.get("backoff_base", 0.5)))
            else:
                raise AdapterError(f"报表 {rid} 轮询超时", code="PollTimeout", retryable=True)
        doc = self._call("GET", f"/reports/2021-06-30/documents/{doc_id}")
        resp = requests.get(doc["url"], timeout=60)
        content = resp.content
        if doc.get("compressionAlgorithm") == "GZIP":
            content = gzip.decompress(content)
        return {"document_id": doc_id, "content": content.decode("utf-8", "replace")}

    # ---------------- 铺货（新增） ----------------
    # Amazon SP-API 商品创建：官方推荐 JSON_LISTINGS_FEED（Feed API）——一次提交
    # 多 SKU、异步处理、通过 report 回查结果；比 Listings Items PUT 单品更适合铺货场景。
    FEED_JSON_LISTINGS = "JSON_LISTINGS_FEED"
    EP_FEEDS = "/feeds/2021-06-30/feeds"
    EP_FEED_DOC = "/feeds/2021-06-30/documents"

    def publish_product(self, listing):
        """提交商品到 Amazon：创建 JSON_LISTINGS_FEED feed（异步任务）。
        
        流程：1) POST /feeds 拿 uploadDocumentId + feedId
              2) PUT 上传 JSON 正文到预签名 URL（S3，不走 SP-API 签名）
              3) 返回 feedId 供编排层轮询 get_publish_status
        幂等：以 sku 为 seller_sku，Amazon 对同一 SKU 的 feed 是 upsert。
        JSON Listings 的 header.schema_version 用 1.0，messages 里每条 = 一个 SKU。
        """
        if not isinstance(listing, dict):
            raise AdapterError("Amazon 铺货: listing 必须为 dict", code="BadListing", retryable=False)
        sku = str(listing.get("sku") or "").strip()
        name = str(listing.get("name") or "").strip()
        if not sku or not name:
            raise AdapterError("Amazon 铺货: sku 与 name 必填", code="BadListing", retryable=False)
        cfg = self._require_cfg()
        marketplace = cfg.get("marketplace_id")
        if not marketplace:
            raise AdapterError("Amazon 铺货: marketplace_id 必填", code="BadListing", retryable=False)
        try:
            price = float(listing.get("price") or 0)
        except (TypeError, ValueError):
            raise AdapterError("Amazon 铺货: price 非法", code="BadListing", retryable=False)
        if price <= 0:
            raise AdapterError("Amazon 铺货: price 必须 > 0", code="BadListing", retryable=False)

        variants = [v for v in (listing.get("variants") or []) if v]
        if not variants:
            variants = [{"sku": sku, "price": price, "stock": int(listing.get("stock") or 0)}]

        # JSON Listings feed：每条消息一个 SKU，attributes 用官方属性名（如 item_name / pct_of_discount）
        messages = []
        images = listing.get("images") or []
        for v in variants:
            v_sku = str(v.get("sku") or sku)
            v_price = float(v.get("price") or price)
            attrs = {
                "sku": v_sku,
                "item_name": [{"value": name}],
                "list_price": [{"value": round(v_price, 2), "currency": str(listing.get("currency") or "USD")}],
                "country_of_origin": [{"value": "CN"}],
            }
            if listing.get("description"):
                attrs["item_description"] = [{"value": str(listing["description"]),
                                              "language_tag": "en_US"}]
            if listing.get("brand"):
                attrs["brand_name"] = [{"value": str(listing["brand"])}]
            if images:
                attrs["main_image_locator"] = [{"media_location": str(images[0])}]
                for i, url in enumerate(images[1:6]):  # Amazon 最多 6 张附图
                    attrs[f"other_image_locator_{i + 1}"] = [{"media_location": str(url)}]
            # 类目属性：键为官方属性名（如 color / size），值为标量或 {"value":...}
            for k, val in (listing.get("attributes") or {}).items():
                attrs[str(k)] = val if isinstance(val, list) else [{"value": str(val)}]
            messages.append({
                "messageId": v_sku,
                "opType": "UPDATE",
                "attributes": attrs,
            })

        feed_json = {
            "header": {
                "reportType": "POST_PRODUCT_DATA",
                "sellerId": str(cfg.get("seller_id") or ""),
                "version": "2.0",
            },
            "messages": messages,
        }
        # 1) 创建 feed → 拿预签名上传 URL
        created = self._call("POST", self.EP_FEEDS, body={
            "feedType": self.FEED_JSON_LISTINGS,
            "marketplaceIds": [marketplace],
        })
        feed_id = str(created.get("feedId") or "")
        doc = created.get("uploadDocumentId") or (created.get("uploadDocument") or {}).get("uploadDocumentId")
        url = (created.get("uploadDocument") or {}).get("url") or created.get("uploadDocumentUrl")
        if not feed_id or not url:
            raise AdapterError("Amazon 铺货: 创建 feed 未返回 feedId/上传 URL",
                               code="NoFeedDocument", retryable=False)
        # 2) 上传 feed 正文到预签名 URL（S3 直传，不经 SP-API 网关）
        resp = requests.put(url, data=json.dumps(feed_json, ensure_ascii=False),
                            headers={"Content-Type": "application/json"}, timeout=60)
        if resp.status_code >= 400:
            raise AdapterError(f"Amazon 铺货: feed 上传失败 HTTP {resp.status_code}",
                               code=f"UploadHTTP{resp.status_code}", retryable=resp.status_code >= 500)
        return {"platform_product_id": None, "task_id": feed_id,
                "status": "SUBMITTED", "raw": {"feed_id": feed_id, "document_id": doc}}

    def get_publish_status(self, task_id):
        """GET /feeds/2021-06-30/feeds/{feedId}：processingStatus=DONE/FATAL/CANCELLED。"""
        feed = self._call("GET", f"{self.EP_FEEDS}/{task_id}")
        status = str(feed.get("processingStatus") or "").upper()
        if status in ("FATAL", "CANCELLED"):
            return {"status": "FAILED", "task_id": task_id, "platform_product_id": None,
                    "error": "; ".join(feed.get("errors") or []) or status}
        if status == "DONE":
            return {"status": "PUBLISHED", "task_id": task_id,
                    "platform_product_id": feed.get("resultDocumentId"), "error": None}
        return {"status": "PROCESSING", "task_id": task_id,
                "platform_product_id": None, "error": None}
