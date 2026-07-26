# AutoERP 交接文档

## 1. 架构总览

模块化单体（Flask），对应方案 PPT 的五层架构：

```
渠道接入层   app/adapters/          每平台一个适配器，模拟平台已内置，淘宝骨架已搭
开放集成层   PlatformAdapter 接口   fetch_new_orders / push_inventory / notify_shipment
                                    / fetch_settlement / fetch_cancellations
业务中台     app/services/          orders(订单) inventory(库存) purchasing(采购) finance(财务)
AI 决策层    app/services/ai.py     forecast(预测) pricing(定价) sentinel(哨兵) daily_summary(简报)
数据底座     app/db.py + SQLite     规则引擎 rules.py / 调度器 scheduler.py / 事件流 events
```

前端：`app/static/` 零依赖 SPA（hash 路由 + fetch + SVG 图表），无需构建工具。
所有接口在 `app/api.py`，REST + Session 认证。

## 2. 订单状态机

```
NEW → AUDITED → ROUTED → SHIPPED → DELIVERED
 ↘ EXCEPTION（人工池：放行→AUDITED / 关闭→CANCELLED）
 ↘ CANCELLED（买家取消，仅发货前允许）
```
- 每步幂等：抓单按 platform_no 去重；锁定/扣减/回补全部写 stock_logs 流水
- 路由时锁库存，发货时扣减并释放，全程账实可追溯

## 3. 自动化任务（scheduler.py）

| 任务 | 周期 | 说明 |
|---|---|---|
| 抓单 | 8s | 各启用店铺适配器拉新单+取消单 |
| 履约流水线 | 5s | 审单→路由→发货→跟踪 |
| 库存渠道同步 | 12s | 可售库存推全渠道（一盘货） |
| 采购补货检查 | 20s | 销速×覆盖时长 vs 可售+在途 |
| 采购到货入库 | 10s | 交期到达自动入库回补 |
| 财务对账 | 25s | 签收订单拉账单勾对+算利润 |
| 定价扫描 | 30s | 竞品比价生成改价建议 |
| 经营哨兵 | 15s | 超卖/积压/物流超时/亏损/差异率巡检 |

演示节奏为秒级；上生产改常数即可（发货/签收延时在 `orders.py` 顶部，物流超时在 `ai.py`）。

## 4. 规则引擎（运营自助配置）

设置页直接编辑 JSON，保存即生效：
- AUDIT：`blacklist_buyers / max_amount / max_qty_per_item / min_address_len`
- ROUTING：`region_map`（区域→仓库代码），库存不足自动按优先级改仓
- PURCHASE：`velocity_window_min / cover_target_min / auto_po_limit_amount`（超阈值转人工确认）
- PRICING：`min_margin_pct（保底毛利）/ max_change_pct（单次最大调价）`

## 5. 已知取舍与二期方向

- SQLite + 线程锁支撑演示与小规模生产；日单过万建议切 PostgreSQL + 任务队列（Celery/RQ）
- 认证为单管理员 Session，需多角色时在 api.py 扩 users 表与权限装饰器
- 模拟平台发货/结算即时完成；真实平台需处理密文解密（合规）、API 限流退避（骨架已留）
- LLM 经营简报：设 `LLM_API_KEY/LLM_BASE_URL/LLM_MODEL` 环境变量即启用，兼容 OpenAI 协议

## 6. 关键验收数据（云端实测）

- 8/8 端到端测试通过（含幂等、异常池、采购闭环、对账、利润非空校验）
- 连续运行下订单自动化率 ~91%（异常样本注入率 ~9%，与设计一致）
- 对账自动匹配率 ~95%（模拟平台注入 5% 差异样本，全部被正确归类为差异单）
