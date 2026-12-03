"""平台适配器统一接口。

接入真实平台时，实现本接口并在 registry 注册即可，业务层零改动。
- fetch_new_orders: 拉取新支付订单（真实平台建议消息推送为主、本方法轮询兜底）
- push_inventory:   推送可售库存到平台
- notify_shipment:  发货回传（运单号）
- fetch_settlement: 拉取结算账单
- fetch_cancellations: 拉取买家取消/退款
- publish_product:  【铺货】把标准化商品发布到平台（新增，见 LISTING_SCHEMA）
- get_publish_status: 【铺货】查询异步提交任务的发布结果

铺货统一输入（LISTING_SCHEMA）——业务层/编排层只产这一份结构，各平台适配器
自行做字段映射，新增平台零改动业务层：
{
  "sku": "本地主SKU", "name": "标题", "description": "描述",
  "category_id": "平台类目ID", "price": 数字, "currency": "USD",
  "images": ["https://...", ...],            # 已本地化/可公开访问的图片 URL
  "brand": "品牌", "weight": 0.3,             # kg
  "attributes": {"color": "红", ...},         # 平台类目属性（键为平台属性 ID 或标准名）
  "variants": [                               # 可选；空则按单规格发布
     {"sku": "SKU-RED", "price": 数字, "stock": 整数, "attributes": {"color": "红"}}
  ],
  "stock": 整数                                # 单规格时的可售库存
}

铺货统一返回（各适配器必须遵守，编排层据此落库）：
{
  "platform_product_id": "平台商品ID",         # 成功时必有
  "task_id": "平台异步任务ID",                # 异步平台（Ozon/Amazon）返回
  "status": "SUBMITTED" | "PUBLISHED",
  "raw": {...}                                 # 平台原始响应（排障用，不含密钥）
}
失败一律抛适配器自己的 AdapterError（RuntimeError 子类），编排层据此重试/告警。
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

    # ---------------- 铺货（新增统一契约） ----------------
    def publish_product(self, listing):
        """把标准化商品发布到平台。参数/返回见模块文档 LISTING_SCHEMA。
        未实现铺货的平台（如国内骨架适配器）保持默认抛出，编排层跳过并标注。"""
        raise NotImplementedError(f"{self.platform}: 未实现 publish_product")

    def get_publish_status(self, task_id):
        """查询异步发布任务结果。return dict: status(PUBLISHED/FAILED/PROCESSING),
        platform_product_id, error。同步发布的平台可不实现（返回 PUBLISHED）。"""
        return {"status": "PUBLISHED", "task_id": task_id, "platform_product_id": None, "error": None}
