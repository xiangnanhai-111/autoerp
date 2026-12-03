"""Shopee OpenAPI v2 适配器骨架（真实对接模板）。

接入步骤（拿到店铺后）：
1. 入驻 Shopee 开放平台 https://open.shopee.com ，创建应用获得 partner_id / partner_key
   （先在测试环境 partner.test-stable.shopeemobile.com 联调，再申请上生产）
2. 店铺授权：生成授权链接 /api/v2/shop/auth_partner（带 partner_id+sign+redirect），
   卖家登录确认后回调返回 code + shop_id，用 code 换 access_token/refresh_token
3. access_token 有效期 4 小时，refresh_token 30 天 —— 必须做定时刷新任务
   （/api/v2/auth/access_token/get，refresh_token 单次有效，刷新后要落库覆盖）

partner_id / shop_id 体系（Shopee 特色，区别于国内平台）：
- partner_id：ISV/开发者应用维度，一个应用服务多店铺；参与所有签名
- shop_id：店铺维度，授权后获得；「店铺级 API」必须同时传 shop_id + access_token
- merchant_id：跨境主账号（CB 商家）维度，商家级 API（如全球商品）用 merchant_id 替代 shop_id
- 公共 API（auth 类）仅需 partner 级签名，不带 token/shop_id

签名规范（HMAC-SHA256，本实现真实可测）：
  base_string 按 API 类型拼接（无分隔符）：
    公共 API：  partner_id + api_path + timestamp
    店铺级 API：partner_id + api_path + timestamp + access_token + shop_id
    商家级 API：partner_id + api_path + timestamp + access_token + merchant_id
  sign = HMAC_SHA256(key=partner_key, msg=base_string) 的十六进制【小写】
  请求时 partner_id/timestamp/sign(+access_token/shop_id) 全部放 URL query
  timestamp 为 unix 秒，与服务端偏差 ±5 分钟内有效
"""
import hashlib, hmac, time, json, requests
from .base import PlatformAdapter
from ..vault import dec_config

HOST = "https://partner.shopeemobile.com"             # 生产（全球通用）
HOST_TEST = "https://partner.test-stable.shopeemobile.com"  # 测试环境
# 特殊站点独立域名（巴西合规要求；中国大陆卖家主体走 CN 域名），按店铺站点选择
SITE_HOSTS = {"BR": "https://openplatform.shopee.com.br",
              "CN": "https://openplatform.shopee.cn"}


def shopee_sign(partner_id, api_path, timestamp, partner_key, access_token="", shop_id=""):
    """Shopee v2 签名真实实现：HMAC-SHA256(partner_key, 拼接串)，十六进制小写。

    公共 API 不传 access_token/shop_id；店铺级 API 两者必传（顺序 token 在前）。
    """
    base = f"{partner_id}{api_path}{timestamp}{access_token}{shop_id}"
    return hmac.new(str(partner_key).encode("utf-8"), base.encode("utf-8"),
                    hashlib.sha256).hexdigest()


def build_auth_url(partner_id, partner_key, redirect_url, timestamp=None, test_env=False):
    """店铺授权链接生成真实实现（公共 API 签名：partner_id + path + timestamp）。

    卖家打开此链接登录确认后，redirect_url 会收到 code + shop_id，
    再用 code 调 /api/v2/auth/token/get 换 access_token/refresh_token。
    """
    ts = int(timestamp or time.time())
    path = "/api/v2/shop/auth_partner"
    sign = shopee_sign(partner_id, path, ts, partner_key)
    host = HOST_TEST if test_env else HOST
    from urllib.parse import quote
    return (f"{host}{path}?partner_id={partner_id}&timestamp={ts}"
            f"&sign={sign}&redirect={quote(str(redirect_url), safe='')}")


