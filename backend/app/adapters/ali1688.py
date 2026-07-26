"""1688（阿里巴巴国内批发站）开放平台采购客户端 —— 无货源/代发链路专用。

与销售侧 PlatformAdapter 完全独立：1688 在本系统里是"货源供给方"，不是销售渠道，
因此不进 adapters.REGISTRY，由 s1688 模块直接实例化 Ali1688Client 使用。

== 接入步骤（拿到企业支付宝/1688 买家账号后）==
1. 入驻 1688 开放平台 https://open.1688.com ，创建"自研应用"，获得 appKey / appSecret
2. 申请 API 权限包：商品搜索(com.alibaba.product) + 交易(com.alibaba.trade)；
   跨境代采需额外申请「跨境宝/CyBg 跨境订单」权限包（alibaba.trade.createOrder4CyBg 等）
3. 买家账号 OAuth2 授权：引导登录 https://auth.1688.com/oauth/authorize?client_id=appKey
   &site=1688&redirect_uri=... ，回调拿 code，用 code 换 access_token / refresh_token
   （access_token 有效期约 10 小时，refresh_token 半年，需定时刷新并回写配置）
4. 支付：API 只能"创建"订单，付款需以下方式之一 —— 详见本文件底部 PAY_NOTE

== 签名协议（阿里系 AOP 网关，与淘宝 TOP 的 md5 拼接同源但算法不同）==
网关：https://gw.open.1688.com/openapi/param2/{version}/{namespace}/{apiName}/{appKey}
签名因子 = urlPath + 所有业务参数按 key 升序的 "key+value" 无分隔拼接
  其中 urlPath = "param2/{version}/{namespace}/{apiName}/{appKey}"（不含网关域名与开头斜杠）
_aop_signature = HMAC-SHA1(key=appSecret, msg=签名因子) 的十六进制【大写】
签名后 _aop_signature 与业务参数一起 POST（form 表单）提交。

== Mock 模式 ==
appKey/appSecret/access_token 任一缺失即进入内置模拟：搜索/详情按关键词与 offerId
CRC32 派生确定性数据；下单返回模拟单号（MO 前缀）并登记到 _MOCK_ORDERS；
订单状态随时间自动推进：下单 8 秒内"待发货"→ 16 秒内"已发货(含快递单号)"→ 之后"已签收"。
测试可直接改 _MOCK_ORDERS[oid]["created"] 快进时间，保证全链路演示与断言可控。
"""
import hashlib, hmac, json, time, random, zlib, requests

GATEWAY = "https://gw.open.1688.com/openapi"

# 模拟订单登记表：orderId -> {"created": epoch秒, "offer_id":..., "sku_id":..., "qty":...}
# 模块级共享：s1688 模块每次新建 Client 也能查到之前下的模拟单；测试可回拨 created 快进状态。
_MOCK_ORDERS = {}
MOCK_SEND_AFTER = 8    # 秒：模拟供应商发货时长（待发货 → 已发货）
MOCK_SIGN_AFTER = 16   # 秒：模拟国内快递时长（已发货 → 已签收/到达中转仓）

MOCK_SUPPLIERS = [
    "义乌市百汇日用品厂", "深圳华强北数码批发行", "广州白云美妆源头工厂",
    "杭州四季青服饰一件代发", "东莞长安五金制品厂", "佛山南海家居用品公司",
]

# 状态码 → 中文（getBuyerView 的 status 字段，真实值为小写英文枚举）
TRADE_STATUS_TEXT = {
    "waitbuyerpay": "待付款",
    "waitsellersend": "待发货",
    "waitbuyerreceive": "已发货",
    "confirm_goods": "已收货",
    "signed": "已签收",
    "success": "交易成功",
    "cancel": "已取消",
    "terminated": "已终止",
}


def _seed_int(s):
    """确定性种子：mock 数据全部由 CRC32 派生，同输入同输出，测试可精确断言。"""
    return zlib.crc32(str(s).encode("utf-8"))


