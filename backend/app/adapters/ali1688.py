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
import hashlib, hmac, html, json, re, time, random, zlib, requests
from urllib.parse import urlencode

GATEWAY = "https://gw.open.1688.com/openapi"
OAUTH_AUTHORIZE_URL = "https://auth.1688.com/oauth/authorize"
OAUTH_TOKEN_URL = "https://gw.open.1688.com/openapi/param2/1/system.oauth2/getToken/{app_key}"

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


# ================================================================ 商品详情字段解析
# 1688 各接口/版本对图片、类目、属性的嵌套层级不一致（productImage.images /
# productImage.imageList / 顶层 images；attributes 里有的是 attributeValue 有的是 value），
# 统一走多路径兜底解析，避免某个字段缺失就整个铺货失败。

_IMG_TAG_RE = re.compile(r'<img[^>]+src=["\']([^"\']+)["\']', re.I)
_HTML_TAG_RE = re.compile(r"<[^>]+>")


def _dedup_keep(urls):
    """去空、去重、保持原顺序（主图顺序即平台展示顺序，不可乱）。"""
    seen, out = set(), []
    for u in urls or []:
        u = str(u or "").strip()
        if u and u not in seen:
            seen.add(u)
            out.append(u)
    return out


def _norm_img_list(raw):
    """图片列表归一化：元素可能是 URL 字符串，也可能是 {"imageURI":...} 字典。"""
    out = []
    for it in raw or []:
        if isinstance(it, dict):
            out.append(it.get("imageURI") or it.get("url") or it.get("imageUrl") or "")
        else:
            out.append(it)
    return _dedup_keep(out)


def extract_images(info):
    """从商品详情提取 (主图列表, 详情图列表)。

    主图：productImage.images[] / productImage.imageList[] / 顶层 images[]，
          外加 fullPathImageURI（部分接口只给这张主图首图）。
    详情图：description HTML 里的 <img src>（详情长图，通常带促销水印，
           铺货默认只用主图，详情图单独返回供人工挑选）。
    """
    pi = info.get("productImage") or {}
    main_raw = []
    for src in (pi.get("images"), pi.get("imageList"), info.get("images")):
        if isinstance(src, list):
            main_raw.extend(src)
    if pi.get("fullPathImageURI"):
        main_raw.insert(0, pi["fullPathImageURI"])
    main = _norm_img_list(main_raw)
    detail = _dedup_keep(_IMG_TAG_RE.findall(str(info.get("description") or "")))
    # 详情图里若混入主图，去掉重复（保持主图优先级）
    detail = [u for u in detail if u not in set(main)]
    return main, detail


def extract_attributes(info):
    """商品属性 → {属性名: 属性值}。

    1688 返回 attributes[] 形如 {attributeID, attributeName, attributeValue}，
    值是字符串或字符串数组（多选属性）。这里只保留名称→值，attributeID 供需要时
    由平台适配器按类目属性表再映射（Amazon/Ozon 需数字属性 ID 的场景）。
    """
    out = {}
    for a in (info.get("attributes") or []):
        if not isinstance(a, dict):
            continue
        name = str(a.get("attributeName") or a.get("name") or "").strip()
        val = a.get("attributeValue")
        if val in (None, "", []):
            val = a.get("value")
        if isinstance(val, (list, tuple)):
            val = ",".join(str(v) for v in val if v not in (None, ""))
        if name and val not in (None, ""):
            out[name] = str(val)
    return out


def plain_text(html_text):
    """详情 HTML → 纯文本摘要（平台描述字段多为纯文本，长图另行处理）。"""
    return re.sub(r"\s+", " ", html.unescape(_HTML_TAG_RE.sub(" ", str(html_text or "")))).strip()


