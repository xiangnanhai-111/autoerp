"""SQLite 数据访问层（生产可平滑迁移 PostgreSQL：SQL 保持 ANSI 风格，DDL 见 SCHEMA）"""
import os, sqlite3, json, time, threading
from contextlib import contextmanager

DB_PATH = os.environ.get("ERP_DB", os.path.join(os.path.dirname(__file__), "..", "erp.db"))
_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS shops(
  id INTEGER PRIMARY KEY, code TEXT UNIQUE, name TEXT, platform TEXT,
  adapter TEXT, enabled INTEGER DEFAULT 1, config_json TEXT DEFAULT '{}');
CREATE TABLE IF NOT EXISTS warehouses(
  id INTEGER PRIMARY KEY, code TEXT UNIQUE, name TEXT, region TEXT, priority INTEGER DEFAULT 10);
CREATE TABLE IF NOT EXISTS products(
  id INTEGER PRIMARY KEY, sku TEXT UNIQUE, name TEXT, category TEXT,
  cost REAL, price REAL, weight REAL DEFAULT 0.3, safety_stock INTEGER DEFAULT 20);
CREATE TABLE IF NOT EXISTS stocks(
  product_id INTEGER, warehouse_id INTEGER, qty INTEGER DEFAULT 0, locked INTEGER DEFAULT 0,
  PRIMARY KEY(product_id, warehouse_id));
CREATE TABLE IF NOT EXISTS stock_logs(
  id INTEGER PRIMARY KEY, ts REAL, product_id INTEGER, warehouse_id INTEGER,
  delta INTEGER, type TEXT, ref TEXT);
CREATE TABLE IF NOT EXISTS suppliers(
  id INTEGER PRIMARY KEY, name TEXT, lead_time_min REAL DEFAULT 3);
CREATE TABLE IF NOT EXISTS orders(
  id INTEGER PRIMARY KEY, shop_id INTEGER, platform_no TEXT UNIQUE, buyer TEXT,
  receiver TEXT, address TEXT, region TEXT, amount REAL, status TEXT DEFAULT 'NEW',
  exception_reason TEXT, warehouse_id INTEGER, waybill TEXT, auto INTEGER DEFAULT 1,
  created_at REAL, paid_at REAL, audited_at REAL, shipped_at REAL, delivered_at REAL,
  cancel_reason TEXT, cost REAL DEFAULT 0, fee REAL DEFAULT 0, profit REAL);
CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status);
CREATE TABLE IF NOT EXISTS order_items(
  id INTEGER PRIMARY KEY, order_id INTEGER, product_id INTEGER, qty INTEGER, price REAL);
CREATE TABLE IF NOT EXISTS purchase_orders(
  id INTEGER PRIMARY KEY, supplier_id INTEGER, status TEXT DEFAULT 'SUGGESTED',
  auto INTEGER DEFAULT 1, created_at REAL, expected_at REAL, received_at REAL, total_cost REAL DEFAULT 0);
CREATE TABLE IF NOT EXISTS purchase_items(
  id INTEGER PRIMARY KEY, po_id INTEGER, product_id INTEGER, qty INTEGER, cost REAL);
CREATE TABLE IF NOT EXISTS bills(
  id INTEGER PRIMARY KEY, shop_id INTEGER, period TEXT, income REAL, commission REAL,
  ad_fee REAL, other_fee REAL, created_at REAL, status TEXT DEFAULT 'PULLED');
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
    conn = sqlite3.connect(DB_PATH, timeout=15, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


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
    with db() as c:
        fresh = not c.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='shops'").fetchone()
        c.executescript(SCHEMA)
    return fresh


def q(sql, args=(), one=False):
    with db() as c:
        rows = [dict(r) for r in c.execute(sql, args).fetchall()]
    return (rows[0] if rows else None) if one else rows


def x(sql, args=()):
    """执行写操作，返回 lastrowid"""
    with _lock, db() as c:
        cur = c.execute(sql, args)
        return cur.lastrowid


def xr(sql, args=()):
    """执行写操作，返回影响行数（用于原子认领/条件状态迁移，防并发重复处理）"""
    with _lock, db() as c:
        cur = c.execute(sql, args)
        return cur.rowcount


def xmany(sql, seq):
    with _lock, db() as c:
        c.executemany(sql, seq)


def now():
    return time.time()


def get_setting(key, default=None):
    r = q("SELECT value FROM settings WHERE key=?", (key,), one=True)
    return json.loads(r["value"]) if r else default


def set_setting(key, value):
    x("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
      (key, json.dumps(value)))


def log_event(kind, message):
    x("INSERT INTO events(ts,kind,message) VALUES(?,?,?)", (now(), kind, message))
    # 只保留最近 500 条
    x("DELETE FROM events WHERE id NOT IN (SELECT id FROM events ORDER BY id DESC LIMIT 500)")
