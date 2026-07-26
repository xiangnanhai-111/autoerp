# AutoERP 插件模块开发规范（所有模块开发者必读）

每个模块 = 3 个文件，**禁止修改任何核心/共享文件**：

1. `backend/app/modules/<key>.py` — 后端（表结构 + API + 定时任务 + 演示数据）
2. `backend/app/static/modules/<key>.js` — 前端页面
3. `backend/tests/test_<key>.py` — unittest 测试

## 后端模板

```python
"""<模块中文名>：一句话说明"""
import json, time, random
from flask import Blueprint, request, jsonify
from ..db import q, x, now, log_event, get_setting, set_setting

MODULE = {"key": "wms", "label": "仓储 WMS", "icon": "🏭", "order": 10}

SCHEMA = """
CREATE TABLE IF NOT EXISTS wms_waves(...);   -- 表名必须带模块前缀，全部 IF NOT EXISTS
"""

bp = Blueprint("m_wms", __name__, url_prefix="/api/wms")

@bp.get("/list")
def list_():
    return jsonify(rows=q("SELECT ..."))

def _job_tick():
    ...  # 自动化任务（可选）

JOBS = [("WMS波次生成", 15, _job_tick)]   # 可选

def seed_demo():
    if q("SELECT 1 FROM wms_xx LIMIT 1", one=True): return   # 必须幂等
    ...
```

要点：
- 数据访问只用 `..db` 的 `q(sql,args,one=)` / `x(sql,args)`（返回 lastrowid）/ `now()` / `log_event(kind,msg)`
- 读核心表（orders/products/stocks/shops/warehouses/rules/alerts...）随意；**写核心表要克制**：
  只允许通过明确业务动作（如更新 rules.params_json、插入 alerts/events）；不得改核心表结构
- 认证已由框架全局处理（/api/* 自动要求登录），模块内不用管
- 时间戳用 `now()`（epoch 秒），展示格式化 `time.strftime('%m-%d %H:%M', time.localtime(ts))`
- 金额 round(?, 2)；所有接口返回 `jsonify(...)`；写操作后 `log_event` 记一笔

## 前端模板（零依赖，可用全局助手）

```js
/* <模块中文名> 页面 */
registerPage("wms", "仓储 WMS", "🏭", async () => {
  const d = await api("/wms/list");        // 全局 api()，自动带 cookie，401 自动弹登录
  return `<div class="topbar"><div><h1>仓储 WMS</h1><div class="sub">副标题</div></div></div>
    <div class="panel"><table>...</table></div>`;
}, { order: 10 });                          // noRefresh:true 表示页面含编辑框，不自动5秒刷新

window.wms_doSomething = async (id) => {    // 动作函数必须挂 window 且带模块前缀
  await api(`/wms/act/${id}`, { method: "POST", body: {...} });
  route();                                   // 全局 route() 重新渲染当前页
};
```

可用全局助手：`api(path,opts)`、`badge(status)`（状态徽章，见 style.css 的 b-XXX 类）、
`esc(text)`（必须用于所有用户数据插值）、`svgLine(dataArr)`（迷你折线图）、`state`（tab/page 状态）。
可用 CSS 类：`panel / cards / card(.v .t) / tabs / badge b-XXX / btn(.mint .ghost .red .sm) /
pill / muted / grid2 / feed / row / spacer / summary / pager`。风格：白底卡片、藏青 #1E2761 主色、
薄荷绿 #02C39A 强调，与现有页面一致。中文界面。

## 测试模板

```python
import os, unittest
os.environ["ERP_DB"] = "/tmp/erp_test_wms.db"; os.environ["ERP_NO_SCHED"] = "1"
import os as _os
if _os.path.exists("/tmp/erp_test_wms.db"): _os.remove("/tmp/erp_test_wms.db")
from app import create_app
from app.db import q, x, now

class T(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(start_scheduler=False)
        cls.c = cls.app.test_client()
        cls.c.post("/api/login", json={"username": "admin", "password": "admin123"})
    def test_xx(self): ...
```

- 每个模块 ≥6 个用例，覆盖：接口可用、核心业务闭环、边界/异常、幂等
- 测试必须全绿才算完成；运行：`cd backend && python -m unittest tests.test_<key> -v`

## 硬性约束

- 仅新建上述 3 个文件（如需拆分可加 `modules/<key>_*.py` 辅助文件，同前缀）
- 表名/Blueprint 名/window 函数名/CSS 无新增全局类，全部 `<key>` 前缀，避免冲突
- 不引入任何新 pip/npm 依赖（环境只有 Flask/requests/numpy/pandas + 标准库）
- SCHEMA 只用 `CREATE TABLE IF NOT EXISTS` / `CREATE INDEX IF NOT EXISTS`
- 代码密度：真实功能，禁止无意义注释或重复代码凑行数
