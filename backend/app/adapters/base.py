"""平台适配器统一接口。

接入真实平台时，实现本接口并在 registry 注册即可，业务层零改动。
- fetch_new_orders: 拉取新支付订单（真实平台建议消息推送为主、本方法轮询兜底）
- push_inventory:   推送可售库存到平台
- notify_shipment:  发货回传（运单号）
- fetch_settlement: 拉取结算账单
- fetch_cancellations: 拉取买家取消/退款
"""


class PlatformAdapter:
    platform = "base"

    def __init__(self, shop):
        self.shop = shop  # dict: id/code/name/config_json...

    def fetch_new_orders(self):
        """return list[dict]: platform_no, buyer, receiver, address, region,
        paid_at, items:[{sku, qty, price}]"""
        raise NotImplementedError

    def push_inventory(self, sku_qty_map):
        raise NotImplementedError

    def notify_shipment(self, platform_no, waybill, carrier="ZTO"):
        raise NotImplementedError

    def fetch_settlement(self, order_rows):
        """按已签收订单生成/拉取账单。return dict: period, lines:[{platform_no, amount, commission, fee}], ad_fee"""
        raise NotImplementedError

    def fetch_cancellations(self):
        """return list[platform_no]"""
        return []
