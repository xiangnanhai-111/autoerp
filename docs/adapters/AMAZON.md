# Amazon SP-API 适配器接入手册

适配器：`backend/app/adapters/amazon.py`（`AmazonAdapter`，Selling Partner API）
契约测试：`backend/tests/test_amazon_adapter.py`（离线拦截 requests，含 AWS 官方签名向量）

## 1. 客户开通步骤

1. **注册开发者**：Seller Central → Partner Network → Develop Apps，
   完成开发者资料审核（数据保护政策 DPP 问卷，涉及 PII 需说明用途与存储加密方案）。
2. **创建 SP-API 应用**：获得 LWA（Login with Amazon）凭证
   `lwa_client_id` / `lwa_client_secret`。
3. **店铺授权**：
   - 自研应用：Develop Apps 页面点击 **Authorize** 自授权，直接生成 `refresh_token`；
   - 第三方应用：走 OAuth 授权流程（Seller Central 应用商店安装 → 回调 `spapi_oauth_code`
     → `POST /auth/o2/token` 换 `refresh_token`）。
4. **选择区域与站点**：区域端点 NA/EU/FE（`region` 字段），站点 `marketplace_id`
   见适配器 `MARKETPLACE_IDS` 常量表（US=ATVPDKIKX0DER，JP=A1VC38T7YXB528 …）。
5. **PII 权限（收件人地址）**：应用需通过 **Restricted Role**（Direct-to-Consumer
   Shipping）审核；运行时经 Tokens API 换 RDT（受限令牌）访问地址与买家信息。
   未获批时适配器自动降级：订单照常拉取，地址留空仅供备货。
6. 在 AutoERP「渠道接入」向导创建店铺，platform 选 `amazon`，按下表填入凭证。

## 2. 凭证字段（config_json）

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `lwa_client_id` | 是 | LWA 应用 client_id |
| `lwa_client_secret` | 是 | LWA 应用 client_secret |
| `refresh_token` | 是 | 店铺授权 refresh_token（长期有效，撤销授权即失效） |
| `marketplace_id` | 是 | 站点 ID，见 `MARKETPLACE_IDS` |
| `region` | 否 | `na`（默认）/ `eu` / `fe`，决定 API 端点 |
| `seller_id` | 库存/发货必填 | Seller Central 卖家编号（Merchant Token） |
| `use_rdt` | 否 | 默认 true；false 时抓单不申请 RDT（无 PII） |
| `fba_skus` | 否 | FBA 托管 SKU 名单，库存推送时跳过 |
| `product_type` | 否 | Listings PATCH 的 productType，默认 `PRODUCT` |
| `lookback_sec` / `settle_lookback_sec` | 否 | 抓单窗口（默认 1800s）/ 结算窗口（默认 14 天） |
| `max_retries` / `backoff_base` | 否 | 重试次数（默认 3）/ 退避基数秒（默认 0.5） |

## 3. 认证体系（两层）

1. **LWA token**（每次请求必带）：`refresh_lwa_token()` 向
   `https://api.amazon.com/auth/o2/token` 用 refresh_token 换 access_token
   （1 小时有效，带 60 秒提前量进程内缓存），请求头 `x-amz-access-token`。
2. **AWS SigV4**：2023-10 起 SP-API **不再要求** SigV4（仅 LWA 即可）；
   适配器保留完整实现（`sigv4_string_to_sign` / `sigv4_signature` /
   `sigv4_authorization_header`），可与 AWS 官方文档 AKIDEXAMPLE 测试向量互验，
   供 grantless 老应用/托管场景使用。
3. **RDT 受限令牌**（PII 前置）：`POST /tokens/2021-03-01/restrictedDataToken`
   声明 `restrictedResources`（method+path+dataElements），返回的 RDT 替换
   `x-amz-access-token` 调受限接口；约 1 小时有效，不做长缓存。

