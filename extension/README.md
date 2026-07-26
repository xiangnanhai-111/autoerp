# AutoERP 通道B · 浏览器插件

拦截卖家后台**自己的**接口响应（页面渲染表格前拉取的那份 JSON），一键送入你自己的 AutoERP。

## 设计边界（为什么它不是爬虫）

> 判断标准：关掉浏览器窗口，它还能干活吗？能，就说明越线了。

- ✅ 只旁路复制页面已经发生的接口响应（`resp.clone()`，页面数据分毫不动）
- ✅ 单号回填只填输入框并派发 `input` 事件，**提交永远由你自己点**
- ❌ 不自动点击、不自动翻页、不后台定时拉取、关掉浏览器即停

同时诚实说明：即便守住这条线，平台服务条款通常仍不允许第三方工具介入后台，是否使用由你自己判断。

## 安装

1. Chrome → `chrome://extensions` → 打开「开发者模式」→「加载已解压的扩展程序」→ 选本目录
2. 点插件图标：填 ERP 地址（默认 `http://127.0.0.1:8000`）与接入令牌（ERP「通道B·插件」页复制）
3. 打开卖家后台订单列表页，插件自动捕获并送入 ERP（图标绿色角标 = 新增单数）

> WSL2 + Windows 镜像网络模式下，Windows 的 Chrome 可直接访问 WSL 里的 `127.0.0.1:8000`，无需配 IP。

## 文件结构（Manifest V3）

| 文件 | world | 职责 |
|---|---|---|
| `inject.js` | MAIN | 接管 `window.fetch` / `XMLHttpRequest`，命中订单接口特征则 `resp.clone()` 旁路复制 |
| `bridge.js` | ISOLATED | 页面环境 → 扩展环境的唯一桥（postMessage → chrome.runtime） |
| `background.js` | service worker | 暂存捕获 + POST 到 ERP `/api/ingest/<platform>`（带 `X-ERP-Token`，绕过 CORS） |
| `popup.html/js` | - | 配置、捕获状态、手动发送、待回填运单（填入/复制） |

## 新平台接入

1. 平台后台 → F12 → Network → Fetch/XHR → 点「订单列表」→ 找到返回订单 JSON 的请求
2. 把 URL 特征加进 `inject.js` 的 `CAPTURE_PATTERNS`，`manifest.json` 加 host 权限
3. ERP 侧在 `app/modules/ingest.py` 的 `NORMALIZERS` 加一个标准化函数（或直接用 `generic` 直传格式）
