"""Ozon Seller API 适配器（真实对接实现，客户填入凭证即可联调）。

接入步骤（拿到店铺后）：
1. Ozon 卖家后台 https://seller.ozon.ru → Настройки(Settings) → Seller API → API keys
   → «Сгенерировать ключ»(Generate key) 生成 Api-Key，同页可见 Client-Id（数字店铺 ID）
2. 密钥角色选 Admin（或至少勾选 Orders/Products/Finance 读写权限）
3. 将 client_id / api_key 填入 shops.config_json 即可（无 OAuth、无签名、无回调，
   Ozon 是主流跨境平台中接入最简单的：纯 HTTP 头认证）

认证方式（每个请求两只 HTTP 头）：
    Client-Id: <数字店铺ID>
    Api-Key:   <UUID 形式密钥>
基址统一 https://api-seller.ozon.ru ，接口几乎全部为 POST + JSON body。

config_json 字段：
    client_id     必填  卖家后台 Client-Id（字符串即可，数字亦兼容）
    api_key       必填  Seller API key
    fulfillment   可选  "fbs"(默认，卖家仓发货) / "fbo"(Ozon 仓代发，只读单不发货)
    warehouse_id  FBS 必填  卖家仓 ID（后台 Логистика→Склады 或 /v1/warehouse/list 获取）
    lookback_days 可选  抓单/结算回溯窗口天数，默认 3（结算默认 30）

错误与限流：
- 业务错误返回 {"code": <grpc数字码>, "message": "...", "details": [...]}，
  统一包装为 AdapterError（含 http_status / code / message / retriable）
- 429(限流) 与 5xx(服务端抖动) 自动指数退避重试 3 次（1s/2s/4s，honor Retry-After 头），
  仍失败抛 AdapterError(retriable=True)；4xx 业务错误不重试
- 官方限速参考：多数端点 ≥1000 次/分钟/账号，stocks 更新 80 请求/分钟且
  同一 offer_id 每 2 分钟至多更新 1 次 —— 推库存已按 100 条/请求分批

注册说明：本文件不改动 adapters/__init__.py（共享文件）；核心维护者上线时在
REGISTRY 增加一行  "ozon": OzonAdapter  即可（未注册前 get_adapter 回落 Mock）。
"""
import calendar
import json
import time

import requests

from .base import PlatformAdapter
from ..vault import dec_config

OZON_API_BASE = "https://api-seller.ozon.ru"

# 各端点路径常量（拼写集中一处，测试与文档同源引用）
EP_FBS_UNFULFILLED = "/v3/posting/fbs/unfulfilled/list"   # FBS 待处理订单
EP_FBS_LIST = "/v3/posting/fbs/list"                      # FBS 全量/按状态列表（取消单用）
EP_FBS_GET = "/v3/posting/fbs/get"                        # FBS 单票详情（发货前取商品行）
EP_FBO_LIST = "/v2/posting/fbo/list"                      # FBO 订单列表
EP_STOCKS = "/v2/products/stocks"                         # 库存推送
EP_SHIP = "/v4/posting/fbs/ship"                          # 发货（组包）
EP_FINANCE = "/v3/finance/transaction/list"               # 财务流水（结算归集）
EP_WAREHOUSES = "/v1/warehouse/list"                      # 卖家仓列表（配置向导用）
EP_LABEL = "/v2/posting/fbs/package-label"                # 面单 PDF（打印用）
EP_RETURNS = "/v1/returns/list"                           # 退货列表（售后模块用）
EP_PRODUCT_LIST = "/v2/product/list"                      # 商品列表（offer_id↔product_id 映射）
EP_PRODUCT_IMPORT = "/v2/products/import"                 # 商品创建/更新（批量，异步任务）
EP_TASK_GET = "/v1/task/get"                              # 异步任务状态查询

# 抓单时认为"待发货"的 FBS 状态（awaiting_registration 之后、发货之前）
FBS_OPEN_STATUSES = ("awaiting_packaging", "awaiting_deliver")

# Ozon posting 状态 → 本地订单状态（orders.status）映射：抓单/对账/售后统一口径
OZON_STATUS_MAP = {
    "acceptance_in_progress": "NEW",        # 入库受理中（FBO）
    "awaiting_registration": "NEW",         # 等待登记
    "awaiting_approve": "NEW",              # 待审核确认
    "awaiting_packaging": "NEW",            # 待组包（= 本地待审单/待配货）
    "awaiting_deliver": "AUDITED",          # 已组包待交接（= 本地已审待发）
    "driver_pickup": "SHIPPED",             # 司机已揽收
    "sent_by_seller": "SHIPPED",            # 卖家已发出（rFBS）
    "delivering": "SHIPPED",                # 配送中
    "delivered": "DELIVERED",               # 已签收
    "cancelled": "CANCELLED",               # 已取消
    "arbitration": "EXCEPTION",             # 仲裁中
    "client_arbitration": "EXCEPTION",      # 买家仲裁
    "not_accepted": "EXCEPTION",            # 分拣中心拒收
}


