"""淘宝/天猫适配器骨架（真实对接模板）。

接入步骤（拿到店铺后）：
1. 入驻淘宝开放平台/聚石塔，创建应用获取 app_key/app_secret，店铺授权获取 session（access_token）
2. 订单类接口走奇门/TOP：taobao.trades.sold.get / taobao.trade.fullinfo.get（收件人为密文，需按平台规范解密）
3. 库存：taobao.item.quantity.update；发货：taobao.logistics.offline.send
4. 结算：alipay.data.bill 或平台账单下载
本骨架保留签名与调用框架，填入密钥后按 TODO 完成字段映射即可。
"""
import hashlib, time, json, requests
from .base import PlatformAdapter
from ..vault import dec_config

GATEWAY = "https://eco.taobao.com/router/rest"


class TaobaoAdapter(PlatformAdapter):
    platform = "taobao"

    def _cfg(self):
        return dec_config(self.shop.get("config_json"))

    def _sign(self, params, secret):
        s = secret + "".join(f"{k}{params[k]}" for k in sorted(params)) + secret
        return hashlib.md5(s.encode()).hexdigest().upper()

    def _call(self, method, **kw):
        cfg = self._cfg()
        params = {
            "method": method, "app_key": cfg.get("app_key", ""), "session": cfg.get("session", ""),
            "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"), "format": "json", "v": "2.0",
            "sign_method": "md5", **{k: v for k, v in kw.items()},
        }
        params["sign"] = self._sign(params, cfg.get("app_secret", ""))
        resp = requests.post(GATEWAY, data=params, timeout=15)
        return resp.json()

    def fetch_new_orders(self):
        # TODO: taobao.trades.sold.get 分页拉取 WAIT_SELLER_SEND_GOODS，映射为标准订单结构
        raise NotImplementedError("填入 app_key/app_secret/session 后按 TODO 实现字段映射")

    def push_inventory(self, sku_qty_map):
        # TODO: taobao.item.quantity.update（按 num_iid/sku_id 映射）
        raise NotImplementedError

    def notify_shipment(self, platform_no, waybill, carrier="ZTO"):
        # TODO: taobao.logistics.offline.send(tid=platform_no, out_sid=waybill, company_code=carrier)
        raise NotImplementedError

    def fetch_settlement(self, order_rows):
        raise NotImplementedError
