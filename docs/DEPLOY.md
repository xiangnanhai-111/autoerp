# AutoERP 部署手册（私有部署 · 一客户一实例）

> 目标读者：会用 Docker 的运维/技术型卖家。照本文档从零到跑起来 ≤ 30 分钟。

## 1. 前置要求

- 一台 Linux / macOS / Windows(WSL2) 机器，2C4G 起步
- Docker 与 Docker Compose v2（`docker compose version` 能出版本号即可）

## 2. 首次部署（一条命令）

```bash
git clone <你的仓库地址> autoerp && cd autoerp
# 编辑 docker-compose.yml 的 environment（见下节），然后：
docker compose up -d
# 打开 http://<服务器IP>:8000
```

首次登录：账号 `admin`，初始密码 `admin123`，**系统强制你立刻改密**。
（或部署前设置 `ERP_ADMIN_PASS` 直接指定正式密码，跳过强制改密。）

## 3. 必配环境变量（docker-compose.yml → environment）

| 变量 | 必须 | 说明 |
|---|---|---|
| `ERP_SECRET` | ✅ | 会话签名密钥，改成随机长串 |
| `ERP_CONFIG_KEY` | 建议 | 平台密钥加密主密钥；不设回落 ERP_SECRET。**设置后不可更换**，否则已存密文解不开 |
| `ERP_ADMIN_PASS` | 可选 | admin 初始密码；不设则首登强制改密 |
| `ERP_INGEST_TOKEN` | 可选 | 通道B插件接入令牌；不设则系统自动生成（通道B页可查看/轮换） |
| `ERP_BACKUP_DIR` | 可选 | 备份目录，默认数据卷内 `backups/` |
| `ANTHROPIC_API_KEY` | 可选 | 配置后 AI 员工自动切换 claude-opus-5 引擎（需镜像内 `pip install anthropic`） |

## 4. 30 分钟看到自己的真实订单（零门槛路径）

1. 登录 → 「渠道接入」→ 向导选 **文件摆渡（通道C）** → 建店铺（选平台映射预设）
2. 平台后台导出订单 CSV（Ozon/Amazon/TikTok 原生表头即可，无需改格式）
3. 「文件摆渡」页上传 → 逐行校验 → 自动走完 审单→分仓 流水线
4. 进阶：装 `extension/` 浏览器插件（见 extension/README.md），打开卖家后台自动捕获

## 5. 日常运维

- **健康自检**：「运维中心」页，一页看全（数据库/磁盘/调度器/各通道新鲜度/待办）
- **备份**：默认每 24h 自动备份，保留 14 份，可在运维中心调整；也可立即备份/下载
- **升级**：`./scripts/upgrade.sh` —— 自动 备份→拉新→重建→健康检查，失败自动回滚代码
- **出问题**：「运维中心 → 导出诊断包」，把 zip 发给支持方（已脱敏，无密钥无业务明细）

## 6. 数据与安全

- 所有数据在你自己的服务器：SQLite 单文件（数据卷 `erp-data`）+ 备份目录
- 平台 API 密钥加密存储（AES 级对称加密 + 完整性校验），UI 只显示掩码
- 权限矩阵全局强拦截：只读账号连一个写接口都打不进（rbac 页可配角色权限）
- 生产建议：前置 Nginx/Caddy 做 HTTPS；数据库文件所在磁盘开快照

## 7. 常见问题

| 现象 | 处理 |
|---|---|
| 忘了 admin 密码 | 有其他 admin 则用其重置；全忘了：备份库 → sqlite3 删 `rbac_users` 中 admin 行 → 重启后用 ERP_ADMIN_PASS 重建 |
| 升级后起不来 | `docker compose logs autoerp` 看迁移报错；`scripts/upgrade.sh` 已自动回滚代码，数据用升级前备份还原 |
| 插件连不上 ERP | 确认 ERP 地址可从浏览器所在机器访问；令牌与「通道B」页一致；WSL2 需 Windows 镜像网络模式 |
| 想换机器 | 新机器部署后，把旧机器最近备份 `gunzip` 出的 erp.db 放进数据卷再启动 |