def map_status(ozon_status):
    """Ozon posting 状态 → 本地订单状态；未知状态一律 EXCEPTION 引导人工介入。"""
    return OZON_STATUS_MAP.get(str(ozon_status or "").lower(), "EXCEPTION")

PAGE_LIMIT = 1000          # posting 列表类端点单页上限（官方上限 1000）
STOCKS_BATCH = 100         # /v2/products/stocks 单次最多 100 个商品
RETRY_MAX = 3              # 429/5xx 额外重试次数（总尝试 = 1 + RETRY_MAX）
RETRY_BASE_DELAY = 1.0     # 指数退避基数：1s → 2s → 4s
TIMEOUT = 30

# ---------------------------------------------------------------------------
# OZON_MARKETS：市场常量（佣金参考表 + 仓/物流概念），供利润试算模块引用。
# 佣金为 FBS 模式类目销售佣金参考区间（%），Ozon 每季度调整，
# 精确值以卖家后台「Комиссии и тарифы」实时费率为准 —— 试算时取区间中值即可。
# ---------------------------------------------------------------------------
OZON_MARKETS = {
    "currency": "RUB",                     # Ozon 面向买家统一卢布计价结算
    "settlement_currency_note": "跨境卖家可选 CNY/USD 提现，按 Ozon 内部牌价折算，"
                                "记账建议以 RUB 流水为准、提现日再做汇兑损益",
    "fbs_commission": {                    # 类目 → (最低%, 最高%) FBS 销售佣金参考区间
        "electronics":      (4.0, 9.5),    # 电子产品/数码配件
        "appliances":       (5.0, 10.0),   # 家电
        "clothes":          (15.0, 22.5),  # 服装
        "shoes":            (15.0, 20.0),  # 鞋靴
        "beauty":           (10.0, 18.0),  # 美妆个护
        "home":             (10.0, 16.5),  # 家居家装
        "kitchen":          (10.0, 15.0),  # 厨具餐具
        "toys":             (10.0, 15.0),  # 玩具
        "sports":           (10.0, 15.0),  # 运动户外
        "auto":             (8.0, 14.0),   # 汽车用品
        "jewelry":          (12.0, 18.0),  # 首饰饰品
        "books":            (15.0, 20.0),  # 图书文创
        "food":             (5.0, 10.0),   # 食品（跨境受限类目，需资质）
        "pet":              (8.0, 14.0),   # 宠物用品
        "default":          (10.0, 17.0),  # 未匹配类目的兜底区间
    },
    # 佣金之外的固定费项参考（利润试算需一并扣除）
    "extra_fees": {
        "acquiring_pct": 1.5,              # 收单/支付手续费 ~1.5%
        "last_mile_pct": 5.5,              # 尾程配送费：货值 5.5%，有上下限
        "last_mile_min_rub": 20.0,
        "last_mile_max_rub": 500.0,
        "fbs_processing_note": "FBS 干线+分拣按体积重量阶梯计费(logistics)，"
                               "流水中体现为 services 内 DirectFlowTrans/Deliv 等科目",
    },
    # warehouse（仓）概念：warehouse_id 是【卖家自建 FBS 仓】的数字 ID，
    # 推库存/产运单都要指明是哪个仓的货。与 Ozon 自营集群仓（FBO 入仓目的地）是两码事。
    "warehouse_concept": {
        "fbs": "卖家自有仓+自送/快递揽收；后台 Логистика→Склады 建仓后得 warehouse_id，"
               "本适配器 push_inventory 即推到该仓；一个店可多仓，config_json 填主力仓",
        "rfbs": "realFBS：卖家全程自配（含尾程），运单号由卖家上传，适合大件/俄境外直发",
        "fbo": "Ozon 仓代发：先入仓（Хоругвино/Тверь/Казань/Новосибирск 等集群），"
               "库存由 Ozon 托管，无需 push_inventory，抓单走 /v2/posting/fbo/list",
        "clusters": ["Москва(Хоругвино)", "Тверь", "Санкт-Петербург", "Казань",
                     "Екатеринбург", "Новосибирск", "Ростов-на-Дону", "Хабаровск"],
    },
}


