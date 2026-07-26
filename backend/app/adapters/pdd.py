"""拼多多开放平台适配器骨架（真实对接模板）。

接入步骤（拿到店铺后）：
1. 入驻拼多多开放平台 https://open.pinduoduo.com ，创建应用获取 client_id / client_secret
2. 店铺授权（OAuth 授权码模式）换 access_token（有效期 90 天，refresh_token 换新）
3. 订单收件人为密文，需申请「订单解密」权限包并通过消费者信息保护审核（pdd.open.decrypt 批量解密）
4. 全部请求 POST 到统一网关，用 type 参数路由到具体接口（拼多多特色：无独立 method 参数名）

签名规范（MD5 大写，本实现真实可测）：
1. 所有请求参数（含 type/client_id/timestamp 等系统参数，剔除 sign）按参数名 ASCII 升序
2. 拼接为 key1value1key2value2...（值为 JSON 的先序列化为字符串再参与）
3. 首尾各拼一次 client_secret，MD5 后转【大写】即 sign

限流说明（对接时必须实现的客户端限流，配置见「渠道接入-API限流」页）：
- 拼多多按「应用+接口」双维度限流：普通应用单接口默认 ~5 QPS，日调用量按等级 10w~100w 次
- 触发限流返回 error_code=70031/70032（API 限流）；正确姿势：令牌桶 + 指数退避重试(0.5s/1s/2s)
- 订单增量接口 pdd.order.number.list.increment.get 窗口最大 30 分钟，建议 5 分钟窗口 + 重叠 1 分钟
- 大促期间平台会临时收紧配额，抓单任务需支持动态调低频率（读 channels_rate_limits 表）
"""
import hashlib, time, json, requests
from .base import PlatformAdapter
from ..vault import dec_config

GATEWAY = "https://gw-api.pinduoduo.com/api/router"
OAUTH_TOKEN_TYPE = "pdd.pop.auth.token.refresh"   # token 刷新也走 type 路由（无独立端点）

# 拼多多常见错误码 → 处理策略
ERROR_CODES = {
    10019: "access_token 过期：用 refresh_token 走 pdd.pop.auth.token.refresh 刷新",
    10035: "access_token 无效：店铺可能取消授权，需重新引导授权",
    70031: "API 限流（应用维度）：令牌桶退避，见渠道接入-限流配置页",
    70032: "API 限流（接口维度）：降低该接口调用频率",
    52100: "参数解析失败：业务 JSON 参数需字符串化后平铺",
}

# 拼多多物流公司编码（logistics_id）常用映射；生产用 pdd.logistics.companies.get 拉取落表
CARRIER_MAP = {"ZTO": 1, "YUNDA": 2, "YTO": 3, "STO": 5, "SF": 44, "EMS": 6, "JD": 68}


def pdd_split_windows(start_ts, end_ts, span=1800, overlap=60):
    """增量抓单窗口切分：拼多多增量接口窗口上限 30 分钟，返回 [(from,to)] 列表。

    相邻窗口重叠 overlap 秒防止边界漏单（真实可测）。
    """
    out, cur = [], int(start_ts)
    end_ts = int(end_ts)
    while cur < end_ts:
        nxt = min(cur + span, end_ts)
        out.append((max(int(start_ts), cur - overlap if out else cur), nxt))
        cur = nxt
    return out


def pdd_sign(params, client_secret):
    """拼多多 MD5 签名：secret + 升序 k1v1k2v2... + secret，MD5 转大写。"""
    items = sorted((k, v) for k, v in params.items() if k != "sign" and v is not None)
    plain = client_secret + "".join(f"{k}{v}" for k, v in items) + client_secret
    return hashlib.md5(plain.encode("utf-8")).hexdigest().upper()