def _num(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default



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


# ================================================================ OAuth2 授权与令牌
# access_token 约 10 小时过期、refresh_token 半年，必须能自动刷新并回写配置，
# 否则接入后第二天就全线 401。以下三个函数走的是不走签名的 OAuth2 端点。

def authorize_url(app_key, redirect_uri):
    """买家账号授权页 URL：用户登录 1688 并同意后，浏览器跳回 redirect_uri 带 code。"""
    if not app_key:
        raise ValueError("app_key 未配置")
    return OAUTH_AUTHORIZE_URL + "?" + urlencode(
        {"client_id": app_key, "site": "1688", "redirect_uri": redirect_uri or ""})


def _token_request(app_key, app_secret, payload):
    """OAuth2 令牌端点统一调用（client_id/client_secret + grant 参数）。"""
    if not (app_key and app_secret):
        raise ValueError("app_key / app_secret 未配置，无法换取令牌")
    url = OAUTH_TOKEN_URL.format(app_key=app_key)
    body = {"client_id": app_key, "client_secret": app_secret}
    body.update({k: v for k, v in payload.items() if v not in (None, "")})
    resp = requests.post(url, data=body, timeout=15)
    try:
        data = resp.json()
    except ValueError:
        raise RuntimeError(f"1688 OAuth 返回非 JSON（HTTP {resp.status_code}）：{resp.text[:200]}")
    if not isinstance(data, dict) or data.get("error") or data.get("error_code"):
        raise RuntimeError(f"1688 OAuth 失败：{str(data)[:300]}")
    if not data.get("access_token"):
        raise RuntimeError(f"1688 OAuth 未返回 access_token：{str(data)[:300]}")
    return data


def exchange_token(app_key, app_secret, code, redirect_uri=""):
    """授权码 code → access_token / refresh_token（grant_type=authorization_code）。"""
    if not code:
        raise ValueError("授权码 code 不能为空")
    return _token_request(app_key, app_secret,
                          {"grant_type": "authorization_code",
                           "code": code, "redirect_uri": redirect_uri})


def refresh_access_token(app_key, app_secret, refresh_token):
    """用 refresh_token 换新的 access_token（grant_type=refresh_token）。"""
    if not refresh_token:
        raise ValueError("refresh_token 不能为空")
    return _token_request(app_key, app_secret,
                          {"grant_type": "refresh_token", "refresh_token": refresh_token})


class Ali1688Client:
    """1688 采购侧客户端（独立于销售 PlatformAdapter 的接口体系）。

    config: {"app_key":..., "app_secret":..., "access_token":...}
    凭证不全时自动进入 mock 模式，保证无外网/无凭证环境全链路可演示。
    """
    platform = "1688"

    # 令牌失效时网关返回的 error_code / message 特征（命中即自动刷新后重试一次）
    _TOKEN_ERR_HINTS = ("token", "unauthorized", "authorize", "登录", "授权", "expired")

    def __init__(self, config=None, on_refresh=None):
        self.cfg = dict(config or {})
        # 令牌刷新后的回写回调（由 s1688 模块注入：加密落库，避免每次新建 Client 后丢令牌）
        self.on_refresh = on_refresh

    @property
    def is_mock(self):
        return not (self.cfg.get("app_key") and self.cfg.get("app_secret")
                    and self.cfg.get("access_token"))

    def refresh_token(self):
        """用 refresh_token 换新令牌，就地更新配置并回调落库。返回新配置。"""
        new = refresh_access_token(self.cfg.get("app_key"), self.cfg.get("app_secret"),
                                   self.cfg.get("refresh_token"))
        self.cfg["access_token"] = new["access_token"]
        if new.get("refresh_token"):
            self.cfg["refresh_token"] = new["refresh_token"]
        self.cfg["token_expires_at"] = time.time() + _num(new.get("expires_in"), 36000)
        if self.on_refresh:
            self.on_refresh(dict(self.cfg))
        return dict(self.cfg)

    def _ensure_token(self):
        """临近过期（5 分钟内）先用 refresh_token 换新，减少一次失败往返。"""
        exp = _num(self.cfg.get("token_expires_at"), 0)
        if self.cfg.get("refresh_token") and exp and time.time() > exp - 300:
            self.refresh_token()

    # ---------------------------------------------------------------- 调用框架
    def _call(self, namespace, api_name, version=1, **params):
        """真实调用：POST 表单到 AOP 网关，自动补时间戳与签名。

        参数值若为 dict/list 会 JSON 序列化（1688 复杂参数如 addressParam 走 JSON 字符串）。
        令牌失效时自动刷新并重试一次；重试仍失败则抛出，由上层落告警。
        """
        self._ensure_token()
        try:
            return self._raw_call(namespace, api_name, version, params)
        except RuntimeError as e:
            msg = str(e).lower()
            if not (self.cfg.get("refresh_token") and any(h in msg for h in self._TOKEN_ERR_HINTS)):
                raise
            self.refresh_token()
            return self._raw_call(namespace, api_name, version, params)

    def _raw_call(self, namespace, api_name, version, params):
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
            info = data.get("productInfo") or data.get("result") or {}
            if not isinstance(info, dict):
                info = {}
            sale = info.get("saleInfo") or {}
            ranges = [{"beginQuantity": int(r.get("startQuantity") or 1),
                       "price": float(r.get("price") or 0)}
                      for r in (sale.get("priceRanges") or [])]
            images, detail_images = extract_images(info)
            return {
                "offerId": str(offer_id),
                "subject": info.get("subject", ""),
                "supplier": (info.get("supplierLoginId") or info.get("companyName") or ""),
                "moq": int(sale.get("minOrderQuantity") or 1),
                "price": ranges[0]["price"] if ranges else _num(sale.get("unitPrice")),
                "priceRanges": ranges,
                "skus": [{"skuId": str(s.get("skuId") or ""),
                          "spec": ";".join(f"{a.get('attributeName')}:{a.get('attributeValue')}"
                                           for a in (s.get("attributes") or [])
                                           if isinstance(a, dict)),
                          "price": _num(s.get("price")),
                          "stock": int(s.get("amountOnSale") or 0)}
                         for s in (info.get("skuInfos") or [])],
                # 铺货所需字段
                "images": images,
                "detail_images": detail_images,
                "category_id": str(info.get("categoryID") or info.get("categoryId") or ""),
                "attributes": extract_attributes(info),
                "description": str(info.get("description") or ""),
                "brand": str(info.get("brandName") or info.get("brand") or ""),
                "offline": info.get("status") not in (None, "published"),
                "stock": int(sale.get("amountOnSale") or 0),
                "mock": False,
            }
        # -------- mock：offerId 派生确定性详情 --------
        h = _seed_int(offer_id)
        price = round(5 + (h % 4000) / 100.0, 2)
        moq = (2, 10, 50)[h % 3]
        colors = ("黑色", "白色", "藏青", "米灰")
        n_img = 3 + h % 3          # 3~5 张主图
        return {
            "offerId": str(offer_id),
            "subject": f"1688 货源 {offer_id} 工厂直供 支持一件代发",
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
            # 铺货所需字段（mock 图片用保留域名 .test，绝不冒充真实 CDN，
            # 真实发布前必须在 listing.images 覆盖为平台可访问的真实图片）
            "images": [f"https://mock.autoerp.test/1688/{offer_id}/{i}.jpg" for i in range(n_img)],
            "detail_images": [f"https://mock.autoerp.test/1688/{offer_id}/d{i}.jpg"
                              for i in range(2)],
            "category_id": str(100000 + h % 90000),
            "attributes": {"品牌": "无品牌", "货号": f"H{offer_id}", "产地": "中国"},
            "description": f"<p>1688 货源 {offer_id} 工厂直供</p>"
                           f"<img src=\"https://mock.autoerp.test/1688/{offer_id}/d0.jpg\"/>",
            "brand": "",
            "offline": False,
            "stock": 2000 + h % 8000,
            "mock": True,
        }

    # ---------------------------------------------------------------- 铺货转换
    def to_listing(self, offer_id, overrides=None, detail=None):
        """1688 货源 → 铺货统一 listing（字段定义见 adapters/base.py 的 LISTING_SCHEMA）。

        overrides 可覆盖/补充：sku / name / description / currency / price / markup /
        images / attributes / category_id / category_map={平台: 平台类目ID} / stock / variants。

        定价规则：overrides.price 优先；否则 1688 单价 × markup（默认 2.5）保留两位。
        类目规则：1688 的 categoryID 与 Amazon/Ozon/TikTok/Shopee 类目体系完全不同，
          绝不直接复用 —— category_map 必须由调用方按目标平台提供真实类目 ID，
          缺失时本方法照常产出 listing，由编排层回报 missing_category 提示人工补齐。

        返回 (listing, detail)：listing 可直接建铺货批次；detail 含 1688 原价/起订量/
        详情图等参考信息，供前端预览。
        """
        o = dict(overrides or {})
        d = detail or self.get_product_detail(offer_id)
        if d.get("offline"):
            raise ValueError(f"1688 货源 #{offer_id} 已下架，不能铺货")

        markup = _num(o.get("markup"), 2.5)
        if markup <= 0:
            # 显式传 0/负数视为调用方笔误，直接拒绝而不是悄悄回落到默认倍数（会算错售价）
            raise ValueError("markup 必须为正数")
        cost = _num(d.get("price"))
        default_price = round(cost * markup, 2)
        price = default_price if o.get("price") in (None, "") else _num(o.get("price"), default_price)

        sku = str(o.get("sku") or f"1688-{offer_id}")
        raw_imgs = o.get("images")
        if isinstance(raw_imgs, str):
            raw_imgs = [raw_imgs]
        images = _dedup_keep(raw_imgs if isinstance(raw_imgs, list) else []) \
            or list(d.get("images") or [])

        attrs = {str(k): str(v) for k, v in (d.get("attributes") or {}).items()}
        if isinstance(o.get("attributes"), dict):
            attrs.update({str(k): str(v) for k, v in o["attributes"].items()})

        raw_variants = o.get("variants")
        variants = []
        if isinstance(raw_variants, list) and raw_variants:
            for i, v in enumerate(raw_variants):
                if not isinstance(v, dict):
                    continue
                variants.append({
                    "sku": str(v.get("sku") or f"{sku}-{i + 1}"),
                    "price": _num(v.get("price"), price),
                    "stock": int(_num(v.get("stock"), 0)),
                    "attributes": v.get("attributes") or {},
                })
        else:
            # 无显式覆盖时按 1688 的 SKU 规格自动生成变体（价格同样套 markup）
            for i, s in enumerate(d.get("skus") or []):
                variants.append({
                    "sku": f"{sku}-{i + 1}",
                    "price": round(_num(s.get("price"), cost) * markup, 2),
                    "stock": int(_num(s.get("stock"), 0)),
                    "attributes": {"规格": str(s.get("spec") or "")},
                })

        listing = {
            "sku": sku,
            "name": str(o.get("name") or d.get("subject") or f"1688-{offer_id}"),
            "description": str(o.get("description")
                               or plain_text(d.get("description"))
                               or d.get("subject") or ""),
            "category_id": o.get("category_id"),
            "price": float(price or 0),
            "currency": str(o.get("currency") or "USD"),
            "images": images,
            "brand": str(o.get("brand") or d.get("brand") or ""),
            "weight": _num(o.get("weight"), 0.3) or 0.3,
            "attributes": attrs,
            "variants": variants,
            "stock": int(_num(o.get("stock"), _num(d.get("stock")))),
            # 下划线前缀为内部字段：发布前由编排层剥离，不会下发到平台
            "_source": {"platform": "1688", "offer_id": str(offer_id),
                        "supplier": d.get("supplier"), "cost": cost,
                        "moq": d.get("moq"),
                        "images_mock": bool(d.get("mock"))},
        }
        cmap = o.get("category_map")
        if isinstance(cmap, dict) and cmap:
            listing["_category_map"] = {str(k): v for k, v in cmap.items()}
        return listing, d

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