def estimate_fbs_fees(category, price_rub):
    """利润试算辅助：按类目参考佣金区间估算单件 FBS 平台扣费（RUB）。

    返回 dict: commission_min/commission_max/acquiring/last_mile/total_min/total_max。
    仅为报价参考，精确费率以后台实时数据（fetch_settlement 拉回的真实流水）为准。
    """
    lo, hi = OZON_MARKETS["fbs_commission"].get(
        category, OZON_MARKETS["fbs_commission"]["default"])
    fees = OZON_MARKETS["extra_fees"]
    acquiring = round(price_rub * fees["acquiring_pct"] / 100, 2)
    last_mile = round(min(max(price_rub * fees["last_mile_pct"] / 100,
                              fees["last_mile_min_rub"]), fees["last_mile_max_rub"]), 2)
    c_min, c_max = round(price_rub * lo / 100, 2), round(price_rub * hi / 100, 2)
    return {
        "commission_min": c_min, "commission_max": c_max,
        "acquiring": acquiring, "last_mile": last_mile,
        "total_min": round(c_min + acquiring + last_mile, 2),
        "total_max": round(c_max + acquiring + last_mile, 2),
    }


class AdapterError(RuntimeError):
    """平台适配器统一结构化异常。

    属性：
      platform    平台标识（"ozon"）
      http_status HTTP 状态码（网络层失败为 0）
      code        平台业务错误码（Ozon 为 grpc 数字码或本地字符串码）
      message     可读错误信息
      retriable   True 表示限流/服务端抖动类，调用方（调度器）可稍后整体重试
    """

    def __init__(self, platform, message, http_status=0, code=None, retriable=False):
        super().__init__(f"[{platform}] {message} (http={http_status} code={code}"
                         f" retriable={retriable})")
        self.platform = platform
        self.http_status = http_status
        self.code = code
        self.message = message
        self.retriable = retriable


def _parse_iso(s):
    """Ozon ISO8601 UTC 时间串 → epoch 秒。兼容带/不带毫秒："2026-07-20T10:11:12Z"、
    "2026-07-20T10:11:12.123456Z"。空值返回 0。"""
    if not s:
        return 0
    s = str(s).rstrip("Z")
    if "." in s:
        s = s.split(".", 1)[0]
    try:
        return calendar.timegm(time.strptime(s, "%Y-%m-%dT%H:%M:%S"))
    except ValueError:
        return 0


def _iso(ts):
    """epoch 秒 → Ozon 接口要求的 ISO8601 UTC（带 Z）。"""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


