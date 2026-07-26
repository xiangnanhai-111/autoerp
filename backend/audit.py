"""运行时安全与健壮性审计：越权扫描 / 模糊输入 / 并发一致性。"""
import os, json, threading, random, sys

os.environ["ERP_DB"] = "/tmp/erp_audit.db"
os.environ["ERP_NO_SCHED"] = "1"
if os.path.exists("/tmp/erp_audit.db"):
    os.remove("/tmp/erp_audit.db")

from app import create_app
from app.db import q, x, now
from app.services import orders as osvc, inventory as inv

app = create_app(start_scheduler=False)
issues = []

# ---------- 1. 越权扫描：所有 /api/* 路由未登录必须 401 ----------
anon = app.test_client()
open_routes, checked = [], 0
for rule in app.url_map.iter_rules():
    path = str(rule)
    if not path.startswith("/api/") or path in ("/api/login", "/api/rbac/login"):
        continue  # 登录端点本身必须匿名可达
    url = path
    for arg in rule.arguments:
        url = url.replace(f"<int:{arg}>", "1").replace(f"<{arg}>", "x")
    for m in (rule.methods & {"GET", "POST", "PUT", "DELETE"}):
        r = anon.open(url, method=m, json={} if m != "GET" else None)
        checked += 1
        if r.status_code != 401:
            open_routes.append(f"{m} {url} -> {r.status_code}")
if open_routes:
    issues.append(("HIGH", f"未鉴权即可访问的路由 {len(open_routes)} 个", open_routes[:10]))
print(f"[鉴权] 扫描 {checked} 个方法端点，未授权可访问: {len(open_routes)}")

# ---------- 2. 模糊输入：写接口打畸形载荷，不允许出现 500 ----------
c = app.test_client()
c.post("/api/login", json={"username": "admin", "password": "admin123"})
payloads = [
    None, {}, {"a": 1}, {"delta": "abc"}, {"delta": -99999999999},
    {"product_id": 999999, "warehouse_id": -1, "delta": 2**60},
    {"params_json": "{bad json"}, {"action": "??", "note": "x" * 10000},
    {"username": "'; DROP TABLE orders;--", "password": "<script>alert(1)</script>"},
]
fuzz_500 = []
targets = []
for rule in app.url_map.iter_rules():
    p = str(rule)
    if p.startswith("/api/") and "POST" in rule.methods:
        url = p
        for arg in rule.arguments:
            url = url.replace(f"<int:{arg}>", "999999").replace(f"<{arg}>", "zzz")
        targets.append(url)
for url in targets:
    for pl in payloads:
        try:
            r = c.post(url, json=pl) if pl is not None else c.post(url, data="not-json",
                                                                   content_type="application/json")
            if r.status_code >= 500:
                fuzz_500.append(f"{url} <- {str(pl)[:60]} -> {r.status_code}")
        except Exception as e:
            fuzz_500.append(f"{url} <- {str(pl)[:60]} -> EXC {type(e).__name__}")
seen = sorted(set(f.split(" <-")[0] for f in fuzz_500))
if fuzz_500:
    issues.append(("MED", f"模糊输入触发 500/异常：{len(fuzz_500)} 次（{len(seen)} 个端点）", seen[:15]))
print(f"[模糊] {len(targets)} 个POST端点 × {len(payloads)} 载荷，500/异常: {len(fuzz_500)} 次，端点数 {len(seen)}")

# ---------- 3. 并发一致性：并发抓单+流水线+人工调整，验证库存守恒 ----------
for _ in range(4):
    osvc.pull_orders()
def worker_pipeline():
    for _ in range(30):
        try:
            osvc.run_pipeline()
        except Exception as e:
            issues.append(("HIGH", f"流水线并发异常 {type(e).__name__}: {e}", []))
def worker_adjust():
    prods = q("SELECT id FROM products LIMIT 8")
    for _ in range(60):
        p = random.choice(prods)
        try:
            inv.adjust(p["id"], random.choice([1, 2]), random.choice([-2, -1, 1, 2, 5]), "并发测试")
        except Exception as e:
            issues.append(("HIGH", f"库存并发异常 {type(e).__name__}", []))
def worker_pull():
    for _ in range(15):
        try:
            osvc.pull_orders()
        except Exception as e:
            issues.append(("HIGH", f"抓单并发异常 {type(e).__name__}", []))

ths = [threading.Thread(target=f) for f in
       [worker_pipeline, worker_pipeline, worker_adjust, worker_adjust, worker_pull]]
[t.start() for t in ths]
[t.join() for t in ths]

# 强制推进时间完成发货/签收
x("UPDATE orders SET audited_at = audited_at - 999 WHERE status='ROUTED'")
osvc.ship_routed()
x("UPDATE orders SET shipped_at = shipped_at - 999 WHERE status='SHIPPED'")
osvc.track_shipped()

neg_lock = q("SELECT COUNT(*) n FROM stocks WHERE locked < 0", one=True)["n"]
if neg_lock:
    issues.append(("HIGH", f"负锁定库存 {neg_lock} 行", []))
# 锁定守恒：stocks.locked 总量 == 仍处 ROUTED 状态订单的未出库锁定量
locked_total = q("SELECT COALESCE(SUM(locked),0) v FROM stocks", one=True)["v"]
routed_qty = q("""SELECT COALESCE(SUM(oi.qty),0) v FROM order_items oi
                  JOIN orders o ON o.id=oi.order_id WHERE o.status='ROUTED'""", one=True)["v"]
if locked_total != routed_qty:
    issues.append(("HIGH", f"锁定量不守恒：stocks.locked={locked_total} vs ROUTED待出库={routed_qty}", []))
# 流水对账：每个(商品,仓)的 IN/OUT/ADJ 流水合计 == 当前qty - 初始qty
drift = q("""SELECT s.product_id, s.warehouse_id, s.qty,
             COALESCE((SELECT SUM(delta) FROM stock_logs l
                       WHERE l.product_id=s.product_id AND l.warehouse_id=s.warehouse_id
                       AND l.type IN ('IN','OUT','ADJ')),0) moved
             FROM stocks s""")
init = {}  # 种子初始量：核心8 SKU 主仓400/分仓200；模块种子商品以首次日志前的 qty 无法直接还原，跳过非核心
core = {r["id"] for r in q("SELECT id FROM products WHERE sku LIKE 'SKU-%'")}
bad_drift = []
for r in drift:
    if r["product_id"] not in core:
        continue
    base = 400 if r["warehouse_id"] == 1 else 200
    if base + r["moved"] != r["qty"]:
        bad_drift.append((r["product_id"], r["warehouse_id"], base, r["moved"], r["qty"]))
if bad_drift:
    issues.append(("HIGH", f"库存流水与实际不平 {len(bad_drift)} 行", bad_drift[:5]))
print(f"[并发] 订单 {q('SELECT COUNT(*) n FROM orders', one=True)['n']} 笔并发处理完成；"
      f"负锁定 {neg_lock}；锁定守恒 {'OK' if locked_total == routed_qty else 'FAIL'}；"
      f"流水对账 {'OK' if not bad_drift else 'FAIL'}")

# ---------- 汇总 ----------
print("\n========== 审计结果 ==========")
if not issues:
    print("未发现问题")
for lv, title, detail in issues:
    print(f"[{lv}] {title}")
    for d in detail:
        print(f"   - {d}")
sys.exit(1 if any(lv == "HIGH" for lv, _, _ in issues) else 0)
