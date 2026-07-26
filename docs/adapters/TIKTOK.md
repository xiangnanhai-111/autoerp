# TikTok Shop 适配器接入手册

适配器：`backend/app/adapters/tiktok.py`（`TikTokAdapter`，API 版本 202309）
契约测试：`backend/tests/test_tiktok_adapter.py`（离线拦截 requests，可随时回归）

## 1. 客户开通步骤

1. **注册开发者**：入驻 TikTok Shop 合作伙伴中心 <https://partner.tiktokshop.com>，
   创建应用（跨境卖家选 **Cross-Border** 应用类型），获得 `app_key` / `app_secret`。
2. **申请 API 权限包**：应用后台勾选 Order / Product / Fulfillment / Finance 四个权限组
   （对应本适配器的抓单、库存、发货、结算四条链路）。
3. **店铺授权**：卖家打开授权链接
   `https://services.tiktokshop.com/open/authorize?service_id=<应用service_id>`，
   登录确认后回调携带 `auth_code`，用 `/api/v2/token/get` 换取
   `access_token`（7 天有效）与 `refresh_token`（30 天有效）。
4. **获取 shop_cipher**：调 `/authorization/202309/shops` 拿到店铺列表，
   记录每家店的 `cipher`（店铺密文，店铺级 API 必带 query 参数）。
5. **token 刷新任务**：适配器已内置 `TikTokAdapter.refresh_token()`
   （GET `https://auth.tiktok-shops.com/api/v2/token/refresh`，授权域名无需业务签名），
   定时任务建议每 6 天调用一次，返回的新 `access_token` / `refresh_token`
   原子回写 `shops.config_json`（refresh_token 单次轮换，旧值随即作废）；
   刷新失败抛不可重试 `AdapterError`，需告警并人工重授权。
6. **PII 权限（可选）**：收件人姓名/详细地址默认脱敏，全量需在合作伙伴中心
   申请 Data Protection 权限包并通过合规审核。
7. 在 AutoERP「渠道接入」向导创建店铺，platform 选 `tiktok`，按下表填入凭证。

## 2. 凭证字段（config_json）

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `app_key` | 是 | 合作伙伴中心应用 key |
| `app_secret` | 是 | 应用 secret（参与签名，泄露需立即重置） |
| `access_token` | 是 | 店铺授权 token（7 天有效，走 `x-tts-access-token` 头） |
| `shop_cipher` | 跨境店必填 | 店铺密文，店铺级 API 的 query 参数 |
| `refresh_token` | 建议 | 刷新用（30 天有效，单次使用后轮换） |
| `lookback_sec` | 否 | 抓单滑动窗口秒数，默认 900 |
| `max_retries` | 否 | 限流/瞬时错误最大重试次数，默认 3 |
| `backoff_base` | 否 | 退避基数秒，默认 0.5（实际 sleep = base × 2^attempt） |

## 3. 签名规范

```
base_string = api_path + 按参数名升序拼接的 k1v1k2v2...（剔除 sign 与 access_token）
              + 请求体 JSON 原文（GET 无体则为空串）
sign = HMAC_SHA256(key=app_secret, msg=base_string) 的十六进制小写
```

- 公共参数：`app_key` + `timestamp`（unix 秒，服务端容差 ±5 分钟）+ `shop_cipher`；
  `sign` 放 query；`access_token` 不参与签名，走请求头 `x-tts-access-token`。
- 请求体序列化必须与签名原文**逐字节一致**：适配器统一
  `json.dumps(body, separators=(",", ":"), sort_keys=True)`。
- 固定向量（契约测试断言）：`tiktok_sign("ts_secret", "/order/202309/orders/search",
  {app_key=ak123, timestamp=1760000000, shop_cipher=CIPHER1, page_size=50},
  '{"order_status":"AWAITING_SHIPMENT"}')`
  → `08924046aa7abbb9f32cc3caccd1074d4e7bba8c17c7b570b195e8a277dd8661`

**Webhook 推送（可选，抓单以推送为主、轮询兜底）**：合作伙伴中心配置回调地址后，
订单状态变更实时推送；用 `tiktok_verify_webhook(app_key, app_secret, 原始报文, 签名)`
验签（HMAC-SHA256(app_secret, app_key + body)，签名在 Authorization 头），
验签失败必须丢弃报文并返回 4xx。注意用**原始报文字节**验签，不得反序列化后重排。

## 4. 接口清单（基址 `https://open-api.tiktokglobalshop.com`）