class OzonAdapter(PlatformAdapter):
    platform = "ozon"
    REQUIRED_KEYS = ("client_id", "api_key")

    # ------------------------------------------------------------------
    # 基础设施：配置 / 认证头 / 统一调用（重试退避 + 结构化错误）
    # ------------------------------------------------------------------
    def _cfg(self):
        return dec_config(self.shop.get("config_json"))

    def _headers(self):
        cfg = self._cfg()
        client_id, api_key = str(cfg.get("client_id", "")).strip(), str(cfg.get("api_key", "")).strip()
        if not client_id or not api_key:
            # 生态契约：缺凭证抛 NotImplementedError（核心服务静默跳过该店铺，不算故障）
            raise NotImplementedError(
                "Ozon 缺少凭证：config_json 需填 client_id 与 api_key"
                "（Ozon 后台 Settings→Seller API→API keys 生成）")
        return {"Client-Id": client_id, "Api-Key": api_key,
                "Content-Type": "application/json"}

    def _call(self, path, body, raw=False):
        """统一 POST 调用：Client-Id/Api-Key 头认证；429/5xx 指数退避重试 RETRY_MAX 次；
        其余错误解析 Ozon 标准错误体 {"code","message","details"} 后抛 AdapterError。
        raw=True 时（面单 PDF 等二进制端点）2xx 直接返回 resp.content 字节。"""
        headers = self._headers()
        url = OZON_API_BASE + path
        last_err = None
        for attempt in range(RETRY_MAX + 1):
            try:
                resp = requests.post(url, json=body, headers=headers, timeout=TIMEOUT)
            except requests.RequestException as e:            # 网络层异常同样退避
                last_err = AdapterError(self.platform, f"网络异常: {e}", retriable=True)
                if attempt < RETRY_MAX:
                    time.sleep(RETRY_BASE_DELAY * (2 ** attempt))
                    continue
                raise last_err
            if resp.status_code == 429 or resp.status_code >= 500:
                last_err = AdapterError(
                    self.platform,
                    "限流(429)" if resp.status_code == 429 else f"服务端错误({resp.status_code})",
                    http_status=resp.status_code, code="rate_limited"
                    if resp.status_code == 429 else "server_error", retriable=True)
                if attempt < RETRY_MAX:
                    delay = RETRY_BASE_DELAY * (2 ** attempt)
                    ra = resp.headers.get("Retry-After")
                    if ra and str(ra).isdigit():              # 服务端指定等待则取较大者
                        delay = max(delay, float(ra))
                    time.sleep(delay)
                    continue
                raise last_err
            if raw and resp.status_code < 400:                # 二进制响应（PDF 面单）
                return resp.content
            try:
                data = resp.json()
            except ValueError:
                raise AdapterError(self.platform, f"响应非 JSON: {resp.text[:200]}",
                                   http_status=resp.status_code, code="bad_response")
            if resp.status_code >= 400:                       # 4xx 业务错误：不重试
                raise AdapterError(self.platform,
                                   data.get("message") or f"HTTP {resp.status_code}",
                                   http_status=resp.status_code,
                                   code=data.get("code"), retriable=False)
            return data
        raise last_err  # pragma: no cover（循环内必 return/raise，保底）

    # ------------------------------------------------------------------
    # 抓单：FBS 走 /v3/posting/fbs/unfulfilled/list；FBO 走 /v2/posting/fbo/list
    # ------------------------------------------------------------------
    def fetch_new_orders(self):
        cfg = self._cfg()
        if str(cfg.get("fulfillment", "fbs")).lower() == "fbo":
            return self._fetch_fbo_orders()
        return self._fetch_fbs_orders()

    def _fetch_fbs_orders(self):
        """FBS 待处理订单：POST /v3/posting/fbs/unfulfilled/list，dir=ASC + offset 分页，
        客户端过滤 awaiting_packaging / awaiting_deliver 两个待发货状态。"""
        cfg = self._cfg()
        lookback = int(cfg.get("lookback_days", 3)) * 86400
        t = time.time()
        out, offset = [], 0
        while True:
            body = {
                "dir": "ASC",
                "filter": {"cutoff_from": _iso(t - lookback),
                           "cutoff_to": _iso(t + 14 * 86400)},   # cutoff 为出库截止时间，向后开窗
                "limit": PAGE_LIMIT,
                "offset": offset,
                "with": {"analytics_data": True, "financial_data": True, "barcodes": False},
            }
            data = self._call(EP_FBS_UNFULFILLED, body)
            result = data.get("result") or {}
            postings = result.get("postings") or []
            for p in postings:
                if p.get("status") in FBS_OPEN_STATUSES:
                    out.append(self._map_posting(p, fulfillment="fbs"))
            if len(postings) < PAGE_LIMIT:
                break
            offset += PAGE_LIMIT
        return out

    def _fetch_fbo_orders(self):
        """FBO 订单：POST /v2/posting/fbo/list（Ozon 仓代发，抓单只读、无需发货回传）。
        v2 fbo/list 的 result 直接是数组，filter 用 since/to 时间窗。"""
        cfg = self._cfg()
        lookback = int(cfg.get("lookback_days", 3)) * 86400
        t = time.time()
        out, offset = [], 0
        while True:
            body = {
                "dir": "ASC",
                "filter": {"since": _iso(t - lookback), "to": _iso(t)},
                "limit": PAGE_LIMIT,
                "offset": offset,
                "translit": True,
                "with": {"analytics_data": True, "financial_data": True},
            }
            data = self._call(EP_FBO_LIST, body)
            postings = data.get("result") or []
            for p in postings:
                if p.get("status") in ("awaiting_packaging", "awaiting_deliver",
                                       "delivering", "processing"):
                    out.append(self._map_posting(p, fulfillment="fbo"))
            if len(postings) < PAGE_LIMIT:
                break
            offset += PAGE_LIMIT
        return out

    def _map_posting(self, p, fulfillment="fbs"):
        """Ozon posting → 标准订单结构。

        字段映射：
          posting_number                  -> platform_no（如 "57195475-0050-3"）
          addressee.name / customer.name  -> buyer / receiver（FBO 常脱敏为空，回落 platform_no 买家占位）
          customer.address.*              -> address（国际地址拼接：国家, 州/区, 城市, 详细地址, 邮编）
          analytics_data.region|city      -> region（无 address 权限时的兜底展示）
          in_process_at                   -> paid_at（ISO8601 → epoch 秒）
          products[]: offer_id -> items[].sku（offer_id 即卖家自编 SKU，与本地 products.sku 对齐）
                      quantity -> items[].qty；price(字符串) -> items[].price(float)
                      sku(数字) -> items[].ozon_sku（Ozon 系统货号，发货组包要用）
          currency_code                   -> currency（默认 "RUB"，跨境一律卢布计价）
        """
        addressee = p.get("addressee") or {}
        customer = p.get("customer") or {}
        analytics = p.get("analytics_data") or {}
        addr = customer.get("address") or {}
        name = (addressee.get("name") or customer.get("name") or "").strip()
        # 国际地址拼接：有权限时用 customer.address 全量字段；否则用 analytics 的市/区兜底
        parts = [addr.get("country"), addr.get("region"), addr.get("city"),
                 addr.get("address_tail"), addr.get("zip_code")]
        address = ", ".join(str(x) for x in parts if x) or ", ".join(
            str(x) for x in (analytics.get("region"), analytics.get("city")) if x) or "详见Ozon后台"
        region = analytics.get("region") or addr.get("region") or "俄罗斯"
        items, amount, currency = [], 0.0, "RUB"
        for prod in p.get("products") or []:
            price = float(prod.get("price") or 0)             # Ozon price 是字符串
            qty = int(prod.get("quantity") or 0)
            currency = prod.get("currency_code") or currency
            items.append({"sku": prod.get("offer_id"), "qty": qty, "price": price,
                          "ozon_sku": prod.get("sku")})
            amount += price * qty
        return {
            "platform_no": p.get("posting_number"),
            "buyer": name or f"Ozon买家-{p.get('posting_number')}",
            "receiver": name or f"Ozon买家-{p.get('posting_number')}",
            "address": address,
            "region": region,
            "paid_at": _parse_iso(p.get("in_process_at")),
            "amount": round(amount, 2),
            "currency": currency,
            "items": items,
            "fulfillment": fulfillment,
            "raw_status": p.get("status"),
        }

    # ------------------------------------------------------------------
    # 库存推送：POST /v2/products/stocks（offer_id + stock + warehouse_id）
    # ------------------------------------------------------------------
    def push_inventory(self, sku_qty_map):
        """按 100 条/批推送 FBS 仓库存。FBO 模式库存由 Ozon 托管，直接跳过。

        注意官方限制：stocks 端点 80 请求/分钟；同一 offer_id 每 2 分钟仅可更新一次
        （重复更新返回 TOO_MANY_REQUESTS 的 item 级错误，会体现在返回的 errors 里）。
        """
        cfg = self._cfg()
        if str(cfg.get("fulfillment", "fbs")).lower() == "fbo":
            return {"ok": True, "count": 0, "skipped": "FBO 模式库存由 Ozon 仓托管，无需推送"}
        warehouse_id = int(cfg.get("warehouse_id") or 0)
        if not warehouse_id:
            # 生态契约：必备配置缺失抛 NotImplementedError（核心静默跳过，不算运行故障）
            raise NotImplementedError(
                "Ozon FBS 推库存需在 config_json 配置 warehouse_id"
                "（后台 Логистика→Склады 或 /v1/warehouse/list 查询）")
        entries = [{"offer_id": str(sku), "stock": int(qty), "warehouse_id": warehouse_id}
                   for sku, qty in sku_qty_map.items()]
        updated, errors = 0, []
        for i in range(0, len(entries), STOCKS_BATCH):
            data = self._call(EP_STOCKS, {"stocks": entries[i:i + STOCKS_BATCH]})
            for r in data.get("result") or []:
                if r.get("updated"):
                    updated += 1
                elif r.get("errors"):
                    errors.append({"offer_id": r.get("offer_id"),
                                   "errors": r.get("errors")})
        return {"ok": not errors, "count": len(entries), "updated": updated, "errors": errors}

    # ------------------------------------------------------------------
    # 发货回传：POST /v4/posting/fbs/ship（先取单内商品行，再整票组一个包裹）
    # ------------------------------------------------------------------
    def notify_shipment(self, platform_no, waybill, carrier="ZTO"):
        """FBS 发货 = «собрать заказ»（组包）：
        1) POST /v3/posting/fbs/get 取该票 products（要用 Ozon 数字 sku 组包）
        2) POST /v4/posting/fbs/ship：packages 内整票一个包裹 + posting_number
        Ozon FBS 面单/追踪号由平台生成（ship 后从 posting 的 tracking_number 取回），
        入参 waybill/carrier 记录在返回结构中供本地留痕；rFBS 自配渠道才需上传自有单号。
        """
        detail = self._call(EP_FBS_GET, {"posting_number": platform_no,
                                         "with": {"analytics_data": False,
                                                  "financial_data": False}})
        products = (detail.get("result") or {}).get("products") or []
        if not products:
            raise AdapterError(self.platform,
                               f"发货失败：posting {platform_no} 无商品行（单号错误或已发）",
                               code="empty_posting")
        pkg = [{"product_id": prod.get("sku"), "quantity": int(prod.get("quantity") or 0)}
               for prod in products]
        data = self._call(EP_SHIP, {
            "posting_number": platform_no,
            "packages": [{"products": pkg}],
            "with": {"additional_data": True},
        })
        shipped = data.get("result") or []
        return {"ok": bool(shipped), "postings": shipped,
                "waybill": waybill, "carrier": carrier,
                "note": "Ozon 物流面单由平台生成，追踪号以 posting.tracking_number 为准"}

    # ------------------------------------------------------------------
    # 结算：POST /v3/finance/transaction/list 按 posting_number 归集三类费用
    # ------------------------------------------------------------------
    def fetch_settlement(self, order_rows):
        """拉取财务流水并按票号归集为标准结算结构。

        归集口径（每 posting_number 一行）：
          amount     = Σ accruals_for_sale         （销售应计货款）
          commission = Σ |sale_commission|          （销售佣金，流水中为负数）
          fee        = Σ |services[].price|         （物流/分拣等 processing 费用科目：
                        MarketplaceServiceItemDirectFlowTrans / DelivToCustomer /
                        Fulfillment / Dropoff 等，一律绝对值计入 fee）
        无票号的营销扣费（OperationMarketplaceMarketingActionCost 等）归集到 ad_fee。
        分页：page/page_size，循环至 page > page_count。
        """
        cfg = self._cfg()
        wanted = {o["platform_no"] for o in order_rows} if order_rows else None
        paid_ts = [o.get("paid_at") or 0 for o in order_rows or []]
        t_to = time.time()
        t_from = min([p for p in paid_ts if p] or [t_to - int(cfg.get("lookback_days", 30)) * 86400])
        acc, ad_fee, page = {}, 0.0, 1
        while True:
            data = self._call(EP_FINANCE, {
                "filter": {
                    "date": {"from": _iso(t_from), "to": _iso(t_to)},
                    "operation_type": [],
                    "posting_number": "",
                    "transaction_type": "all",
                },
                "page": page,
                "page_size": PAGE_LIMIT,
            })
            result = data.get("result") or {}
            for op in result.get("operations") or []:
                pn = (op.get("posting") or {}).get("posting_number") or ""
                if not pn:                                   # 无票号：广告/营销/订阅类整店扣费
                    if "Marketing" in (op.get("operation_type") or "") or \
                       "Marketing" in (op.get("type") or ""):
                        ad_fee += abs(float(op.get("amount") or 0))
                    continue
                if wanted is not None and pn not in wanted:
                    continue
                line = acc.setdefault(pn, {"platform_no": pn, "amount": 0.0,
                                           "commission": 0.0, "fee": 0.0})
                line["amount"] += float(op.get("accruals_for_sale") or 0)
                sc = float(op.get("sale_commission") or 0)
                if sc < 0:
                    line["commission"] += -sc
                for svc in op.get("services") or []:
                    line["fee"] += abs(float(svc.get("price") or 0))
            if page >= int(result.get("page_count") or 1):
                break
            page += 1
        lines = [{k: (round(v, 2) if isinstance(v, float) else v) for k, v in ln.items()}
                 for ln in acc.values()]
        return {"period": f"{_iso(t_from)[:10]} ~ {_iso(t_to)[:10]}",
                "lines": lines, "ad_fee": round(ad_fee, 2)}

    # ------------------------------------------------------------------
    # 取消单：POST /v3/posting/fbs/list 过滤 status=cancelled
    # ------------------------------------------------------------------
    def fetch_cancellations(self):
        """增量窗口轮询已取消 FBS 票：filter.status=cancelled，offset 分页
        （v3 fbs/list 返回 result.has_next 指示是否还有下一页）。"""
        cfg = self._cfg()
        if not str(cfg.get("client_id", "")).strip() or not str(cfg.get("api_key", "")).strip():
            return []  # 生态契约：未配置凭证的店铺返回空，不视为故障
        lookback = int(cfg.get("lookback_days", 3)) * 86400
        t = time.time()
        out, offset = [], 0
        while True:
            data = self._call(EP_FBS_LIST, {
                "dir": "ASC",
                "filter": {"since": _iso(t - lookback), "to": _iso(t),
                           "status": "cancelled"},
                "limit": PAGE_LIMIT,
                "offset": offset,
                "with": {"analytics_data": False, "financial_data": False},
            })
            result = data.get("result") or {}
            postings = result.get("postings") or []
            out.extend(p.get("posting_number") for p in postings
                       if p.get("posting_number"))
            if not result.get("has_next"):
                break
            offset += PAGE_LIMIT
        return out

    # ------------------------------------------------------------------
    # 扩展能力（配置向导 / 打单 / 售后 / 商品映射，均为真实端点直连）
    # ------------------------------------------------------------------
    def list_warehouses(self):
        """POST /v1/warehouse/list：列出卖家 FBS/rFBS 仓，配置向导用它帮客户选
        warehouse_id（避免手抄错）。返回精简结构 + 原始 raw 备查。"""
        data = self._call(EP_WAREHOUSES, {})
        out = []
        for w in data.get("result") or []:
            out.append({
                "warehouse_id": w.get("warehouse_id"),
                "name": w.get("name"),
                "is_rfbs": bool(w.get("is_rfbs")),
                "status": w.get("status"),               # created/disabled/blocked/error
                "can_use": str(w.get("status", "")).lower() in ("created", "new"),
            })
        return out

    def get_label(self, posting_number):
        """POST /v2/posting/fbs/package-label：取该票 Ozon 物流面单 PDF 字节流。

        注意：组包（ship）成功后稍等片刻面单才可取（平台异步生成），过早调用
        返回业务错误 POSTINGS_NOT_READY —— 调用方按 retriable 语义稍后重试即可。
        """
        content = self._call(EP_LABEL, {"posting_number": [posting_number]}, raw=True)
        if not isinstance(content, (bytes, bytearray)) or not content.startswith(b"%PDF"):
            raise AdapterError(self.platform,
                               f"面单响应异常（非 PDF），posting={posting_number}",
                               code="bad_label")
        return bytes(content)

    def fetch_returns(self):
        """POST /v1/returns/list：拉取退货/拒收件（售后模块登记与退款核对用）。

        分页为 last_id 游标（非 offset）：带上一页最后一条的 id 续拉，
        has_next=false 停止。映射为标准售后结构：
          id                         -> return_id
          posting_number             -> platform_no
          product.offer_id/quantity  -> sku / qty
          product.price.price        -> price（RUB 字符串转 float）
          visual.status.sys_name     -> status（如 ReturnedToOzon/Cancelled…）
          return_reason_name         -> reason
        """
        cfg = self._cfg()
        lookback = int(cfg.get("lookback_days", 3)) * 86400
        t = time.time()
        out, last_id = [], 0
        while True:
            data = self._call(EP_RETURNS, {
                "filter": {"logistic_return_date": {
                    "time_from": _iso(t - lookback), "time_to": _iso(t)}},
                "limit": 500,
                "last_id": last_id,
            })
            rows = data.get("returns") or []
            for r in rows:
                prod = r.get("product") or {}
                price = prod.get("price") or {}
                out.append({
                    "return_id": r.get("id"),
                    "platform_no": r.get("posting_number"),
                    "sku": prod.get("offer_id"),
                    "qty": int(prod.get("quantity") or 1),
                    "price": float(price.get("price") or 0),
                    "status": ((r.get("visual") or {}).get("status") or {}).get("sys_name"),
                    "reason": r.get("return_reason_name"),
                })
                last_id = r.get("id") or last_id
            if not data.get("has_next") or not rows:
                break
        return out

    def list_products(self):
        """POST /v2/product/list：拉全店 offer_id ↔ product_id 映射
        （改价/下架等按 product_id 操作的端点要用；对账时校验 SKU 是否已上架）。

        分页为 last_id 游标：result.last_id 为空串表示拉完。
        返回 dict: offer_id -> {"product_id", "archived"}。
        """
        out, last_id = {}, ""
        while True:
            data = self._call(EP_PRODUCT_LIST, {
                "filter": {"visibility": "ALL"},
                "last_id": last_id,
                "limit": PAGE_LIMIT,
            })
            result = data.get("result") or {}
            items = result.get("items") or []
            for it in items:
                if it.get("offer_id"):
                    out[it["offer_id"]] = {"product_id": it.get("product_id"),
                                           "archived": bool(it.get("archived"))}
            last_id = result.get("last_id") or ""
            if not last_id or not items:
                break
        return out

    # ---------------- 铺货（新增） ----------------
    def publish_product(self, listing):
        """POST /v2/products/import 创建商品（异步任务）。
        
        Ozon 用 offer_id 作为幂等键：同一 offer_id 重复导入=更新，不会重复建品。
        attributes 传入平台类目属性字典：键为 Ozon attribute id（数字字符串），
        值为 dict {"values":[{"dictionary_value_id":...}]} 或标量（自动包 value）。
        """
        if not isinstance(listing, dict):
            raise AdapterError("ozon", "Ozon 铺货: listing 必须为 dict", code="BadListing", retriable=False)
        sku = str(listing.get("sku") or "").strip()
        name = str(listing.get("name") or "").strip()
        if not sku or not name:
            raise AdapterError("ozon", "Ozon 铺货: sku 与 name 必填", code="BadListing", retriable=False)
        category_id = int(listing.get("category_id") or 0)
        if not category_id:
            raise AdapterError("ozon", "Ozon 铺货: category_id 必填（Ozon 类目 ID）",
                               code="BadListing", retriable=False)
        try:
            price = float(listing.get("price") or 0)
        except (TypeError, ValueError):
            raise AdapterError("ozon", "Ozon 铺货: price 非法", code="BadListing", retriable=False)
        if price <= 0:
            raise AdapterError("ozon", "Ozon 铺货: price 必须 > 0", code="BadListing", retriable=False)

        images = listing.get("images") or []
        if not isinstance(images, list):
            raise AdapterError("ozon", "Ozon 铺货: images 必须为 list", code="BadListing", retriable=False)
        # Ozon 图片用 file_name + index，file_name 为可公开访问的 URL
        image_items = [{"file_name": str(u), "index": i}
                       for i, u in enumerate(images[:15]) if u]  # Ozon 单品最多 15 图

        # 统一 listing 的 attributes 可能是标准名（color/size）或 Ozon 数字属性 ID。
        # 数字键直接用；标准名按常用属性表映射；其余非数字键跳过（不同平台属性不通用，
        # 不能因其他平台的属性名导致 Ozon 铺货整体崩溃）。
        STD_ATTR_IDS = {"color": 10096, "colour": 10096, "size": 10097,
                        "brand": 9021, "material": 10098, "weight": 10234}
        attrs = []
        for k, v in (listing.get("attributes") or {}).items():
            try:
                aid = int(k)
            except (TypeError, ValueError):
                aid = STD_ATTR_IDS.get(str(k).strip().lower())
                if aid is None:
                    continue
            if isinstance(v, dict) and "values" in v:
                attrs.append({"complex_id": 0, "id": aid, "values": v["values"]})
            else:
                attrs.append({"complex_id": 0, "id": aid,
                              "values": [{"value": str(v)}]})
        variants = [v for v in (listing.get("variants") or []) if v]
        if not variants:
            variants = [{"sku": sku, "price": price, "stock": int(listing.get("stock") or 0)}]

        item = {
            "offer_id": sku,
            "name": name,
            "category_id": category_id,
            "price": str(round(price, 2)),
            "old_price": str(round(float(listing.get("old_price") or price), 2)),
            "currency_code": str(listing.get("currency") or "RUB"),
            "images": image_items,
            "attributes": attrs,
        }
        if listing.get("description"):
            item["description"] = str(listing["description"])
        if listing.get("brand"):
            item["brand"] = str(listing["brand"])
        if variants:
            item["skus"] = [{
                "sku": str(v.get("sku") or sku),
                "price": str(round(float(v.get("price") or price), 2)),
                "stock": int(v.get("stock") or 0),
            } for v in variants]

        data = self._call(EP_PRODUCT_IMPORT, {"items": [item]})
        result = data.get("result") or {}
        task_id = str(result.get("task_id") or "")
        errors = result.get("errors") or []
        if errors:
            # 同步校验错误（如类目不存在）：不重试，交编排层告警
            raise AdapterError("ozon", "Ozon 铺货被拒: " + str(errors[0].get("message") or errors[0]),
                               code=str(errors[0].get("code") or "ImportRejected"), retriable=False)
        if not task_id:
            raise AdapterError("ozon", "Ozon 铺货未返回 task_id", code="NoTaskId", retriable=False)
        return {"platform_product_id": None, "task_id": task_id,
                "status": "SUBMITTED", "raw": {"task_id": task_id}}

    def get_publish_status(self, task_id):
        """POST /v1/task/get 查询导入任务：state=finished 成功 / failed 失败。"""
        data = self._call(EP_TASK_GET, {"task_id": str(task_id)})
        result = data.get("result") or {}
        state = str(result.get("state") or "").lower()
        if state == "failed":
            err = result.get("error") or result.get("errors") or "未知错误"
            return {"status": "FAILED", "task_id": task_id, "platform_product_id": None,
                    "error": str(err)}
        if state == "finished":
            return {"status": "PUBLISHED", "task_id": task_id,
                    "platform_product_id": None, "error": None}
        return {"status": "PROCESSING", "task_id": task_id,
                "platform_product_id": None, "error": None}
