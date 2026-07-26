"""报表中心模块测试：聚合口径与手工 SQL 对照、ABC 边界、周转、损益毛利率、
CSV 导出（表头/行数/鉴权）、环比计算、空库不崩、KPI 快照与配置校验。
运行：cd backend && python -m unittest tests.test_reports -v
"""
import csv
import io
import os
import unittest

os.environ["ERP_DB"] = "/tmp/erp_test_reports.db"
os.environ["ERP_NO_SCHED"] = "1"
os.environ.setdefault("ERP_ADMIN_PASS", "admin123")  # 测试用初始管理密码（走正式环境变量通道）
if os.path.exists("/tmp/erp_test_reports.db"):
    os.remove("/tmp/erp_test_reports.db")

from app import create_app  # noqa: E402
import sys  # noqa: E402
dbmod = sys.modules["app.db"]  # app 包的 db 属性被同名函数遮蔽，从模块表取真身
from app.db import q, x, now  # noqa: E402
from app.services import finance, orders  # noqa: E402
from app.modules import reports  # noqa: E402


def _gen_business_data():
    """跑一遍真实业务链路：抓单→审单→分仓→发货→签收→财务勾对，
    再补一笔取消单与一笔例外单，让四张报表都有素材。"""
    for _ in range(8):
        orders.pull_orders()
    orders.audit_new()
    orders.route_audited()
    # 把时间戳拨回，制造可观测的各环节时长：审单 100 秒 / 发货 210 秒（触发超时）/ 签收 90 秒
    x("UPDATE orders SET created_at=?, audited_at=? WHERE status='ROUTED'",
      (now() - 400, now() - 300))
    orders.ship_routed()
    x("UPDATE orders SET shipped_at=? WHERE status='SHIPPED'", (now() - 90,))
    orders.track_shipped()
    finance.pull_and_reconcile()
    # 取消单（进取消率统计）
    oid = x("""INSERT INTO orders(shop_id,platform_no,buyer,receiver,address,region,amount,
               status,cancel_reason,created_at) VALUES(1,'RPT-CXL','测试买家','测试买家',
               '上海市测试路100号','华东',88.8,'CANCELLED','买家取消',?)""", (now(),))
    p = q("SELECT id, price FROM products WHERE sku='SKU-T001'", one=True)
    x("INSERT INTO order_items(order_id,product_id,qty,price) VALUES(?,?,1,?)",
      (oid, p["id"], p["price"]))
    # 例外单（进例外原因分布）
    x("""INSERT INTO orders(shop_id,platform_no,buyer,receiver,address,region,amount,
         status,exception_reason,created_at) VALUES(1,'RPT-EXC','风险买家','风险买家',
         '广州市测试大道9号','华南',66.6,'EXCEPTION','测试例外原因',?)""", (now(),))


