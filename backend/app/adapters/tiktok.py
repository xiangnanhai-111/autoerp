"""TikTok Shop Partner API（202309 版本）适配器 —— 真实对接实现。

接入步骤（拿到店铺后）：
1. 入驻 TikTok Shop 合作伙伴中心 https://partner.tiktokshop.com ，创建应用
   获得 app_key / app_secret（跨境店选 Cross-Border 应用类型）
2. 店铺授权：卖家打开授权链接 https://services.tiktokshop.com/open/authorize?service_id=xxx
   确认后回调返回 auth_code，用 /api/v2/token/get 换 access_token / refresh_token
   （access_token 7 天有效、refresh_token 30 天，需定时刷新回写 config_json）
3. 跨境店必须再调 /authorization/202309/shops 获取 shop_cipher（店铺密文，
   所有店铺级 API 以 query 参数携带），本地店（美国本土店等）同样返回 cipher
4. 收件人 PII：默认返回脱敏；全量地址需在合作伙伴中心申请 Data Protection 权限包

签名规范（HMAC-SHA256，本实现真实可测）：
  base_string = api_path + 按参数名升序拼接的 k1v1k2v2...（剔除 sign 与 access_token）
                + 请求体 JSON 原文（GET 无体则为空串）
  sign = HMAC_SHA256(key=app_secret, msg=base_string) 的十六进制【小写】
  参数必含 app_key + timestamp（unix 秒，±5 分钟内有效）；sign 放 query；
  access_token 不参与签名，走请求头 x-tts-access-token
"""
import hashlib, hmac, time, json, requests
from .base import PlatformAdapter
from ..vault import dec_config

HOST = "https://open-api.tiktokglobalshop.com"     # 全球统一网关（含美区/东南亚/英区）
AUTH_HOST = "https://auth.tiktok-shops.com"        # 授权/token 独立域名（不参与业务签名）
API_VERSION = "202309"

# 可重试的 HTTP 状态：限流 + 服务端瞬时错误（指数退避后重试）
RETRYABLE_HTTP = {429, 500, 502, 503, 504}
# 可重试的业务错误码（官方错误码表）：36009001 触发限流 / 50000000 内部错误
RETRYABLE_CODES = {36009001, 50000000}
# 常见业务错误码 → 排障提示（_call 抛错时附带）
ERROR_HINTS = {
    105000: "app_key 无效或应用未上线",
    105001: "签名错误：检查 app_secret、参数排序、body 原文是否与签名时一致",
    105002: "access_token 过期/无效：走 refresh_token 刷新流程",
    36009001: "触发限流：按应用 QPS 配额做令牌桶退避",
    12052901: "shop_cipher 缺失或与授权店铺不匹配",
}
# 本地承运商码 → TikTok shipping_provider_id（示例映射；生产以
# GET /logistics/202309/shipping_providers 拉取的真实 id 落配置表为准）
SHIPPING_PROVIDERS = {
    "ZTO": "7117858858072114949", "YTO": "7117858858072131333", "YUNDA": "7117858858072147717",
    "SF": "6840821919655003910", "EMS": "6840821919655020294", "USPS": "6617675021119438849",
    "UPS": "6617675021119455233", "FEDEX": "6617675021119471617", "DHL": "6617675021119487999",
    "YANWEN": "7117858858072164101", "CAINIAO": "7117858858072180485",
}
# 结算交易费用字段（statement_transactions 中归入 lines[].fee 的科目）
FEE_FIELDS = ("transaction_fee", "credit_card_handling_fee", "platform_shipping_fee",
              "affiliate_commission", "sfp_service_fee", "fbt_fulfillment_fee",
              "customer_service_fee", "retail_delivery_fee")


class AdapterError(RuntimeError):
    """平台调用错误（与各跨境适配器统一的错误风格）。

    code: 平台业务错误码或 HTTP 状态；retryable: 调用方可按退避策略重试。
    """

    def __init__(self, message, code=None, retryable=False, platform="tiktok"):
        super().__init__(f"[{platform}] {message} (code={code}, retryable={retryable})")
        self.platform, self.code, self.retryable = platform, code, retryable
        self.retriable = retryable   # 兼容别名：与 ozon.py 的 AdapterError 属性拼写一致