class ShopeeAdapter(PlatformAdapter):
    platform = "shopee"
    REQUIRED_KEYS = ("partner_id", "partner_key", "shop_id", "access_token")

    def _cfg(self):
        return dec_config(self.shop.get("config_json"))

    # ---------------- 调用框架（店铺级 API） ----------------
    def _call(self, api_path, method="GET", query=None, body=None, test_env=False):
        cfg = self._cfg()
        ts = int(time.time())
        pid, sid = str(cfg.get("partner_id", "")), str(cfg.get("shop_id", ""))
        token = cfg.get("access_token", "")
        params = {
            "partner_id": pid, "timestamp": ts, "shop_id": sid, "access_token": token,
            "sign": shopee_sign(pid, api_path, ts, cfg.get("partner_key", ""), token, sid),
            **(query or {}),
        }
        resp = requests.request(method, (HOST_TEST if test_env else HOST) + api_path,
                                params=params, json=body, timeout=15)
        data = resp.json()
        if data.get("error"):
            raise RuntimeError(f"Shopee API error {data['error']}: {data.get('message')}")
        return data.get("response", data)

    # ---------------- token 刷新框架 ----------------
    def refresh_token(self):
        """access_token 刷新框架（4 小时有效，建议每 3.5 小时定时刷新）。

        TODO：POST /api/v2/auth/access_token/get（公共级签名：partner_id+path+timestamp）
          body: {"refresh_token": cfg['refresh_token'], "partner_id": int(partner_id),
                 "shop_id": int(shop_id)}
          → {"access_token","refresh_token","expire_in"}；refresh_token 单次有效，
          必须原子回写 config_json（刷新失败旧 token 已废，需告警人工重授权）。
        """
        raise NotImplementedError("Shopee: TODO /api/v2/auth/access_token/get 刷新并回写 shops.config_json")

    # ---------------- 订单类 ----------------
    def fetch_new_orders(self):
        """拉取待发货订单。

        TODO 接口：GET /api/v2/order/get_order_list
          query：time_range_field=pay_time、time_from/time_to（epoch 秒，窗口<=15 天，建议 10 分钟）、
                 order_status=READY_TO_SHIP、page_size(<=100)、cursor 翻页
          详情：GET /api/v2/order/get_order_detail（order_sn_list 逗号分隔<=50 单，
                response_optional_fields=buyer_username,recipient_address,item_list,pay_time,total_amount）
        TODO 字段映射（Shopee → 标准订单结构）：
          order_sn                  -> platform_no（形如 2407011ABCDEFG）
          buyer_username            -> buyer
          recipient_address.name    -> receiver（部分站点脱敏，全量需申请数据权限）
          recipient_address.full_address -> address
          recipient_address.state / region 站点码(SG/MY/TH/VN/PH/TW/BR) -> region
          pay_time                  -> paid_at（epoch 秒直接用）
          total_amount              -> amount（当地币种：注意 currency 字段，需汇率折算记账）
          item_list[]:
            model_sku / item_sku    -> items[].sku（model_sku=规格级商家编码，优先；空取 item_sku）
            model_quantity_purchased -> items[].qty
            model_discounted_price  -> items[].price
        """
        raise NotImplementedError("Shopee: 填入 partner/shop 凭证后按 TODO 实现 get_order_list 映射")

    # ---------------- 库存类 ----------------
    def push_inventory(self, sku_qty_map):
        """TODO 接口：POST /api/v2/product/update_stock
          body：item_id、stock_list:[{model_id, seller_stock:[{stock:数量}]}]（绝对覆盖）
        TODO 映射：本地 sku -> shopee item_id/model_id：
          GET /api/v2/product/get_item_list + get_model_list 按 model_sku 反查建映射表；
          批量接口单次<=50 个 model，超出分批；限流约 10 QPS/partner。
        """
        raise NotImplementedError("Shopee: TODO POST /api/v2/product/update_stock(item_id, model_id, stock)")

    # ---------------- 发货类 ----------------
    def notify_shipment(self, platform_no, waybill, carrier="ZTO"):
        """TODO 流程（Shopee 发货为三步，与国内平台差异最大处）：
          1) GET /api/v2/logistics/get_shipping_parameter?order_sn=platform_no
             → 判断 pickup（揽收）/ dropoff（自寄）模式及必填参数
          2) POST /api/v2/logistics/ship_order（order_sn + pickup/dropoff 参数）
          3) 运单号：多数渠道由 Shopee 分配 —— GET /api/v2/logistics/get_tracking_number
             取回后回写本地 waybill；仅少数自寄渠道由卖家上传 tracking_number
        TODO：跨境 SLS 首公里面单打印 GET /api/v2/logistics/get_shipping_document_*
        """
        raise NotImplementedError("Shopee: TODO get_shipping_parameter → ship_order → get_tracking_number")

    # ---------------- 结算类 ----------------
    def fetch_settlement(self, order_rows):
        """TODO 接口：GET /api/v2/payment/get_escrow_detail?order_sn=（逐单）
          批量：GET /api/v2/payment/get_escrow_list（按 release_time 窗口分页）
        TODO 字段映射（order_income → 标准结算结构）：
          order_sn                    -> lines[].platform_no
          escrow_amount               -> lines[].amount（放款金额）
          commission_fee              -> lines[].commission（平台佣金）
          service_fee + transaction_fee + shipping 差额科目 -> lines[].fee
          广告费：/api/v2/ads 系列独立拉取汇总进 ad_fee；币种按站点折算
        """
        raise NotImplementedError("Shopee: TODO get_escrow_list/get_escrow_detail 拉取放款明细并映射")

    def fetch_cancellations(self):
        """TODO：GET /api/v2/order/get_order_list?order_status=CANCELLED 增量窗口轮询，
        或推送 webhook（开放平台配置 Push 机制 order_status 事件）映射 order_sn 列表。"""
        return []

    # ---------------- 铺货（新增） ----------------
    def publish_product(self, listing):
        """POST /api/v2/product/add 创建商品（同步返回 item_id）。
        
        Shopee 铺货特点：
        - 图片必须先 /api/v2/media_space/upload_image 拿 image_id（这里用 URL 透传兜底，
          官方要求 image_id；配置里给 image_base64 时可先上传换 id）
        - 类目属性需 /api/v2/product/get_category 拿 category_id + /get_attributes 校验必填
        - seller_sku 为商家编码（幂等参考），价格与库存走 model（多规格）
        """
        if not isinstance(listing, dict):
            raise RuntimeError("Shopee 铺货: listing 必须为 dict")
        sku = str(listing.get("sku") or "").strip()
        name = str(listing.get("name") or "").strip()
        if not sku or not name:
            raise RuntimeError("Shopee 铺货: sku 与 name 必填")
        category_id = int(listing.get("category_id") or 0)
        if not category_id:
            raise RuntimeError("Shopee 铺货: category_id 必填（Shopee 类目 ID）")
        try:
            price = float(listing.get("price") or 0)
        except (TypeError, ValueError):
            raise RuntimeError("Shopee 铺货: price 非法")
        if price <= 0:
            raise RuntimeError("Shopee 铺货: price 必须 > 0")

        images = listing.get("images") or []
        if not isinstance(images, list) or not images:
            raise RuntimeError("Shopee 铺货: images 至少 1 张")
        variants = [v for v in (listing.get("variants") or []) if v]
        if not variants:
            variants = [{"sku": sku, "price": price, "stock": int(listing.get("stock") or 0),
                         "attributes": {}}]

        body = {
            "category_id": category_id,
            "name": name,
            "description": str(listing.get("description") or name)[:3000],
            "price": round(price, 2),
            "quantity": sum(int(v.get("stock") or 0) for v in variants),
            "image": [str(u) for u in images[:9]],  # Shopee 最多 9 图
            "item_sku": sku,
            "weight": float(listing.get("weight") or 0.3) * 1000,  # g
            "model_list": [{
                "model_sku": str(v.get("sku") or sku),
                "model_price": round(float(v.get("price") or price), 2),
                "model_quantity": int(v.get("stock") or 0),
                "model_name": "/".join(str(x) for x in (v.get("attributes") or {}).values()) or "默认",
            } for v in variants],
        }
        if listing.get("brand"):
            body["brand"] = str(listing["brand"])
        data = self._call("/api/v2/product/add", method="POST", body=body)
        item_id = int(data.get("item_id") or 0)
        if not item_id:
            raise RuntimeError("Shopee 铺货未返回 item_id: " + str(data))
        return {"platform_product_id": str(item_id), "task_id": None,
                "status": "SUBMITTED", "raw": {"item_id": item_id}}