class TestReports(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(start_scheduler=False)
        cls.c = cls.app.test_client()
        cls.c.post("/api/login", json={"username": "admin", "password": "admin123"})
        _gen_business_data()

    # ---------- 1. 销售聚合与手工 SQL 对照 ----------
    def test_01_sales_aggregation_matches_sql(self):
        r = self.c.get("/api/reports/sales?granularity=hour&limit=500")
        self.assertEqual(r.status_code, 200)
        d = r.get_json()
        total_n = q("SELECT COUNT(*) n FROM orders WHERE created_at IS NOT NULL", one=True)["n"]
        total_gmv = round(q("""SELECT COALESCE(SUM(amount),0) v FROM orders
                               WHERE status!='CANCELLED' AND created_at IS NOT NULL""",
                            one=True)["v"], 2)
        self.assertEqual(sum(b["n"] for b in d["buckets"]), total_n)
        self.assertAlmostEqual(sum(b["gmv"] for b in d["buckets"]), total_gmv, places=1)
        # 每桶客单价 = GMV / 有效单
        for b in d["buckets"]:
            if b["valid"]:
                self.assertAlmostEqual(b["aov"], round(b["gmv"] / b["valid"], 2), places=2)
        # 取消率：桶内取消数 / 全部
        b0 = d["buckets"][-1]
        self.assertAlmostEqual(b0["cancel_rate"],
                               round(b0["cancelled"] / b0["n"] * 100, 1), places=1)
        # 按天粒度：总量口径与按小时一致（同一批订单换个桶宽）
        dd = self.c.get("/api/reports/sales?granularity=day&limit=500").get_json()
        self.assertEqual(dd["granularity"], "day")
        self.assertEqual(sum(b["n"] for b in dd["buckets"]), total_n)
        self.assertAlmostEqual(sum(b["gmv"] for b in dd["buckets"]), total_gmv, places=1)
        self.assertLessEqual(len(dd["buckets"]), len(d["buckets"]))  # 天桶数 ≤ 小时桶数

    # ---------- 2. 三张透视表口径一致 ----------
    def test_02_pivots_consistent(self):
        d = self.c.get("/api/reports/sales?granularity=hour").get_json()
        total_gmv = round(q("""SELECT COALESCE(SUM(amount),0) v FROM orders
                               WHERE status!='CANCELLED'""", one=True)["v"], 2)
        self.assertAlmostEqual(sum(r["gmv"] for r in d["by_shop"]), total_gmv, places=1)
        self.assertAlmostEqual(sum(r["gmv"] for r in d["by_region"]), total_gmv, places=1)
        # 类目透视走明细口径：Σ(qty×price) 与手工 SQL 对照
        cat_gmv = round(q("""SELECT COALESCE(SUM(oi.qty*oi.price),0) v FROM order_items oi
                             JOIN orders o ON o.id=oi.order_id
                             WHERE o.status!='CANCELLED'""", one=True)["v"], 2)
        self.assertAlmostEqual(sum(r["gmv"] for r in d["by_category"]), cat_gmv, places=1)
        for r in d["by_shop"]:
            self.assertIn("win_gmv_mom", r)  # 透视行必须带环比字段

    # ---------- 3. ABC 分级边界 ----------
    def test_03_abc_boundaries(self):
        rows = [{"sku": "A1", "gmv": 70.0}, {"sku": "B1", "gmv": 20.0}, {"sku": "C1", "gmv": 10.0}]
        out = reports._abc_classify(rows, 70.0, 90.0)
        self.assertEqual([r["grade"] for r in out], ["A", "B", "C"])  # 恰好 70/90 边界
        self.assertEqual([r["cum_pct"] for r in out], [70.0, 90.0, 100.0])
        # 单款独占 100% GMV：应为 A（跨界项归入更高级）
        solo = reports._abc_classify([{"sku": "S", "gmv": 500.0}], 70.0, 90.0)
        self.assertEqual(solo[0]["grade"], "A")
        # GMV 为 0 的款一律 C；全零时全部 C
        mixed = reports._abc_classify(
            [{"sku": "X", "gmv": 100.0}, {"sku": "Z", "gmv": 0.0}], 70.0, 90.0)
        self.assertEqual(mixed[1]["grade"], "C")
        zeros = reports._abc_classify([{"sku": "Z1", "gmv": 0}, {"sku": "Z2", "gmv": 0}])
        self.assertTrue(all(r["grade"] == "C" for r in zeros))
        # 接口侧：分级计数与明细一致，且至少存在一个 A 级
        d = self.c.get("/api/reports/inventory").get_json()
        got = {"A": 0, "B": 0, "C": 0}
        for r in d["abc"]:
            got[r["grade"]] += 1
        self.assertEqual(got, d["grade_count"])
        self.assertGreaterEqual(got["A"], 1)

    # ---------- 4. 周转计算与手工推导对照 ----------
    def test_04_turnover_calculation(self):
        window_min = 60
        d = self.c.get(f"/api/reports/inventory?window_min={window_min}").get_json()
        since = now() - window_min * 60
        for row in d["turnover"]:
            pid = row["id"]
            end_qty = q("SELECT COALESCE(SUM(qty),0) v FROM stocks WHERE product_id=?",
                        (pid,), one=True)["v"]
            net = q("""SELECT COALESCE(SUM(delta),0) v FROM stock_logs
                       WHERE product_id=? AND ts>=? AND type IN ('IN','OUT','ADJ')""",
                    (pid, since - 5), one=True)["v"]  # 容忍取样时间差
            sold = q("""SELECT COALESCE(SUM(oi.qty),0) v FROM order_items oi
                        JOIN orders o ON o.id=oi.order_id
                        WHERE oi.product_id=? AND o.status!='CANCELLED' AND o.created_at>=?""",
                     (pid, since - 5), one=True)["v"]
            self.assertEqual(row["qty"], end_qty)
            begin = max(end_qty - net, 0)
            avg = (begin + end_qty) / 2.0
            if avg > 0:
                self.assertAlmostEqual(row["turnover"], round(sold / avg, 3), delta=0.05)
            self.assertEqual(row["sold_units"], sold)
        # 库存价值：成本/售价两口径合计与手工 SQL 对照
        v = d["value"]
        cost_total = round(q("""SELECT COALESCE(SUM(st.qty*p.cost),0) v FROM stocks st
                                JOIN products p ON p.id=st.product_id""", one=True)["v"], 2)
        retail_total = round(q("""SELECT COALESCE(SUM(st.qty*p.price),0) v FROM stocks st
                                  JOIN products p ON p.id=st.product_id""", one=True)["v"], 2)
        self.assertAlmostEqual(v["total_cost"], cost_total, places=1)
        self.assertAlmostEqual(v["total_retail"], retail_total, places=1)

    # ---------- 5. 履约时长与手工 SQL 对照 ----------
    def test_05_fulfillment_durations(self):
        d = self.c.get("/api/reports/fulfillment").get_json()
        avg_audit = q("""SELECT AVG(audited_at-created_at) v FROM orders
                         WHERE audited_at IS NOT NULL AND created_at IS NOT NULL""",
                      one=True)["v"]
        self.assertIsNotNone(d["durations"]["audit"]["avg_s"])
        self.assertAlmostEqual(d["durations"]["audit"]["avg_s"], round(avg_audit, 1), delta=0.2)
        avg_ship = q("""SELECT AVG(shipped_at-audited_at) v FROM orders
                        WHERE shipped_at IS NOT NULL AND audited_at IS NOT NULL""",
                     one=True)["v"]
        self.assertAlmostEqual(d["durations"]["ship"]["avg_s"], round(avg_ship, 1), delta=0.2)
        # 我们把发货时长拨到了 ~120 秒 > 60 秒阈值：必然出现超时单
        self.assertGreater(d["timeout"]["ship"]["over_n"], 0)
        self.assertGreater(d["timeout"]["ship"]["over_pct"], 0)
        # 各仓发货量合计 = 已发货订单数
        shipped_total = q("""SELECT COUNT(*) n FROM orders
                             WHERE shipped_at IS NOT NULL AND warehouse_id IS NOT NULL""",
                          one=True)["n"]
        self.assertEqual(sum(w["shipped"] for w in d["by_warehouse"]), shipped_total)
        # 例外原因分布包含我们造的那笔
        reasons = {e["reason"]: e["n"] for e in d["exceptions"]}
        self.assertIn("测试例外原因", reasons)

    # ---------- 6. 损益毛利率 ----------
    def test_06_pnl_margin(self):
        d = self.c.get("/api/reports/finance").get_json()
        t = d["total"]
        m = q("""SELECT COUNT(*) n, COALESCE(SUM(amount),0) rev, COALESCE(SUM(cost),0) cogs,
                 COALESCE(SUM(fee),0) fees FROM orders WHERE profit IS NOT NULL""", one=True)
        self.assertGreater(t["n"], 0, "对账后必须有已勾对订单")
        self.assertEqual(t["n"], m["n"])
        self.assertAlmostEqual(t["revenue"], round(m["rev"], 2), places=1)
        gross = round(m["rev"] - m["cogs"] - m["fees"], 2)
        self.assertAlmostEqual(t["gross"], gross, places=1)
        self.assertAlmostEqual(t["margin_pct"], round(gross / m["rev"] * 100, 2), places=1)
        # 按店铺损益合计 = 总损益
        self.assertAlmostEqual(sum(r["revenue"] for r in d["by_shop"]), t["revenue"], places=1)
        self.assertAlmostEqual(sum(r["gross"] for r in d["by_shop"]), t["gross"], places=1)
        for r in d["by_shop"]:
            self.assertAlmostEqual(r["gross"], round(r["revenue"] - r["cogs"] - r["fees"], 2),
                                   places=1)

    # ---------- 7. 环比计算 ----------
    def test_07_mom_calculation(self):
        self.assertEqual(reports._pct_change(150, 100), 50.0)
        self.assertEqual(reports._pct_change(50, 100), -50.0)
        self.assertEqual(reports._pct_change(100, 100), 0.0)
        self.assertIsNone(reports._pct_change(10, 0))     # 上期为 0：无法计算
        self.assertIsNone(reports._pct_change(0, None))
        self.assertEqual(reports._pct_change(-30, -60), 50.0)  # 负基数取绝对值
        d = self.c.get("/api/reports/sales?granularity=hour").get_json()
        s = d["summary"]
        # 本期数据全部落在当前窗口 → cur 与手工 SQL 一致；mom 字段齐全
        cur_n = q("SELECT COUNT(*) n FROM orders WHERE created_at>=?",
                  (now() - s["window_s"],), one=True)["n"]
        self.assertEqual(s["cur"]["n"], cur_n)
        for k in ("n", "gmv", "aov", "cancel_rate"):
            self.assertIn(k, s["mom"])
        if s["prev"]["n"] == 0:
            self.assertIsNone(s["mom"]["n"])

    # ---------- 8. CSV 导出：表头与行数 ----------
    def test_08_csv_export_headers_and_rows(self):
        expects = {
            "sales": ["时间段", "订单数", "有效订单", "取消单", "GMV", "客单价", "取消率%", "GMV环比%"],
            "inventory": ["SKU", "商品", "类目", "在库", "平均库存", "窗口销量", "窗口GMV",
                          "周转率(销量/均库存)", "GMV占比%", "累计占比%", "ABC分级",
                          "成本价值", "售价价值"],
            "fulfillment": ["指标", "样本数", "平均(秒)", "P50(秒)", "P90(秒)", "最大(秒)",
                            "超时阈值(秒)", "超时单数", "超时占比%"],
            "finance": ["科目", "订单数", "收入", "商品成本", "平台费", "毛利", "毛利率%"],
        }
        for kind, header in expects.items():
            r = self.c.get(f"/api/reports/export/{kind}.csv")
            self.assertEqual(r.status_code, 200, kind)
            cd = r.headers.get("Content-Disposition", "")
            self.assertIn("attachment", cd, kind)
            self.assertIn(f"report_{kind}_", cd, kind)
            self.assertTrue(r.headers["Content-Type"].startswith("text/csv"), kind)
            text = r.data.decode("utf-8-sig")  # 去 BOM
            rows = list(csv.reader(io.StringIO(text)))
            self.assertEqual(rows[0], header, kind)
            self.assertGreater(len(rows), 1, f"{kind} 导出必须含数据行")
        # 库存 CSV 行数 = 表头 + 每个 SKU 一行
        n_products = q("SELECT COUNT(*) n FROM products", one=True)["n"]
        text = self.c.get("/api/reports/export/inventory.csv").data.decode("utf-8-sig")
        self.assertEqual(len(list(csv.reader(io.StringIO(text)))), n_products + 1)
        # 财务 CSV 行数 = 表头 + 合计 + 每店铺一行 + 每差异归类一行
        fin = self.c.get("/api/reports/finance").get_json()
        text = self.c.get("/api/reports/export/finance.csv").data.decode("utf-8-sig")
        self.assertEqual(len(list(csv.reader(io.StringIO(text)))),
                         1 + 1 + len(fin["by_shop"]) + len(fin["diff_categories"]))
        # 未知报表类型 → 404
        self.assertEqual(self.c.get("/api/reports/export/nope.csv").status_code, 404)

    # ---------- 9. 导出与报表接口鉴权 ----------
    def test_09_export_requires_auth(self):
        anon = self.app.test_client()
        for path in ["/api/reports/export/sales.csv", "/api/reports/export/finance.csv",
                     "/api/reports/sales", "/api/reports/bigscreen"]:
            self.assertEqual(anon.get(path).status_code, 401, path)

    # ---------- 10. 大屏聚合与 KPI 快照 ----------
    def test_10_bigscreen_and_snapshot(self):
        d = self.c.get("/api/reports/bigscreen").get_json()
        k = d["kpi"]
        self.assertEqual(k["orders_total"], q("SELECT COUNT(*) n FROM orders", one=True)["n"])
        self.assertEqual(len(d["orders_series"]), 30)
        self.assertEqual(len(d["gmv_series"]), 30)
        self.assertGreater(sum(d["orders_series"]), 0)  # 刚生成的订单在近30分钟序列里
        self.assertTrue(d["events"])
        # 状态分布合计 = 订单总数
        self.assertEqual(sum(s["n"] for s in d["status_dist"]), k["orders_total"])
        # 快照任务：执行两次，行数递增，趋势接口能读到
        n0 = q("SELECT COUNT(*) n FROM reports_kpi_snapshots", one=True)["n"]
        reports._job_snapshot()
        reports._job_snapshot()
        n1 = q("SELECT COUNT(*) n FROM reports_kpi_snapshots", one=True)["n"]
        self.assertEqual(n1, n0 + 2)
        trend = self.c.get("/api/reports/bigscreen").get_json()["trend"]
        self.assertGreaterEqual(len(trend), n1 if n1 <= 40 else 40)

    # ---------- 11. 配置读写与校验 ----------
    def test_11_config_validation(self):
        r = self.c.post("/api/reports/config", json={"abc_a_pct": 95, "abc_b_pct": 90})
        self.assertEqual(r.status_code, 400)  # A 必须小于 B
        r = self.c.post("/api/reports/config", json={"stale_min": "abc"})
        self.assertEqual(r.status_code, 400)
        r = self.c.post("/api/reports/config", json={"stale_min": 45, "stale_qty": 10})
        self.assertEqual(r.status_code, 200)
        cfg = self.c.get("/api/reports/config").get_json()["config"]
        self.assertEqual(cfg["stale_min"], 45)
        self.assertEqual(cfg["stale_qty"], 10)
        # 呆滞预警使用查询参数覆盖：阈值调低后能触发（库存充足且刚无销量的 SKU 不存在
        # 时也不崩，返回列表即可）
        d = self.c.get("/api/reports/inventory?stale_min=0&stale_qty=999999").get_json()
        self.assertEqual(d["stale"], [])
        # seed 幂等：重复执行不报错、配置仍在
        reports.seed_demo()
        reports.seed_demo()
        self.assertIsNotNone(self.c.get("/api/reports/config").get_json()["config"])

    # ---------- 12. Top SKU 与堆叠矩阵口径一致 ----------
    def test_12_top_skus_and_matrix(self):
        d = self.c.get("/api/reports/sales?granularity=hour").get_json()
        self.assertTrue(d["top_skus"], "窗口内应有成交 SKU")
        # 排行必须按 GMV 降序，且份额合计 ≈ 100%
        gmvs = [r["gmv"] for r in d["top_skus"]]
        self.assertEqual(gmvs, sorted(gmvs, reverse=True))
        self.assertAlmostEqual(sum(r["share_pct"] for r in d["top_skus"]), 100.0, delta=1.5)
        # 每行与手工 SQL 对照
        since = now() - 3600
        for r in d["top_skus"][:3]:
            m = q("""SELECT COALESCE(SUM(oi.qty),0) units,
                     ROUND(COALESCE(SUM(oi.qty*oi.price),0),2) gmv
                     FROM order_items oi JOIN orders o ON o.id=oi.order_id
                     JOIN products p ON p.id=oi.product_id
                     WHERE p.sku=? AND o.status!='CANCELLED' AND o.created_at>=?""",
                  (r["sku"], since - 5), one=True)
            self.assertEqual(r["units"], m["units"], r["sku"])
        # 堆叠矩阵：所有序列长度与时间轴对齐，合计 = 同时段销售聚合的 GMV 合计
        mx = d["matrix"]
        for s in mx["series"]:
            self.assertEqual(len(s["data"]), len(mx["buckets"]))
        all_buckets = self.c.get("/api/reports/sales?limit=500").get_json()["buckets"]
        expect = sum(b["gmv"] for b in all_buckets if b["bucket"] in set(mx["buckets"]))
        self.assertAlmostEqual(sum(sum(s["data"]) for s in mx["series"]), expect, delta=1.0)

    # ---------- 13. 时长直方图与仓库价值 ----------
    def test_13_histogram_and_wh_value(self):
        d = self.c.get("/api/reports/fulfillment").get_json()
        # 每个环节直方图分箱之和 = 该环节样本数
        for key in ("audit", "ship", "deliver"):
            self.assertEqual(sum(b["n"] for b in d["histogram"][key]),
                             d["durations"][key]["n"], key)
            self.assertEqual([b["label"] for b in d["histogram"][key]],
                             ["0-30秒", "30-60秒", "1-2分", "2-5分", ">5分"])
        inv = self.c.get("/api/reports/inventory").get_json()
        # 仓库维度价值合计 = 全库价值合计
        self.assertAlmostEqual(sum(w["cost_value"] for w in inv["by_warehouse"]),
                               inv["value"]["total_cost"], places=1)
        self.assertAlmostEqual(sum(w["retail_value"] for w in inv["by_warehouse"]),
                               inv["value"]["total_retail"], places=1)
        wh = q("""SELECT COALESCE(SUM(st.qty),0) v FROM stocks st WHERE st.warehouse_id=1""",
               one=True)["v"]
        row = next(w for w in inv["by_warehouse"] if w["code"] == "WH-SH")
        self.assertEqual(row["qty"], wh)

    # ---------- 14. 损益走势与 KPI 快照导出 ----------
    def test_14_profit_trend_and_kpis_csv(self):
        d = self.c.get("/api/reports/finance").get_json()
        self.assertTrue(d["trend"], "对账后应有损益走势")
        # 走势各桶收入/毛利合计 = 损益表合计（同为已勾对口径）
        self.assertAlmostEqual(sum(t["revenue"] for t in d["trend"]),
                               d["total"]["revenue"], places=1)
        self.assertAlmostEqual(sum(t["gross"] for t in d["trend"]),
                               d["total"]["gross"], places=1)
        for t in d["trend"]:
            if t["revenue"]:
                self.assertAlmostEqual(t["margin_pct"],
                                       round(t["gross"] / t["revenue"] * 100, 2), places=1)
        # KPI 快照 CSV：表头正确，行数 = 快照条数
        r = self.c.get("/api/reports/export/kpis.csv")
        self.assertEqual(r.status_code, 200)
        self.assertIn("attachment", r.headers.get("Content-Disposition", ""))
        rows = list(csv.reader(io.StringIO(r.data.decode("utf-8-sig"))))
        self.assertEqual(rows[0], ["采样时间", "累计订单", "今日订单", "今日GMV", "累计利润",
                                   "自动化率%", "未处理告警", "例外单"])
        n_snap = q("SELECT COUNT(*) n FROM reports_kpi_snapshots", one=True)["n"]
        self.assertEqual(len(rows) - 1, min(n_snap, 600))

    # ---------- 15. 取消原因 / 地区履约 / 大屏扩展块 ----------
    def test_15_cancel_reasons_and_region(self):
        d = self.c.get("/api/reports/sales").get_json()
        reasons = {r["reason"]: r for r in d["cancel_reasons"]}
        self.assertIn("买家取消", reasons)  # setUpClass 造的取消单
        n_cancel = q("SELECT COUNT(*) n FROM orders WHERE status='CANCELLED'", one=True)["n"]
        self.assertEqual(sum(r["n"] for r in d["cancel_reasons"]), n_cancel)
        ful = self.c.get("/api/reports/fulfillment").get_json()
        # 地区履约行数 = 非取消订单的地区数；订单量合计对得上
        n_valid = q("SELECT COUNT(*) n FROM orders WHERE status!='CANCELLED'", one=True)["n"]
        self.assertEqual(sum(r["n"] for r in ful["by_region"]), n_valid)
        bs = self.c.get("/api/reports/bigscreen").get_json()
        for key in ("region_gmv", "top_skus", "alerts"):
            self.assertIn(key, bs)
        self.assertLessEqual(len(bs["top_skus"]), 5)
        day_gmv = round(q("""SELECT COALESCE(SUM(amount),0) v FROM orders
                             WHERE status!='CANCELLED' AND created_at>=?""",
                          (reports._day_start(),), one=True)["v"], 2)
        self.assertAlmostEqual(sum(r["gmv"] for r in bs["region_gmv"]), day_gmv, delta=1.0)

    # ---------- 16. 快照裁剪与配置部分更新 ----------
    def test_16_snapshot_prune_and_partial_config(self):
        # 快照只保留最近 600 条：先灌满再触发一次任务
        base = now()
        for i in range(605):
            x("""INSERT INTO reports_kpi_snapshots(ts,orders_total,orders_today,gmv_today,
                 profit_total,auto_rate,alerts_open,exceptions) VALUES(?,?,?,?,?,?,?,?)""",
              (base + i * 0.001, i, i, 0, 0, 100.0, 0, 0))
        reports._job_snapshot()
        n = q("SELECT COUNT(*) n FROM reports_kpi_snapshots", one=True)["n"]
        self.assertEqual(n, 600)
        # 部分更新配置：只改一个键，其余键保留
        before = self.c.get("/api/reports/config").get_json()["config"]
        r = self.c.post("/api/reports/config", json={"timeout_audit_s": 99})
        self.assertEqual(r.status_code, 200)
        after = self.c.get("/api/reports/config").get_json()["config"]
        self.assertEqual(after["timeout_audit_s"], 99)
        for k, v in before.items():
            if k != "timeout_audit_s":
                self.assertEqual(after[k], v, k)
        # 超时阈值立即生效：99 秒阈值下审单超时单数应与手工 SQL 一致
        ful = self.c.get("/api/reports/fulfillment").get_json()
        self.assertEqual(ful["durations"]["audit"]["limit_s"], 99)
        over = q("""SELECT COUNT(*) n FROM orders WHERE audited_at IS NOT NULL
                    AND created_at IS NOT NULL AND (audited_at-created_at)>99""",
                 one=True)["n"]
        self.assertEqual(ful["timeout"]["audit"]["over_n"], over)

    # ---------- 17. 百分位 / 补货风险 / KPI 回看接口 ----------
    def test_17_percentiles_risk_and_kpis(self):
        # P50/P90：与手工最近秩法对照（审单环节）
        d = self.c.get("/api/reports/fulfillment").get_json()
        vals = sorted(r["d"] for r in q(
            """SELECT (audited_at-created_at) d FROM orders
               WHERE audited_at IS NOT NULL AND created_at IS NOT NULL"""))
        import math
        exp_p50 = round(vals[max(math.ceil(0.5 * len(vals)), 1) - 1], 1)
        exp_p90 = round(vals[max(math.ceil(0.9 * len(vals)), 1) - 1], 1)
        self.assertEqual(d["durations"]["audit"]["p50_s"], exp_p50)
        self.assertEqual(d["durations"]["audit"]["p90_s"], exp_p90)
        # 补充百分位帮助函数的边界：单元素 / 空
        self.assertEqual(reports._percentile([5.0], 90), 5.0)
        self.assertIsNone(reports._percentile([], 50))
        # 补货风险：清空某 SKU 库存 → 必须入列且缺口正确
        pid = q("SELECT id, safety_stock FROM products WHERE sku='SKU-H101'", one=True)
        x("UPDATE stocks SET qty=0, locked=0 WHERE product_id=?", (pid["id"],))
        inv = self.c.get("/api/reports/inventory").get_json()
        risk = {r["sku"]: r for r in inv["replenish_risk"]}
        self.assertIn("SKU-H101", risk)
        r = risk["SKU-H101"]
        self.assertEqual(r["available"], 0)
        self.assertEqual(r["gap"], pid["safety_stock"])
        self.assertIn(r["risk"], ("LOW", "MED", "HIGH"))
        # KPI 回看接口：行数与统计块
        k = self.c.get("/api/reports/kpis?limit=50").get_json()
        n_snap = q("SELECT COUNT(*) n FROM reports_kpi_snapshots", one=True)["n"]
        self.assertEqual(len(k["rows"]), min(n_snap, 50))
        if k["rows"]:
            self.assertEqual(k["stats"]["n"], len(k["rows"]))
            self.assertIn("auto_rate_last", k["stats"])
            # 序列按采样先后（id 升序）返回，供折线图直接使用
            ids = [r2["id"] for r2 in k["rows"]]
            self.assertEqual(ids, sorted(ids))

    # ---------- 18. 时段画像 / 自动 vs 人工 / 风险 CSV ----------
    def test_18_hour_profile_auto_manual_risk_csv(self):
        d = self.c.get("/api/reports/sales").get_json()
        hp = d["hour_profile"]
        self.assertEqual(len(hp["hours"]), 24)  # 全天 24 桶，无数据小时补零
        self.assertEqual(sum(h["n"] for h in hp["hours"]),
                         q("SELECT COUNT(*) n FROM orders WHERE created_at IS NOT NULL",
                           one=True)["n"])
        if hp["peak_hour"] is not None:
            peak = hp["hours"][hp["peak_hour"]]
            self.assertEqual(peak["n"], max(h["n"] for h in hp["hours"]))
        ful = self.c.get("/api/reports/fulfillment").get_json()
        avm = ful["auto_vs_manual"]
        n_auto = q("SELECT COUNT(*) n FROM orders WHERE auto=1 AND status!='CANCELLED'",
                   one=True)["n"]
        n_manual = q("SELECT COUNT(*) n FROM orders WHERE auto=0 AND status!='CANCELLED'",
                     one=True)["n"]
        self.assertEqual(avm.get("auto", {}).get("n", 0), n_auto)
        self.assertEqual(avm.get("manual", {}).get("n", 0), n_manual)
        # 风险清单 CSV：表头正确，行数与接口一致（test_17 已制造一条风险）
        r = self.c.get("/api/reports/export/risk.csv")
        self.assertEqual(r.status_code, 200)
        self.assertIn("attachment", r.headers.get("Content-Disposition", ""))
        rows = list(csv.reader(io.StringIO(r.data.decode("utf-8-sig"))))
        self.assertEqual(rows[0], ["SKU", "商品", "可售", "安全库存", "缺口", "在途采购", "风险等级"])
        api_rows = self.c.get("/api/reports/inventory").get_json()["replenish_risk"]
        self.assertEqual(len(rows) - 1, len(api_rows))

    # ---------- 19. 空数据库全部接口不崩 ----------
    def test_19_empty_db_no_crash(self):
        old_path = dbmod.DB_PATH
        empty = "/tmp/erp_test_reports_empty.db"
        if os.path.exists(empty):
            os.remove(empty)
        try:
            dbmod.DB_PATH = empty
            dbmod.init_db()
            with dbmod.db() as c:
                c.executescript(reports.SCHEMA)
            for path in ["/api/reports/sales?granularity=hour", "/api/reports/sales?granularity=day",
                         "/api/reports/inventory", "/api/reports/fulfillment",
                         "/api/reports/finance", "/api/reports/bigscreen",
                         "/api/reports/kpis"]:
                r = self.c.get(path)
                self.assertEqual(r.status_code, 200, path)
            d = self.c.get("/api/reports/sales").get_json()
            self.assertEqual(d["buckets"], [])
            self.assertEqual(d["summary"]["cur"]["n"], 0)
            self.assertIsNone(d["summary"]["mom"]["gmv"])  # 0/0 环比 → None
            fin = self.c.get("/api/reports/finance").get_json()
            self.assertEqual(fin["total"]["revenue"], 0)
            self.assertEqual(fin["total"]["margin_pct"], 0.0)
            inv = self.c.get("/api/reports/inventory").get_json()
            self.assertEqual(inv["turnover"], [])
            self.assertEqual(inv["value"]["total_cost"], 0)
            ful = self.c.get("/api/reports/fulfillment").get_json()
            self.assertIsNone(ful["durations"]["audit"]["avg_s"])
            self.assertEqual(ful["durations"]["audit"]["over_pct"], 0.0)
            # 空库导出：仅表头也必须成功
            for kind in ["sales", "inventory", "fulfillment", "finance", "kpis", "risk"]:
                r = self.c.get(f"/api/reports/export/{kind}.csv")
                self.assertEqual(r.status_code, 200, kind)
                rows = list(csv.reader(io.StringIO(r.data.decode("utf-8-sig"))))
                self.assertGreaterEqual(len(rows), 1, kind)
        finally:
            dbmod.DB_PATH = old_path
            if os.path.exists(empty):
                os.remove(empty)


if __name__ == "__main__":
    unittest.main(verbosity=2)