def aop_signature(url_path, params, app_secret):
    """1688 AOP 网关签名（真实可测的核心算法）。

    url_path 形如 "param2/1/com.alibaba.product/alibaba.product.productList/appKey"；
    params 为全部待提交参数（不含 _aop_signature 本身，None 值剔除）；
    返回 HMAC-SHA1 十六进制大写。
    """
    factors = url_path + "".join(
        k + str(params[k]) for k in sorted(params)
        if k != "_aop_signature" and params[k] is not None)
    return hmac.new(str(app_secret).encode("utf-8"), factors.encode("utf-8"),
                    hashlib.sha1).hexdigest().upper()


class Ali1688Client:
    """1688 采购侧客户端（独立于销售 PlatformAdapter 的接口体系）。

    config: {"app_key":..., "app_secret":..., "access_token":...}
    凭证不全时自动进入 mock 模式，保证无外网/无凭证环境全链路可演示。
    """
    platform = "1688"

    def __init__(self, config=None):
        self.cfg = dict(config or {})

    @property
    def is_mock(self):
        return not (self.cfg.get("app_key") and self.cfg.get("app_secret")
                    and self.cfg.get("access_token"))

    # ---------------------------------------------------------------- 调用框架
    def _call(self, namespace, api_name, version=1, **params):
        """真实调用：POST 表单到 AOP 网关，自动补时间戳与签名。

        参数值若为 dict/list 会 JSON 序列化（1688 复杂参数如 addressParam 走 JSON 字符串）。
        """
        url_path = f"param2/{version}/{namespace}/{api_name}/{self.cfg.get('app_key', '')}"
        payload = {}
        for k, v in params.items():
            if v is None:
                continue
            payload[k] = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)
        payload["access_token"] = self.cfg.get("access_token", "")
        payload["_aop_timestamp"] = str(int(time.time() * 1000))
        payload["_aop_signature"] = aop_signature(url_path, payload, self.cfg.get("app_secret", ""))
        resp = requests.post(f"{GATEWAY}/{url_path}", data=payload, timeout=15)
        data = resp.json()
        if isinstance(data, dict) and (data.get("error_code") or data.get("errorCode")):
            raise RuntimeError(
                f"1688 API {api_name} error {data.get('error_code') or data.get('errorCode')}: "
                f"{data.get('error_message') or data.get('errorMessage')}")
        return data

    # ---------------------------------------------------------------- 商品搜索
    def search_product(self, keyword, page=1, page_size=20):
        """按关键词搜货源 → com.alibaba.product : alibaba.product.productList

        真实字段映射：productList[] 的 productID→offerId、subject、referencePrice、
        minOrderQuantity→moq、sellerLoginId/companyName→supplier、saleQuantity→saleCount。

        TODO(图搜)：1688 还提供拍照搜款 alibaba.product.imageQuery（上传图片 base64 →
        imageId → 以图搜同款/相似款），跨境选品强烈建议接入；需单独申请「图搜」权限包，
        且图片 ≤3MB、jpg/png。本版本仅关键词搜索，图搜留待权限开通后补充。
        """
        if not self.is_mock:
            data = self._call("com.alibaba.product", "alibaba.product.productList",
                              keywords=keyword, pageNo=page, pageSize=page_size)
            rows = (data.get("result") or {}).get("productList") or data.get("productList") or []
            return [{
                "offerId": str(r.get("productID") or r.get("offerId") or ""),
                "subject": r.get("subject", ""),
                "price": float(r.get("referencePrice") or 0),
                "moq": int(r.get("minOrderQuantity") or 1),
                "supplier": r.get("companyName") or r.get("sellerLoginId") or "",
                "saleCount": int(r.get("saleQuantity") or 0),
                "url": f"https://detail.1688.com/offer/{r.get('productID')}.html",
            } for r in rows]
        # -------- mock：关键词派生确定性货源列表 --------
        base = _seed_int(keyword)
        out = []
        for i in range(min(int(page_size), 8)):
            h = _seed_int(f"{keyword}#{(page - 1) * page_size + i}")
            offer_id = str(600000000000 + h % 99999999999)
            price = round(5 + (h % 4000) / 100.0, 2)
            out.append({
                "offerId": offer_id,
                "subject": f"{keyword} 源头工厂现货批发 支持一件代发 款{i + 1}",
                "price": price,
                "moq": (2, 2, 10, 10, 50)[h % 5],
                "supplier": MOCK_SUPPLIERS[(base + i) % len(MOCK_SUPPLIERS)],
                "saleCount": 100 + h % 9000,
                "url": f"https://detail.1688.com/offer/{offer_id}.html",
            })
        return out

    # ---------------------------------------------------------------- 商品详情
    def get_product_detail(self, offer_id):
        """货源详情（SKU 规格 / 价格阶梯 / 起订量）→ alibaba.product.productInfo

        真实字段映射：productInfo.skuInfos[]（specId/skuId/attributes/price/amountOnSale）、
        saleInfo.priceRanges[]（startQuantity+price 即阶梯价）、saleInfo.minOrderQuantity、
        productInfo.status（published=在售，其余视为下架）。
        """
        if not self.is_mock:
            data = self._call("com.alibaba.product", "alibaba.product.productInfo",
                              productID=offer_id)
            info = (data.get("productInfo") or data.get("result") or {})
            sale = info.get("saleInfo") or {}
            ranges = [{"beginQuantity": int(r.get("startQuantity") or 1),
                       "price": float(r.get("price") or 0)}
                      for r in (sale.get("priceRanges") or [])]
            return {
                "offerId": str(offer_id),
                "subject": info.get("subject", ""),
                "supplier": (info.get("supplierLoginId") or ""),
                "moq": int(sale.get("minOrderQuantity") or 1),
                "price": ranges[0]["price"] if ranges else float(sale.get("unitPrice") or 0),
                "priceRanges": ranges,
                "skus": [{"skuId": str(s.get("skuId") or ""),
                          "spec": ";".join(f"{a.get('attributeName')}:{a.get('attributeValue')}"
                                           for a in (s.get("attributes") or [])),
                          "price": float(s.get("price") or 0),
                          "stock": int(s.get("amountOnSale") or 0)}
                         for s in (info.get("skuInfos") or [])],
                "offline": info.get("status") not in (None, "published"),
                "stock": int(sale.get("amountOnSale") or 0),
            }
        # -------- mock：offerId 派生确定性详情 --------
        h = _seed_int(offer_id)
        price = round(5 + (h % 4000) / 100.0, 2)
        moq = (2, 10, 50)[h % 3]
        colors = ("黑色", "白色", "藏青", "米灰")
        return {
            "offerId": str(offer_id),
            "subject": f"1688 货源 {offer_id} 工厂直供",
            "supplier": MOCK_SUPPLIERS[h % len(MOCK_SUPPLIERS)],
            "moq": moq,
            "price": price,
            # 价格阶梯：量大价优（moq / 5×moq / 20×moq 三档）
            "priceRanges": [
                {"beginQuantity": moq, "price": price},
                {"beginQuantity": moq * 5, "price": round(price * 0.95, 2)},
                {"beginQuantity": moq * 20, "price": round(price * 0.90, 2)},
            ],
            "skus": [{"skuId": f"sku-{offer_id}-{i}", "spec": f"颜色:{c}",
                      "price": round(price + i * 0.5, 2), "stock": 500 + (h + i * 131) % 5000}
                     for i, c in enumerate(colors[: 2 + h % 3])],
            "offline": False,
            "stock": 2000 + h % 8000,
        }

    # ---------------------------------------------------------------- 下单
    def create_order(self, offer_id, sku_id, qty, address):
        """创建 1688 采购单（收货地址 = 我方中转仓）
        → com.alibaba.trade : alibaba.trade.fastCreateOrder（快速下单，免购物车）

        address 结构（addressParam）：{"fullName","mobile","provinceText","cityText",
        "areaText","townText","address","postCode"} —— 本系统固定填中转仓收货组。
        cargoParamList: [{"offerId","specId"(或 skuId),"quantity"}]

        ⚠ 跨境代采建议改用 alibaba.trade.createOrder4CyBg（跨境宝专用建单接口）：
        - 支持跨境贸易类型标记（tradeType=fxassure 跨境担保交易）、境外收货人报关信息
        - 结算走跨境宝人民币账户，可出口退税/合规凭证
        - 需在开放平台单独申请「跨境订单」权限包；接口参数与 fastCreateOrder 基本兼容，
          仅多 outOrderInfo(外部单号)/tradeType 字段 —— 切换时改 api_name 与补两参即可。

        付款不在本方法内：见 PAY_NOTE（诚E赊/支付宝代扣协议，兜底人工确认）。
        """
        qty = int(qty)
        if qty <= 0:
            raise ValueError("采购数量必须为正")
        if not self.is_mock:
            data = self._call(
                "com.alibaba.trade", "alibaba.trade.fastCreateOrder",
                flow="general",     # general=大市场交易流程；跨境宝走 createOrder4CyBg
                addressParam=address,
                cargoParamList=[{"offerId": str(offer_id), "specId": str(sku_id or ""),
                                 "quantity": qty}])
            result = data.get("result") or data
            return {"orderId": str(result.get("orderId") or ""),
                    "totalAmount": round(float(result.get("totalSuccessAmount") or 0), 2),
                    "postFee": round(float(result.get("postFee") or 0), 2)}
        # -------- mock：登记模拟单，返回模拟单号 --------
        detail = self.get_product_detail(offer_id)
        oid = f"MO{int(time.time() * 1000)}{random.randint(100, 999)}"
        _MOCK_ORDERS[oid] = {"created": time.time(), "offer_id": str(offer_id),
                             "sku_id": str(sku_id or ""), "qty": qty}
        return {"orderId": oid,
                "totalAmount": round(detail["price"] * qty, 2),
                "postFee": 0.0}

    # ---------------------------------------------------------------- 订单状态
    def get_order_status(self, order_id):
        """查询采购单状态 → com.alibaba.trade : alibaba.trade.getBuyerView

        返回统一结构：{"orderId","status","statusText","logisticsNo"}
        status 枚举（真实平台）：waitbuyerpay/waitsellersend(待发货)/
        waitbuyerreceive(已发货)/confirm_goods/signed(已签收)/success/cancel。
        物流单号在 nativeLogistics.logisticsItems[].logisticsBillNo。
        """
        if not self.is_mock:
            data = self._call("com.alibaba.trade", "alibaba.trade.getBuyerView",
                              webSite="1688", orderId=str(order_id))
            result = data.get("result") or {}
            base = result.get("baseInfo") or {}
            status = str(base.get("status") or "").lower()
            items = ((result.get("nativeLogistics") or {}).get("logisticsItems") or [])
            waybill = str(items[0].get("logisticsBillNo")) if items else ""
            return {"orderId": str(order_id), "status": status,
                    "statusText": TRADE_STATUS_TEXT.get(status, status),
                    "logisticsNo": waybill}
        # -------- mock：按下单后经过的时间自动推进 --------
        rec = _MOCK_ORDERS.setdefault(str(order_id), {"created": time.time()})
        elapsed = time.time() - rec["created"]
        if elapsed < MOCK_SEND_AFTER:
            status, waybill = "waitsellersend", ""
        elif elapsed < MOCK_SIGN_AFTER:
            status = "waitbuyerreceive"
            waybill = f"YT{_seed_int(order_id) % 10 ** 10:010d}"   # 确定性模拟快递单号
        else:
            status = "signed"
            waybill = f"YT{_seed_int(order_id) % 10 ** 10:010d}"
        return {"orderId": str(order_id), "status": status,
                "statusText": TRADE_STATUS_TEXT.get(status, status), "logisticsNo": waybill}


PAY_NOTE = """1688 采购单支付说明（API 无法直接划扣现金，三种落地方案）：
1. 诚E赊（推荐）：1688 官方账期支付。买家开通后，API 建单可选 tradeType=creditBuy，
   订单自动用赊账额度支付、确认收货后 T+N 还款 —— 全自动无人值守的唯一正路。
2. 支付宝免密代扣协议：签约 alibaba.alipay.url.get 获取支付链接后由绑定的企业支付宝
   代扣（需在支付宝端签"批量代扣"协议，单笔限额内自动扣款）。
3. 人工确认兜底：以上均未开通时，系统建单后停在"待付款"，采购看板会出现
   「待付款」提示，人工到 1688 网页端批量付款，付款后轮询会自动推进后续状态。
本系统默认按 3 兜底：金额阈值内自动建单，是否自动扣款取决于账号侧协议开通情况。"""
