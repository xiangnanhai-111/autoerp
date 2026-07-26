"""仓储 WMS 模块测试：库位/波次/拣货路径/复核/盘点/调拨/鉴权/幂等。
运行：cd backend && python -m unittest tests.test_wms -v
"""
import os, unittest, itertools

os.environ["ERP_DB"] = "/tmp/erp_test_wms.db"
os.environ["ERP_NO_SCHED"] = "1"
os.environ.setdefault("ERP_ADMIN_PASS", "admin123")  # 测试用初始管理密码（走正式环境变量通道）
if os.path.exists("/tmp/erp_test_wms.db"):
    os.remove("/tmp/erp_test_wms.db")

from app import create_app  # noqa: E402
from app.db import q, x, now  # noqa: E402
from app.modules import wms  # noqa: E402

_seq = itertools.count(1)


class TestWMS(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(start_scheduler=False)
        cls.c = cls.app.test_client()
        cls.c.post("/api/login", json={"username": "admin", "password": "admin123"})

    # ------------------------------------------------------------ 工具

    def _mk_order(self, wh_id, items):
        """直接落一笔 ROUTED 订单（模拟核心履约引擎分仓后的状态）。items=[(sku,qty)]"""
        pno = f"WMS-T{next(_seq):04d}"
        oid = x("""INSERT INTO orders(shop_id,platform_no,buyer,receiver,address,region,amount,
                   status,warehouse_id,created_at,audited_at)
                   VALUES(1,?,'测试买家','测试收件人','上海市浦东新区测试路100号','华东',199,
                   'ROUTED',?,?,?)""", (pno, wh_id, now(), now()))
        for sku, qty in items:
            p = q("SELECT id, price FROM products WHERE sku=?", (sku,), one=True)
            x("INSERT INTO order_items(order_id,product_id,qty,price) VALUES(?,?,?,?)",
              (oid, p["id"], qty, p["price"]))
        return oid

    def _wave_of(self, oid):
        r = q("SELECT wave_id FROM wms_wave_orders WHERE order_id=?", (oid,), one=True)
        return r["wave_id"] if r else None

    # ------------------------------------------------------------ 模块注册 / 演示数据

    def test_01_module_registered(self):
        r = self.c.get("/api/modules")
        mods = {m["key"]: m for m in r.json["rows"]}
        self.assertIn("wms", mods)
        self.assertEqual(mods["wms"]["label"], "仓储 WMS")
        self.assertTrue(mods["wms"]["js"], "前端 wms.js 必须存在并被暴露")

    def test_02_seed_locations(self):
        for w in q("SELECT id FROM warehouses"):
            n = q("SELECT COUNT(*) n FROM wms_locations WHERE warehouse_id=?", (w["id"],), one=True)["n"]
            self.assertGreaterEqual(n, 30, "每仓库位数必须 ≥30")
            bound = q("""SELECT COUNT(DISTINCT product_id) n FROM wms_locations
                         WHERE warehouse_id=? AND product_id IS NOT NULL""", (w["id"],), one=True)["n"]
            # 其它模块可能追加商品，核心 seed 至少 8 个 SKU 有绑定库位
            self.assertGreaterEqual(bound, 8, "每仓至少 8 个 SKU 有绑定库位")
            for sku in ("SKU-T001", "SKU-B302"):
                self.assertIsNotNone(
                    q("""SELECT l.id FROM wms_locations l JOIN products p ON p.id=l.product_id
                         WHERE l.warehouse_id=? AND p.sku=? AND l.ltype='PICK'""",
                      (w["id"], sku), one=True), f"{sku} 应绑定拣选位")
        # seed 幂等：重复调用不再新增
        before = q("SELECT COUNT(*) n FROM wms_locations", one=True)["n"]
        wms.seed_demo()
        self.assertEqual(q("SELECT COUNT(*) n FROM wms_locations", one=True)["n"], before)
        # 利用率统计接口
        r = self.c.get("/api/wms/locations")
        self.assertEqual(r.status_code, 200)
        for u in r.json["util"]:
            self.assertGreater(u["total"], 0)
            self.assertAlmostEqual(u["rate"], round(u["used"] * 100.0 / u["total"], 1))

    def test_03_auth_required(self):
        anon = self.app.test_client()
        self.assertEqual(anon.get("/api/wms/stats").status_code, 401)
        self.assertEqual(anon.post("/api/wms/waves/generate").status_code, 401)
        self.assertEqual(anon.post("/api/wms/transfers/create", json={}).status_code, 401)

    # ------------------------------------------------------------ 波次拣货

    def test_10_wave_generation_groups_by_warehouse(self):
        o1 = self._mk_order(1, [("SKU-T001", 2)])
        o2 = self._mk_order(1, [("SKU-H101", 1), ("SKU-D201", 1)])
        o3 = self._mk_order(2, [("SKU-B301", 3)])
        created = wms.generate_waves()
        self.assertGreaterEqual(len(created), 2, "两个仓库的订单应各自聚合成波次")
        w1, w2, w3 = self._wave_of(o1), self._wave_of(o2), self._wave_of(o3)
        self.assertIsNotNone(w1)
        self.assertEqual(w1, w2, "同仓订单进同一波次")
        self.assertNotEqual(w1, w3, "不同仓订单必须拆到不同波次")
        self.assertEqual(q("SELECT warehouse_id FROM wms_waves WHERE id=?", (w1,), one=True)["warehouse_id"], 1)
        self.assertEqual(q("SELECT warehouse_id FROM wms_waves WHERE id=?", (w3,), one=True)["warehouse_id"], 2)
        # 拣货任务 = 订单明细行数，且都关联了绑定库位
        tasks = q("SELECT * FROM wms_pick_tasks WHERE wave_id=?", (w1,))
        self.assertEqual(len(tasks), 3)
        self.assertTrue(all(t["location_id"] for t in tasks), "已绑定 SKU 的任务必须带库位")

    def test_11_wave_generation_idempotent(self):
        oid = self._mk_order(1, [("SKU-T002", 1)])
        wms.generate_waves()
        wid = self._wave_of(oid)
        n_waves = q("SELECT COUNT(*) n FROM wms_waves", one=True)["n"]
        n_tasks = q("SELECT COUNT(*) n FROM wms_pick_tasks", one=True)["n"]
        # 再跑两遍：同一订单不重复进波次、不重复生成任务
        wms.generate_waves()
        wms.generate_waves()
        self.assertEqual(self._wave_of(oid), wid)
        self.assertEqual(q("SELECT COUNT(*) n FROM wms_waves", one=True)["n"], n_waves)
        self.assertEqual(q("SELECT COUNT(*) n FROM wms_pick_tasks", one=True)["n"], n_tasks)
        self.assertEqual(q("SELECT COUNT(*) n FROM wms_wave_orders WHERE order_id=?", (oid,), one=True)["n"], 1)

    def test_12_pick_path_sorted_by_aisle(self):
        # 多 SKU 订单 → 任务应按 巷道→货架→层 的 seq 排序（拣货路径优化）
        oid = self._mk_order(1, [("SKU-B302", 1), ("SKU-T001", 1), ("SKU-H102", 2), ("SKU-D202", 1)])
        wms.generate_waves()
        wid = self._wave_of(oid)
        tasks = q("""SELECT t.seq, l.aisle, l.rack, l.level FROM wms_pick_tasks t
                     JOIN wms_locations l ON l.id=t.location_id
                     WHERE t.wave_id=? ORDER BY t.seq""", (wid,))
        self.assertEqual(len(tasks), 4)
        self.assertEqual([t["seq"] for t in tasks], [1, 2, 3, 4], "seq 必须连续编号")
        path = [(t["aisle"], t["rack"], t["level"]) for t in tasks]
        self.assertEqual(path, sorted(path), "拣货顺序必须按 巷道→货架→层 单调递进")

    def test_13_wave_split_over_capacity(self):
        # 超过单波次上限(30)的同仓订单必须拆成多个波次
        oids = [self._mk_order(2, [("SKU-H101", 1)]) for _ in range(wms.WAVE_MAX_ORDERS + 5)]
        wms.generate_waves()
        wave_ids = {self._wave_of(o) for o in oids}
        self.assertGreaterEqual(len(wave_ids), 2, "35 单应拆为至少 2 个波次")
        for wid in wave_ids:
            n = q("SELECT COUNT(*) n FROM wms_wave_orders WHERE wave_id=?", (wid,), one=True)["n"]
            self.assertLessEqual(n, wms.WAVE_MAX_ORDERS)

    def test_14_pick_flow_generates_checks(self):
        o1 = self._mk_order(1, [("SKU-T001", 2), ("SKU-H101", 3)])
        o2 = self._mk_order(1, [("SKU-D201", 1)])
        wms.generate_waves()
        wid = self._wave_of(o1)
        self.assertEqual(wid, self._wave_of(o2))
        # 单任务拣货：波次未完成前不应生成复核任务
        t0 = q("SELECT id FROM wms_pick_tasks WHERE wave_id=? ORDER BY seq LIMIT 1", (wid,), one=True)
        r = self.c.post(f"/api/wms/pick/{t0['id']}/done")
        self.assertTrue(r.json["ok"])
        self.assertEqual(q("SELECT status FROM wms_waves WHERE id=?", (wid,), one=True)["status"], "PICKING")
        self.assertEqual(q("SELECT COUNT(*) n FROM wms_check_tasks WHERE wave_id=?", (wid,), one=True)["n"], 0)
        # 拣货完成幂等
        r = self.c.post(f"/api/wms/pick/{t0['id']}/done")
        self.assertTrue(r.json["ok"])
        # 整波拣完 → 波次 PICKED + 每单一个复核任务
        r = self.c.post(f"/api/wms/waves/{wid}/pick_all")
        self.assertTrue(r.json["ok"])
        w = q("SELECT * FROM wms_waves WHERE id=?", (wid,), one=True)
        self.assertEqual(w["status"], "PICKED")
        self.assertEqual(q("SELECT COUNT(*) n FROM wms_pick_tasks WHERE wave_id=? AND status='PENDING'",
                           (wid,), one=True)["n"], 0)
        self.assertEqual(q("SELECT COUNT(*) n FROM wms_check_tasks WHERE wave_id=?", (wid,), one=True)["n"], 2)
        self.__class__.check_wave = wid
        self.__class__.check_o1 = o1

    # ------------------------------------------------------------ 复核装箱

    def test_15_check_scan_weight_and_wave_done(self):
        wid = self.__class__.check_wave
        o1 = self.__class__.check_o1
        c1 = q("SELECT * FROM wms_check_tasks WHERE wave_id=? AND order_id=?", (wid, o1), one=True)
        r = self.c.post(f"/api/wms/checks/{c1['id']}/scan")
        self.assertTrue(r.json["ok"])
        # 包裹重量 = Σ 商品 weight × 数量（默认 weight=0.3：2+3 件 → 1.5kg）
        self.assertAlmostEqual(r.json["weight"], 1.5, places=2)
        # 重复扫描幂等：重量不变
        r2 = self.c.post(f"/api/wms/checks/{c1['id']}/scan")
        self.assertTrue(r2.json["ok"])
        self.assertAlmostEqual(r2.json["weight"], 1.5, places=2)
        # 波次内还有单未复核 → 波次仍是 PICKED
        self.assertEqual(q("SELECT status FROM wms_waves WHERE id=?", (wid,), one=True)["status"], "PICKED")
        for c in q("SELECT * FROM wms_check_tasks WHERE wave_id=? AND status='PENDING'", (wid,)):
            self.c.post(f"/api/wms/checks/{c['id']}/scan")
        self.assertEqual(q("SELECT status FROM wms_waves WHERE id=?", (wid,), one=True)["status"], "CHECKED")
        self.assertEqual(self.c.post("/api/wms/checks/99999/scan").status_code, 404)

    def test_15b_check_fail_not_blocking(self):
        # 复核异常：任务 FAILED + HIGH 告警，且不阻塞波次转 CHECKED
        o1 = self._mk_order(2, [("SKU-B301", 1)])
        o2 = self._mk_order(2, [("SKU-B302", 2)])
        wms.generate_waves()
        wid = self._wave_of(o1)
        self.assertEqual(wid, self._wave_of(o2))
        self.c.post(f"/api/wms/waves/{wid}/pick_all")
        checks = q("SELECT * FROM wms_check_tasks WHERE wave_id=? ORDER BY id", (wid,))
        self.assertEqual(len(checks), 2)
        n_alert = q("SELECT COUNT(*) n FROM alerts WHERE atype='wms_checkfail'", one=True)["n"]
        r = self.c.post(f"/api/wms/checks/{checks[0]['id']}/fail", json={"reason": "缺件"})
        self.assertTrue(r.json["ok"])
        self.assertEqual(q("SELECT status FROM wms_check_tasks WHERE id=?",
                           (checks[0]["id"],), one=True)["status"], "FAILED")
        self.assertEqual(q("SELECT COUNT(*) n FROM alerts WHERE atype='wms_checkfail'",
                           one=True)["n"], n_alert + 1, "复核异常必须写告警转人工")
        # 已处理任务不可再标异常
        self.assertEqual(self.c.post(f"/api/wms/checks/{checks[0]['id']}/fail").status_code, 400)
        # 另一单复核通过 → 波次 CHECKED（FAILED 不阻塞其余订单交接）
        self.c.post(f"/api/wms/checks/{checks[1]['id']}/scan")
        self.assertEqual(q("SELECT status FROM wms_waves WHERE id=?", (wid,), one=True)["status"], "CHECKED")

    def test_15c_picklist_text(self):
        wid = self.__class__.check_wave
        r = self.c.get(f"/api/wms/waves/{wid}/picklist_text")
        self.assertTrue(r.json["ok"])
        txt = r.json["text"]
        code = q("SELECT code FROM wms_waves WHERE id=?", (wid,), one=True)["code"]
        self.assertIn(f"拣货单 {code}", txt)
        self.assertIn("[✓]", txt, "已完成任务应带勾选标记")
        self.assertIn("行走路径：", txt)
        loc = q("""SELECT l.code FROM wms_pick_tasks t JOIN wms_locations l ON l.id=t.location_id
                   WHERE t.wave_id=? ORDER BY t.seq LIMIT 1""", (wid,), one=True)["code"]
        self.assertIn(loc, txt, "路径必须包含首个库位")
        self.assertEqual(self.c.get("/api/wms/waves/99999/picklist_text").status_code, 404)

    def test_16_pick_short_reports_alert(self):
        # 缺货上报：任务转 SHORT、写 HIGH 告警，且不阻塞波次完成
        oid = self._mk_order(1, [("SKU-T001", 1), ("SKU-H101", 2)])
        wms.generate_waves()
        wid = self._wave_of(oid)
        tasks = q("SELECT * FROM wms_pick_tasks WHERE wave_id=? ORDER BY seq", (wid,))
        alerts_before = q("SELECT COUNT(*) n FROM alerts WHERE atype='wms_short'", one=True)["n"]
        r = self.c.post(f"/api/wms/pick/{tasks[0]['id']}/short")
        self.assertTrue(r.json["ok"])
        self.assertEqual(q("SELECT status FROM wms_pick_tasks WHERE id=?",
                           (tasks[0]["id"],), one=True)["status"], "SHORT")
        self.__class__.short_pid = tasks[0]["product_id"]
        alerts_after = q("SELECT COUNT(*) n FROM alerts WHERE atype='wms_short'", one=True)["n"]
        self.assertEqual(alerts_after, alerts_before + 1, "缺货必须写一条哨兵告警")
        # 幂等：重复上报不再新增告警
        self.c.post(f"/api/wms/pick/{tasks[0]['id']}/short")
        self.assertEqual(q("SELECT COUNT(*) n FROM alerts WHERE atype='wms_short'", one=True)["n"],
                         alerts_after)
        # 其余任务拣完 → 波次照常完成（SHORT 不阻塞）
        for t in tasks[1:]:
            self.c.post(f"/api/wms/pick/{t['id']}/done")
        self.assertEqual(q("SELECT status FROM wms_waves WHERE id=?", (wid,), one=True)["status"], "PICKED")

    def test_17_wave_handover_state_machine(self):
        wid = self.__class__.check_wave          # test_15 已复核完成(CHECKED)
        # 非 CHECKED 波次不可交接
        picking = q("SELECT id FROM wms_waves WHERE status='PICKING' LIMIT 1", one=True)
        if picking:
            self.assertEqual(self.c.post(f"/api/wms/waves/{picking['id']}/handover").status_code, 400)
        r = self.c.post(f"/api/wms/waves/{wid}/handover")
        self.assertTrue(r.json["ok"])
        self.assertGreater(r.json["total_weight"], 0)
        self.assertEqual(q("SELECT status FROM wms_waves WHERE id=?", (wid,), one=True)["status"], "HANDOVER")
        # 交接单落库：包裹数 = 波次订单数，总重 = 复核重量合计
        ho = q("SELECT * FROM wms_handovers WHERE wave_id=?", (wid,), one=True)
        self.assertIsNotNone(ho, "交接必须生成出库交接单")
        self.assertEqual(ho["parcel_count"],
                         q("SELECT order_count FROM wms_waves WHERE id=?", (wid,), one=True)["order_count"])
        self.assertAlmostEqual(ho["total_weight"], r.json["total_weight"], places=2)
        # 重复交接幂等：不产生第二张交接单
        r = self.c.post(f"/api/wms/waves/{wid}/handover")
        self.assertTrue(r.json["ok"])
        self.assertEqual(q("SELECT COUNT(*) n FROM wms_handovers WHERE wave_id=?", (wid,), one=True)["n"], 1)
        self.assertEqual(self.c.post("/api/wms/waves/99999/handover").status_code, 404)

    def test_18_wave_config_effective(self):
        cfg = self.c.get("/api/wms/config").json
        self.assertEqual(cfg["wave_max_orders"], wms.WAVE_MAX_ORDERS)
        self.assertTrue(cfg["auto_wave"])
        # 非法值被拒
        self.assertEqual(self.c.post("/api/wms/config", json={"wave_max_orders": 0}).status_code, 400)
        self.assertEqual(self.c.post("/api/wms/config", json={"wave_max_orders": "abc"}).status_code, 400)
        # 关闭自动生成：定时任务空转，订单不进波次
        self.c.post("/api/wms/config", json={"auto_wave": False})
        oid = self._mk_order(1, [("SKU-T002", 1)])
        self.assertEqual(wms._job_generate(), [])
        self.assertIsNone(self._wave_of(oid))
        # 单波上限 2：5 单拆 ≥3 波
        self.c.post("/api/wms/config", json={"auto_wave": True, "wave_max_orders": 2})
        oids = [oid] + [self._mk_order(1, [("SKU-T002", 1)]) for _ in range(4)]
        self.assertTrue(wms._job_generate())
        wave_ids = {self._wave_of(o) for o in oids}
        self.assertGreaterEqual(len(wave_ids), 3, "上限 2 时 5 单至少拆 3 波")
        for wid in wave_ids:
            self.assertLessEqual(q("SELECT COUNT(*) n FROM wms_wave_orders WHERE wave_id=?",
                                   (wid,), one=True)["n"], 2)
        # 还原默认策略
        self.c.post("/api/wms/config", json={"wave_max_orders": wms.WAVE_MAX_ORDERS, "auto_wave": True})

    def test_19_short_replen_loop(self):
        # test_16 缺货上报应已自动生成补货任务（存储位 → 拣选位）
        pid = self.__class__.short_pid
        rp = q("""SELECT r.*, lf.ltype ft, lt.ltype tt FROM wms_replens r
                  LEFT JOIN wms_locations lf ON lf.id=r.from_loc
                  LEFT JOIN wms_locations lt ON lt.id=r.to_loc
                  WHERE r.product_id=? AND r.warehouse_id=1 AND r.status='PENDING'""",
                (pid,), one=True)
        self.assertIsNotNone(rp, "缺货上报必须自动生成补货任务")
        self.assertEqual(rp["ft"], "STORE")
        self.assertEqual(rp["tt"], "PICK")
        sku = q("SELECT sku FROM products WHERE id=?", (pid,), one=True)["sku"]
        # 同 SKU 已有待补任务 → 手工重复创建被拒（防重复）
        r = self.c.post("/api/wms/replens/create",
                        json={"sku": sku, "warehouse_id": 1, "qty": 10})
        self.assertEqual(r.status_code, 400)
        # 完成上架：任务 DONE，缺货告警自动确认
        r = self.c.post(f"/api/wms/replens/{rp['id']}/done")
        self.assertTrue(r.json["ok"])
        self.assertEqual(q("SELECT status FROM wms_replens WHERE id=?", (rp["id"],), one=True)["status"], "DONE")
        self.assertEqual(q("""SELECT COUNT(*) n FROM alerts
                              WHERE atype='wms_short' AND status='OPEN' AND title LIKE ?""",
                           (f"%{sku}%",), one=True)["n"], 0, "补货完成应确认对应缺货告警")
        # 幂等完成 + 完成后可再创建
        self.assertTrue(self.c.post(f"/api/wms/replens/{rp['id']}/done").json["ok"])
        r = self.c.post("/api/wms/replens/create",
                        json={"sku": sku, "warehouse_id": 1, "qty": 5})
        self.assertTrue(r.json["ok"])
        self.assertEqual(self.c.post("/api/wms/replens/99999/done").status_code, 404)

    # ------------------------------------------------------------ 库位绑定

    def test_20_location_bind_unbind(self):
        loc = q("SELECT * FROM wms_locations WHERE product_id IS NULL LIMIT 1", one=True) or \
              q("SELECT * FROM wms_locations ORDER BY id DESC LIMIT 1", one=True)
        r = self.c.post(f"/api/wms/locations/{loc['id']}/bind", json={"sku": "SKU-T001"})
        self.assertTrue(r.json["ok"])
        pid = q("SELECT id FROM products WHERE sku='SKU-T001'", one=True)["id"]
        self.assertEqual(q("SELECT product_id FROM wms_locations WHERE id=?", (loc["id"],), one=True)["product_id"], pid)
        r = self.c.post(f"/api/wms/locations/{loc['id']}/bind", json={"sku": "SKU-NOPE"})
        self.assertEqual(r.status_code, 400)
        r = self.c.post(f"/api/wms/locations/{loc['id']}/bind", json={"sku": ""})
        self.assertTrue(r.json["ok"])
        self.assertIsNone(q("SELECT product_id FROM wms_locations WHERE id=?", (loc["id"],), one=True)["product_id"])

    # ------------------------------------------------------------ 盘点

    def test_30_count_diff_adjust_correctness(self):
        # 抽盘美妆类目（与其它用例的库存互不干扰）
        r = self.c.post("/api/wms/counts/create",
                        json={"warehouse_id": 2, "ctype": "PART", "category": "美妆"})
        self.assertTrue(r.json["ok"])
        cid = r.json["id"]
        items = q("SELECT * FROM wms_count_items WHERE count_id=?", (cid,))
        n_cat = q("SELECT COUNT(*) n FROM products WHERE category='美妆'", one=True)["n"]
        self.assertEqual(len(items), n_cat, "抽盘明细必须覆盖类目下全部 SKU")
        for it in items:
            book = q("SELECT qty FROM stocks WHERE product_id=? AND warehouse_id=2",
                     (it["product_id"],), one=True)
            self.assertEqual(it["book_qty"], book["qty"] if book else 0, "账面数量必须快照 stocks.qty")
        tgt = next(i for i in items if i["book_qty"] >= 4)
        # 未录完不允许完成
        rr = self.c.post(f"/api/wms/counts/{cid}/finish")
        self.assertEqual(rr.status_code, 400)
        # 录入：目标 SKU 盘亏 4 件，其余 SKU 无差异
        self.c.post(f"/api/wms/counts/{cid}/record",
                    json={"item_id": tgt["id"], "real_qty": tgt["book_qty"] - 4})
        for it in items:
            if it["id"] != tgt["id"]:
                self.c.post(f"/api/wms/counts/{cid}/record",
                            json={"item_id": it["id"], "real_qty": it["book_qty"]})
        rr = self.c.post(f"/api/wms/counts/{cid}/finish")
        self.assertTrue(rr.json["ok"])
        self.assertEqual(rr.json["n_diff"], 1)
        # 差异报告
        d = self.c.get(f"/api/wms/counts/{cid}").json
        self.assertEqual(d["report"]["n_diff"], 1)
        self.assertEqual(d["report"]["shortage"], 4)
        self.assertEqual(d["report"]["surplus"], 0)
        # 一键调整：stocks 减 4 并写 ADJ 流水，ref='盘点PD-x'
        rr = self.c.post(f"/api/wms/counts/{cid}/adjust")
        self.assertTrue(rr.json["ok"])
        self.assertEqual(rr.json["adjusted"], 1)
        after = q("SELECT qty FROM stocks WHERE product_id=? AND warehouse_id=2",
                  (tgt["product_id"],), one=True)["qty"]
        self.assertEqual(after, tgt["book_qty"] - 4, "调整后账实一致")
        lg = q("SELECT * FROM stock_logs WHERE type='ADJ' AND ref=?", (f"盘点PD-{cid}",))
        self.assertEqual(len(lg), 1)
        self.assertEqual(lg[0]["delta"], -4)
        # 再次调整幂等：不重复扣减、不重复写流水
        rr = self.c.post(f"/api/wms/counts/{cid}/adjust")
        self.assertTrue(rr.json["ok"])
        self.assertEqual(rr.json["adjusted"], 0)
        self.assertEqual(q("SELECT qty FROM stocks WHERE product_id=? AND warehouse_id=2",
                           (tgt["product_id"],), one=True)["qty"], after)
        self.assertEqual(len(q("SELECT * FROM stock_logs WHERE type='ADJ' AND ref=?",
                               (f"盘点PD-{cid}",))), 1)
        # 完成后不允许再录入
        rr = self.c.post(f"/api/wms/counts/{cid}/record",
                         json={"item_id": tgt["id"], "real_qty": 1})
        self.assertEqual(rr.status_code, 400)
        self.__class__.adj_cid = cid
        self.__class__.adj_sku = q("SELECT sku FROM products WHERE id=?",
                                   (tgt["product_id"],), one=True)["sku"]

    def test_31_count_validation(self):
        r = self.c.post("/api/wms/counts/create", json={"warehouse_id": 99, "ctype": "FULL"})
        self.assertEqual(r.status_code, 400)
        r = self.c.post("/api/wms/counts/create",
                        json={"warehouse_id": 1, "ctype": "PART", "category": "不存在的类目"})
        self.assertEqual(r.status_code, 400)
        r = self.c.post("/api/wms/counts/create", json={"warehouse_id": 1, "ctype": "PART"})
        self.assertEqual(r.status_code, 400)
        # 全盘覆盖全部 SKU；负数实盘被拒
        n_prod = q("SELECT COUNT(*) n FROM products", one=True)["n"]
        r = self.c.post("/api/wms/counts/create", json={"warehouse_id": 1, "ctype": "FULL"})
        cid = r.json["id"]
        self.assertEqual(q("SELECT COUNT(*) n FROM wms_count_items WHERE count_id=?",
                           (cid,), one=True)["n"], n_prod)
        it = q("SELECT * FROM wms_count_items WHERE count_id=? LIMIT 1", (cid,), one=True)
        r = self.c.post(f"/api/wms/counts/{cid}/record", json={"item_id": it["id"], "real_qty": -1})
        self.assertEqual(r.status_code, 400)
        # 模拟录入填满剩余
        r = self.c.post(f"/api/wms/counts/{cid}/simulate")
        self.assertTrue(r.json["ok"])
        self.assertEqual(q("SELECT COUNT(*) n FROM wms_count_items WHERE count_id=? AND real_qty IS NULL",
                           (cid,), one=True)["n"], 0)

    def test_32_count_report_text(self):
        cid = self.__class__.adj_cid
        r = self.c.get(f"/api/wms/counts/{cid}/report_text")
        self.assertTrue(r.json["ok"])
        txt = r.json["text"]
        self.assertIn(f"盘点报告 PD-{cid}", txt)
        self.assertIn(self.__class__.adj_sku, txt, "差异 SKU 必须出现在报告中")
        self.assertIn("-4", txt)
        self.assertIn("已按差异修正", txt, "已调整的盘点应注明库存已修正")
        self.assertEqual(self.c.get("/api/wms/counts/99999/report_text").status_code, 404)

    # ------------------------------------------------------------ 仓间调拨

    def test_33_cycle_count_job(self):
        # 今天已有盘点 → 循环抽盘空转（防重复）
        self.assertEqual(wms._job_cycle_count(), 0)
        # 把既有盘点"挪到昨天"并结束进行中的 → 每仓自动创建一单抽盘
        x("""UPDATE wms_counts SET created_at=created_at-86400,
             status=CASE WHEN status='COUNTING' THEN 'DONE' ELSE status END""")
        before = q("SELECT COUNT(*) n FROM wms_counts", one=True)["n"]
        self.assertEqual(wms._job_cycle_count(), 2, "两仓各自动创建一单抽盘")
        news = q("SELECT * FROM wms_counts ORDER BY id DESC LIMIT 2")
        for c in news:
            self.assertEqual(c["ctype"], "PART")
            self.assertTrue(c["category"])
            self.assertGreater(q("SELECT COUNT(*) n FROM wms_count_items WHERE count_id=?",
                                 (c["id"],), one=True)["n"], 0)
        # 再跑一遍：今天已盘，幂等
        self.assertEqual(wms._job_cycle_count(), 0)
        self.assertEqual(q("SELECT COUNT(*) n FROM wms_counts", one=True)["n"], before + 2)

    def test_40_transfer_conservation(self):
        pid = q("SELECT id FROM products WHERE sku='SKU-D201'", one=True)["id"]
        total_before = q("SELECT COALESCE(SUM(qty),0) v FROM stocks WHERE product_id=?", (pid,), one=True)["v"]
        from_before = q("SELECT qty FROM stocks WHERE product_id=? AND warehouse_id=1", (pid,), one=True)["qty"]
        r = self.c.post("/api/wms/transfers/create",
                        json={"sku": "SKU-D201", "from_wh": 1, "to_wh": 2, "qty": 10})
        self.assertTrue(r.json["ok"])
        tid = r.json["id"]
        # 出库：来源仓 -10，总量暂时 -10（在途）
        r = self.c.post(f"/api/wms/transfers/{tid}/out")
        self.assertTrue(r.json["ok"])
        self.assertEqual(q("SELECT qty FROM stocks WHERE product_id=? AND warehouse_id=1",
                           (pid,), one=True)["qty"], from_before - 10)
        self.assertEqual(q("SELECT status FROM wms_transfers WHERE id=?", (tid,), one=True)["status"], "TRANSIT")
        # 重复出库被状态机拒绝，不产生二次扣减（幂等）
        r = self.c.post(f"/api/wms/transfers/{tid}/out")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(q("SELECT qty FROM stocks WHERE product_id=? AND warehouse_id=1",
                           (pid,), one=True)["qty"], from_before - 10)
        # 入库：目标仓 +10，总量守恒
        to_before = q("SELECT qty FROM stocks WHERE product_id=? AND warehouse_id=2", (pid,), one=True)["qty"]
        r = self.c.post(f"/api/wms/transfers/{tid}/in")
        self.assertTrue(r.json["ok"])
        self.assertEqual(q("SELECT qty FROM stocks WHERE product_id=? AND warehouse_id=2",
                           (pid,), one=True)["qty"], to_before + 10)
        total_after = q("SELECT COALESCE(SUM(qty),0) v FROM stocks WHERE product_id=?", (pid,), one=True)["v"]
        self.assertEqual(total_after, total_before, "调拨完成后总库存必须守恒")
        self.assertEqual(q("SELECT status FROM wms_transfers WHERE id=?", (tid,), one=True)["status"], "DONE")
        # 重复入库被拒
        self.assertEqual(self.c.post(f"/api/wms/transfers/{tid}/in").status_code, 400)
        # 库存流水：一出一进，净变动 0
        logs = q("SELECT * FROM stock_logs WHERE ref=? ORDER BY id", (f"调拨TR-{tid}",))
        self.assertEqual([l["type"] for l in logs], ["OUT", "IN"])
        self.assertEqual(sum(l["delta"] for l in logs), 0)

    def test_41_transfer_validation(self):
        r = self.c.post("/api/wms/transfers/create",
                        json={"sku": "SKU-D201", "from_wh": 1, "to_wh": 1, "qty": 5})
        self.assertEqual(r.status_code, 400)
        r = self.c.post("/api/wms/transfers/create",
                        json={"sku": "SKU-D201", "from_wh": 1, "to_wh": 2, "qty": 0})
        self.assertEqual(r.status_code, 400)
        r = self.c.post("/api/wms/transfers/create",
                        json={"sku": "SKU-D201", "from_wh": 1, "to_wh": 2, "qty": 10 ** 6})
        self.assertEqual(r.status_code, 400)
        self.assertIn("不足", r.json["msg"])
        r = self.c.post("/api/wms/transfers/create",
                        json={"sku": "SKU-NOPE", "from_wh": 1, "to_wh": 2, "qty": 1})
        self.assertEqual(r.status_code, 400)
        # 取消：仅 CREATED 可取消，取消后不可出库，库存不变
        pid = q("SELECT id FROM products WHERE sku='SKU-D201'", one=True)["id"]
        before = q("SELECT qty FROM stocks WHERE product_id=? AND warehouse_id=1", (pid,), one=True)["qty"]
        tid = self.c.post("/api/wms/transfers/create",
                          json={"sku": "SKU-D201", "from_wh": 1, "to_wh": 2, "qty": 3}).json["id"]
        self.assertTrue(self.c.post(f"/api/wms/transfers/{tid}/cancel").json["ok"])
        self.assertEqual(q("SELECT status FROM wms_transfers WHERE id=?", (tid,), one=True)["status"],
                         "CANCELLED")
        self.assertTrue(self.c.post(f"/api/wms/transfers/{tid}/cancel").json["ok"])  # 幂等
        self.assertEqual(self.c.post(f"/api/wms/transfers/{tid}/out").status_code, 400)
        self.assertEqual(q("SELECT qty FROM stocks WHERE product_id=? AND warehouse_id=1",
                           (pid,), one=True)["qty"], before, "取消不得动库存")
        # 已完成(DONE)的单不可取消
        done = q("SELECT id FROM wms_transfers WHERE status='DONE' LIMIT 1", one=True)
        self.assertEqual(self.c.post(f"/api/wms/transfers/{done['id']}/cancel").status_code, 400)

    def test_42_transfer_suggest_and_accept(self):
        # 制造两仓失衡：SKU-D202 上海可用 200 vs 广州 5
        pid = q("SELECT id FROM products WHERE sku='SKU-D202'", one=True)["id"]
        x("UPDATE stocks SET qty=200, locked=0 WHERE product_id=? AND warehouse_id=1", (pid,))
        x("UPDATE stocks SET qty=5, locked=0 WHERE product_id=? AND warehouse_id=2", (pid,))
        rows = self.c.get("/api/wms/transfers/suggest").json["rows"]
        s = next((r for r in rows if r["sku"] == "SKU-D202"), None)
        self.assertIsNotNone(s, "严重失衡的 SKU 必须出现在调拨建议中")
        self.assertEqual((s["from_wh"], s["to_wh"]), (1, 2), "从富余仓调向紧缺仓")
        self.assertEqual(s["qty"], (200 - 5) // 3, "建议量 = 差额 1/3")
        # 采纳建议 → 生成标准调拨单
        r = self.c.post("/api/wms/transfers/suggest/accept",
                        json={"product_id": s["product_id"], "from_wh": s["from_wh"],
                              "to_wh": s["to_wh"], "qty": s["qty"]})
        self.assertTrue(r.json["ok"])
        t = q("SELECT * FROM wms_transfers WHERE id=?", (r.json["id"],), one=True)
        self.assertEqual((t["status"], t["qty"]), ("CREATED", s["qty"]))
        # 非法采纳被拒
        self.assertEqual(self.c.post("/api/wms/transfers/suggest/accept",
                                     json={"product_id": 99999, "from_wh": 1, "to_wh": 2,
                                           "qty": 1}).status_code, 400)
        # 两仓调平后该 SKU 不再出现在建议里
        x("UPDATE stocks SET qty=100 WHERE product_id=? AND warehouse_id=1", (pid,))
        x("UPDATE stocks SET qty=100 WHERE product_id=? AND warehouse_id=2", (pid,))
        rows = self.c.get("/api/wms/transfers/suggest").json["rows"]
        self.assertIsNone(next((r for r in rows if r["sku"] == "SKU-D202"), None))

    # ------------------------------------------------------------ 接口面 / 统计

    def test_50_api_surface_and_stats(self):
        for path in ["/wms/stats", "/wms/waves", "/wms/checks", "/wms/locations",
                     "/wms/counts", "/wms/transfers", "/wms/kpi", "/wms/locations/heat",
                     "/wms/replens", "/wms/handovers", "/wms/config", "/wms/stock_logs",
                     "/wms/transfers/suggest"]:
            self.assertEqual(self.c.get("/api" + path).status_code, 200, path)
        s = self.c.get("/api/wms/stats").json
        self.assertGreater(s["waves_today"], 0)
        self.assertEqual(len(s["warehouses"]), 2)
        self.assertIn("美妆", s["categories"])
        self.assertGreaterEqual(s["handover_today"], 1, "test_17 已交接一波")
        self.assertGreaterEqual(s["pickers_on"], 4)
        self.assertEqual(s["transit"], q("SELECT COUNT(*) n FROM wms_transfers WHERE status='TRANSIT'",
                                         one=True)["n"])
        # 库位筛选：类型 / 仅空闲
        picks = self.c.get("/api/wms/locations?warehouse_id=1&ltype=PICK").json["rows"]
        self.assertTrue(picks and all(l["ltype"] == "PICK" and l["warehouse_id"] == 1 for l in picks))
        free = self.c.get("/api/wms/locations?free=1").json["rows"]
        self.assertTrue(all(l["product_id"] is None for l in free))
        # 波次明细接口
        wid = q("SELECT id FROM wms_waves ORDER BY id LIMIT 1", one=True)["id"]
        d = self.c.get(f"/api/wms/waves/{wid}").json
        self.assertIn("tasks", d)
        self.assertEqual(self.c.get("/api/wms/waves/99999").status_code, 404)
        # 定时任务已注册
        self.assertTrue(any(j[0] == "WMS波次生成" for j in wms.JOBS))

    def test_51_kpi_and_heat(self):
        k = self.c.get("/api/wms/kpi").json
        self.assertEqual(len(k["series"]), 12, "波次曲线固定 12 个小时桶")
        self.assertGreater(sum(k["series"]), 0, "本轮生成的波次应落入曲线")
        self.assertGreater(k["picked_today"], 0)
        self.assertGreaterEqual(k["short_today"], 1, "缺货上报应计入 KPI")
        self.assertGreater(k["avg_weight"], 0)
        self.assertTrue(0 <= k["check_rate"] <= 100)
        h = self.c.get("/api/wms/locations/heat").json["rows"]
        self.assertGreaterEqual(len(h), 10, "两仓 × 5 巷道")
        for r in h:
            self.assertLessEqual(r["bound"], r["total"])
            self.assertAlmostEqual(r["rate"], round(r["bound"] * 100.0 / r["total"], 1))
        # 热力中的待拣数与任务表一致
        pend = q("""SELECT COUNT(*) n FROM wms_pick_tasks t
                    JOIN wms_locations l ON l.id=t.location_id WHERE t.status='PENDING'""",
                 one=True)["n"]
        self.assertEqual(sum(r["pending"] for r in h), pend)

    def test_52_pickers_and_assignment(self):
        # 演示数据：拣货员分驻两仓
        pickers = q("SELECT * FROM wms_pickers WHERE active=1")
        self.assertGreaterEqual(len(pickers), 4)
        self.assertEqual({p["warehouse_id"] for p in pickers}, {1, 2}, "两仓都要有拣货员")
        # 每个波次都被指派唯一拣货员，且拣货员与波次同仓
        waves = q("SELECT * FROM wms_waves")
        for w in waves:
            a = q("SELECT * FROM wms_wave_assign WHERE wave_id=?", (w["id"],))
            self.assertEqual(len(a), 1, f"波次 {w['code']} 必须指派 1 名拣货员")
            k = q("SELECT * FROM wms_pickers WHERE id=?", (a[0]["picker_id"],), one=True)
            self.assertEqual(k["warehouse_id"], w["warehouse_id"], "拣货员必须与波次同仓")
        # KPI 拣货员绩效：波次合计 = 全部已指派波次
        k = self.c.get("/api/wms/kpi").json
        self.assertEqual(sum(p["waves"] for p in k["by_picker"]), len(waves))

    def test_53_stock_logs_endpoint(self):
        rows = self.c.get("/api/wms/stock_logs").json["rows"]
        refs = " ".join(r["ref"] for r in rows)
        self.assertIn("调拨TR-", refs, "调拨出入库流水必须可查")
        self.assertIn("盘点PD-", refs, "盘点调整流水必须可查")
        for r in rows:
            self.assertIn(r["type"], ("ADJ", "OUT", "IN"))
            self.assertTrue(r["sku"] and r["wh_name"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
