# 跃航 ERP 多租户隔离评估（第五阶段）

> 结论先行：**公开销售前不能直接开多租户**。当前是单实例 SQLite（全库约 153 张表），
> 套餐/试用/续费是「一个企业工作空间」的骨架。本次只落地了最小安全步
> （核心表 `workspace_id` 预留列，迁移 0004），真隔离需按下面路线做完并全量回归。

## 现状审计

- 核心业务表（`backend/app/db.py`）：shops / warehouses / products / stocks /
  suppliers / orders / order_items / purchase_orders / bills / bill_lines /
  recons / rules / alerts / settings / events 等；各业务模块另有上百张表
  （workflow / finclose / growth / support / pilot / rbac …）。
- 全局唯一约束是最大风险点：`shops.code`、`warehouses.code`、`products.sku`、
  `orders.platform_no` 都是全局 UNIQUE。两个客户用相同 SKU 或相同平台订单号
  就会互相冲突，必须改成 `(workspace_id, sku)` 复合唯一。
- 查询层没有租户过滤：所有模块直接 `q("SELECT ... FROM orders ...")`，
  没有统一数据访问层可一处注入过滤，靠逐模块改造 + 测试兜底。
- 凭证已加密（vault，shops.config_json / 1688 凭证），但主密钥是全实例一把
  （ERP_CONFIG_KEY/ERP_SECRET），多租户后应评估每租户派生子密钥。
- rbac 用户表无 workspace 归属；登录会话无租户上下文。
- 定时任务（scheduler）按全库扫描，租户化后需按租户分片或带 workspace 条件。
- SQLite 单文件：多客户并发写会互相锁库（已有 busy_timeout/WAL 缓解，
  但客户量上来后应迁 PostgreSQL，db.py 已注明 SQL 保持 ANSI 风格）。

## 方案对比

| 方案 | 做法 | 优点 | 缺点 | 适用 |
|---|---|---|---|---|
| A. 列级隔离（共享库） | 每张业务表加 `workspace_id`，查询统一过滤，复合唯一键 | 运维简单、跨租户运营统计方便、迁移可渐进 | 改造面大（153 表+全部查询），漏一处过滤就串数据，必须靠自动化测试+代码审查兜底 | 客户多、单价低的标准 SaaS |
| B. 每租户独立库 | 一客户一个 SQLite 文件（或 PG schema），实例按租户路由 | 隔离最干净、备份/迁移/注销按客户走、现有代码几乎不用改查询 | 客户多了文件/连接管理重，跨客户统计要聚合，升级要逐库跑迁移 | 试点期、客户少、卖高价（与跃航「一客户一实例」原始定位一致） |
| C. 每租户独立实例 | 一客户一套部署（容器/进程） | 隔离与资源都干净，可定制 | 运维最重，成本最高 | 企业版专属部署 |

**建议**：试点期用 B（独立库，几乎零改造即可卖前几家），
验证付费意愿后再投入 A 的列级改造 + PostgreSQL；
企业版保留 C。不要在没做完 A 的情况下把多个真实客户放进同一个库。

## 本次已落地的最小步（迁移 0004）

- 核心表 shops / warehouses / products / suppliers / orders /
  purchase_orders / bills 增加 `workspace_id INTEGER DEFAULT 1` + 索引，
  存量数据默认归工作空间 1；全新库 SCHEMA 同步带列。
- `db.current_workspace_id()` 预留租户上下文入口（当前恒为 1）。
- **没有**改唯一约束、没有改任何查询、没有动模块表——所以现有数据与
  功能零影响；这一步只是给方案 A 铺地基，不代表已隔离。

## 方案 A 完整改造清单（估算工作量：大，需专项排期）

1. 全部业务表加 `workspace_id`（模块表逐个迁移，含 wf_* / fin_* / support_* 等）。
2. 唯一约束改复合：`(workspace_id, sku/code/platform_no)`，SQLite 需重建表迁移。
3. 会话带 workspace 上下文；`q/x` 查询层或各模块统一注入过滤；
   写操作强制盖 workspace_id，禁止前端传入。
4. rbac 用户归属 workspace；平台管理员（运营方）与租户管理员分开。
5. 定时任务按租户遍历；告警/待办/工单带 workspace。
6. 凭证每租户派生子密钥；导出/备份按租户。
7. 串数据专项测试：双租户同 SKU/同订单号/互查互改全部用例 + 全量回归。
8. SQLite → PostgreSQL（客户量/并发触发时）。

## 决策待确认（需产品方拍板）

- 试点客户走独立库（B）还是等列级隔离（A）再卖？
- 正式域名与服务器规格（免费共享机不适合承载付费客户数据）。
- 真实支付渠道（微信/支付宝商户号或 Stripe）与发票流程。
