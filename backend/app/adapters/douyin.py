"""抖店（抖音电商开放平台）适配器骨架（真实对接模板）。

接入步骤（拿到店铺后）：
1. 入驻抖音电商开放平台 https://op.jinritemai.com ，创建应用获取 app_key / app_secret
2. 店铺授权换 access_token（有效期 7 天，refresh_token 换新，必须做定时刷新任务）
3. 收件人信息为密文，需申请「商家自研-订单权限包」+ 数据安全评估，用官方解密 SDK 落库
4. 网关：https://openapi-fxg.jinritemai.com/<method路径>，method 形如 order.searchList
   （HTTP 路径为 method 的 '.'→'/'：order.searchList → /order/searchList）

签名规范（HMAC-SHA256，本实现真实可测）：
1. 业务参数做 marshal：JSON 序列化时按 key 升序（嵌套对象递归排序）、去空格
   （separators=(',',':')）、非 ASCII 不转义 —— 与官方 SDK 的 marshal 规则一致，
   否则同一参数两端序列化结果不同会导致验签失败（最常见踩坑点）
2. 拼接待签串：app_key{app_key}method{method}param_json{marshal后}timestamp{ts}v{v}
   （按 参数名+参数值 键升序拼接，无分隔符；timestamp 为 yyyy-MM-dd HH:mm:ss）
3. sign_method=hmac-sha256 时：sign = HMAC_SHA256(key=app_secret, msg=待签串) 的十六进制小写
   （旧版 md5 为 secret+待签串+secret 后 MD5，新接入一律用 hmac-sha256）

消息推送说明（真实接入时抓单主链路，轮询仅兜底）：
- 抖店以「消息推送」为第一优先：开放平台配置回调 URL，订阅 trade_TradeCreate /
  trade_TradePaid / trade_TradeCancel / refund_* 等 topic
- 推送体带签名头（app_secret 做 HMAC 校验），需在 3 秒内返回 {"code":0}，否则平台重试 8 次
- 建议架构：回调服务只做验签+落 MQ，本适配器 fetch_new_orders 作为漏单兜底轮询（10 分钟窗口）
"""
import hashlib, hmac, time, json, requests
from .base import PlatformAdapter
from ..vault import dec_config

GATEWAY = "https://openapi-fxg.jinritemai.com"


