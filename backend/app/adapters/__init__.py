from .csv_file import CsvFileAdapter
from .mock import MockAdapter
from .taobao import TaobaoAdapter
from .jd import JdAdapter
from .pdd import PddAdapter
from .douyin import DouyinAdapter
from .amazon import AmazonAdapter
from .shopee import ShopeeAdapter
from .ozon import OzonAdapter
from .tiktok import TikTokAdapter

REGISTRY = {
    "mock": MockAdapter,        # 模拟平台（演示/联调）
    "csv": CsvFileAdapter,      # 通道C·文件摆渡（上传平台导出文件，零门槛兜底，永不失效）
    "taobao": TaobaoAdapter,    # 淘宝/天猫（骨架，填密钥后启用）
    # 新平台：实现 PlatformAdapter 后在此注册，如 "jd": JdAdapter, "amazon": AmazonAdapter
    "jd": JdAdapter,            # 京东宙斯（骨架，填密钥后启用）
    "pdd": PddAdapter,          # 拼多多开放平台（骨架，填密钥后启用）
    "douyin": DouyinAdapter,    # 抖店（骨架，填密钥后启用）
    "amazon": AmazonAdapter,    # Amazon SP-API（完整实现：LWA+SigV4+订单/库存/Feed发货/结算/FBA）
    "shopee": ShopeeAdapter,    # Shopee OpenAPI v2（骨架，填密钥后启用）
    "ozon": OzonAdapter,        # Ozon Seller API（完整实现：FBS/FBO订单/库存/发货/结算/面单/退货）
    "tiktok": TikTokAdapter,    # TikTok Shop 202309（完整实现：订单/库存/发货/结算/webhook校验）
    # 1688 为采购侧客户端（adapters/ali1688.py 的 Ali1688Client），由 s1688 模块直接调用，不走销售 REGISTRY
}


def get_adapter(shop):
    cls = REGISTRY.get(shop["adapter"], MockAdapter)
    return cls(shop)
