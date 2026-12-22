"""轻量数据库迁移（P1-3）：版本表 + 有序脚本，不引入 Alembic。

约定：
- 每条迁移 = (版本号, 说明, SQL 字符串或 callable(conn))，按版本号升序执行
- 全新数据库：各模块 SCHEMA 即最新结构，直接「盖章」为已应用（stamp），不执行脚本
- 存量数据库：逐条执行未应用的迁移，每条一个事务；失败即抛异常中止启动，绝不带伤运行
- 执行时机：load_modules 内所有模块 DDL 之后、seed 之前（表全、数据旧，正是迁移点）

新增字段/改结构：SCHEMA 里写最新版（服务全新库），这里追加一条迁移（服务存量库）。
"""
from .db import db, now


def _mig_0002_encrypt_shop_configs(conn):
    """存量 shops.config_json 明文 → vault 加密。"""
    from .vault import enc_config, is_encrypted
    rows = conn.execute("SELECT id, config_json FROM shops").fetchall()
    for r in rows:
        if r["config_json"] and not is_encrypted(r["config_json"]):
            conn.execute("UPDATE shops SET config_json=? WHERE id=?",
                         (enc_config(r["config_json"]), r["id"]))


def _mig_0003_content_i18n(conn):
    """商品资料版本多语言深化：卖点/类目/属性/素材/来源/状态列（存量补列）。"""
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(workbench_product_content)")}
    for name, ddl in (
        ("bullets", "ALTER TABLE workbench_product_content ADD COLUMN bullets TEXT DEFAULT '[]'"),
        ("category_id", "ALTER TABLE workbench_product_content ADD COLUMN category_id TEXT DEFAULT ''"),
        ("attributes_json", "ALTER TABLE workbench_product_content ADD COLUMN attributes_json TEXT DEFAULT '{}'"),
        ("images_json", "ALTER TABLE workbench_product_content ADD COLUMN images_json TEXT DEFAULT '[]'"),
        ("source", "ALTER TABLE workbench_product_content ADD COLUMN source TEXT DEFAULT 'manual'"),
        ("status", "ALTER TABLE workbench_product_content ADD COLUMN status TEXT DEFAULT 'DRAFT'"),
    ):
        if cols and name not in cols:
            conn.execute(ddl)


_CORE_TABLES = ("shops", "warehouses", "products", "suppliers",
                "orders", "purchase_orders", "bills")


def _mig_0004_workspace_id(conn):
    """多租户最小步：核心表加 workspace_id 并默认填充 1（存量数据归演示企业）。

    只加列+索引，不改唯一约束、不改查询：sku/platform_no/code 仍全局唯一，
    真隔离前必须先改复合唯一键并全量注入查询过滤（见 docs/MULTI_TENANT.md）。
    """
    for tbl in _CORE_TABLES:
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({tbl})")}
        if cols and "workspace_id" not in cols:
            conn.execute(f"ALTER TABLE {tbl} ADD COLUMN workspace_id INTEGER DEFAULT 1")
        if cols:
            conn.execute(f"UPDATE {tbl} SET workspace_id=1 WHERE workspace_id IS NULL")
            conn.execute(f"CREATE INDEX IF NOT EXISTS idx_{tbl}_ws ON {tbl}(workspace_id)")


MIGRATIONS = [
    ("0001", "rbac_users 增加 must_change_pw 列（首启强制改密）",
     "ALTER TABLE rbac_users ADD COLUMN must_change_pw INTEGER DEFAULT 0"),
    ("0002", "shops.config_json 存量明文密钥加密", _mig_0002_encrypt_shop_configs),
    ("0003", "workbench_product_content 多语言深化列", _mig_0003_content_i18n),
    ("0004", "核心表 workspace_id 多租户预留列", _mig_0004_workspace_id),
]


def run_migrations(stamp_only=False):
    """返回本次实际执行的迁移版本列表。"""
    with db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS schema_migrations("
                  "version TEXT PRIMARY KEY, name TEXT, applied_at REAL)")
        applied = {r["version"] for r in c.execute("SELECT version FROM schema_migrations")}
    ran = []
    for ver, name, script in MIGRATIONS:
        if ver in applied:
            continue
        with db() as c:  # 每条迁移独立事务，失败自动回滚并向上抛出
            if not stamp_only:
                if callable(script):
                    script(c)
                else:
                    c.executescript(script)
                ran.append(ver)
            c.execute("INSERT INTO schema_migrations(version,name,applied_at) VALUES(?,?,?)",
                      (ver, name, now()))
    return ran
