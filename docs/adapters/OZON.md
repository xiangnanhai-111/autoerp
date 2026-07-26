# Ozon Seller API 适配器对接手册

适用文件：`backend/app/adapters/ozon.py`（`OzonAdapter`，platform=`ozon`）
契约测试：`backend/tests/test_ozon_adapter.py`（22 用例，mock 拦截 requests，无外网可跑）

Ozon 是主流跨境平台中接入成本最低的一家：**无 OAuth、无签名、无回调**，
每个请求带两只 HTTP 头（`Client-Id` + `Api-Key`）即可。客户拿到密钥填入
`config_json` 后可直接联调。

---

## 1. 客户开通步骤（约 5 分钟）

1. 登录 Ozon 卖家后台 <https://seller.ozon.ru>
2. 右上角 **Настройки（Settings）→ Seller API → API keys**
3. 点 **Сгенерировать ключ（Generate key）**：
   - Key 名称随意（建议 `AutoERP`）
   - 角色权限选 **Admin**（或至少勾选 Orders / Products / Finance 的读写）
4. 生成后页面显示两个值，一起抄下来：
   - **Client-Id**：数字店铺 ID（同页顶部可见）
   - **Api-Key**：UUID 形式密钥（生成后仅显示一次，丢失需重新生成）
5. FBS 卖家再查一个仓 ID：后台 **Логистика → Склады** 打开卖家仓详情页，
   URL/页面中的数字即 `warehouse_id`（或调 `POST /v1/warehouse/list` 列出）
6. 在 AutoERP「渠道店铺」新建店铺，adapter 选 `ozon`，填入 config_json（见下）

> 注册说明：本适配器不改动共享文件 `adapters/__init__.py`；上线时由核心维护者
> 在 `REGISTRY` 中加一行 `"ozon": OzonAdapter` 即完成挂载（未注册前回落 Mock）。

## 2. config_json 字段说明

```json
{
  "client_id":     "123456",
  "api_key":       "a1b2c3d4-e5f6-7890-abcd-ef0123456789",
  "fulfillment":   "fbs",
  "warehouse_id":  22334455,
  "lookback_days": 3
}
```

| 字段 | 必填 | 说明 |
|---|---|---|
| `client_id` | 是 | 卖家后台 Client-Id（数字店铺 ID，字符串/数字均可） |
| `api_key` | 是 | Seller API key（Settings→API keys 生成） |
| `fulfillment` | 否 | `fbs`（默认，卖家仓发货，全功能）/ `fbo`（Ozon 仓代发：只抓单和结算，不推库存不回传发货） |
| `warehouse_id` | FBS 必填 | 卖家 FBS 仓数字 ID，推库存/组包发货指向此仓 |
| `lookback_days` | 否 | 抓单/取消单回溯窗口天数，默认 3；结算默认回溯 30 天或订单最早支付日 |

凭证缺失时适配器在发起任何 HTTP 前抛 `AdapterError(code="missing_credentials")`。

## 3. 端点与能力总览

基址统一 `https://api-seller.ozon.ru`，全部 POST + JSON body。

| 适配器方法 | Ozon 端点 | 说明 |
|---|---|---|
| `fetch_new_orders`（FBS） | `POST /v3/posting/fbs/unfulfilled/list` | `dir=ASC`、`limit=1000` + `offset` 分页；客户端过滤 `awaiting_packaging` / `awaiting_deliver` |
| `fetch_new_orders`（FBO） | `POST /v2/posting/fbo/list` | `fulfillment=fbo` 时切换；`since/to` 时间窗 |
| `push_inventory` | `POST /v2/products/stocks` | `offer_id + stock + warehouse_id`，100 条/批 |
| `notify_shipment` | `POST /v3/posting/fbs/get` → `POST /v4/posting/fbs/ship` | 先取单内商品行，再 `packages + posting_number` 组包发货 |
| `fetch_settlement` | `POST /v3/finance/transaction/list` | `transaction_type=all`，`page/page_size` 分页，按票号归集 |
| `fetch_cancellations` | `POST /v3/posting/fbs/list` | `filter.status=cancelled`，`has_next` 翻页 |
| `list_warehouses` | `POST /v1/warehouse/list` | 配置向导选 `warehouse_id` 用（含可用性判断） |
| `get_label` | `POST /v2/posting/fbs/package-label` | 面单 PDF 字节流（组包后异步生成，稍等再取） |
| `fetch_returns` | `POST /v1/returns/list` | 退货/拒收件，`last_id` 游标翻页，售后模块用 |
| `list_products` | `POST /v2/product/list` | `offer_id ↔ product_id` 全店映射，`last_id` 游标 |

**三种分页范式**（Ozon 端点混用，适配器已各自处理，二开时别搞混）：

1. `offset` 递增：posting 列表类（unfulfilled/fbo）——满页(`=limit`)续拉，不满页停
2. `has_next` 布尔：`/v3/posting/fbs/list` ——为 true 继续 `offset += limit`
3. `last_id` 游标：returns / product list ——带上一页游标续拉，空游标/空页停

