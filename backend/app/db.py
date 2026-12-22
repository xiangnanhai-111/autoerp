"""SQLite 数据访问层（生产可平滑迁移 PostgreSQL：SQL 保持 ANSI 风格，DDL 见 SCHEMA）"""
import os, sqlite3, json, time, threading
from contextlib import contextmanager

DB_PATH = os.environ.get("ERP_DB", os.path.join(os.path.dirname(__file__), "..", "erp.db"))
_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS shops(
  id INTEGER PRIMARY KEY, code TEXT UNIQUE, name TEXT, platform TEXT,
  adapter TEXT, enabled INTEGER DEFAULT 1, config_json TEXT DEFAULT '{}',
  workspace_id INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS warehouses(
  id INTEGER PRIMARY KEY, code TEXT UNIQUE, name TEXT, region TEXT, priority INTEGER DEFAULT 10,
  workspace_id INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS products(
  id INTEGER PRIMARY KEY, sku TEXT UNIQUE, name TEXT, category TEXT,
  cost REAL, price REAL, weight REAL DEFAULT 0.3, safety_stock INTEGER DEFAULT 20,
  workspace_id INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS stocks(
  product_id INTEGER, warehouse_id INTEGER, qty INTEGER DEFAULT 0, locked INTEGER DEFAULT 0,
  PRIMARY KEY(product_id, warehouse_id));
CREATE TABLE IF NOT EXISTS stock_logs(
  id INTEGER PRIMARY KEY, ts REAL, product_id INTEGER, warehouse_id INTEGER,
  delta INTEGER, type TEXT, ref TEXT);
CREATE TABLE IF NOT EXISTS suppliers(
  id INTEGER PRIMARY KEY, name TEXT, lead_time_min REAL DEFAULT 3,
  workspace_id INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS orders(
  id INTEGER PRIMARY KEY, shop_id INTEGER, platform_no TEXT UNIQUE, buyer TEXT,
  receiver TEXT, address TEXT, region TEXT, amount REAL, status TEXT DEFAULT 'NEW',
  exception_reason TEXT, warehouse_id INTEGER, waybill TEXT, auto INTEGER DEFAULT 1,
  created_at REAL, paid_at REAL, audited_at REAL, shipped_at REAL, delivered_at REAL,
  cancel_reason TEXT, cost REAL DEFAULT 0, fee REAL DEFAULT 0, profit REAL,
  workspace_id INTEGER DEFAULT 1);
CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);
CREATE TABLE IF NOT EXISTS order_items(
  id INTEGER PRIMARY KEY, order_id INTEGER, product_id INTEGER, qty INTEGER, price REAL);
CREATE TABLE IF NOT EXISTS purchase_orders(
  id INTEGER PRIMARY KEY, supplier_id INTEGER, status TEXT DEFAULT 'SUGGESTED',
  auto INTEGER DEFAULT 1, created_at REAL, expected_at REAL, received_at REAL, total_cost REAL DEFAULT 0,
  workspace_id INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS purchase_items(
  id INTEGER PRIMARY KEY, po_id INTEGER, product_id INTEGER, qty INTEGER, cost REAL);
CREATE TABLE IF NOT EXISTS bills(
  id INTEGER PRIMARY KEY, shop_id INTEGER, period TEXT, income REAL, commission REAL,
  ad_fee REAL, other_fee REAL, created_at REAL, status TEXT DEFAULT 'PULLED',
  workspace_id INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS bill_lines(
  id INTEGER PRIMARY KEY, bill_id INTEGER, platform_no TEXT, amount REAL, commission REAL, fee REAL);
CREATE TABLE IF NOT EXISTS recons(
  id INTEGER PRIMARY KEY, order_id INTEGER, bill_line_id INTEGER, expected REAL, actual REAL,
  diff REAL, status TEXT, category TEXT, created_at REAL);
CREATE TABLE IF NOT EXISTS rules(
  id INTEGER PRIMARY KEY, rtype TEXT, name TEXT, params_json TEXT, priority INTEGER DEFAULT 10, enabled INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS alerts(
  id INTEGER PRIMARY KEY, ts REAL, level TEXT, atype TEXT, title TEXT, detail TEXT, status TEXT DEFAULT 'OPEN');
CREATE TABLE IF NOT EXISTS price_suggestions(
  id INTEGER PRIMARY KEY, ts REAL, product_id INTEGER, current_price REAL, suggested REAL,
  competitor REAL, reason TEXT, status TEXT DEFAULT 'PENDING');
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS events(id INTEGER PRIMARY KEY, ts REAL, kind TEXT, message TEXT);
CREATE INDEX IF NOT EXISTS idx_orders_created ON orders(created_at);
CREATE INDEX IF NOT EXISTS idx_orders_shop ON orders(shop_id, status);
CREATE INDEX IF NOT EXISTS idx_oi_order ON order_items(order_id);
CREATE INDEX IF NOT EXISTS idx_oi_product ON order_items(product_id);
CREATE INDEX IF NOT EXISTS idx_slog_pw ON stock_logs(product_id, warehouse_id);
CREATE INDEX IF NOT EXISTS idx_slog_ts ON stock_logs(ts);
CREATE INDEX IF NOT EXISTS idx_recons_order ON recons(order_id);
CREATE INDEX IF NOT EXISTS idx_alerts_status ON alerts(status);
CREATE INDEX IF NOT EXISTS idx_bill_lines_bill ON bill_lines(bill_id);
"""


def _connect():
    """每次调用建独立连接。注意：journal_mode 不在这里设（见 _ensure_wal）。"""
    conn = sqlite3.connect(DB_PATH, timeout=15, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    # busy_timeout 必须先设：它决定后续语句等锁的上限。
    # 缺了它，并发下任何一次抢锁失败都会立刻抛错，且 SQLite 会把抢锁失败
    # 报成 "attempt to write a readonly database"，极易误判成文件权限问题。
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def _ensure_wal():
    """把库切成 WAL —— 只在初始化时做一次。

    journal_mode 是**数据库持久属性**，切过之后每个新连接自动就是 WAL，无需逐连接重设。
    早期实现每条连接都执行 PRAGMA journal_mode=WAL：调度器一次拉起十几个线程时，
    它们会同时抢模式切换锁；抢输的那条连接 pager 残留状态，之后同一连接上的写操作
    统一报 "attempt to write a readonly database" —— 这才是启动期只读报错的真正原因。
    """
    try:
        c = sqlite3.connect(DB_PATH, timeout=15)
        c.execute("PRAGMA busy_timeout=15000")
        c.execute("PRAGMA journal_mode=WAL")
        c.close()
    except sqlite3.OperationalError:
        pass  # 已有别的进程持有写锁：库多半已是 WAL，沿用当前模式即可


@contextmanager
def db():
    conn = _connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    """建核心表。返回本次是否全新建库（migrations 据此决定 stamp 还是执行）。"""
    _ensure_wal()  # 单线程时机切一次，之后所有连接自动继承 WAL
    with db() as c:
        fresh = not c.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='shops'").fetchone()
        c.executescript(SCHEMA)
    return fresh


def _retry(fn, attempts=4, base_delay=0.02):
    """对 SQLite 的瞬时只读/锁冲突做有限重试。

    背景：本项目每次读写都新建连接（不做连接池）。调度器一次拉起 25 个后台任务，
    连接频繁开闭；在 Windows + WAL 下偶发 SQLITE_READONLY（"attempt to write a
    readonly database"），实际并未落盘、事务已回滚，属可安全重放的瞬时故障。
    只对 READONLY / LOCKED 重试，其他错误立即抛出，避免掩盖真实问题。
    """
    last = None
    for i in range(attempts):
        try:
            return fn()
        except sqlite3.OperationalError as e:
            msg = str(e).lower()
            if "readonly" not in msg and "locked" not in msg and "busy" not in msg:
                raise
            last = e
            time.sleep(base_delay * (2 ** i))
    raise last


def q(sql, args=(), one=False):
    def _do():
        with db() as c:
            return [dict(r) for r in c.execute(sql, args).fetchall()]

    rows = _retry(_do)
    return (rows[0] if rows else None) if one else rows


def x(sql, args=()):
    """执行写操作，返回 lastrowid"""
    def _do():
        with _lock, db() as c:
            return c.execute(sql, args).lastrowid

    return _retry(_do)


def xr(sql, args=()):
    """执行写操作，返回影响行数（用于原子认领/条件状态迁移，防并发重复处理）"""
    def _do():
        with _lock, db() as c:
            return c.execute(sql, args).rowcount

    return _retry(_do)


def xmany(sql, seq):
    def _do():
        with _lock, db() as c:
            c.executemany(sql, seq)

    _retry(_do)


def now():
    return time.time()


def get_setting(key, default=None):
    r = q("SELECT value FROM settings WHERE key=?", (key,), one=True)
    return json.loads(r["value"]) if r else default


def set_setting(key, value):
    x("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
      (key, json.dumps(value)))


def current_workspace_id():
    """当前企业工作空间 id（多租户预留，见 docs/MULTI_TENANT.md）。

    单实例试点期恒为 1；真多租户时改为从会话/租户上下文读取，
    并在查询层统一注入 workspace_id 过滤，业务代码逐步迁移。
    """
    return 1


def log_event(kind, message):
    """写一条系统事件，并滚动裁剪到最近 500 条。

    合并到同一个连接里做：log_event 是调度任务里调用最频繁的写操作，
    拆成两次 x() 会让连接开闭次数翻倍，正是并发只读报错的高发点。
    """
    def _do():
        with _lock, db() as c:
            c.execute("INSERT INTO events(ts,kind,message) VALUES(?,?,?)", (now(), kind, message))
            c.execute("DELETE FROM events WHERE id NOT IN "
                      "(SELECT id FROM events ORDER BY id DESC LIMIT 500)")

    _retry(_do)