def tiktok_sign(app_secret, api_path, params, body=""):
    """TikTok Shop 签名真实实现：HMAC-SHA256(app_secret, path + 排序参数串 + body)。

    params 中的 sign 与 access_token 不参与签名；结果十六进制小写。
    固定输入 → 固定输出，可离线断言（契约测试用）。
    """
    keys = sorted(k for k in params if k not in ("sign", "access_token"))
    base = api_path + "".join(f"{k}{params[k]}" for k in keys) + (body or "")
    return hmac.new(str(app_secret).encode("utf-8"), base.encode("utf-8"),
                    hashlib.sha256).hexdigest()


def tiktok_verify_webhook(app_key, app_secret, body, signature):
    """订单状态推送（Webhook）验签：HMAC-SHA256(app_secret, app_key + body) 十六进制小写。

    平台推送请求头 Authorization 携带签名；验签失败必须丢弃报文并返回 4xx。
    body 为原始报文字符串（不得先反序列化再重排，否则字节不一致验签必失败）。
    """
    if not signature:
        return False
    expect = hmac.new(str(app_secret).encode("utf-8"),
                      (str(app_key) + (body or "")).encode("utf-8"),
                      hashlib.sha256).hexdigest()
    return hmac.compare_digest(expect, str(signature))


def _join_address(ra):
    """国际地址拼装：address_line1~4 + 区/市/州 + 邮编 + 国家码，逗号分隔去空。"""
    parts = [ra.get("address_line1"), ra.get("address_line2"),
             ra.get("address_line3"), ra.get("address_line4")]
    for d in (ra.get("district_info") or []):   # district_info 为结构体列表，展开区/市/州名
        parts.append(d.get("address_name"))
    parts += [ra.get("postal_code"), ra.get("region_code")]
    full = ra.get("full_address")
    if full:                          # 平台已拼好的完整地址优先
        return full
    return ", ".join(str(p) for p in parts if p)


