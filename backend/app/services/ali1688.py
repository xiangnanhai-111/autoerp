"""1688 货源接入服务（跨模块共享）：凭证读取 / 客户端构建 / 令牌刷新回写。

为什么单独抽一层：采购链路（modules/s1688.py）和铺货链路（modules/listing_publish.py）
都要拿 1688 客户端。凭证加密、容错解密、令牌过期回写这三件事只能有一份实现，
否则两处逻辑分叉，会出现「采购能调通、铺货 401」这类难排查的问题。

凭证存放：settings 表 s1688_credentials，值为 vault 加密串（enc:v1:...）；
兼容早期明文 dict，坏数据按「未配置」处理，绝不因凭证损坏阻断模块加载。
"""
import time

from ..db import get_setting, set_setting, log_event
from ..vault import dec_config, enc_config, mask_config
from ..adapters.ali1688 import Ali1688Client, PAY_NOTE, authorize_url, exchange_token  # noqa: F401

CRED_KEY = "s1688_credentials"


def load_credentials():
    """读取 1688 凭证 dict；加密串、历史明文、空值、坏密文都安全返回 dict。"""
    raw = get_setting(CRED_KEY, None)
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw:
        try:
            return dec_config(raw)
        except ValueError:
            return {}
    return {}


def save_credentials(cfg):
    """加密写入凭证（vault）。调用方负责先校验必填字段。"""
    set_setting(CRED_KEY, enc_config(cfg or {}))


def clear_credentials():
    set_setting(CRED_KEY, enc_config({}))


def masked_credentials():
    """UI 展示用：密钥脱敏，永不返回明文。"""
    return mask_config(load_credentials())


def build_client():
    """构建 1688 客户端。令牌刷新后加密回写，跨请求复用，避免 10 小时有效期一到全线 401。"""
    def _save(cfg):
        save_credentials(cfg)
        log_event("s1688", "1688 access_token 已自动刷新并回写配置")

    return Ali1688Client(load_credentials(), on_refresh=_save)


def is_mock():
    """是否处于 mock（凭证不全）模式。"""
    return build_client().is_mock


def store_token_token(token, extra=None):
    """把 OAuth 换来的令牌写入配置：token 为 exchange_token() 的返回 dict。
    extra 用于顺带写入 redirect_uri 等附属字段（空值不覆盖）。"""
    cfg = load_credentials()
    cfg.update({k: v for k, v in (extra or {}).items() if v})
    cfg["access_token"] = token["access_token"]
    if token.get("refresh_token"):
        cfg["refresh_token"] = token["refresh_token"]
    cfg["token_expires_at"] = time.time() + float(token.get("expires_in") or 36000)
    save_credentials(cfg)
    return cfg


__all__ = ["CRED_KEY", "PAY_NOTE", "authorize_url", "exchange_token",
           "load_credentials", "save_credentials", "clear_credentials",
           "masked_credentials", "build_client", "is_mock", "store_token_token"]