def dy_marshal(obj):
    """抖店 marshal 规范：key 递归升序、无空格、中文不转义的 JSON 串。"""
    return json.dumps(obj or {}, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def dy_sign(app_key, method, param_json, timestamp, app_secret, v="2"):
    """抖店 HMAC-SHA256 签名：对 键名升序拼接串 做 HMAC，十六进制小写。"""
    plain = (f"app_key{app_key}method{method}param_json{param_json}"
             f"timestamp{timestamp}v{v}")
    return hmac.new(app_secret.encode("utf-8"), plain.encode("utf-8"), hashlib.sha256).hexdigest()


def dy_verify_push(app_key, app_secret, body, event_sign):
    """消息推送验签真实实现：event-sign = MD5(app_key + 推送原始 body + app_secret)。

    回调服务收到推送后先验签再入队；用 compare_digest 防时序攻击。body 必须是
    原始报文字符串（不能先 json.loads 再序列化，字段顺序变了验签必失败）。
    """
    expect = hashlib.md5(f"{app_key}{body}{app_secret}".encode("utf-8")).hexdigest()
    return hmac.compare_digest(expect, str(event_sign or ""))


# 抖店物流公司编码（company_code）常用映射；生产用 order.logisticsCompanyList 拉取落表
CARRIER_MAP = {"ZTO": "zhongtong", "YTO": "yuantong", "SF": "shunfeng", "YUNDA": "yunda",
               "STO": "shentong", "EMS": "ems", "JD": "jd"}


class DouyinAdapter(PlatformAdapter):
    platform = "douyin"
    REQUIRED_KEYS = ("app_key", "app_secret", "access_token")

    def _cfg(self):
        return dec_config(self.shop.get("config_json"))

    # ---------------- token 刷新框架 ----------------
    def refresh_token(self):
        """access_token 刷新框架（7 天有效，必须部署定时任务，建议每 6 天刷一次）。

        TODO：_call("token.refresh", {"refresh_token": cfg['refresh_token'],
                                      "grant_type": "refresh_token"})
          → {"access_token","refresh_token","expires_in"}；新旧 token 落库覆盖 config_json。
          刷新失败（refresh_token 也过期）时发 alerts 告警提示重新授权。
        """
        raise NotImplementedError("Douyin: TODO token.refresh 定时刷新并回写 shops.config_json")

    # ---------------- 调用框架 ----------------
    def _call(self, method, biz=None):
        cfg = self._cfg()
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        pj = dy_marshal(biz)
        params = {
            "app_key": cfg.get("app_key", ""),
            "method": method,
            "param_json": pj,
            "timestamp": ts,
            "v": "2",
            "sign_method": "hmac-sha256",
            "access_token": cfg.get("access_token", ""),
            "sign": dy_sign(cfg.get("app_key", ""), method, pj, ts, cfg.get("app_secret", "")),
        }
        url = GATEWAY + "/" + method.replace(".", "/")
        resp = requests.post(url, params=params, json=biz or {}, timeout=15)
        data = resp.json()
        if data.get("code") not in (10000, 0, None) or data.get("err_no"):
            raise RuntimeError(f"Douyin API error {data.get('code') or data.get('err_no')}: "
                               f"{data.get('msg') or data.get('message')}")
        return data.get("data", data)

    # ---------------- 敏感信息解密框架 ----------------
    def decrypt_address(self, cipher_infos):
        """收件人密文批量解密框架。

        TODO：_call("order.batchDecrypt", {"cipher_infos": [{"auth_id": order_id,
              "cipher_text": 密文}, ...]})   # 单次 <=50 条
          返回 decrypt_infos：decrypted_text 对回收件人姓名/电话/地址。
          平台按「解密量/订单量」比值风控，超比例会触发限制 —— 只在打单发货环节解密；
          虚拟号场景优先用 order.getSearchIndex 的脱敏检索，能不解密就不解密。
        """
        raise NotImplementedError("Douyin: TODO order.batchDecrypt 批量解密（<=50条/次，发货前按需）")

    # ---------------- 订单类 ----------------
    def fetch_new_orders(self):
        """拉取待发货订单（兜底轮询；主链路走消息推送，见模块 docstring）。

        TODO 接口：order.searchList（POST /order/searchList）
          业务参数：order_status=2（备货中=已支付待发货）、create_time_start/end（epoch 秒）、
                    page/size(<=100)、order_by="create_time"
        TODO 字段映射（抖店 → 标准订单结构）：
          order_id            -> platform_no（字符串主单号，SKU 单为 sku_order_list[].order_id）
          doudian_open_id     -> buyer（脱敏买家标识）
          post_receiver       -> receiver（密文，解密 SDK：open_address_id + 密文字段）
          post_addr.province.name + city.name + town.name + detail -> address
          post_addr.province.name -> region（映射大区表）
          pay_time            -> paid_at（epoch 秒直接用）
          order_amount / 100  -> amount（★抖店金额单位是【分】，必须除以 100）
          sku_order_list[]:
            code / out_sku_id -> items[].sku（商家编码；未维护则 sku_id 建映射表）
            item_num          -> items[].qty
            sum_amount/100/item_num 或 origin_amount/100 -> items[].price（分→元）
        """
        raise NotImplementedError("Douyin: 填入 app_key/app_secret/access_token 后按 TODO 实现 order.searchList 映射")

    # ---------------- 库存类 ----------------
    def push_inventory(self, sku_qty_map):
        """TODO 接口：sku.syncStock（POST /sku/syncStock）
          业务参数：product_id、sku_id、stock_num（普通库存绝对覆盖）、incremental=false
        TODO 映射：本地 sku -> 抖店 sku_id：product.listV2 + sku.list 按 code（商家编码）反查建表；
          区域仓/阶梯库存用 sku.syncStockBatch，注意接口限流 10 QPS。
        """
        raise NotImplementedError("Douyin: TODO sku.syncStock(product_id, sku_id, stock_num)")

    # ---------------- 发货类 ----------------
    def notify_shipment(self, platform_no, waybill, carrier="ZTO"):
        """TODO 接口：order.logisticsAdd（POST /order/logisticsAdd）
          业务参数：order_id=platform_no、logistics_code=waybill、
                    company_code（order.logisticsCompanyList 拉取：zhongtong/yuantong/shunfeng...）
          拆单发货用 order.logisticsAddMultiPack（pack_list 指定各包裹 sku）
        TODO carrier 映射表：'ZTO'->'zhongtong'，'YTO'->'yuantong'，'SF'->'shunfeng'，'YD'->'yunda'
        """
        raise NotImplementedError("Douyin: TODO order.logisticsAdd(order_id, company_code, logistics_code)")

    # ---------------- 结算类 ----------------
    def fetch_settlement(self, order_rows):
        """TODO 接口：finance.orderSettle（POST /finance/orderSettle，按结算时间分页）
          业务参数：start_time/end_time、page/size、time_type=1（结算时间）
        TODO 字段映射：
          order_id        -> lines[].platform_no
          settle_amount/100 -> lines[].amount（分→元）
          platform_service_fee/100 -> lines[].commission（平台技术服务费）
          commission/100（达人佣金）+ colonel_service_fee/100（团长）等 -> lines[].fee
          广告费：巨量千川独立接口，汇总进 ad_fee
        """
        raise NotImplementedError("Douyin: TODO finance.orderSettle 分页拉取并映射（金额单位为分）")

    def fetch_cancellations(self):
        """TODO：主链路订阅消息 trade_TradeCancel / refund_RefundAgreed；
        兜底轮询 afterSale.List（type=售后退款成功）映射 order_id 列表返回。"""
        return []
