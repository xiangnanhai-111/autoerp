"""利润真相引擎测试：8 项成本归集、三层输出、下钻解释、反推定价、独立模式。

关键账目全部手算核对（结算日汇率 RUB/CNY=0.08 固定注入，不依赖 fx 演示行情波动）。

运行：cd backend && python -m unittest tests.test_profit -v
"""
import os
import time
import unittest

os.environ["ERP_DB"] = "/tmp/erp_test_profit.db"
os.environ["ERP_NO_SCHED"] = "1"
os.environ.setdefault("ERP_ADMIN_PASS", "admin123")
if os.path.exists("/tmp/erp_test_profit.db"):
    os.remove("/tmp/erp_test_profit.db")

from app import create_app  # noqa: E402
from app.db import q, x, now  # noqa: E402

from datetime import date, timedelta
DAY = (date.today() - timedelta(days=7)).isoformat()


class TestProfit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(start_scheduler=False)
        cls.c = cls.app.test_client()
        r = cls.c.post("/api/login", json={"username": "admin", "password": "admin123"})
        assert r.status_code == 200
        # 固定 2026-07-20 时点汇率：插到当日 23:58（本地），保证它是「结算日 ≤23:59 的最近一笔」，
        # 压过 fx 演示 seed 可能生成的历史行情
        ts = time.mktime(time.strptime(DAY, "%Y-%m-%d")) + 86280
        x("INSERT INTO fx_rates(pair,rate,source,ts) VALUES('RUB/CNY',0.08,'test',?)", (ts,))
        # 测试专用 SKU（避开演示数据）
        x("INSERT INTO products(sku,name,category,cost,price) VALUES('SKU-X','测试品','测试',12,50)")

    def imp(self, kind, csv_text):
        return self.c.post(f"/api/profit/import/{kind}", json={"csv": csv_text}).get_json()

    # ---------- 导入 + 手算核对 ----------
    def test_01_cost_rollup_hand_checked(self):
        d = self.imp("purchases", "sku,qty,unit_cost\nSKU-X,60,9\nSKU-X,40,11.5\n")
        self.assertEqual(d["ok_n"], 2)  # 加权均价 = (60×9+40×11.5)/100 = 10.0
        d = self.imp("freight", "batch_no,sku,qty,batch_fee,weight_g\nB1,SKU-X,100,300,200\n")
        self.assertEqual(d["ok_n"], 1)  # 头程 300/100 件 = 3.0/件
        d = self.imp("bills",
                     "platform_no,sku,qty,gross,currency,commission,fee,settled_day\n"
                     f"OZ-X1,SKU-X,2,1100,RUB,137.5,16.5,{DAY}\n")
        self.assertEqual(d["ok_n"], 1)
        b = q("SELECT * FROM profit_bills WHERE platform_no='OZ-X1'", one=True)
        items = {i["cost_type"]: i for i in
                 q("SELECT * FROM profit_items WHERE bill_id=?", (b["id"],))}
        # 手算：收入 1100×0.08=88；佣金 137.5×0.08=11；杂费 16.5×0.08=1.32；
        #       采购 2×10=20；头程 2×3=6 → 净利 = 88-11-1.32-20-6 = 49.68
        self.assertAlmostEqual(items["revenue"]["amount_cny"], 88.0, places=2)
        self.assertAlmostEqual(items["commission"]["amount_cny"], 11.0, places=2)
        self.assertAlmostEqual(items["payment"]["amount_cny"], 1.32, places=2)
        self.assertAlmostEqual(items["purchase"]["amount_cny"], 20.0, places=2)
        self.assertAlmostEqual(items["freight"]["amount_cny"], 6.0, places=2)
        d = self.c.get(f"/api/profit/explain/{b['id']}").get_json()
        self.assertAlmostEqual(d["profit"], 49.68, places=2)
        self.assertAlmostEqual(d["unit_profit"], 24.84, places=2)
        # 每项都有计算依据（可解释性硬要求）
        for i in d["items"]:
            self.assertTrue(i["basis"], f"{i['cost_type']} 缺少计算依据")
        self.assertIn("0.08", items["revenue"]["basis"])
        self.assertIn("加权均价 10.0", items["purchase"]["basis"])

    def test_02_bills_idempotent(self):
        d = self.imp("bills", f"platform_no,sku,qty,gross\nOZ-X1,SKU-X,2,1100\n")
        self.assertIn("幂等", d["results"][0]["msg"])
        self.assertEqual(q("SELECT COUNT(*) n FROM profit_bills WHERE platform_no='OZ-X1'",
                           one=True)["n"], 1)

    def test_03_ad_allocation(self):
        # 当日两行账单：广告 80 按回款占比分摊（88 vs 44 → 53.33 / 26.67）
        self.imp("bills", "platform_no,sku,qty,gross,currency,settled_day\n"
                          f"OZ-X2,SKU-X,1,550,RUB,{DAY}\n")
        self.imp("ad", f"day,amount_cny\n{DAY},80\n")
        b1 = q("SELECT * FROM profit_bills WHERE platform_no='OZ-X1'", one=True)
        b2 = q("SELECT * FROM profit_bills WHERE platform_no='OZ-X2'", one=True)
        a1 = q("SELECT amount_cny FROM profit_items WHERE bill_id=? AND cost_type='ad'",
               (b1["id"],), one=True)["amount_cny"]
        a2 = q("SELECT amount_cny FROM profit_items WHERE bill_id=? AND cost_type='ad'",
               (b2["id"],), one=True)["amount_cny"]
        self.assertAlmostEqual(a1 + a2, 80.0, places=1)
        self.assertAlmostEqual(a1 / a2, 2.0, places=1)  # 88:44 = 2:1

    def test_04_freight_volumetric(self):
        """抛比：40×30×20cm=24000cm³ → 体积重 3000g > 实重 500g，按体积重分摊。"""
        self.imp("freight", "batch_no,sku,qty,batch_fee,weight_g,l,w,h\n"
                            "B2,SKU-X,10,100,500,40,30,20\n"
                            "B2,SKU-T001,10,100,500,10,10,10\n")
        rows = {r["sku"]: r for r in q("SELECT * FROM profit_freight WHERE batch_no='B2'")}
        self.assertEqual(rows["SKU-X"]["chargeable_g"], 30000)      # 3000g/件 × 10
        self.assertEqual(rows["SKU-T001"]["chargeable_g"], 5000)    # 实重 500g/件 × 10
        self.assertAlmostEqual(rows["SKU-X"]["line_fee"], 100 * 30000 / 35000, places=2)

    def test_05_returns_and_storage(self):
        self.imp("returns", f"sku,refund,currency,return_freight,damage_loss,day\n"
                            f"SKU-X,550,RUB,12,8,{DAY}\n")
        self.imp("storage", f"day_from,day_to,amount_cny\n{DAY},{DAY},30\n")
        b = q("SELECT * FROM profit_bills WHERE platform_no='OZ-X1'", one=True)
        items = {i["cost_type"]: i["amount_cny"] for i in
                 q("SELECT * FROM profit_items WHERE bill_id=?", (b["id"],))}
        # 退货池 = 550×0.08+12+8 = 64 ÷ 已售 3 件 → 21.33/件 × 2 件
        self.assertAlmostEqual(items["return_loss"], round(64 / 3, 4) * 2, places=1)
        # 仓储 30 × 2/3 件占比
        self.assertAlmostEqual(items["storage"], 20.0, places=1)

    # ---------- 三层输出 ----------
    def test_10_three_levels(self):
        r = self.c.get("/api/profit/overview?days=90").get_json()
        self.assertTrue(r["ok"])
        self.assertIn("margin_pct", r["total"])
        self.assertTrue(any(s["sku"] == "SKU-X" for s in r["skus"]))
        r = self.c.get("/api/profit/sku/SKU-X?days=90").get_json()
        self.assertTrue(r["trend"], "必须有日趋势")
        self.assertIn("commission", r["composition"])
        self.assertEqual(len(r["bills"]), 2)

    def test_11_demo_hero_is_loser(self):
        """演示数据必须直接给出病毒时刻：爆款 SKU-B301 在亏钱。"""
        r = self.c.get("/api/profit/overview?days=30").get_json()
        self.assertIsNotNone(r["hero"], "演示数据必须包含亏损 SKU")
        self.assertIn("每单亏", r["hero"]["headline"])
        b301 = next(s for s in r["skus"] if s["sku"] == "SKU-B301")
        self.assertLess(b301["profit"], 0, "演示爆款 SKU-B301 必须整体亏损")
        # 亏损结论必须可下钻解释
        b = q("SELECT id FROM profit_bills WHERE sku='SKU-B301' LIMIT 1", one=True)
        d = self.c.get(f"/api/profit/explain/{b['id']}").get_json()
        self.assertLess(d["unit_profit"], 0)
        self.assertTrue(all(i["basis"] for i in d["items"] if i["cost_type"] != "return_loss"))

    # ---------- 反推定价 ----------
    def test_20_reverse_pricing(self):
        x("""INSERT OR REPLACE INTO fx_market_fees(platform,market,name,currency,commission_pct,
             payment_pct,fulfill_fixed,fulfill_per_kg,updated_at)
             VALUES('Test','TESTM','测试市场','RUB',10,2,0,0,?)""", (now(),))
        # 反推用「最新」汇率：再插一笔最新的 0.08，压过 fx 演示行情
        x("INSERT INTO fx_rates(pair,rate,source,ts) VALUES('RUB/CNY',0.08,'test',?)", (now() + 60,))
        d = self.c.post("/api/profit/reverse",
                        json={"sku": "SKU-X", "target_margin_pct": 20}).get_json()
        self.assertTrue(d["ok"])
        m = next(r for r in d["markets"] if r["market"] == "TESTM")
        self.assertTrue(m["ok"])
        # price = unit_cost / (1-0.10-0.02-0.20)；换 RUB 按最新汇率 0.08
        expect_cny = d["unit_cost"] / 0.68
        self.assertAlmostEqual(m["price_cny"], round(expect_cny, 2), places=1)
        self.assertAlmostEqual(m["price_foreign"], round(expect_cny / 0.08, 2), places=0)
        self.assertIn("单件成本", m["basis"])
        # 非法目标利润率
        self.assertEqual(self.c.post("/api/profit/reverse",
                                     json={"sku": "SKU-X", "target_margin_pct": 95}).status_code, 400)

    # ---------- ERP 同步 + 独立性 ----------
    def test_30_sync_erp_idempotent(self):
        p = q("SELECT id, price FROM products WHERE sku='SKU-X'", one=True)
        oid = x("""INSERT INTO orders(shop_id,platform_no,buyer,amount,status,created_at,
                   delivered_at,cost,fee,profit) VALUES(1,'ERP-SYNC-1','买家',100,'DELIVERED',?,?,24,10,66)""",
                (now(), now()))
        x("INSERT INTO order_items(order_id,product_id,qty,price) VALUES(?,?,2,50)", (oid, p["id"]))
        d = self.c.post("/api/profit/sync_erp", json={}).get_json()
        self.assertEqual(d["synced"], 1)
        d = self.c.post("/api/profit/sync_erp", json={}).get_json()
        self.assertEqual(d["synced"], 0, "重复同步必须幂等")
        b = q("SELECT * FROM profit_bills WHERE platform_no='ERP-SYNC-1'", one=True)
        self.assertEqual(b["src"], "erp")
        self.assertAlmostEqual(b["gross"], 100.0, places=2)

    def test_31_import_validation(self):
        d = self.imp("bills", "foo,bar\n1,2\n")
        self.assertFalse(d.get("ok_n", 0))
        self.assertIn("表头缺少必填列", d["msg"])
        self.assertEqual(self.c.post("/api/profit/import/hack", json={"csv": "a"}).status_code, 400)
        d = self.imp("purchases", "sku,qty,unit_cost\nSKU-X,abc,9\n")
        self.assertEqual(d["ok_n"], 0)
        self.assertIn("数字列格式错误", d["results"][0]["msg"])

    def test_32_config(self):
        d = self.c.post("/api/profit/config", json={"config": {"payment_pct": 1.0}}).get_json()
        self.assertEqual(d["config"]["payment_pct"], 1.0)
        b = q("SELECT * FROM profit_bills WHERE platform_no='OZ-X1'", one=True)
        pay = q("SELECT amount_cny, basis FROM profit_items WHERE bill_id=? AND cost_type='payment'",
                (b["id"],), one=True)
        # 1.32 账单杂费 + 88×1% 提现费 = 2.20
        self.assertAlmostEqual(pay["amount_cny"], 2.20, places=2)
        self.assertIn("提现费", pay["basis"])
        self.c.post("/api/profit/config", json={"config": {"payment_pct": 0}})

    def test_40_viewer_read_only(self):
        v = self.app.test_client()
        v.post("/api/login", json={"username": "view1", "password": "view123456"})
        self.assertEqual(v.get("/api/profit/overview").status_code, 200)
        self.assertEqual(v.post("/api/profit/rebuild", json={}).status_code, 403)


if __name__ == "__main__":
    unittest.main()