class TikTokAdapter(PlatformAdapter):
    platform = "tiktok"
    # 凭证字段（渠道接入向导按此清单收集）；shop_cipher 跨境店必填，本土店可留空
    REQUIRED_KEYS = ("app_key", "app_secret", "access_token")
    OPTIONAL_KEYS = ("shop_cipher", "refresh_token", "lookback_sec", "max_retries", "backoff_base")

    def _cfg(self):
        return dec_config(self.shop.get("config_json"))

    def _require_cfg(self):
        cfg = self._cfg()
        missing = [k for k in self.REQUIRED_KEYS if not cfg.get(k)]
        if missing:
            raise NotImplementedError(
                f"TikTok: 缺少凭证 {'/'.join(missing)}，请在渠道接入向导配置后启用")
        return cfg

    # ---------------- token 刷新 ----------------
    def refresh_token(self):
        """access_token 刷新（7 天有效，建议每 6 天定时刷新）：
        GET https://auth.tiktok-shops.com/api/v2/token/refresh
        （授权域名接口无需业务签名，凭 app_key + app_secret + refresh_token）

        返回 {"access_token","refresh_token","expire_at"}；调用方必须原子回写
        shops.config_json —— refresh_token 同步轮换（30 天有效，旧值随即作废），
        刷新失败需告警并人工重新授权。
        """
        cfg = self._cfg()
        missing = [k for k in ("app_key", "app_secret", "refresh_token") if not cfg.get(k)]
        if missing:
            raise NotImplementedError(f"TikTok: 缺少凭证 {'/'.join(missing)}，无法刷新 token")
        resp = requests.get(AUTH_HOST + "/api/v2/token/refresh",
                            params={"app_key": cfg["app_key"], "app_secret": cfg["app_secret"],
                                    "refresh_token": cfg["refresh_token"],
                                    "grant_type": "refresh_token"}, timeout=15)
        data = resp.json()
        d = data.get("data") or {}
        if int(data.get("code", -1)) != 0 or not d.get("access_token"):
            raise AdapterError(f"token 刷新失败: {data.get('message')}",
                               code=data.get("code"), retryable=False)
        return {"access_token": d["access_token"],
                "refresh_token": d.get("refresh_token") or cfg["refresh_token"],
                "expire_at": int(d.get("access_token_expire_in", 0))}

    # ---------------- 调用框架（签名 + 限流退避） ----------------
    def _call(self, method, path, query=None, body=None):
        """统一请求入口：组参 → 签名 → 请求 → 限流/瞬时错误指数退避 → 业务错误抛 AdapterError。

        退避策略：429/5xx 或可重试业务码时 sleep(backoff_base * 2^attempt)，
        优先遵循响应头 Retry-After；重试耗尽后抛 retryable=True 的 AdapterError。
        """
        cfg = self._require_cfg()
        attempts = int(cfg.get("max_retries", 3))
        backoff = float(cfg.get("backoff_base", 0.5))
        body_str = json.dumps(body, separators=(",", ":"), sort_keys=True) if body is not None else ""
        last_err = None
        for attempt in range(attempts + 1):
            params = {"app_key": cfg["app_key"], "timestamp": int(time.time())}
            if cfg.get("shop_cipher"):
                params["shop_cipher"] = cfg["shop_cipher"]
            params.update(query or {})
            params["sign"] = tiktok_sign(cfg["app_secret"], path, params, body_str)
            resp = requests.request(
                method, HOST + path, params=params,
                data=body_str.encode("utf-8") if body is not None else None,
                headers={"x-tts-access-token": cfg["access_token"],
                         "Content-Type": "application/json"}, timeout=20)
            if resp.status_code in RETRYABLE_HTTP:
                last_err = AdapterError(f"HTTP {resp.status_code} 限流/服务端错误 {path}",
                                        code=resp.status_code, retryable=True)
                if attempt < attempts:
                    ra = resp.headers.get("Retry-After")
                    time.sleep(float(ra) if ra else min(backoff * (2 ** attempt), 30))
                    continue
                raise last_err
            try:
                data = resp.json()
            except ValueError:
                raise AdapterError(f"非 JSON 响应 HTTP {resp.status_code} {path}",
                                   code=resp.status_code, retryable=False)
            code = int(data.get("code", -1))
            if code == 0:
                return data.get("data") or {}
            hint = ERROR_HINTS.get(code, "")
            if code in RETRYABLE_CODES:
                last_err = AdapterError(f"{data.get('message')} {hint}".strip(),
                                        code=code, retryable=True)
                if attempt < attempts:
                    time.sleep(min(backoff * (2 ** attempt), 30))
                    continue
                raise last_err
            raise AdapterError(f"{data.get('message')} {hint}".strip(), code=code, retryable=False)
        raise last_err  # pragma: no cover（循环内必 return/raise，防御性兜底）

    # ---------------- 订单类 ----------------
    def _search_orders(self, status):
        """POST /order/202309/orders/search：按状态搜索，page_token 翻页拉全。"""
        cfg = self._cfg()
        since = int(time.time() - float(cfg.get("lookback_sec", 900)))
        out, page_token = [], ""
        while True:
            query = {"page_size": 50, "sort_field": "create_time", "sort_order": "DESC"}
            if page_token:
                query["page_token"] = page_token
            data = self._call("POST", f"/order/{API_VERSION}/orders/search", query=query,
                              body={"order_status": status, "update_time_ge": since})
            out.extend(data.get("orders") or [])
            page_token = data.get("next_page_token") or ""
            if not page_token:
                break
        return out

    def _map_order(self, o):
        """字段映射（TikTok → 标准订单结构）：
          id                        -> platform_no（形如 576461413038785752）
          buyer_email / user_id     -> buyer（平台脱敏转发邮箱优先）
          recipient_address.name    -> receiver
          recipient_address.full_address（或行拼装）-> address（国际地址）
          recipient_address.region_code(US/GB/ID/TH/VN/MY/PH/SG) -> region
          paid_time                 -> paid_at（epoch 秒直接用）
          payment.total_amount      -> amount；payment.currency -> currency（记账需折算）
          line_items[]（一件一行）  -> items[] 按 seller_sku 聚合 qty，sale_price -> price
        """
        ra = o.get("recipient_address") or {}
        pay = o.get("payment") or {}
        agg = {}
        for li in o.get("line_items") or []:
            sku = li.get("seller_sku") or li.get("sku_id")
            if sku not in agg:
                agg[sku] = {"sku": sku, "qty": 0, "price": round(float(li.get("sale_price", 0)), 2)}
            agg[sku]["qty"] += 1
        return {
            "platform_no": str(o.get("id")),
            "buyer": o.get("buyer_email") or str(o.get("user_id") or "tiktok-buyer"),
            "receiver": ra.get("name") or "",
            "address": _join_address(ra),
            "region": ra.get("region_code") or "",
            "paid_at": float(o.get("paid_time") or time.time()),
            "amount": round(float(pay.get("total_amount", 0)), 2),
            "currency": pay.get("currency") or "USD",
            "items": list(agg.values()),
        }

    def fetch_new_orders(self):
        """拉取待发货订单（status=AWAITING_SHIPMENT）并映射为标准结构。"""
        return [self._map_order(o) for o in self._search_orders("AWAITING_SHIPMENT")
                if o.get("status") in (None, "AWAITING_SHIPMENT")]

    def fetch_cancellations(self):
        """拉取已取消订单（status=CANCELLED）→ platform_no 列表；未配置凭证时静默空。"""
        cfg = self._cfg()
        if any(not cfg.get(k) for k in self.REQUIRED_KEYS):
            return []
        return [str(o.get("id")) for o in self._search_orders("CANCELLED")]

    # ---------------- 库存类 ----------------
    def _sku_index(self):
        """seller_sku → (product_id, sku_id) 反查表：POST /product/202309/products/search 翻页建立。

        生产建议缓存到 config_json 或独立映射表，避免每次全量拉取。
        """
        index, page_token = {}, ""
        while True:
            query = {"page_size": 100}
            if page_token:
                query["page_token"] = page_token
            data = self._call("POST", f"/product/{API_VERSION}/products/search",
                              query=query, body={"status": "ACTIVATE"})
            for p in data.get("products") or []:
                for s in p.get("skus") or []:
                    if s.get("seller_sku"):
                        index[s["seller_sku"]] = (str(p.get("id")), str(s.get("id")))
            page_token = data.get("next_page_token") or ""
            if not page_token:
                break
        return index

    def push_inventory(self, sku_qty_map):
        """推送库存：POST /product/202309/products/{product_id}/inventory/update（绝对覆盖）。

        按 product_id 分组批量提交；平台无此 seller_sku 的记入 skipped 不阻断整体。
        """
        self._require_cfg()
        index = self._sku_index()
        by_product, skipped = {}, []
        for sku, qty in sku_qty_map.items():
            if sku not in index:
                skipped.append(sku)
                continue
            pid, sku_id = index[sku]
            by_product.setdefault(pid, []).append({"id": sku_id,
                                                   "inventory": [{"quantity": int(qty)}]})
        for pid, skus in by_product.items():
            self._call("POST", f"/product/{API_VERSION}/products/{pid}/inventory/update",
                       body={"skus": skus})
        return {"ok": True, "count": len(sku_qty_map) - len(skipped), "skipped": skipped}

    # ---------------- 发货类 ----------------
    def notify_shipment(self, platform_no, waybill, carrier="ZTO"):
        """发货回传（两步）：
        1) GET /fulfillment/202309/orders/{order_id}/packages → 取平台生成的 package_id
        2) POST /fulfillment/202309/packages/{package_id}/ship
           body: handover_method=PICKUP + self_shipment{tracking_number, shipping_provider_id}
        自寄（卖家运单）走 self_shipment；平台物流（TikTok Shipping）无需传 tracking_number。
        """
        self._require_cfg()
        data = self._call("GET", f"/fulfillment/{API_VERSION}/orders/{platform_no}/packages")
        packages = data.get("packages") or []
        if not packages:
            raise AdapterError(f"订单 {platform_no} 尚未生成包裹，无法回传运单",
                               code="NO_PACKAGE", retryable=True)
        package_id = str(packages[0].get("id"))
        provider = SHIPPING_PROVIDERS.get(str(carrier).upper(), str(carrier))
        self._call("POST", f"/fulfillment/{API_VERSION}/packages/{package_id}/ship",
                   body={"handover_method": "PICKUP",
                         "self_shipment": {"tracking_number": str(waybill),
                                           "shipping_provider_id": provider}})
        return {"ok": True, "package_id": package_id, "tracking_number": str(waybill)}

    # ---------------- 结算类 ----------------
    def fetch_settlement(self, order_rows):
        """结算账单归集（两级）：
        1) GET /finance/202309/statements：最近结算单 → period（statement_time）
        2) 逐单 GET /finance/202309/orders/{order_id}/statement_transactions：
           revenue_amount -> lines[].amount（营收）
           platform_commission（负值取绝对值）-> lines[].commission（平台佣金）
           transaction_fee 等 FEE_FIELDS 科目（负值取绝对值汇总）-> lines[].fee
        未出账订单（无交易明细）跳过，待下个结算周期再归集；TikTok 广告费走
        Ads API 独立体系，此处 ad_fee 固定 0，由广告模块另行归集。
        """
        self._require_cfg()
        st = self._call("GET", f"/finance/{API_VERSION}/statements",
                        query={"page_size": 20, "sort_field": "statement_time",
                               "sort_order": "DESC"})
        statements = st.get("statements") or []
        period = (time.strftime("%Y-%m-%d", time.localtime(int(statements[0]["statement_time"])))
                  if statements else time.strftime("%Y-%m-%d"))
        lines = []
        for o in order_rows:
            data = self._call("GET",
                              f"/finance/{API_VERSION}/orders/{o['platform_no']}/statement_transactions")
            txns = data.get("statement_transactions") or []
            if not txns:
                continue
            amount = commission = fee = 0.0
            for t in txns:
                amount += float(t.get("revenue_amount", 0))
                commission += abs(float(t.get("platform_commission", 0)))
                fee += sum(abs(float(t.get(f, 0))) for f in FEE_FIELDS)
            lines.append({"platform_no": o["platform_no"], "amount": round(amount, 2),
                          "commission": round(commission, 2), "fee": round(fee, 2)})
        return {"period": period, "lines": lines, "ad_fee": 0.0}

    # ---------------- 铺货（新增） ----------------
    def publish_product(self, listing):
        """POST /product/202309/products 创建商品（同步返回 product_id）。
        
        TikTok 铺货特点：
        - 图片必须先走 /upload/202309/images 上传拿 uri（图片源必须是公开 URL 或 base64）
        - 类目需先查 /product/202309/categories 获取叶子 category_id + 属性规则
        - 价格用 tax_exclusive_price（不含税价）+ currency；SKU 层 seller_sku 作幂等键
        """
        if not isinstance(listing, dict):
            raise AdapterError("TikTok 铺货: listing 必须为 dict", code=105000, retryable=False)
        sku = str(listing.get("sku") or "").strip()
        name = str(listing.get("name") or "").strip()
        if not sku or not name:
            raise AdapterError("TikTok 铺货: sku 与 name 必填", code=105000, retryable=False)
        category_id = int(listing.get("category_id") or 0)
        if not category_id:
            raise AdapterError("TikTok 铺货: category_id 必填（TikTok 叶子类目 ID）",
                               code=105000, retryable=False)
        try:
            price = float(listing.get("price") or 0)
        except (TypeError, ValueError):
            raise AdapterError("TikTok 铺货: price 非法", code=105000, retryable=False)
        if price <= 0:
            raise AdapterError("TikTok 铺货: price 必须 > 0", code=105000, retryable=False)

        currency = str(listing.get("currency") or "USD")
        images = listing.get("images") or []
        if not isinstance(images, list) or not images:
            raise AdapterError("TikTok 铺货: images 至少 1 张", code=105000, retryable=False)
        # 图片 uri：平台接受已上传的 uri；若传的是 http URL，按文档先用 upload_images 换 uri
        image_uris = []
        for u in images[:9]:  # TikTok 最多 9 图
            u = str(u)
            if u.startswith("http"):
                try:
                    up = self._call("POST", f"/upload/{API_VERSION}/images",
                                    body={"image_urls": [u]})
                    got = (up.get("data") or {}).get("images") or []
                    image_uris.append(str(got[0].get("uri") or u) if got else u)
                except AdapterError:
                    raise  # 上传失败必须阻断：带不可用 uri 建品必失败
            else:
                image_uris.append(u)

        variants = [v for v in (listing.get("variants") or []) if v]
        if not variants:
            variants = [{"sku": sku, "price": price, "stock": int(listing.get("stock") or 0)}]
        skus = []
        for v in variants:
            v_sku = str(v.get("sku") or sku)
            v_price = float(v.get("price") or price)
            skus.append({
                "seller_sku": v_sku,
                "price": {"tax_exclusive_price": round(v_price, 2), "currency": currency},
                "quantity": int(v.get("stock") or 0),
            })

        body = {
            "name": name,
            "description": str(listing.get("description") or name)[:1000],
            "category_id": category_id,
            "images": [{"uri": u} for u in image_uris if u],
            "skus": skus,
        }
        if listing.get("brand"):
            body["brand_name"] = str(listing["brand"])
        if listing.get("attributes"):
            body["product_attributes"] = str(listing["attributes"])

        data = self._call("POST", f"/product/{API_VERSION}/products", body=body)
        d = data.get("data") or {}
        product_id = str(d.get("product_id") or "")
        if not product_id:
            raise AdapterError("TikTok 铺货未返回 product_id: " + str(data.get("message") or ""),
                               code=data.get("code"), retryable=False)
        return {"platform_product_id": product_id, "task_id": None,
                "status": "SUBMITTED", "raw": {"product_id": product_id}}
