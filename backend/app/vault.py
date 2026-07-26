"""平台密钥加密存储（P1-2）：shops.config_json 等敏感配置的对称加密。

纯标准库实现（项目纪律：不引入第三方依赖）：
- 密钥派生：PBKDF2-HMAC-SHA256，主密钥来自环境变量 ERP_CONFIG_KEY（缺省回落 ERP_SECRET）
- 加密：SHA-256 计数器模式密钥流（hash-CTR）异或明文
- 完整性：HMAC-SHA256 Encrypt-then-MAC，解密前先验签，防篡改
- 密文格式：enc:v1:<nonce_hex>:<ct_hex>:<tag_hex>

dec_config() 兼容读取历史明文 JSON（迁移期间新旧并存），写入一律走 enc_config()。
铁律：密钥永不入库明文、永不进前端、永不写日志（mask_config 供 UI 展示用）。
"""
import hashlib
import hmac
import json
import os
import secrets

_PREFIX = "enc:v1:"
_BLOCK = 32  # SHA-256 输出块长


def _master_key():
    raw = os.environ.get("ERP_CONFIG_KEY") or os.environ.get("ERP_SECRET") or "dev-secret-change-me"
    return hashlib.pbkdf2_hmac("sha256", raw.encode("utf-8"), b"autoerp-vault-v1", 200_000)


_KEY_CACHE = None


def _keys():
    global _KEY_CACHE
    if _KEY_CACHE is None:
        mk = _master_key()
        _KEY_CACHE = (hashlib.sha256(mk + b"enc").digest(), hashlib.sha256(mk + b"mac").digest())
    return _KEY_CACHE


def _keystream(key_enc, nonce, length):
    out = b""
    for i in range(0, length, _BLOCK):
        out += hashlib.sha256(key_enc + nonce + (i // _BLOCK).to_bytes(8, "big")).digest()
    return out[:length]


def is_encrypted(s):
    return isinstance(s, str) and s.startswith(_PREFIX)


def enc_config(cfg):
    """dict（或 JSON 字符串）→ enc:v1 密文串。"""
    if isinstance(cfg, str):
        cfg = json.loads(cfg or "{}")
    pt = json.dumps(cfg or {}, ensure_ascii=False).encode("utf-8")
    key_enc, key_mac = _keys()
    nonce = secrets.token_bytes(16)
    ct = bytes(a ^ b for a, b in zip(pt, _keystream(key_enc, nonce, len(pt))))
    tag = hmac.new(key_mac, nonce + ct, hashlib.sha256).digest()
    return _PREFIX + nonce.hex() + ":" + ct.hex() + ":" + tag.hex()


def dec_config(s):
    """密文串（或历史明文 JSON / None）→ dict。验签失败抛 ValueError。"""
    if not s:
        return {}
    if not is_encrypted(s):
        try:
            v = json.loads(s)
            return v if isinstance(v, dict) else {}
        except (ValueError, TypeError):
            return {}
    try:
        nonce_hex, ct_hex, tag_hex = s[len(_PREFIX):].split(":")
        nonce, ct, tag = bytes.fromhex(nonce_hex), bytes.fromhex(ct_hex), bytes.fromhex(tag_hex)
    except ValueError:
        raise ValueError("密文格式损坏")
    key_enc, key_mac = _keys()
    if not hmac.compare_digest(hmac.new(key_mac, nonce + ct, hashlib.sha256).digest(), tag):
        raise ValueError("密文校验失败：密钥不匹配或数据被篡改（检查 ERP_CONFIG_KEY/ERP_SECRET）")
    pt = bytes(a ^ b for a, b in zip(ct, _keystream(key_enc, nonce, len(ct))))
    return json.loads(pt.decode("utf-8"))


_SECRET_HINTS = ("key", "secret", "token", "pass", "sign", "credential")


def mask_config(cfg):
    """UI 展示用：疑似密钥字段掩码为 前2+***+后2，其余原样。"""
    out = {}
    for k, v in (cfg or {}).items():
        if any(h in str(k).lower() for h in _SECRET_HINTS) and isinstance(v, str) and v:
            out[k] = (v[:2] + "***" + v[-2:]) if len(v) > 6 else "***"
        else:
            out[k] = v
    return out