| 能力 | 接口 | 说明 |
| --- | --- | --- |
| 抓单 | `POST /order/202309/orders/search` | status=AWAITING_SHIPMENT，`page_token` 翻页 |
| 取消单 | `POST /order/202309/orders/search` | status=CANCELLED |
| SKU 反查 | `POST /product/202309/products/search` | 建 seller_sku → (product_id, sku_id) 索引 |
| 库存推送 | `POST /product/202309/products/{product_id}/inventory/update` | 绝对覆盖，按商品分组批量 |
| 包裹查询 | `GET /fulfillment/202309/orders/{order_id}/packages` | 取平台生成的 package_id |
| 发货回传 | `POST /fulfillment/202309/packages/{package_id}/ship` | tracking_number + shipping_provider_id |
| 结算单 | `GET /finance/202309/statements` | 结算周期（period） |
| 结算明细 | `GET /finance/202309/orders/{order_id}/statement_transactions` | 佣金/交易费归集 |

## 5. 字段映射表

### 5.1 订单（TikTok → 标准订单结构）

| TikTok 字段 | 标准字段 | 备注 |
| --- | --- | --- |
| `id` | `platform_no` | 形如 576461413038785752 |
| `buyer_email`（缺省 `user_id`） | `buyer` | 平台脱敏转发邮箱 |
| `recipient_address.name` | `receiver` | 需 PII 权限方为全量 |
| `recipient_address.full_address`（缺省行拼装） | `address` | address_line1~4 + district_info + postal_code + region_code |
| `recipient_address.region_code` | `region` | US/GB/ID/TH/VN/MY/PH/SG |
| `paid_time` | `paid_at` | epoch 秒直接用 |
| `payment.total_amount` | `amount` | 当地币种 |
| `payment.currency` | `currency` | 记账需汇率折算 |
| `line_items[]`（一件一行） | `items[]` | 按 `seller_sku` 聚合 qty；`sale_price` → price |

### 5.2 结算（statement_transactions → 标准结算结构）

| TikTok 字段 | 标准字段 | 备注 |
| --- | --- | --- |
| `revenue_amount` | `lines[].amount` | 营收 |
| `platform_commission` | `lines[].commission` | 负值取绝对值 |
| `transaction_fee` / `credit_card_handling_fee` / `platform_shipping_fee` / `affiliate_commission` / `sfp_service_fee` / `fbt_fulfillment_fee` 等 | `lines[].fee` | 负值取绝对值汇总（见 `FEE_FIELDS`） |
| `statements[0].statement_time` | `period` | 最近结算单日期 |
| —（广告费走 Ads API 独立体系） | `ad_fee` | 固定 0，由广告模块另行归集 |

未出账订单（无 statement_transactions）本期跳过，下个结算周期自动补齐。

### 5.3 承运商映射

本地 carrier 码 → `shipping_provider_id` 见 `SHIPPING_PROVIDERS`（ZTO/YTO/YUNDA/SF/
EMS/USPS/UPS/FEDEX/DHL/YANWEN/CAINIAO）。生产以
`GET /logistics/202309/shipping_providers` 拉取的真实 id 落配置表为准；
无匹配时原值透传（平台校验失败会返回业务错误码）。

## 6. 限流退避与错误处理

- HTTP `429/500/502/503/504` 与业务码 `36009001`（限流）/`50000000`（内部错误）
  按 `backoff_base × 2^attempt` 指数退避重试，优先遵循 `Retry-After` 响应头；
  重试耗尽抛 `AdapterError(retryable=True)`。
- 其余业务错误立即抛 `AdapterError(retryable=False)`，携带错误码与排障提示
  （`ERROR_HINTS`：105001 签名错误 / 105002 token 过期 / 12052901 cipher 不匹配等）。
- `AdapterError` 为 `RuntimeError` 子类，与调度器现有异常处理兼容。
- 凭证未配置时业务方法抛 `NotImplementedError`（渠道自检显示"待配置"），
  `fetch_cancellations` 静默返回空（监控探活不刷错误日志）。

## 7. 上线检查清单

1. 沙箱应用联调通过（合作伙伴中心可创建 sandbox 店铺）
2. token 刷新定时任务就位，刷新失败有告警
3. `shipping_providers` 真实 id 已落配置表
4. 限流配置页为 tiktok 平台设置 QPS（应用默认配额 10 QPS/接口组）
5. 灰度：先单店抓单只读运行 24h，核对订单/金额无误后开启库存推送与发货回传