## 4. 字段映射表

### 4.1 订单（posting → 标准订单结构）

| Ozon 字段 | 标准字段 | 备注 |
|---|---|---|
| `posting_number` | `platform_no` | 形如 `57195475-0050-3`（一单可拆多票） |
| `addressee.name` / `customer.name` | `buyer` / `receiver` | FBO 常脱敏，为空时用 `Ozon买家-<票号>` 占位 |
| `customer.address.{country, region, city, address_tail, zip_code}` | `address` | 国际地址逗号拼接；无 PII 权限时回落 `analytics_data.region, city` |
| `analytics_data.region` | `region` | 兜底 `customer.address.region`，再兜底「俄罗斯」 |
| `in_process_at` | `paid_at` | ISO8601(UTC, Z) → epoch 秒 |
| `products[].offer_id` | `items[].sku` | offer_id 即卖家自编货号，与本地 `products.sku` 对齐 |
| `products[].quantity` | `items[].qty` | |
| `products[].price` | `items[].price` | Ozon 返回字符串，已转 float |
| `products[].sku`（数字） | `items[].ozon_sku` | Ozon 系统货号，`/v4/ship` 组包时作 `product_id` |
| `products[].currency_code` | `currency` | 跨境统一 `RUB`（返回结构顶层标注） |
| `status` | `raw_status` | 原始状态留痕 |
| — | `fulfillment` | `fbs` / `fbo` 标注来源链路 |
| Σ price×qty | `amount` | 票内商品小计（RUB） |

### 4.2 结算（finance operation → 标准账单行）

按 `posting.posting_number` 归集，每票一行：

| Ozon 字段 | 标准字段 | 口径 |
|---|---|---|
| `accruals_for_sale` | `lines[].amount` | 销售应计货款，求和 |
| `sale_commission`（负数） | `lines[].commission` | 取绝对值求和 |
| `services[].price`（负数） | `lines[].fee` | 物流/分拣等 processing 科目（`DirectFlowTrans` / `DelivToCustomer` / `Dropoff` / `Fulfillment`…）绝对值求和 |
| 无票号营销扣费（`OperationMarketplaceMarketingActionCost` 等） | `ad_fee` | 整店广告费 |

### 4.3 发货

`/v4/posting/fbs/ship` 的 `packages[].products[]` 用 **Ozon 数字 sku 作 `product_id`** + `quantity`，
整票组一个包裹。Ozon FBS 面单与追踪号由平台生成（发货后取 `posting.tracking_number`）；
入参 `waybill/carrier` 记录在返回结构中供本地留痕，仅 rFBS 自配渠道需上传自有单号。

## 5. 限流与重试

- **统一退避**：429 与 5xx 自动指数退避重试 **3 次**（1s → 2s → 4s），若响应带
  `Retry-After` 头则取两者较大值；重试耗尽抛 `AdapterError(retriable=True)`，
  调度器下轮整体重试即可。4xx 业务错误**不重试**，透出 Ozon 标准错误体的
  `code`（grpc 数字码）与 `message`。
- **官方限速参考**：多数端点 ≥1000 次/分钟/账号；`/v2/products/stocks` 为
  80 请求/分钟，且**同一 offer_id 每 2 分钟至多更新一次**（重复更新在返回体
  item 级 `errors` 中报 `TOO_MANY_REQUESTS`，适配器已收敛进返回值 `errors`，
  不会中断整批）。适配器已按 100 条/请求分批推库存。
- 建议抓单频率 1~5 分钟一轮；结算流水每日拉一次即可（Ozon 财务流水 T+1 生成）。

## 6. 佣金参考与利润试算（OZON_MARKETS）

`ozon.py` 内置 `OZON_MARKETS` 常量与 `estimate_fbs_fees(category, price_rub)` 函数：

- `fbs_commission`：类目 → FBS 销售佣金参考区间（%），如 electronics 4~9.5%、
  clothes 15~22.5%，未匹配类目走 `default`(10~17%)。Ozon 每季度调整费率，
  **精确值以后台「Комиссии и тарифы」为准**，试算建议取区间中值。
- `extra_fees`：收单 ~1.5%、尾程配送 5.5%（下限 20 / 上限 500 RUB）等固定费项。
- `warehouse_concept`：FBS（卖家仓+warehouse_id）/ rFBS（全程自配）/ FBO
  （入 Ozon 集群仓：Хоругвино、Тверь、Казань、Новосибирск…）三种履约模式说明。
- 币种：面向买家统一 **RUB** 计价结算；跨境卖家可选 CNY/USD 提现，记账建议以
  RUB 流水为准、提现日再计汇兑损益。

## 7. 订单状态机与本地状态映射

Ozon FBS posting 生命周期（适配器内置 `OZON_STATUS_MAP` / `map_status()`）：

```
awaiting_registration → awaiting_packaging → awaiting_deliver
      → driver_pickup / sent_by_seller → delivering → delivered
任意节点可分叉 → cancelled / arbitration / not_accepted
```