## 4. 接口清单（端点按 region：`sellingpartnerapi-{na|eu|fe}.amazon.com`）

| 能力 | 接口 | 说明 |
| --- | --- | --- |
| 抓单 | `GET /orders/v0/orders` | OrderStatuses=Unshipped,PartiallyShipped，NextToken 翻页 |
| 行项目 | `GET /orders/v0/orders/{id}/orderItems` | NextToken 翻页 |
| 取消单 | `GET /orders/v0/orders` | OrderStatuses=Canceled |
| RDT | `POST /tokens/2021-03-01/restrictedDataToken` | PII 受限令牌 |
| FBM 库存 | `PATCH /listings/2021-08-01/items/{sellerId}/{sku}` | patch `fulfillment_availability`，直连生效 |
| 发货回传 | Feeds API 三步（见下） | feedType=POST_ORDER_FULFILLMENT_DATA |
| 结算归集 | `GET /finances/v0/financialEvents` | PostedAfter 窗口 + NextToken 翻页 |
| FBA 库存 | `GET /fba/inventory/v1/summaries` | 扩展方法 `get_fba_inventory()`，只读 |
| 结算报告 | `GET /reports/2021-06-30/reports` + documents 下载 | `fetch_report("settlement")`，平台两周自动生成 |

**发货回传三步流程**（`notify_shipment`）：
1. `POST /feeds/2021-06-30/documents` → `feedDocumentId` + 预签名上传 `url`
2. `PUT` 上传 Feed XML（`build_fulfillment_feed_xml` 构造，Content-Type 与第 1 步声明一致）
3. `POST /feeds/2021-06-30/feeds`（feedType + marketplaceIds + inputFeedDocumentId）→ `feedId`
   生产建议异步轮询 `GET /feeds/{feedId}` 至 DONE 并下载 resultFeedDocument 核对逐行错误。

## 5. 字段映射表

### 5.1 订单（Amazon → 标准订单结构）

| Amazon 字段 | 标准字段 | 备注 |
| --- | --- | --- |
| `AmazonOrderId` | `platform_no` | 形如 114-1234567-1234567 |
| `BuyerInfo.BuyerEmail` | `buyer` | 脱敏转发邮箱（需 RDT）；无 PII 时 `amazon-buyer` |
| `ShippingAddress.Name` | `receiver` | 需 RDT |
| `AddressLine1/2 + City + StateOrRegion + PostalCode + CountryCode` | `address` | 逗号拼接去空 |
| `ShippingAddress.StateOrRegion`（缺省 CountryCode） | `region` | 美国存州码 |
| `PurchaseDate` | `paid_at` | ISO8601 → epoch 秒 |
| `OrderTotal.Amount` / `CurrencyCode` | `amount` / `currency` | 多币种记账需汇率折算 |
| `orderItems[].SellerSKU / QuantityOrdered / ItemPrice.Amount÷qty` | `items[].sku / qty / price` | ItemPrice 为行总价 |

### 5.2 结算（financialEvents → 标准结算结构）

| Amazon 字段 | 标准字段 | 备注 |
| --- | --- | --- |
| `ShipmentEventList[].AmazonOrderId` | `lines[].platform_no` | |
| `ShipmentItemList[].ItemChargeList[Principal]` | `lines[].amount` | 商品本金 |
| `ItemFeeList[Commission]` | `lines[].commission` | 负值取绝对值 |
| `ItemFeeList[FBAPerUnitFulfillmentFee / FBAWeightBasedFee / ShippingChargeback / VariableClosingFee …]` | `lines[].fee` | 见 `FEE_TYPES_AS_FEE`，取绝对值汇总 |
| `RefundEventList`（Adjustment 系列） | 同单冲减 | 金额取绝对值按方向 -1 归集，不依赖平台正负号约定 |
| `ProductAdsPaymentEventList.transactionValue` | `ad_fee` | 广告费 |

