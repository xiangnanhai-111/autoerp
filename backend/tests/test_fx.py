# -*- coding: utf-8 -*-
"""跨境金融引擎模块测试：汇率折算精度 / 抛比计费取大 / 利润瀑布数学 / 多平台对比 /
市场费用 CRUD / 备货计划数量公式 / 订单 CNY 折算 JOB 幂等。
运行：cd backend && python -m unittest tests.test_fx -v
"""
import os, glob, math, unittest

os.environ["ERP_DB"] = "/tmp/erp_test_fx.db"
os.environ["ERP_NO_SCHED"] = "1"
os.environ.setdefault("ERP_ADMIN_PASS", "admin123")  # 测试用初始管理密码（走正式环境变量通道）
for _f in glob.glob("/tmp/erp_test_fx.db*"):  # 连同 -wal/-shm 一并清理，防止上次中断残留
    os.remove(_f)

from app import create_app  # noqa: E402
from app.db import q, x, now  # noqa: E402
from app.modules import fx as fxm  # noqa: E402


class TestFx(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(start_scheduler=False)
        cls.c = cls.app.test_client()
        cls.c.post("/api/login", json={"username": "admin", "password": "admin123"})

    # ---------------------------------------------------------------- 基础

    def test_01_module_and_api_surface(self):
        """模块注册进导航，所有查询接口可用。"""
        mods = self.c.get("/api/modules").json["rows"]
        fx = [m for m in mods if m["key"] == "fx"]
        self.assertTrue(fx, "fx 模块必须出现在 /api/modules")
        self.assertEqual(fx[0]["label"], "跨境金融")
        self.assertEqual(fx[0]["order"], 24)
        self.assertTrue(fx[0]["js"], "前端 fx.js 必须存在")
        for path in ["/fx/rates", "/fx/rates/history?pair=USD/CNY", "/fx/fees", "/fx/freight",
                     "/fx/calc/history", "/fx/orders", "/fx/overseas", "/fx/plans",
                     "/fx/stats", "/fx/config"]:
            self.assertEqual(self.c.get("/api" + path).status_code, 200, path)

    def test_02_rates_seeded_and_history(self):
        """内置 2026 基准汇率就绪：三个货币对各 31 笔历史（30 天随机游走 + 当前基准值）。"""
        for pair, base in fxm.BASE_RATES.items():
            n = q("SELECT COUNT(*) n FROM fx_rates WHERE pair=?", (pair,), one=True)["n"]
            self.assertGreaterEqual(n, 31, pair)
            latest = q("SELECT rate FROM fx_rates WHERE pair=? ORDER BY ts DESC LIMIT 1",
                       (pair,), one=True)["rate"]
            self.assertAlmostEqual(latest, base, places=6, msg=f"{pair} 最新一笔应等于基准初值")
        r = self.c.get("/api/fx/rates").json
        self.assertEqual(len(r["rows"]), 3)
        self.assertEqual(sorted(r["currencies"]), ["EUR", "RUB", "USD"])
        h = self.c.get("/api/fx/rates/history?pair=RUB/CNY&n=40").json
        self.assertEqual(h["pair"], "RUB/CNY")
        self.assertGreaterEqual(len(h["rows"]), 31)
        ts_list = [row["ts"] for row in h["rows"]]
        self.assertEqual(ts_list, sorted(ts_list), "历史必须按时间升序（供曲线绘制）")
        self.assertEqual(self.c.get("/api/fx/rates/history?pair=JPY/CNY").status_code, 400)

    def test_03_manual_rate_and_convert_round2(self):
        """手动改汇率 + 折算精度（round2 到分）。"""
        self.assertEqual(self.c.post("/api/fx/rates/set",
                                     json={"pair": "JPY/CNY", "rate": 0.05}).status_code, 400)
        self.assertEqual(self.c.post("/api/fx/rates/set",
                                     json={"pair": "USD/CNY", "rate": -1}).status_code, 400)
        self.assertEqual(self.c.post("/api/fx/rates/set",
                                     json={"pair": "USD/CNY", "rate": "abc"}).status_code, 400)
        r = self.c.post("/api/fx/rates/set", json={"pair": "USD/CNY", "rate": 7.13})
        self.assertTrue(r.json["ok"])
        cv = self.c.get("/api/fx/convert?amount=10.555&currency=USD").json
        self.assertEqual(cv["rate"], 7.13)
        self.assertEqual(cv["cny"], round(10.555 * 7.13, 2))  # 75.26，精确到分
        self.assertEqual(cv["cny"], 75.26)
        # CNY 恒等，未知货币拒绝
        self.assertEqual(self.c.get("/api/fx/convert?amount=9.99&currency=CNY").json["cny"], 9.99)
        self.assertEqual(self.c.get("/api/fx/convert?amount=1&currency=KRW").status_code, 400)

    def test_04_rate_at_order_time(self):
        """时点汇率：get_rate(at_ts) 取 <=at_ts 的最近一笔（订单折算的口径基础）。"""
        t = now()
        x("INSERT INTO fx_rates(pair,rate,source,ts) VALUES('USD/CNY',6.5,'测试',?)", (t - 90 * 86400,))
        x("INSERT INTO fx_rates(pair,rate,source,ts) VALUES('USD/CNY',6.8,'测试',?)", (t - 80 * 86400,))
        self.assertEqual(fxm.get_rate("USD", t - 85 * 86400), 6.5)
        self.assertEqual(fxm.get_rate("USD", t - 79 * 86400), 6.8)
        cny, rate = fxm.to_cny(33.33, "USD", t - 85 * 86400)
        self.assertEqual((cny, rate), (round(33.33 * 6.5, 2), 6.5))
        self.assertEqual(fxm.get_rate("CNY"), 1.0)

    # ---------------------------------------------------------------- 头程计费

    TPL = {"first_weight_g": 100, "first_price": 22.0, "cont_unit_g": 100,
           "cont_price": 8.5, "vol_ratio": 8000}

    def test_05_freight_volumetric_max(self):
        """抛比取大：计费重 = max(实重, 长×宽×高×1000/抛比)。"""
        # 实重 500g，小箱 20×15×10=3000cm³ → 体积重 375g → 按实重 500g 计
        fee, chargeable, vol = fxm.calc_freight(500, (20, 15, 10), self.TPL)
        self.assertEqual((chargeable, vol), (500, 375))
        self.assertEqual(fee, round(22.0 + math.ceil(400 / 100) * 8.5, 2))  # 56.0
        self.assertEqual(fee, 56.0)
        # 同实重换大箱 40×25×20=20000cm³ → 体积重 2500g > 实重 → 按体积重计（抛货）
        fee2, chargeable2, vol2 = fxm.calc_freight(500, (40, 25, 20), self.TPL)
        self.assertEqual((chargeable2, vol2), (2500, 2500))
        self.assertEqual(fee2, round(22.0 + math.ceil(2400 / 100) * 8.5, 2))  # 226.0
        self.assertEqual(fee2, 226.0)
        self.assertGreater(fee2, fee, "抛货必须比实重计费贵")

    def test_06_freight_boundaries(self):
        """首重边界与续重向上取整。"""
        self.assertEqual(fxm.calc_freight(100, None, self.TPL)[0], 22.0)   # 恰好首重
        self.assertEqual(fxm.calc_freight(50, None, self.TPL)[0], 22.0)    # 不足首重按首重
        self.assertEqual(fxm.calc_freight(101, None, self.TPL)[0], 30.5)   # 超 1g 进 1 个续重单位
        self.assertEqual(fxm.calc_freight(300, None, self.TPL)[0], 39.0)   # 22 + 2×8.5
        # quote 接口口径一致
        tpl_row = q("SELECT * FROM fx_freight_templates WHERE name='云途全球专线标准'", one=True)
        r = self.c.post("/api/fx/freight/quote",
                        json={"template_id": tpl_row["id"], "weight_g": 101}).json
        self.assertEqual(r["fee"], 30.5)
        self.assertEqual(self.c.post("/api/fx/freight/quote",
                                     json={"template_id": tpl_row["id"], "weight_g": 0}).status_code, 400)

    # ---------------------------------------------------------------- 市场费用 CRUD

    def test_07_market_fees_crud(self):
        """费用配置：预置参考值 + 增/改/删/校验/幂等删除。"""
        rows = self.c.get("/api/fx/fees").json["rows"]
        markets = {r["market"] for r in rows}
        self.assertTrue({"ozon-ru", "amazon-us", "tt-us", "tt-sea"} <= markets, "预置站点必须齐")
        self.assertTrue(all(r["note"] == "参考值，客户可改" for r in rows))
        r = self.c.post("/api/fx/fees", json={
            "platform": "ozon", "market": "crud-mkt", "name": "CRUD 测试站", "currency": "RUB",
            "commission_pct": 12, "payment_pct": 1.5, "fulfill_fixed": 50, "fulfill_per_kg": 10})
        self.assertTrue(r.json["ok"])
        fid = r.json["id"]
        # 重复站点 / 非法费率
        self.assertEqual(self.c.post("/api/fx/fees", json={
            "platform": "ozon", "market": "crud-mkt", "currency": "RUB"}).status_code, 400)
        self.assertEqual(self.c.post(f"/api/fx/fees/{fid}",
                                     json={"commission_pct": 200}).status_code, 400)
        self.assertEqual(self.c.post(f"/api/fx/fees/{fid}",
                                     json={"currency": "KRW"}).status_code, 400)
        # 更新生效
        self.assertTrue(self.c.post(f"/api/fx/fees/{fid}",
                                    json={"commission_pct": 21.5}).json["ok"])
        row = q("SELECT * FROM fx_market_fees WHERE id=?", (fid,), one=True)
        self.assertEqual(row["commission_pct"], 21.5)
        self.assertEqual(row["market"], "crud-mkt")  # 站点编码不可改
        # 删除 + 幂等
        self.assertTrue(self.c.post(f"/api/fx/fees/{fid}/delete").json["ok"])
        self.assertIsNone(q("SELECT id FROM fx_market_fees WHERE id=?", (fid,), one=True))
        self.assertTrue(self.c.post(f"/api/fx/fees/{fid}/delete").json["ok"])

    # ---------------------------------------------------------------- 利润试算

    def _mk_calc_fixture(self):
        """独立市场+专线+固定汇率，供手工算例断言（不依赖预置参考值日后调整）。"""
        if not q("SELECT id FROM fx_market_fees WHERE market='test-us'", one=True):
            self.c.post("/api/fx/fees", json={
                "platform": "amazon", "market": "test-us", "name": "试算基准站", "currency": "USD",
                "commission_pct": 15, "payment_pct": 2.9, "fulfill_fixed": 3.2, "fulfill_per_kg": 0.4})
        tpl = q("SELECT id FROM fx_freight_templates WHERE name='试算基准专线'", one=True)
        if not tpl:
            tid = self.c.post("/api/fx/freight", json={
                "name": "试算基准专线", "first_weight_g": 100, "first_price": 22,
                "cont_unit_g": 100, "cont_price": 8.5, "vol_ratio": 8000,
                "leadtime_days": 12, "markets": "test-us"}).json["id"]
        else:
            tid = tpl["id"]
        self.c.post("/api/fx/rates/set", json={"pair": "USD/CNY", "rate": 7.0})
        return tid

    def test_08_profit_waterfall_math(self):
        """利润瀑布手工算例断言到分：
        售价 19.99 USD ×7.0 = 139.93 → 佣金15% 20.99 → 支付2.9% 4.06 → 履约(3.2+0.4×0.5kg)×7 = 23.80
        → 头程 500g: 22+4×8.5 = 56.00 → 汇损2% 2.80 → 成本 18.00 → 净利 14.28（10.2%）。"""
        tid = self._mk_calc_fixture()
        r = self.c.post("/api/fx/calc", json={
            "cost_cny": 18, "weight_g": 500, "l": 20, "w": 15, "h": 10,
            "market": "test-us", "price_foreign": 19.99, "buffer_pct": 2, "template_id": tid}).json
        self.assertTrue(r["ok"])
        res = r["result"]
        self.assertEqual(res["rate"], 7.0)
        self.assertEqual(res["revenue_cny"], 139.93)
        step = {s["key"]: s["amount"] for s in res["steps"]}
        self.assertEqual(step["commission"], 20.99)
        self.assertEqual(step["payment"], 4.06)
        self.assertEqual(step["fulfill"], 23.80)
        self.assertEqual(step["freight"], 56.00)
        self.assertEqual(step["buffer"], 2.80)
        self.assertEqual(step["cost"], 18.00)
        self.assertEqual(res["net_cny"], 14.28)
        self.assertEqual(res["margin_pct"], 10.2)
        # 瀑布自洽：回款 - 各分项 = 净利（分项先舍入再求和，可到分对账）
        self.assertEqual(round(res["revenue_cny"] - sum(step.values()), 2), res["net_cny"])
        self.assertEqual(res["chargeable_g"], 500)
        self.assertEqual(res["vol_weight_g"], 375)
        # 非法入参
        self.assertEqual(self.c.post("/api/fx/calc", json={
            "market": "test-us", "price_foreign": -5}).status_code, 400)
        self.assertEqual(self.c.post("/api/fx/calc", json={
            "market": "no-such", "price_foreign": 9.9}).status_code, 400)

    def test_09_compare_three_platforms(self):
        """三平台并排对比：同一商品在 amazon-us / tt-us / tt-sea 净利不同，费率最低者最优。"""
        self._mk_calc_fixture()  # 固定 USD=7.0
        r = self.c.post("/api/fx/calc/compare", json={
            "cost_cny": 18, "weight_g": 500, "price_foreign": 19.99, "buffer_pct": 2,
            "markets": ["amazon-us", "tt-us", "tt-sea"]}).json
        self.assertTrue(r["ok"])
        self.assertEqual(len(r["results"]), 3)
        by_mk = {v["market"]: v for v in r["results"]}
        self.assertEqual(set(by_mk), {"amazon-us", "tt-us", "tt-sea"})
        # 同币种同售价 → 回款一致；佣金 15% / 8% / 6% 递减 → 净利严格递增
        self.assertEqual(len({v["revenue_cny"] for v in r["results"]}), 1)
        self.assertLess(by_mk["amazon-us"]["net_cny"], by_mk["tt-us"]["net_cny"])
        self.assertLess(by_mk["tt-us"]["net_cny"], by_mk["tt-sea"]["net_cny"])
        self.assertEqual(r["best_market"], "tt-sea")
        self.assertEqual(by_mk["tt-sea"]["net_cny"],
                         max(v["net_cny"] for v in r["results"]))
        # 市场数量约束
        self.assertEqual(self.c.post("/api/fx/calc/compare", json={
            "price_foreign": 9.9, "markets": ["amazon-us"]}).status_code, 400)

    def test_10_calc_save_history(self):
        """试算结果可保存为选品记录并回读。"""
        tid = self._mk_calc_fixture()
        res = self.c.post("/api/fx/calc", json={
            "cost_cny": 18, "weight_g": 500, "market": "test-us",
            "price_foreign": 19.99, "buffer_pct": 2, "template_id": tid}).json["result"]
        self.assertEqual(self.c.post("/api/fx/calc/save",
                                     json={"result": res}).status_code, 400)  # 缺标题
        r = self.c.post("/api/fx/calc/save", json={
            "title": "候选品A-500g", "market": "test-us",
            "input": {"cost_cny": 18, "weight_g": 500, "price_foreign": 19.99}, "result": res})
        self.assertTrue(r.json["ok"])
        hist = self.c.get("/api/fx/calc/history").json["rows"]
        mine = [h for h in hist if h["title"] == "候选品A-500g"]
        self.assertTrue(mine)
        self.assertEqual(mine[0]["input"]["weight_g"], 500)
        self.assertEqual(mine[0]["result"]["net_cny"], res["net_cny"])
        self.assertTrue(self.c.post(f"/api/fx/calc/history/{mine[0]['id']}/delete").json["ok"])
        left = [h for h in self.c.get("/api/fx/calc/history").json["rows"]
                if h["id"] == mine[0]["id"]]
        self.assertFalse(left)

    # ---------------------------------------------------------------- 备货计划

    def _mk_plan_fixture(self):
        """独立市场 plan-us：近30天销量 60 件（日均2）、海外仓现货 10、覆盖 45 天。"""
        if not q("SELECT id FROM fx_market_fees WHERE market='plan-us'", one=True):
            self.c.post("/api/fx/fees", json={
                "platform": "amazon", "market": "plan-us", "name": "备货测试站", "currency": "USD",
                "commission_pct": 15, "payment_pct": 2.9, "fulfill_fixed": 3.2, "fulfill_per_kg": 0.4})
        tpl = q("SELECT id FROM fx_freight_templates WHERE name='备货基准专线'", one=True)
        tid = tpl["id"] if tpl else self.c.post("/api/fx/freight", json={
            "name": "备货基准专线", "first_weight_g": 100, "first_price": 22,
            "cont_unit_g": 100, "cont_price": 8.5, "vol_ratio": 8000,
            "leadtime_days": 12, "markets": "plan-us"}).json["id"]
        pid = q("SELECT id FROM products WHERE sku='SKU-T001'", one=True)["id"]
        # 其他模块的演示订单（如售后样例）移出 30 天销速窗口，保证销速=60件/30天可精确断言
        x("UPDATE orders SET created_at=? WHERE platform_no!='FX-SALES-1'", (now() - 40 * 86400,))
        if not q("SELECT id FROM orders WHERE platform_no='FX-SALES-1'", one=True):
            oid = x("""INSERT INTO orders(shop_id,platform_no,buyer,amount,status,created_at)
                       VALUES(1,'FX-SALES-1','跨境买家',2994,'DELIVERED',?)""", (now() - 86400,))
            x("INSERT INTO order_items(order_id,product_id,qty,price) VALUES(?,?,60,49.9)", (oid, pid))
        self.c.post("/api/fx/overseas/set", json={"market": "plan-us", "sku": "SKU-T001", "qty": 10})
        return tid, pid

    def test_11_plan_quantity_formula(self):
        """建议量 = ⌈销速×覆盖⌉ − 海外现货 − 在途：60件/30天×45天=90 − 现货10 = 80；
        确认后 80 件转在途，再生成无缺口。确认操作幂等。"""
        tid, pid = self._mk_plan_fixture()
        self.assertEqual(self.c.post("/api/fx/plans/generate",
                                     json={"market": "no-such"}).status_code, 400)
        r = self.c.post("/api/fx/plans/generate",
                        json={"market": "plan-us", "cover_days": 45, "template_id": tid}).json
        self.assertTrue(r["ok"])
        self.assertEqual(r["created"], 1)
        plan_id = r["id"]
        d = self.c.get(f"/api/fx/plans/{plan_id}").json
        self.assertEqual(d["plan"]["status"], "SUGGESTED")
        self.assertEqual(len(d["items"]), 1, "只有有销量缺口的 SKU 进入计划")
        it = d["items"][0]
        self.assertEqual(it["product_id"], pid)
        self.assertEqual(it["qty"], 80)                      # ceil(2×45) − 10 − 0
        self.assertEqual(it["weight_g"], 80 * 300)           # 商品单重 0.3kg
        self.assertEqual(it["freight_est"],
                         round(22 + math.ceil((24000 - 100) / 100) * 8.5, 2))  # 2053.5
        self.assertEqual(d["plan"]["total_qty"], 80)
        # 确认 → 在途；幂等
        self.assertTrue(self.c.post(f"/api/fx/plans/{plan_id}/confirm").json["ok"])
        self.assertTrue(self.c.post(f"/api/fx/plans/{plan_id}/confirm").json["ok"])
        self.assertEqual(q("SELECT status FROM fx_shipment_plans WHERE id=?",
                           (plan_id,), one=True)["status"], "CONFIRMED")
        self.assertEqual(fxm._in_transit("plan-us", pid), 80)
        # 现货10 + 在途80 已覆盖目标90 → 不再生成
        r2 = self.c.post("/api/fx/plans/generate",
                         json={"market": "plan-us", "cover_days": 45, "template_id": tid}).json
        self.assertTrue(r2["ok"])
        self.assertEqual(r2["created"], 0)

    def test_12_plan_receive_replenishes_overseas(self):
        """海外仓收货：在途转现货（10+80=90），收货幂等，不重复加库存。"""
        tid, pid = self._mk_plan_fixture()
        plan = q("""SELECT id FROM fx_shipment_plans WHERE market='plan-us' AND status='CONFIRMED'
                    ORDER BY id DESC""", one=True)
        self.assertIsNotNone(plan, "依赖 test_11 已确认的计划")
        self.assertTrue(self.c.post(f"/api/fx/plans/{plan['id']}/receive").json["ok"])
        qty = q("SELECT qty FROM fx_overseas_stock WHERE market='plan-us' AND product_id=?",
                (pid,), one=True)["qty"]
        self.assertEqual(qty, 90)
        self.assertTrue(self.c.post(f"/api/fx/plans/{plan['id']}/receive").json["ok"])  # 幂等
        self.assertEqual(q("SELECT qty FROM fx_overseas_stock WHERE market='plan-us' AND product_id=?",
                           (pid,), one=True)["qty"], 90)
        self.assertEqual(fxm._in_transit("plan-us", pid), 0)
        # 收货后现货 90 = 目标 90 → 依然无缺口
        r = self.c.post("/api/fx/plans/generate",
                        json={"market": "plan-us", "cover_days": 45, "template_id": tid}).json
        self.assertEqual(r["created"], 0)

    # ---------------------------------------------------------------- 订单折算 JOB

    def test_13_order_fx_job_idempotent(self):
        """跨境订单 CNY 折算：AMZ01(USD) 订单按时点汇率折算，orders.profit 转 CNY 口径；
        JOB 重复运行幂等（不二次折算）。"""
        shop = q("SELECT * FROM shops WHERE code='AMZ01'", one=True)
        self.assertIsNotNone(shop)
        from app.vault import dec_config
        self.assertEqual(dec_config(shop["config_json"]).get("currency"), "USD",
                         "seed 必须为 AMZ01 标记 USD 结算")
        self.c.post("/api/fx/rates/set", json={"pair": "USD/CNY", "rate": 7.0})
        oid = x("""INSERT INTO orders(shop_id,platform_no,buyer,amount,status,created_at,fee,profit)
                   VALUES(?,'FX-USD-1','海外买家',100,'DELIVERED',?,20,30)""",
                (shop["id"], now() + 1))
        n = fxm._job_order_fx()
        self.assertEqual(n, 1)
        row = q("SELECT * FROM fx_order_fx WHERE order_id=?", (oid,), one=True)
        self.assertEqual(row["currency"], "USD")
        self.assertEqual(row["rate"], 7.0)
        self.assertEqual(row["amount_cny"], 700.0)
        self.assertEqual(row["fee_cny"], 140.0)
        self.assertEqual(row["profit_cny"], 210.0)
        self.assertEqual(q("SELECT profit FROM orders WHERE id=?", (oid,), one=True)["profit"], 210.0)
        # 幂等：再跑不重复折算（否则 210 会再 ×7）
        self.assertEqual(fxm._job_order_fx(), 0)
        self.assertEqual(q("SELECT profit FROM orders WHERE id=?", (oid,), one=True)["profit"], 210.0)
        self.assertEqual(q("SELECT COUNT(*) n FROM fx_order_fx WHERE order_id=?",
                           (oid,), one=True)["n"], 1)
        # 接口口径说明与总账
        d = self.c.get("/api/fx/orders").json
        self.assertIn("订单创建时点", d["note"])
        self.assertTrue(any(r["order_id"] == oid for r in d["rows"]))
        # 手动触发端点复用同一逻辑，依旧幂等
        self.assertEqual(self.c.post("/api/fx/orders/run").json["converted"], 0)

    def test_14_rates_job_small_move(self):
        """汇率 JOB：每对新增一笔行情，波幅 ≤0.4%（模拟盘中小幅波动）。"""
        before = {p: q("SELECT rate FROM fx_rates WHERE pair=? ORDER BY ts DESC LIMIT 1",
                       (p,), one=True)["rate"] for p in fxm.BASE_RATES}
        n_before = q("SELECT COUNT(*) n FROM fx_rates", one=True)["n"]
        self.assertEqual(fxm._job_rates(), 3)
        self.assertEqual(q("SELECT COUNT(*) n FROM fx_rates", one=True)["n"], n_before + 3)
        for p, old in before.items():
            new = q("SELECT rate FROM fx_rates WHERE pair=? ORDER BY ts DESC LIMIT 1",
                    (p,), one=True)["rate"]
            self.assertLessEqual(abs(new - old) / old, 0.004, p)
            self.assertGreater(new, 0)
        # 真实源接口按约定预留（未实现时 JOB 回退模拟，不抛错）
        with self.assertRaises(NotImplementedError):
            fxm.fetch_external_rates()

    def test_15_overseas_stock_upsert(self):
        """海外仓库存维护：覆盖式 upsert 幂等 + 入参校验。"""
        self.assertEqual(self.c.post("/api/fx/overseas/set", json={
            "market": "no-such", "sku": "SKU-T001", "qty": 5}).status_code, 400)
        self.assertEqual(self.c.post("/api/fx/overseas/set", json={
            "market": "amazon-us", "sku": "NO-SKU", "qty": 5}).status_code, 400)
        self.assertEqual(self.c.post("/api/fx/overseas/set", json={
            "market": "amazon-us", "sku": "SKU-T002", "qty": -3}).status_code, 400)
        for _ in range(2):  # 覆盖式写两次 → 仍是一行、同数量
            self.assertTrue(self.c.post("/api/fx/overseas/set", json={
                "market": "amazon-us", "sku": "SKU-T002", "qty": 55}).json["ok"])
        rows = q("""SELECT v.qty FROM fx_overseas_stock v JOIN products p ON p.id=v.product_id
                    WHERE v.market='amazon-us' AND p.sku='SKU-T002'""")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["qty"], 55)

    def test_16_config_and_stats(self):
        """汇损 buffer / 覆盖天数配置持久化 + 概览统计口径。"""
        self.assertEqual(self.c.post("/api/fx/config", json={"buffer_pct": 99}).status_code, 400)
        r = self.c.post("/api/fx/config", json={"buffer_pct": 3.5, "cover_days": 60}).json
        self.assertEqual((r["buffer_pct"], r["cover_days"]), (3.5, 60))
        g = self.c.get("/api/fx/config").json
        self.assertEqual((g["buffer_pct"], g["cover_days"]), (3.5, 60))
        st = self.c.get("/api/fx/stats").json
        self.assertEqual(st["pairs"], 3)
        self.assertGreaterEqual(st["markets"], 4)
        self.assertGreaterEqual(st["converted_orders"], 1)   # test_13 折算过
        self.assertEqual(st["config"]["buffer_pct"], 3.5)
        self.assertTrue(any(p["sku"] == "SKU-T001" for p in st["products"]))
        # 恢复默认，避免影响演示口径
        self.c.post("/api/fx/config", json={"buffer_pct": 2.0, "cover_days": 45})

    def test_17_freight_template_crud(self):
        """运费模板 CRUD：预置专线齐全 + 增/改/停用/删/校验。"""
        rows = self.c.get("/api/fx/freight").json["rows"]
        names = {r["name"] for r in rows}
        self.assertTrue({"云途全球专线标准", "燕文经济小包", "俄罗斯优先专线"} <= names)
        self.assertTrue(all(r["vol_ratio"] >= 1000 for r in rows))
        # 创建：缺名称 / 非法抛比拒绝
        self.assertEqual(self.c.post("/api/fx/freight", json={
            "first_weight_g": 100, "first_price": 9, "cont_unit_g": 100, "cont_price": 3,
            "leadtime_days": 9, "markets": "tt-us"}).status_code, 400)
        self.assertEqual(self.c.post("/api/fx/freight", json={
            "name": "坏抛比", "first_weight_g": 100, "first_price": 9, "cont_unit_g": 100,
            "cont_price": 3, "vol_ratio": 100, "leadtime_days": 9,
            "markets": "tt-us"}).status_code, 400)
        tid = self.c.post("/api/fx/freight", json={
            "name": "CRUD 专线", "first_weight_g": 100, "first_price": 9.0, "cont_unit_g": 100,
            "cont_price": 3.0, "vol_ratio": 8000, "leadtime_days": 9, "markets": "tt-us"}).json["id"]
        # 更新价格并停用
        self.assertTrue(self.c.post(f"/api/fx/freight/{tid}",
                                    json={"first_price": 11.5, "enabled": False}).json["ok"])
        row = q("SELECT * FROM fx_freight_templates WHERE id=?", (tid,), one=True)
        self.assertEqual((row["first_price"], row["enabled"]), (11.5, 0))
        # 停用后不参与自动匹配（tt-us 仍能匹配到其它启用模板，且不是本模板）
        r = self.c.post("/api/fx/calc", json={"cost_cny": 10, "weight_g": 200,
                                              "market": "tt-us", "price_foreign": 9.9}).json
        self.assertTrue(r["ok"])
        self.assertNotEqual(r["result"]["template_id"], tid)
        # 删除 + 幂等
        self.assertTrue(self.c.post(f"/api/fx/freight/{tid}/delete").json["ok"])
        self.assertIsNone(q("SELECT id FROM fx_freight_templates WHERE id=?", (tid,), one=True))
        self.assertTrue(self.c.post(f"/api/fx/freight/{tid}/delete").json["ok"])

    def test_18_target_price_reverse(self):
        """目标利润率反推定价：R×(1-比例项) = 固定项，向上取整到分后实际利润率 ≥ 目标。
        手工算例：固定项 = 履约23.8 + 头程56 + 成本18 = 97.8，比例项 29.9% →
        R = 97.8/0.701 = 139.515 → 售价 19.94 USD。"""
        tid = self._mk_calc_fixture()  # USD=7.0 / test-us 15%+2.9% / 3.2+0.4/kg / 22+8.5×100g
        r = self.c.post("/api/fx/calc/target_price", json={
            "cost_cny": 18, "weight_g": 500, "market": "test-us",
            "target_margin_pct": 10, "buffer_pct": 2, "template_id": tid}).json
        self.assertTrue(r["ok"])
        self.assertEqual(r["price_foreign"], 19.94)
        self.assertGreaterEqual(r["achieved_margin_pct"], 10.0)
        # 建议价回代试算与 result 一致（净利/回款自洽）
        v = self.c.post("/api/fx/calc", json={
            "cost_cny": 18, "weight_g": 500, "market": "test-us",
            "price_foreign": r["price_foreign"], "buffer_pct": 2, "template_id": tid}).json["result"]
        self.assertEqual(v["net_cny"], r["net_cny"])
        self.assertGreaterEqual(v["net_cny"] / v["revenue_cny"], 0.10)
        # 少 1 分钱就达不到目标（取整方向正确性，用未舍入比值判定）
        v2 = self.c.post("/api/fx/calc", json={
            "cost_cny": 18, "weight_g": 500, "market": "test-us",
            "price_foreign": round(r["price_foreign"] - 0.01, 2), "buffer_pct": 2,
            "template_id": tid}).json["result"]
        self.assertLess(v2["net_cny"] / v2["revenue_cny"], 0.10)
        # 比例项过高无解
        self.assertEqual(self.c.post("/api/fx/calc/target_price", json={
            "cost_cny": 18, "weight_g": 500, "market": "test-us",
            "target_margin_pct": 60, "buffer_pct": 19}).status_code, 400)

    def test_19_rate_alert_band(self):
        """汇率预警区间：配置后 JOB 破位写哨兵告警（OPEN 去重不刷屏）。"""
        self.assertEqual(self.c.post("/api/fx/rates/alert", json={
            "pair": "USD/CNY", "low": 8, "high": 7}).status_code, 400)
        # 下限设为不可能高位 → 必然“跌破下限”
        self.assertTrue(self.c.post("/api/fx/rates/alert", json={
            "pair": "USD/CNY", "low": 900, "high": 999}).json["ok"])
        before = q("SELECT COUNT(*) n FROM alerts WHERE atype='fx_rate'", one=True)["n"]
        fxm._job_rates()
        fxm._job_rates()  # 第二次不重复告警
        rows = q("SELECT * FROM alerts WHERE atype='fx_rate' AND status='OPEN'")
        self.assertEqual(len(rows), 1)
        self.assertIn("USD/CNY 跌破下限", rows[0]["title"])
        self.assertGreaterEqual(q("SELECT COUNT(*) n FROM alerts WHERE atype='fx_rate'",
                                  one=True)["n"], before + 1)
        # 删除预警配置
        self.assertTrue(self.c.post("/api/fx/rates/alert", json={
            "pair": "USD/CNY", "low": "", "high": ""}).json["ok"])
        sm = self.c.get("/api/fx/rates/summary").json["rows"]
        usd = [s for s in sm if s["pair"] == "USD/CNY"][0]
        self.assertIsNone(usd["alert"])
        self.assertGreater(usd["vol_pct"], 0)
        self.assertGreaterEqual(usd["hi30"], usd["lo30"])

    def test_20_rates_import_and_manifest(self):
        """行情批量导入（非法行自动跳过）+ 备货装箱交接单文字版。"""
        t = now()
        r = self.c.post("/api/fx/rates/import", json={"rows": [
            {"pair": "EUR/CNY", "rate": 7.7, "ts": t - 50 * 86400},
            {"pair": "JPY/CNY", "rate": 0.05},        # 不支持的对 → 跳过
            {"pair": "EUR/CNY", "rate": -1},           # 非法值 → 跳过
            {"pair": "EUR/CNY", "rate": 7.71, "ts": t - 49 * 86400}]}).json
        self.assertEqual((r["imported"], r["skipped"]), (2, 2))
        self.assertEqual(fxm.get_rate("EUR", t - 49.5 * 86400), 7.7)  # 导入点参与时点取值
        self.assertEqual(self.c.post("/api/fx/rates/import", json={"rows": []}).status_code, 400)
        # 装箱单：取 test_12 已收货的 plan-us 计划
        pl = q("SELECT id, code FROM fx_shipment_plans WHERE market='plan-us' ORDER BY id", one=True)
        self.assertIsNotNone(pl)
        m = self.c.get(f"/api/fx/plans/{pl['id']}/manifest_text").json
        self.assertTrue(m["ok"])
        self.assertIn(pl["code"], m["text"])
        self.assertIn("SKU-T001", m["text"])
        self.assertIn("申报价值合计", m["text"])
        self.assertIn("80", m["text"])  # 建议数量
        self.assertEqual(self.c.get("/api/fx/plans/99999/manifest_text").status_code, 404)

    def test_21_loss_order_alert(self):
        """跨境亏损单：折算后 profit_cny < 0 时 JOB 写 HIGH 哨兵告警。"""
        shop = q("SELECT * FROM shops WHERE code='AMZ01'", one=True)
        self.c.post("/api/fx/rates/set", json={"pair": "USD/CNY", "rate": 7.0})
        x("""INSERT INTO orders(shop_id,platform_no,buyer,amount,status,created_at,fee,profit)
             VALUES(?,'FX-USD-LOSS','海外买家',50,'DELIVERED',?,30,-8)""",
          (shop["id"], now() + 1))
        self.assertEqual(fxm._job_order_fx(), 1)
        row = q("SELECT * FROM fx_order_fx WHERE currency='USD' ORDER BY order_id DESC", one=True)
        self.assertEqual(row["profit_cny"], -56.0)
        al = q("SELECT * FROM alerts WHERE atype='fx_loss' AND title LIKE '%FX-USD-LOSS%'", one=True)
        self.assertIsNotNone(al, "亏损跨境单必须触发哨兵告警")
        self.assertEqual(al["level"], "HIGH")
        # 再跑幂等：不重复折算也不重复告警
        self.assertEqual(fxm._job_order_fx(), 0)
        self.assertEqual(q("SELECT COUNT(*) n FROM alerts WHERE atype='fx_loss' AND title LIKE '%FX-USD-LOSS%'",
                           one=True)["n"], 1)

    def test_22_rub_market_small_rate_math(self):
        """小汇率币种（RUB）全链路到分：售价 2500 RUB × 0.08 = 200.00 →
        佣金16% 32.00 → 支付1.6% 3.20 → 履约(76+12×0.5kg)=82RUB→6.56 →
        俄专线 500g: 18+3×5.5=34.50 → 汇损2% 4.00 → 成本 20 → 净利 99.74。"""
        self.c.post("/api/fx/rates/set", json={"pair": "RUB/CNY", "rate": 0.08})
        tpl = q("SELECT id FROM fx_freight_templates WHERE name='俄罗斯优先专线'", one=True)
        r = self.c.post("/api/fx/calc", json={
            "cost_cny": 20, "weight_g": 500, "market": "ozon-ru",
            "price_foreign": 2500, "buffer_pct": 2, "template_id": tpl["id"]}).json
        self.assertTrue(r["ok"])
        res = r["result"]
        self.assertEqual((res["currency"], res["rate"]), ("RUB", 0.08))
        self.assertEqual(res["revenue_cny"], 200.00)
        step = {s["key"]: s["amount"] for s in res["steps"]}
        self.assertEqual(step["commission"], 32.00)
        self.assertEqual(step["payment"], 3.20)
        self.assertEqual(step["fulfill"], 6.56)     # 82 RUB → CNY
        self.assertEqual(step["freight"], 34.50)    # 首重200g 18 + 3×5.5
        self.assertEqual(step["buffer"], 4.00)
        self.assertEqual(res["net_cny"], 99.74)
        self.assertEqual(res["margin_pct"], 49.9)
        # ozon-ru 自动匹配的模板必须真的可达该市场
        auto = self.c.post("/api/fx/calc", json={
            "cost_cny": 20, "weight_g": 500, "market": "ozon-ru",
            "price_foreign": 2500, "buffer_pct": 2}).json["result"]
        row = q("SELECT markets FROM fx_freight_templates WHERE id=?",
                (auto["template_id"],), one=True)
        self.assertIn("ozon-ru", row["markets"].split(","))

    def test_23_module_contract(self):
        """模块规范自检：表全带 fx_ 前缀、JOB 注册格式合法、演示数据幂等重复执行不翻倍。"""
        tables = [r["name"] for r in q(
            "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'fx%'")]
        self.assertGreaterEqual(len(tables), 8)
        self.assertTrue(all(t.startswith("fx_") for t in tables), tables)
        self.assertEqual(len(fxm.JOBS), 2)
        for name, interval, fn in fxm.JOBS:
            self.assertTrue(name.startswith("FX"))
            self.assertGreaterEqual(interval, 5)
            self.assertTrue(callable(fn))
        before = {t: q(f"SELECT COUNT(*) n FROM {t}", one=True)["n"]
                  for t in ("fx_market_fees", "fx_freight_templates")}
        fxm.seed_demo()  # 幂等：已有数据不重复播种
        for t, n in before.items():
            self.assertEqual(q(f"SELECT COUNT(*) n FROM {t}", one=True)["n"], n, t)
        self.assertEqual(fxm.MODULE, {"key": "fx", "label": "跨境金融", "icon": "💱", "order": 24})


if __name__ == "__main__":
    unittest.main(verbosity=2)