| Ozon 状态 | 本地 orders.status | 动作 |
|---|---|---|
| `awaiting_packaging` | `NEW` | 抓单入库，走审单 |
| `awaiting_deliver` | `AUDITED` | 已组包，等交接/打面单 |
| `driver_pickup` / `sent_by_seller` / `delivering` | `SHIPPED` | 在途，不再抓取 |
| `delivered` | `DELIVERED` | 触发结算对账 |
| `cancelled` | `CANCELLED` | `fetch_cancellations` 捕获，释放锁定库存 |
| `arbitration` / `client_arbitration` / `not_accepted` | `EXCEPTION` | 人工介入 |
| 未知新状态 | `EXCEPTION` | 兜底，宁可误报不可漏单 |

## 8. 常见错误码排查

`AdapterError` 携带 `http_status` / `code` / `message` / `retriable` 四元组：

| 现象 | code / http | 原因与处置 |
|---|---|---|
| 一发请求就报错、无 HTTP 调用 | `missing_credentials` | config_json 没填 client_id/api_key |
| 401/403 | Ozon `code:7/16` | Api-Key 失效或角色权限不够 → 后台重新生成 Admin key |
| 400 `POSTING_NOT_FOUND` | `code:5` | 票号错误/已发/已取消，业务错误**不重试** |
| 429 | `rate_limited` (retriable) | 自动退避 3 次仍限流 → 降低轮询频率 |
| 5xx | `server_error` (retriable) | Ozon 端抖动，调度器下轮自愈 |
| 面单报错 | `bad_label` / `POSTINGS_NOT_READY` | ship 后面单异步生成，等 30~60s 再取 |
| 库存推送 `errors` 里 `TOO_MANY_REQUESTS` | item 级错误 | 同一 offer_id 2 分钟内重复更新，下轮自动补推 |

## 9. 对账走查示例（结算三费口径）

某票 `57195475-0050-3` 卖 1500 RUB，财务流水中一条
`OperationAgentDeliveredToCustomer`：

```
accruals_for_sale = 1500.00      → lines[].amount     = 1500.00
sale_commission   = -225.00      → lines[].commission = 225.00   (15% 类目佣金)
services:
  MarketplaceServiceItemDirectFlowTrans   -76.50 ┐
  MarketplaceServiceItemDelivToCustomer   -30.00 ┘→ lines[].fee = 106.50
──────────────────────────────────────────────────
卖家净入账 amount - commission - fee = 1168.50 RUB（= 流水 amount 字段）
```

无票号的 `OperationMarketplaceMarketingActionCost -120.00` 归集到 `ad_fee=120.0`。
与本地利润试算（`estimate_fbs_fees`）差异超阈值时由对账模块生成 `recons` 差异单。

## 10. 附录：抓单请求/响应契约示例

`fetch_new_orders`（FBS）实际发出的请求：

```http
POST https://api-seller.ozon.ru/v3/posting/fbs/unfulfilled/list
Client-Id: 123456
Api-Key: a1b2c3d4-e5f6-7890-abcd-ef0123456789
Content-Type: application/json

{"dir": "ASC",
 "filter": {"cutoff_from": "2026-07-23T00:00:00Z",
            "cutoff_to":   "2026-08-09T00:00:00Z"},
 "limit": 1000, "offset": 0,
 "with": {"analytics_data": true, "financial_data": true, "barcodes": false}}
```

Ozon 响应（节选）经映射后进入本地标准订单结构：

```json
{"platform_no": "57195475-0050-3",
 "buyer": "Иванов Иван Петрович",
 "receiver": "Иванов Иван Петрович",
 "address": "Россия, Московская область, Москва, ул. Ленина, д. 10, кв. 5, 101000",
 "region": "Московская область",
 "paid_at": 1784535330,
 "amount": 3970.0,
 "currency": "RUB",
 "fulfillment": "fbs",
 "raw_status": "awaiting_packaging",
 "items": [
   {"sku": "SKU-USB-C-01", "qty": 2, "price": 1490.0, "ozon_sku": 185479045},
   {"sku": "SKU-MOUSE-02", "qty": 1, "price": 990.0,  "ozon_sku": 185479099}]}
```

完整 fixtures（含 FBO/结算/退货/取消响应原文）见契约测试文件，可直接当接口样例查阅。

## 11. 联调自检清单

1. `config_json` 填好后手动触发一次抓单：无单也应返回空数组而非报错
   （报 `missing_credentials` → 密钥没填对；报 403 → API key 角色权限不足）
2. 推 1 个测试 SKU 库存，去后台商品页核对 FBS 仓可售数
3. 用后台「测试订单」走一遍 `notify_shipment`，确认票状态变为 `awaiting_deliver`
4. 次日拉结算，核对某票 `amount/commission/fee` 与后台财务报表一致
5. 离线回归：`cd backend && python -m unittest tests.test_ozon_adapter -v` 全绿