对账双路径：日常走 financialEvents 增量归集；月结复核走
`fetch_report("settlement")` 下载 GET_V2_SETTLEMENT_REPORT_DATA_FLAT_FILE_V2
平面文件（GZIP 自动解压）交叉核对。

### 5.3 库存

- **FBM(MFN) 自发货**：Listings PATCH `fulfillment_availability`
  （`fulfillment_channel_code=DEFAULT`），逐 SKU 直连生效；失败 SKU 记 `failed`
  不阻断整体，限流耗尽整批上抛下轮重推。
- **FBA**：亚马逊仓托管，**禁止推送**；`fba_skus` 名单跳过。
  快照读取走 `get_fba_inventory()` →
  `{sku: {fulfillable, inbound, reserved, total}}`，供库存看板与补货计算。

### 5.4 承运商映射（`CARRIER_CODES`）

| 本地码 | Amazon CarrierCode |
| --- | --- |
| SF | SF Express |
| YANWEN | Yanwen |
| CAINIAO / EMS | China Post |
| ZTO / YTO / YUNDA | ZTO/YTO/Yunda Express |
| USPS / UPS / FEDEX / DHL | 同名官方码 |

无匹配的承运商走 Feed XML 的 `<CarrierName>` 自定义字段。

## 6. 限流退避与错误处理

- SP-API 按接口独立限流（令牌桶 rate;burst，见响应头 `x-amzn-RateLimit-Limit`，
  如 Orders getOrders ≈ 0.0167 rps / burst 20）。
- 适配器对 `429`（QuotaExceeded）与 `5xx` 按 `backoff_base × 2^attempt` 指数退避重试，
  优先遵循 `Retry-After` 头；耗尽抛 `AdapterError(retryable=True)`。
- `4xx` 业务错误不重试，抛 `AdapterError(retryable=False)` 携带平台错误码。
- `AdapterError` 为 `RuntimeError` 子类，与调度器现有异常处理兼容。
- 凭证未配置时业务方法抛 `NotImplementedError`（渠道自检显示"待配置"），
  `fetch_cancellations` 静默返回空（监控探活不刷错误日志）。
- 生产建议在「渠道接入 → 限流配置」为 amazon 设置保守 QPS 预限流，避免打到平台 429。

## 7. 常见错误与排障

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| LWA `invalid_grant` | refresh_token 失效（卖家撤销授权/凭证轮换） | 重新授权生成 refresh_token 并回写 config_json |
| 403 `Unauthorized`（订单地址） | 应用未获 Restricted Role（PII） | 适配器自动降级无地址拉单；如需地址走审核 |
| 429 `QuotaExceeded` 频发 | 超出接口令牌桶配额 | 调低渠道限流 QPS；检查是否多进程重复轮询 |
| Listings PATCH 400 `InvalidInput` | SKU 不存在 / productType 不符 | 核对 seller_id 与站点在售 SKU；配置 `product_type` |
| Feed 一直 IN_PROGRESS | 平台高峰排队 | 正常现象，轮询任务延长间隔；勿重复提交同单 Feed |
| Feed DONE 但未生效 | resultFeedDocument 有逐行错误 | 下载结果文档核对（承运商码/订单状态不符常见） |
| financialEvents 缺单 | 订单未到结算事件时间 | 属正常滞后；月结用结算报告交叉核对补齐 |

## 8. 上线检查清单

1. 沙箱（sandbox.sellingpartnerapi-*）联调通过，切生产端点
2. Restricted Role 审核状态确认；未获批时验证降级链路（订单无地址仍可入库）
3. `seller_id` 与 `product_type` 已配置，Listings PATCH 在测试 SKU 上验证生效
4. 发货 Feed 轮询任务就位，resultFeedDocument 逐行错误接入告警
5. 灰度：先单站点抓单只读运行 24h，金额/币种核对无误后开启库存推送与发货回传
6. 多币种店铺确认财务模块汇率折算配置（结算按原币归集）
