"""并发一致性回归测试：多线程流水线下库存锁定必须守恒（防止孤儿锁/双重锁定回归）。"""
import os, threading, random, unittest

os.environ["ERP_DB"] = "/tmp/erp_test_conc.db"
os.environ["ERP_NO_SCHED"] = "1"
if os.path.exists("/tmp/erp_test_conc.db"):
    os.remove("/tmp/erp_test_conc.db")

from app import create_app  # noqa: E402
from app.db import q, x  # noqa: E402
from app.services import orders as osvc, inventory as inv  # noqa: E402


class TestConcurrency(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(start_scheduler=False)

    def test_lock_conservation_under_concurrency(self):
        for _ in range(4):
            osvc.pull_orders()

        def pipeline():
            for _ in range(25):
                osvc.run_pipeline()

        def adjust():
            prods = q("SELECT id FROM products LIMIT 8")
            for _ in range(50):
                inv.adjust(random.choice(prods)["id"], random.choice([1, 2]),
                           random.choice([-1, 1, 3]), "并发回归")

        ths = [threading.Thread(target=f) for f in [pipeline, pipeline, pipeline, adjust, osvc.pull_orders]]
        [t.start() for t in ths]
        [t.join() for t in ths]
        # 推进时间走完发货/签收
        x("UPDATE orders SET audited_at = audited_at - 999 WHERE status='ROUTED'")
        osvc.ship_routed()
        x("UPDATE orders SET shipped_at = shipped_at - 999 WHERE status='SHIPPED'")
        osvc.track_shipped()

        self.assertEqual(q("SELECT COUNT(*) n FROM stocks WHERE locked<0", one=True)["n"], 0, "出现负锁定")
        locked = q("SELECT COALESCE(SUM(locked),0) v FROM stocks", one=True)["v"]
        routed = q("""SELECT COALESCE(SUM(oi.qty),0) v FROM order_items oi
                      JOIN orders o ON o.id=oi.order_id WHERE o.status IN ('ROUTED','PACKING')""",
                   one=True)["v"]
        self.assertEqual(locked, routed, f"锁定量不守恒: stocks.locked={locked} 待出库={routed}")

    def test_no_status_regression(self):
        """已推进订单不允许被旧快照回退：每笔订单的 LOCK 总量必须精确等于其明细总量
        （同一商品多行明细合法，双重路由才是缺陷——那会让 LOCK 总量超出明细总量）。"""
        bad = q("""SELECT o.id,
                   (SELECT COALESCE(-SUM(l.delta),0) FROM stock_logs l
                    WHERE l.ref='ORD-'||o.id AND l.type='LOCK') locked_total,
                   (SELECT COALESCE(SUM(oi.qty),0) FROM order_items oi WHERE oi.order_id=o.id) item_total
                   FROM orders o
                   WHERE o.status IN ('ROUTED','PACKING','SHIPPED','DELIVERED')
                   AND locked_total > 0 AND locked_total <> item_total""")
        # locked_total>0：模块种子直接构造的历史单未走流水线（无锁定流水），不在断言范围
        self.assertEqual(len(bad), 0, f"锁定量与明细不符（疑似双重路由）: {bad[:3]}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