class PddAdapter(PlatformAdapter):
    platform = "pdd"
    REQUIRED_KEYS = ("client_id", "client_secret", "access_token")

    def _cfg(self):
        return dec_config(self.shop.get("config_json"))

    # ---------------- type 参数路由调用框架 ----------------
    def _call(self, api_type, **biz):
        """统一网关：type=接口名 路由，系统参数+业务参数平铺后 MD5 大写签名。"""
        cfg = self._cfg()
        params = {
            "type": api_type,                       # 路由参数，如 pdd.order.list.get
            "client_id": cfg.get("client_id", ""),
            "access_token": cfg.get("access_token", ""),
            "timestamp": str(int(time.time())),     # unix 秒
            "data_type": "JSON",
            "version": "V1",
        }
        for k, v in biz.items():                    # 业务参数与系统参数平铺同级
            params[k] = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v
        params["sign"] = pdd_sign(params, cfg.get("client_secret", ""))
        resp = requests.post(GATEWAY, data=params, timeout=15)
        data = resp.json()
        if "error_response" in data:
            ec = data["error_response"].get("error_code")
            hint = ERROR_CODES.get(ec, "")
            raise RuntimeError(f"PDD API error {ec}: {data['error_response'].get('error_msg')} {hint}")
        return data

    def refresh_token(self):
        """access_token 刷新框架（90 天有效，refresh_token 单次可用）。

        TODO：_call(OAUTH_TOKEN_TYPE, refresh_token=cfg['refresh_token'])
          → {"pop_auth_token_refresh_response":{"access_token","refresh_token","expires_in"}}
          新旧 refresh_token 都要落库覆盖 config_json（旧的立即失效）。
        """
        raise NotImplementedError("PDD: TODO pdd.pop.auth.token.refresh 刷新并回写 shops.config_json")

    # ---------------- 敏感信息解密框架 ----------------
    def decrypt_order_fields(self, data_list):
        """收件人密文批量解密框架。

        TODO：_call("pdd.open.decrypt.batch", data_list=[{"data_tag": order_sn,
              "encrypted_data": 密文}, ...])   # 单次 <=100 条
          返回 decrypt_result_list：按 data_tag 对回 receiver/address 明文。
          注意：解密接口有独立限流与审计（平台记录每次解密），仅在发货前解密，
          禁止批量预解密囤明文（违反平台数据安全规范会被封权限）。
        """
        raise NotImplementedError("PDD: TODO pdd.open.decrypt.batch 批量解密（<=100条/次，按需解密）")

    # ---------------- 订单类 ----------------
    def fetch_new_orders(self):
        """拉取新支付订单（增量）。

        TODO 接口：pdd.order.number.list.increment.get（增量单号）+ pdd.order.information.get（详情）
          业务参数：start_confirm_at/end_confirm_at（epoch 秒，窗口<=30min）、
                    order_status=1（待发货）、refund_status=1（无售后）、page/page_size(<=100)
        TODO 字段映射（拼多多 → 标准订单结构）：
          order_sn            -> platform_no（形如 240701-123456789 的字符串）
          -                   -> buyer（PDD 不返回买家账号，用 order_sn 占位或留空）
          receiver_name       -> receiver（密文，pdd.open.decrypt 批量解密，单次<=100条）
          province+city+town+address -> address（同为密文，解密后拼接）
          province            -> region（省份 → 华东/华南/华北/西南 大区映射表）
          confirm_at          -> paid_at（成交时间，epoch 秒直接用）
          pay_amount          -> amount（用户实付；goods_amount 为商品原价，勿混用）
          item_list[]:
            outer_id / outer_goods_id -> items[].sku（优先商家编码 outer_id；空则 sku_id 建映射）
            goods_count       -> items[].qty
            goods_price       -> items[].price
        """
        raise NotImplementedError("PDD: 填入 client_id/client_secret/access_token 后按 TODO 实现增量抓单")

    # ---------------- 库存类 ----------------
    def push_inventory(self, sku_qty_map):
        """TODO 接口：pdd.goods.quantity.update
          业务参数：goods_id、sku_id（可选）、quantity（绝对覆盖模式 modify_type=2 / 增量 1）
        TODO 映射：本地 sku -> pdd sku_id：pdd.goods.list.get 按 outer_id 反查建映射表；
          限流敏感接口（默认 2 QPS），批量推送必须串行 + sleep，见限流配置页。
        """
        raise NotImplementedError("PDD: TODO pdd.goods.quantity.update(goods_id, sku_id, quantity)")

    # ---------------- 发货类 ----------------
    def notify_shipment(self, platform_no, waybill, carrier="ZTO"):
        """TODO 接口：pdd.logistics.online.send
          业务参数：order_sn=platform_no、logistics_id（pdd.logistics.companies.get 拉取：
                    中通=1 圆通=3 韵达=2 顺丰=44，落配置表）、tracking_number=waybill
          注意：拆包发货用 pdd.logistics.online.send 的 sub_order 参数；虚拟单走 pdd.virtual.mobile.charge.send
        TODO carrier 映射表：本地 carrier 码 -> pdd logistics_id
        """
        raise NotImplementedError("PDD: TODO pdd.logistics.online.send(order_sn, logistics_id, tracking_number)")

    # ---------------- 结算类 ----------------
    def fetch_settlement(self, order_rows):
        """TODO 接口：pdd.mall.settlement.list.get（货款结算明细，按结算时间分页）
          业务参数：start_time/end_time（窗口<=24h）、page/page_size
        TODO 字段映射：
          order_sn        -> lines[].platform_no
          amount          -> lines[].amount（结算入账金额，注意正负：售后退款为负数行）
          technical_fee   -> lines[].commission（技术服务费=平台扣点）
          其余科目(优惠券承担/运费险等) -> lines[].fee
          广告费：多多推广接口 pdd.ad... 独立拉取汇总进 ad_fee
        """
        raise NotImplementedError("PDD: TODO pdd.mall.settlement.list.get 按结算窗口分页拉取并映射")

    def fetch_cancellations(self):
        """TODO 接口：pdd.refund.list.increment.get（售后增量，after_sales_status=待商家处理/已同意退款）
        映射 order_sn 列表返回；全量取消也可订阅消息推送 pdd_trade 类目。"""
        return []
