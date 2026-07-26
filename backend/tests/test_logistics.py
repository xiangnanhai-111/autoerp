"""物流管理模块测试：计价/比价/智能选快递/轨迹/异常监控/分析/鉴权。
运行：cd backend && python -m unittest tests.test_logistics -v
"""
import os, unittest

os.environ["ERP_DB"] = "/tmp/erp_test_logistics.db"
os.environ["ERP_NO_SCHED"] = "1"
os.environ.setdefault("ERP_ADMIN_PASS", "admin123")  # 测试用初始管理密码（走正式环境变量通道）
if os.path.exists("/tmp/erp_test_logistics.db"):
    os.remove("/tmp/erp_test_logistics.db")

from app import create_app  # noqa: E402
from app.db import q, x, now  # noqa: E402
from app.modules import logistics as lg  # noqa: E402

_seq = [0]


def mk_order(region="华东", status="SHIPPED", items=(("SKU-T001", 1),)):
    """构造一笔已发货订单（含明细），返回 order_id。products.weight 默认 0.3kg"""
    _seq[0] += 1
    pno = f"LG-TEST-{_seq[0]:04d}"
    t = now()
    oid = x("""INSERT INTO orders(shop_id,platform_no,buyer,receiver,address,region,amount,status,
               created_at,shipped_at,waybill) VALUES(1,?,?,?,?,?,100,?,?,?,?)""",
            (pno, "测试买家", "测试收件人", f"{region}测试地址一号", region, status, t, t, f"WB{_seq[0]:08d}"))
    for sku, qty in items:
        p = q("SELECT id, price FROM products WHERE sku=?", (sku,), one=True)
        x("INSERT INTO order_items(order_id,product_id,qty,price) VALUES(?,?,?,?)",
          (oid, p["id"], qty, p["price"]))
    return oid


def mk_shipment(carrier_code="ZTO", created_ago=0, node_ago=0, node_idx=1, status="IN_TRANSIT"):
    """直接构造一个包裹（不经过订单），用于异常监控测试"""
    _seq[0] += 1
    cid = q("SELECT id FROM logistics_carriers WHERE code=?", (carrier_code,), one=True)["id"]
    t = now()
    return x("""INSERT INTO logistics_shipments(order_id,waybill,carrier_id,region,bill_weight,fee,
                eta_hours,status,node_idx,node_at,created_at)
                VALUES(?,?,?,'华东',1.0,6.0,48,?,?,?,?)""",
             (900000 + _seq[0], f"EXWB{_seq[0]:06d}", cid, status, node_idx,
              t - node_ago, t - created_ago))


class TestLogistics(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(start_scheduler=False)
        cls.c = cls.app.test_client()
        cls.c.post("/api/login", json={"username": "admin", "password": "admin123"})

    # ---------------- 鉴权 ----------------
    def test_01_auth(self):
        anon = self.app.test_client()
        for path in ["/api/logistics/stats", "/api/logistics/carriers", "/api/logistics/shipments"]:
            self.assertEqual(anon.get(path).status_code, 401, path)
        self.assertEqual(anon.post("/api/logistics/quote", json={"weight": 1}).status_code, 401)
        self.assertEqual(self.c.get("/api/logistics/stats").status_code, 200)

    # ---------------- 计价：首重/续重边界 ----------------
    def test_02_fee_boundaries(self):
        rule = q("""SELECT r.* FROM logistics_freight_rules r JOIN logistics_carriers c ON c.id=r.carrier_id
                    WHERE c.code='ZTO' AND r.region='华东'""", one=True)
        # 种子：首重 1kg/6 元，续重 1kg/2 元
        self.assertEqual(lg.calc_fee(rule, 0.5), 6.0)    # 不足首重按首重
        self.assertEqual(lg.calc_fee(rule, 1.0), 6.0)    # 恰好首重（边界）
        self.assertEqual(lg.calc_fee(rule, 1.05), 8.0)   # 刚超首重进 1 个续重单位
        self.assertEqual(lg.calc_fee(rule, 2.0), 8.0)    # 恰好 1 个续重单位（边界）
        self.assertEqual(lg.calc_fee(rule, 2.3), 10.0)   # 进入第 2 个续重单位
        self.assertEqual(lg.bill_weight_of(0.31), 0.4)   # 计费重向上取整到 0.1kg
        self.assertEqual(lg.bill_weight_of(0.3), 0.3)

    # ---------------- 计价：不同区域费率不同 ----------------
    def test_03_region_pricing(self):
        east = self.c.post("/api/logistics/quote", json={"weight": 1, "region": "华东"}).json
        sw = self.c.post("/api/logistics/quote", json={"weight": 1, "region": "西南"}).json
        self.assertTrue(east["ok"] and sw["ok"])
        fee_e = {r["code"]: r["fee"] for r in east["rows"]}
        fee_s = {r["code"]: r["fee"] for r in sw["rows"]}
        self.assertEqual(fee_e["ZTO"], 6.0)
        self.assertEqual(fee_s["ZTO"], 9.0)  # 西南更贵
        bad = self.c.post("/api/logistics/quote", json={"weight": 1, "region": "东北"}).json
        self.assertFalse(bad["ok"])  # 非法区域被拒绝

    # ---------------- 比价：报价升序、最便宜正确 ----------------
    def test_04_quote_compare(self):
        r = self.c.post("/api/logistics/quote", json={"weight": 1.0, "region": "华东"}).json
        fees = [a["fee"] for a in r["rows"]]
        self.assertEqual(fees, sorted(fees))                      # 报价从低到高
        self.assertEqual(len(r["rows"]), 5)                       # 5 家承运商都参与
        self.assertEqual(r["rows"][0]["code"], "YTO")             # 华东 1kg 最便宜为圆通 5.5
        self.assertEqual(r["rows"][0]["fee"], 5.5)

    # ---------------- 智能选快递：默认最便宜 ----------------
    def test_05_assign_cheapest(self):
        oid = mk_order(region="华东", items=(("SKU-T001", 1),))     # 0.3kg
        n = lg.assign_shipments()
        self.assertGreaterEqual(n, 1)
        s = q("""SELECT s.*, c.code FROM logistics_shipments s
                 JOIN logistics_carriers c ON c.id=s.carrier_id WHERE s.order_id=?""", (oid,), one=True)
        self.assertIsNotNone(s)
        self.assertEqual(s["code"], "YTO")                        # 最便宜承运商
        self.assertEqual(s["bill_weight"], 0.3)
        self.assertEqual(s["fee"], 5.5)                           # 首重内
        self.assertEqual(s["status"], "IN_TRANSIT")
        tracks = q("SELECT * FROM logistics_tracks WHERE shipment_id=?", (s["id"],))
        self.assertEqual([t["node"] for t in tracks], ["揽收"])    # 初始轨迹为揽收
        lg.assign_shipments()                                     # 幂等：再跑不重复补记
        self.assertEqual(q("SELECT COUNT(*) n FROM logistics_shipments WHERE order_id=?",
                           (oid,), one=True)["n"], 1)

    # ---------------- 智能选快递：续重计费 + 时效优先策略 ----------------
    def test_06_assign_fastest_and_cont_weight(self):
        oid = mk_order(region="华东", items=(("SKU-T001", 4),))     # 1.2kg，进续重
        lg.assign_shipments()
        s = q("""SELECT s.*, c.code FROM logistics_shipments s
                 JOIN logistics_carriers c ON c.id=s.carrier_id WHERE s.order_id=?""", (oid,), one=True)
        self.assertEqual(s["code"], "YTO")
        self.assertEqual(s["fee"], 7.7)                           # 5.5 + 1×2.2 续重
        r = self.c.post("/api/logistics/config", json={"mode": "fastest"}).json
        self.assertTrue(r["ok"])
        oid2 = mk_order(region="华东")
        lg.assign_shipments()
        s2 = q("""SELECT s.*, c.code FROM logistics_shipments s
                  JOIN logistics_carriers c ON c.id=s.carrier_id WHERE s.order_id=?""", (oid2,), one=True)
        self.assertEqual(s2["code"], "SF")                        # 时效优先 → 顺丰 24h
        self.assertEqual(s2["fee"], 13.0)
        self.c.post("/api/logistics/config", json={"mode": "cheapest"})

    # ---------------- 承运商停用后不参与选择 ----------------
    def test_07_disabled_carrier_excluded(self):
        yto = q("SELECT id FROM logistics_carriers WHERE code='YTO'", one=True)["id"]
        r = self.c.post(f"/api/logistics/carriers/{yto}/toggle").json
        self.assertTrue(r["ok"] and r["enabled"] == 0)
        codes = [a["code"] for a in self.c.post("/api/logistics/quote",
                 json={"weight": 1, "region": "华东"}).json["rows"]]
        self.assertNotIn("YTO", codes)                            # 停用后不参与比价
        oid = mk_order(region="华东")
        lg.assign_shipments()
        s = q("""SELECT c.code FROM logistics_shipments s
                 JOIN logistics_carriers c ON c.id=s.carrier_id WHERE s.order_id=?""", (oid,), one=True)
        self.assertEqual(s["code"], "ZTO")                        # 顺位第二便宜 6.0
        self.c.post(f"/api/logistics/carriers/{yto}/toggle")      # 恢复启用

    # ---------------- 轨迹推进顺序 ----------------
    def test_08_track_progress_order(self):
        oid = mk_order(region="华南")
        lg.assign_shipments()
        s = q("SELECT * FROM logistics_shipments WHERE order_id=?", (oid,), one=True)
        for _ in range(6):  # 每轮把当前节点时间回拨，推进到下一节点
            x("UPDATE logistics_shipments SET node_at=? WHERE id=?", (now() - 999, s["id"]))
            lg.advance_tracks()
        s2 = q("SELECT * FROM logistics_shipments WHERE id=?", (s["id"],), one=True)
        self.assertEqual(s2["status"], "SIGNED")
        self.assertIsNotNone(s2["signed_at"])
        self.assertEqual(s2["node_idx"], len(lg.STAGES) - 1)
        tracks = q("SELECT node, ts FROM logistics_tracks WHERE shipment_id=? ORDER BY ts, id", (s["id"],))
        self.assertEqual([t["node"] for t in tracks], lg.STAGES)  # 揽收→干线→网点→派送→签收
        ts = [t["ts"] for t in tracks]
        self.assertEqual(ts, sorted(ts))                          # 时间单调不减
        lg.advance_tracks()                                       # 已签收不再推进
        self.assertEqual(q("SELECT COUNT(*) n FROM logistics_tracks WHERE shipment_id=?",
                           (s["id"],), one=True)["n"], len(lg.STAGES))

    # ---------------- 滞留判定 + 写 alerts ----------------
    def test_09_stall_detection(self):
        sid = mk_shipment(created_ago=300, node_ago=300, node_idx=1)  # 干线节点停 300s > 阈值 180s
        before = q("SELECT COUNT(*) n FROM alerts WHERE atype='logistics'", one=True)["n"]
        n = lg.monitor_exceptions()
        self.assertGreaterEqual(n, 1)
        s = q("SELECT * FROM logistics_shipments WHERE id=?", (sid,), one=True)
        self.assertEqual(s["status"], "EXCEPTION")
        self.assertIn("滞留", s["exception_reason"])
        after = q("SELECT COUNT(*) n FROM alerts WHERE atype='logistics'", one=True)["n"]
        self.assertEqual(after, before + n)                       # 异常同步写入 alerts
        lg.monitor_exceptions()                                   # 幂等：不重复告警
        self.assertEqual(q("SELECT COUNT(*) n FROM alerts WHERE atype='logistics'", one=True)["n"], after)

    # ---------------- 超时未签收判定 ----------------
    def test_10_timeout_detection(self):
        sid = mk_shipment(created_ago=1000, node_ago=10, node_idx=2)  # 在途 1000s > 阈值 900s
        lg.monitor_exceptions()
        s = q("SELECT * FROM logistics_shipments WHERE id=?", (sid,), one=True)
        self.assertEqual(s["status"], "EXCEPTION")
        self.assertIn("超时未签收", s["exception_reason"])
        a = q("""SELECT * FROM alerts WHERE atype='logistics' AND detail LIKE '%超时未签收%'
                 ORDER BY id DESC LIMIT 1""", one=True)
        self.assertIsNotNone(a)
        self.assertEqual(a["level"], "HIGH")

    # ---------------- 催单处理标记 ----------------
    def test_11_urge(self):
        s = q("SELECT * FROM logistics_shipments WHERE status='EXCEPTION' LIMIT 1", one=True)
        r = self.c.post(f"/api/logistics/shipments/{s['id']}/urge").json
        self.assertTrue(r["ok"])
        self.assertEqual(q("SELECT urged FROM logistics_shipments WHERE id=?",
                           (s["id"],), one=True)["urged"], 1)
        ok = mk_shipment(node_idx=0)                              # 非异常包裹不可催单
        self.assertFalse(self.c.post(f"/api/logistics/shipments/{ok}/urge").json["ok"])

    # ---------------- 时效统计与物流分析 ----------------
    def test_12_analysis(self):
        d = self.c.get("/api/logistics/analysis").json
        self.assertGreaterEqual(len(d["by_carrier"]), 5)
        total = sum(r["n"] for r in d["by_carrier"])
        self.assertGreater(total, 0)
        signed = [r for r in d["by_carrier"] if r["signed"]]
        self.assertTrue(signed)
        self.assertIsNotNone(signed[0]["avg_min"])                # 平均时效已统计
        exed = [r for r in d["by_carrier"] if r["ex"]]
        self.assertTrue(exed and exed[0]["ex_rate"] > 0)          # 异常率已统计
        self.assertGreater(d["summary"]["total_fee"], 0)          # 运费总支出
        self.assertGreater(d["summary"]["avg_fee"], 0)            # 单均运费
        regions = [r["region"] for r in d["by_region"]]
        self.assertIn("华东", regions)                             # 区域时效热度表
        st = self.c.get("/api/logistics/stats").json
        self.assertGreaterEqual(st["signed_today"], 1)
        self.assertGreater(st["total_fee"], 0)

    # ---------------- 承运商增删改 ----------------
    def test_13_carrier_crud(self):
        r = self.c.post("/api/logistics/carriers", json={"code": "dbl", "name": "德邦快递", "avg_hours": 60}).json
        self.assertTrue(r["ok"])
        cid = r["id"]
        self.assertFalse(self.c.post("/api/logistics/carriers",
                                     json={"code": "DBL", "name": "重复"}).json["ok"])  # 编码唯一
        self.assertTrue(self.c.post(f"/api/logistics/carriers/{cid}",
                                    json={"name": "德邦大件", "avg_hours": 55}).json["ok"])
        c = q("SELECT * FROM logistics_carriers WHERE id=?", (cid,), one=True)
        self.assertEqual((c["name"], c["avg_hours"]), ("德邦大件", 55.0))
        self.assertTrue(self.c.post(f"/api/logistics/carriers/{cid}/delete").json["ok"])
        self.assertIsNone(q("SELECT id FROM logistics_carriers WHERE id=?", (cid,), one=True))
        yto = q("SELECT id FROM logistics_carriers WHERE code='YTO'", one=True)["id"]
        self.assertFalse(self.c.post(f"/api/logistics/carriers/{yto}/delete").json["ok"])  # 有包裹禁删

    # ---------------- 运费模板编辑立即影响比价 ----------------
    def test_14_freight_edit(self):
        zto = q("SELECT id FROM logistics_carriers WHERE code='ZTO'", one=True)["id"]
        r = self.c.post("/api/logistics/freight/save", json={
            "carrier_id": zto, "region": "华东",
            "first_weight": 1, "first_fee": 3.0, "cont_weight": 1, "cont_fee": 2.0}).json
        self.assertTrue(r["ok"])
        best = self.c.post("/api/logistics/quote", json={"weight": 1, "region": "华东"}).json["rows"][0]
        self.assertEqual((best["code"], best["fee"]), ("ZTO", 3.0))  # 改价后中通成为最便宜
        bad = self.c.post("/api/logistics/freight/save", json={
            "carrier_id": zto, "region": "华东", "first_weight": 0,
            "first_fee": 3, "cont_weight": 1, "cont_fee": 2}).json
        self.assertFalse(bad["ok"])                               # 非法参数被拒绝
        self.c.post("/api/logistics/freight/save", json={          # 还原种子价
            "carrier_id": zto, "region": "华东",
            "first_weight": 1, "first_fee": 6.0, "cont_weight": 1, "cont_fee": 2.0})


    # ---------------- 地址区域解析兜底 ----------------
    def test_15_infer_region(self):
        self.assertEqual(lg.infer_region("浙江省杭州市西湖区文一西路 100 号"), "华东")
        self.assertEqual(lg.infer_region("广东省深圳市南山区科技园 3 栋"), "华南")
        self.assertEqual(lg.infer_region("北京市朝阳区建国路 88 号院"), "华北")
        self.assertEqual(lg.infer_region("重庆市渝北区龙溪街道 5 号"), "西南")
        self.assertEqual(lg.infer_region("火星基地一号仓"), "华东")   # 未命中默认华东
        self.assertEqual(lg.infer_region(None), "华东")
        # 订单 region 非法时，assign 按地址解析入西南
        oid = mk_order(region="东北")
        x("UPDATE orders SET region='东北', address='四川省成都市高新区天府大道 1 号' WHERE id=?", (oid,))
        lg.assign_shipments()
        s = q("SELECT region FROM logistics_shipments WHERE order_id=?", (oid,), one=True)
        self.assertEqual(s["region"], "西南")

    # ---------------- 批量催单 + 异常恢复在途 ----------------
    def test_16_urge_all_and_resume(self):
        s1 = mk_shipment(created_ago=10, node_ago=10, node_idx=1, status="EXCEPTION")
        s2 = mk_shipment(created_ago=10, node_ago=10, node_idx=2, status="EXCEPTION")
        r = self.c.post("/api/logistics/exceptions/urge_all").json
        self.assertTrue(r["ok"])
        self.assertGreaterEqual(r["n"], 2)
        for sid in (s1, s2):
            self.assertEqual(q("SELECT urged FROM logistics_shipments WHERE id=?", (sid,), one=True)["urged"], 1)
        self.assertEqual(self.c.post("/api/logistics/exceptions/urge_all").json["n"], 0)  # 幂等
        r2 = self.c.post(f"/api/logistics/shipments/{s1}/resume").json
        self.assertTrue(r2["ok"])
        s = q("SELECT * FROM logistics_shipments WHERE id=?", (s1,), one=True)
        self.assertEqual(s["status"], "IN_TRANSIT")
        self.assertIsNone(s["exception_reason"])
        tk = q("SELECT node FROM logistics_tracks WHERE shipment_id=? ORDER BY id DESC LIMIT 1", (s1,), one=True)
        self.assertEqual(tk["node"], "异常恢复")
        self.assertFalse(self.c.post(f"/api/logistics/shipments/{s1}/resume").json["ok"])  # 非异常不可恢复

    # ---------------- CSV 导出 ----------------
    def test_17_export_csv(self):
        r = self.c.get("/api/logistics/export").json
        self.assertTrue(r["ok"])
        self.assertGreater(r["n"], 0)
        lines = r["csv"].split("\n")
        self.assertIn("运单号", lines[0])
        self.assertEqual(len(lines), r["n"] + 1)                  # 表头 + 数据行
        self.assertEqual(len(lines[1].split(",")), len(lines[0].split(",")))  # 列数对齐
        ex = self.c.get("/api/logistics/export?status=EXCEPTION").json
        self.assertTrue(all("异常" in ln or "运单号" in ln for ln in ex["csv"].split("\n")))

    # ---------------- 趋势 / 矩阵 / 覆盖 / 日运费 ----------------
    def test_18_trend_matrix_coverage(self):
        tr = self.c.get("/api/logistics/trend").json
        self.assertEqual(len(tr["shipped"]), tr["window_min"])
        self.assertEqual(len(tr["signed"]), tr["window_min"])
        self.assertGreater(sum(tr["shipped"]), 0)                 # 刚发的包裹计入曲线
        m = self.c.get("/api/logistics/matrix").json
        self.assertEqual(m["regions"], lg.REGIONS)
        self.assertTrue(any(v["n"] > 0 for v in m["cells"].values()))
        cov = self.c.get("/api/logistics/coverage").json
        self.assertTrue(cov["ok_all"])                            # 种子模板全区域覆盖
        cd = self.c.get("/api/logistics/cost_daily").json
        self.assertTrue(cd["rows"])
        today = cd["rows"][0]
        self.assertGreater(today["fee"], 0)
        self.assertAlmostEqual(today["avg_fee"], round(today["fee"] / today["n"], 2))

    # ---------------- 新承运商无模板不参与比价 + 覆盖检查提示 ----------------
    def test_19_coverage_gap(self):
        r = self.c.post("/api/logistics/carriers", json={"code": "YMD", "name": "韵达速递", "avg_hours": 50}).json
        self.assertTrue(r["ok"])
        cid = r["id"]
        cov = self.c.get("/api/logistics/coverage").json
        gap = [g for g in cov["rows"] if g["carrier_id"] == cid]
        self.assertTrue(gap and set(gap[0]["regions"]) == set(lg.REGIONS))   # 4 区域全缺
        codes = [a["code"] for a in self.c.post("/api/logistics/quote",
                 json={"weight": 1, "region": "华东"}).json["rows"]]
        self.assertNotIn("YMD", codes)                            # 无模板不参与比价
        self.c.post(f"/api/logistics/carriers/{cid}/delete")

    # ---------------- 电子面单预览 ----------------
    def test_20_waybill_preview(self):
        s = q("""SELECT s.id, s.waybill FROM logistics_shipments s
                 JOIN orders o ON o.id=s.order_id LIMIT 1""", one=True)
        d = self.c.get(f"/api/logistics/waybill/{s['id']}").json
        self.assertTrue(d["ok"])
        self.assertEqual(d["waybill"], s["waybill"])
        self.assertIn(s["waybill"], d["html"])                    # 面单含运单号
        self.assertIn("收件", d["html"])
        self.assertEqual(self.c.get("/api/logistics/waybill/999999").status_code, 404)

    # ---------------- 时效达成率 ----------------
    def test_21_ontime_rate(self):
        d = self.c.get("/api/logistics/analysis").json
        signed = [r for r in d["by_carrier"] if r["signed"]]
        self.assertTrue(signed)
        for r in signed:
            self.assertIsNotNone(r["ontime_rate"])
            self.assertTrue(0 <= r["ontime_rate"] <= 100)
        # 测试签收都在秒级完成（演示换算 1 分≈1 小时，远小于标称时效）→ 达成率 100%
        self.assertEqual(signed[0]["ontime_rate"], 100.0)


    # ---------------- 电子面单号段顺序取号 ----------------
    def test_22_waybill_pool_allocation(self):
        pool = q("""SELECT p.* FROM logistics_waybill_pools p
                    JOIN logistics_carriers c ON c.id=p.carrier_id WHERE c.code='YTO'""", one=True)
        self.assertIsNotNone(pool)
        expect_no = pool["next_no"]
        oid = mk_order(region="华东")                             # 最便宜 → 圆通
        lg.assign_shipments()
        s = q("SELECT waybill FROM logistics_shipments WHERE order_id=?", (oid,), one=True)
        self.assertEqual(s["waybill"], f"{pool['prefix']}{expect_no}")   # 号段顺序取号
        p2 = q("SELECT next_no FROM logistics_waybill_pools WHERE id=?", (pool["id"],), one=True)
        self.assertEqual(p2["next_no"], expect_no + 1)

    # ---------------- 号段耗尽：告警 + 回退临时单号 ----------------
    def test_23_pool_exhaustion(self):
        r = self.c.post("/api/logistics/carriers", json={"code": "TT", "name": "天天快递", "avg_hours": 55}).json
        cid = r["id"]
        self.c.post("/api/logistics/freight/save", json={          # 华东超低价，确保被选中
            "carrier_id": cid, "region": "华东",
            "first_weight": 1, "first_fee": 1.0, "cont_weight": 1, "cont_fee": 1.0})
        self.c.post("/api/logistics/pools", json={"carrier_id": cid, "prefix": "TT",
                                                  "start_no": 555000, "count": 1})   # 仅 1 个单号
        o1, o2 = mk_order(region="华东"), mk_order(region="华东")
        lg.assign_shipments()
        s1 = q("SELECT waybill FROM logistics_shipments WHERE order_id=?", (o1,), one=True)
        s2 = q("SELECT waybill FROM logistics_shipments WHERE order_id=?", (o2,), one=True)
        self.assertEqual(s1["waybill"], "TT555000")               # 用掉唯一号
        self.assertTrue(s2["waybill"].startswith("TT"))           # 耗尽后回退临时单号
        self.assertNotEqual(s2["waybill"], "TT555000")
        a = q("SELECT * FROM alerts WHERE atype='logistics' AND title LIKE '%号段已耗尽%'", one=True)
        self.assertIsNotNone(a)                                   # 耗尽自动告警
        self.assertEqual(a["level"], "HIGH")
        self.c.post(f"/api/logistics/carriers/{cid}/toggle")      # 停用，避免影响后续选择

    # ---------------- 区域指定承运商优先于比价策略 ----------------
    def test_24_region_pref(self):
        self.assertFalse(self.c.post("/api/logistics/config",
                                     json={"region_pref": {"东北": "SF"}}).json["ok"])   # 非法区域
        self.assertFalse(self.c.post("/api/logistics/config",
                                     json={"region_pref": {"华东": "XXX"}}).json["ok"])  # 编码不存在
        self.assertTrue(self.c.post("/api/logistics/config",
                                    json={"region_pref": {"华东": "EMS"}}).json["ok"])
        oid = mk_order(region="华东")
        lg.assign_shipments()
        s = q("""SELECT c.code, s.fee FROM logistics_shipments s
                 JOIN logistics_carriers c ON c.id=s.carrier_id WHERE s.order_id=?""", (oid,), one=True)
        self.assertEqual(s["code"], "EMS")                        # 指定承运商生效（非最便宜）
        self.assertEqual(s["fee"], 8.0)
        ems = q("SELECT id FROM logistics_carriers WHERE code='EMS'", one=True)["id"]
        self.c.post(f"/api/logistics/carriers/{ems}/toggle")      # 停用指定承运商
        oid2 = mk_order(region="华东")
        lg.assign_shipments()
        s2 = q("""SELECT c.code FROM logistics_shipments s
                  JOIN logistics_carriers c ON c.id=s.carrier_id WHERE s.order_id=?""", (oid2,), one=True)
        self.assertEqual(s2["code"], "YTO")                       # 指定不可用时回落到比价
        self.c.post(f"/api/logistics/carriers/{ems}/toggle")
        self.c.post("/api/logistics/config", json={"region_pref": {}})   # 清空指定

    # ---------------- 理赔闭环：发起→赔付→冲抵运费成本 ----------------
    def test_25_claims(self):
        sid = mk_shipment(status="EXCEPTION", node_idx=2)         # fee=6.0，无关联真实订单 → 上限 6.0
        ok_ship = mk_shipment(status="IN_TRANSIT", node_idx=1)
        self.assertFalse(self.c.post("/api/logistics/claims",
                                     json={"shipment_id": ok_ship, "amount": 5}).json["ok"])  # 非异常不可理赔
        self.assertFalse(self.c.post("/api/logistics/claims",
                                     json={"shipment_id": sid, "amount": 100}).json["ok"])    # 超上限
        r = self.c.post("/api/logistics/claims",
                        json={"shipment_id": sid, "amount": 5, "reason": "包裹丢失"}).json
        self.assertTrue(r["ok"])
        self.assertFalse(self.c.post("/api/logistics/claims",
                                     json={"shipment_id": sid, "amount": 3}).json["ok"])      # 重复待处理
        self.assertTrue(self.c.post(f"/api/logistics/claims/{r['id']}/approve").json["ok"])
        self.assertFalse(self.c.post(f"/api/logistics/claims/{r['id']}/approve").json["ok"])  # 不可重复处理
        cl = q("SELECT * FROM logistics_claims WHERE id=?", (r["id"],), one=True)
        self.assertEqual(cl["status"], "APPROVED")
        self.assertIsNotNone(cl["resolved_at"])
        d = self.c.get("/api/logistics/analysis").json["summary"]
        self.assertGreaterEqual(d["claims_total"], 5.0)           # 赔付计入分析
        self.assertAlmostEqual(d["net_fee"], round(d["total_fee"] - d["claims_total"], 2))
        rows = self.c.get("/api/logistics/claims").json["rows"]
        self.assertTrue(any(c["id"] == r["id"] and c["status"] == "APPROVED" for c in rows))

    # ---------------- 号段管理接口 ----------------
    def test_26_pools_api(self):
        rows = self.c.get("/api/logistics/pools").json["rows"]
        self.assertGreaterEqual(len(rows), 5)                     # 种子：每家承运商一个号段
        for p in rows:
            self.assertEqual(p["total"], p["end_no"] - p["start_no"] + 1)
            self.assertGreaterEqual(p["remaining"], 0)
        self.assertFalse(self.c.post("/api/logistics/pools",
                                     json={"carrier_id": rows[0]["carrier_id"],
                                           "start_no": 1, "count": 0}).json["ok"])   # 数量非法
        self.assertFalse(self.c.post("/api/logistics/pools",
                                     json={"carrier_id": 99999, "start_no": 1, "count": 10}).json["ok"])
        r = self.c.post("/api/logistics/pools", json={"carrier_id": rows[0]["carrier_id"],
                                                      "prefix": "NEW", "start_no": 800000, "count": 500}).json
        self.assertTrue(r["ok"])
        p = q("SELECT * FROM logistics_waybill_pools WHERE id=?", (r["id"],), one=True)
        self.assertEqual((p["start_no"], p["end_no"], p["next_no"]), (800000, 800499, 800000))


    # ---------------- 揽收交接单 ----------------
    def test_27_pickup_batches(self):
        r = self.c.post("/api/logistics/batches/generate").json
        self.assertTrue(r["ok"])
        self.assertGreater(r["n"], 0)                             # 按承运商归集出交接单
        total_in_batch = q("SELECT COUNT(*) n FROM logistics_batch_items", one=True)["n"]
        total_ship = q("SELECT COUNT(*) n FROM logistics_shipments", one=True)["n"]
        self.assertEqual(total_in_batch, total_ship)              # 全部包裹均已交接
        r2 = self.c.post("/api/logistics/batches/generate").json
        self.assertEqual(r2["n"], 0)                              # 幂等：无新包裹不重复生成
        b = self.c.get("/api/logistics/batches").json["rows"][0]
        d = self.c.get(f"/api/logistics/batches/{b['id']}").json
        self.assertTrue(d["ok"])
        self.assertEqual(len(d["items"]), d["batch"]["n"])        # 明细数与单头一致
        self.assertAlmostEqual(d["batch"]["total_fee"],
                               round(sum(i["fee"] for i in d["items"]), 2))
        oid = mk_order(region="华北")                              # 新包裹 → 只归集增量
        lg.assign_shipments()
        r3 = self.c.post("/api/logistics/batches/generate").json
        self.assertEqual(r3["n"], 1)
        self.assertEqual(self.c.get("/api/logistics/batches/99999").status_code, 404)

    # ---------------- 运费对账：匹配/差异判定 ----------------
    def test_28_bill_reconcile(self):
        s_ok = mk_shipment(node_idx=4, status="SIGNED")
        s_bad = mk_shipment(node_idx=4, status="SIGNED")
        self.assertEqual(lg.reconcile_shipment(s_ok, 6.0, 6.0), "MATCH")
        before = q("SELECT COUNT(*) n FROM alerts WHERE title LIKE '%运费对账差异%'", one=True)["n"]
        self.assertEqual(lg.reconcile_shipment(s_bad, 6.0, 8.0), "DIFF")   # 承运商超收 2 元
        after = q("SELECT COUNT(*) n FROM alerts WHERE title LIKE '%运费对账差异%'", one=True)["n"]
        self.assertEqual(after, before + 1)                       # 差异写告警
        self.assertIsNone(lg.reconcile_shipment(s_bad, 6.0, 8.0))  # 幂等：同票不重复核对
        bc = q("SELECT * FROM logistics_bill_checks WHERE shipment_id=?", (s_bad,), one=True)
        self.assertEqual((bc["status"], bc["diff"]), ("DIFF", 2.0))
        lg.reconcile_bills()                                      # 定时任务覆盖全部已签收
        unchecked = q("""SELECT COUNT(*) n FROM logistics_shipments s WHERE s.status='SIGNED'
                         AND NOT EXISTS(SELECT 1 FROM logistics_bill_checks b
                                        WHERE b.shipment_id=s.id)""", one=True)["n"]
        self.assertEqual(unchecked, 0)
        d = self.c.get("/api/logistics/bill_checks").json
        self.assertGreaterEqual(d["summary"]["diff_n"], 1)
        self.assertEqual(d["rows"][0]["status"], "DIFF")          # 差异票置顶展示

    # ---------------- 运营洞察 + 区域化轨迹文案 ----------------
    def test_29a_insights_and_hub_info(self):
        d = self.c.get("/api/logistics/insights").json
        total_ship = q("SELECT COUNT(*) n FROM logistics_shipments", one=True)["n"]
        self.assertEqual(d["total"], total_ship)
        self.assertEqual(sum(b["n"] for b in d["weight_dist"]), total_ship)  # 重量桶完整覆盖
        ex_n = q("SELECT COUNT(*) n FROM logistics_shipments WHERE status='EXCEPTION'", one=True)["n"]
        self.assertEqual(sum(r["n"] for r in d["ex_reasons"]), ex_n)         # 异常原因分布对得上
        moving = q("""SELECT COUNT(*) n FROM logistics_shipments
                      WHERE status IN ('IN_TRANSIT','EXCEPTION')""", one=True)["n"]
        self.assertEqual(sum(r["n"] for r in d["node_dist"]), moving)        # 在途节点分布对得上
        tk = q("""SELECT t.info FROM logistics_tracks t
                  JOIN logistics_shipments s ON s.id=t.shipment_id
                  WHERE t.node='干线运输' AND s.region='华南' LIMIT 1""", one=True)
        if tk:  # 华南干线轨迹应带广州白云分拨中心
            self.assertIn("广州白云", tk["info"])

    # ---------------- 物流日报 ----------------
    def test_29_daily_report(self):
        d = self.c.get("/api/logistics/daily_report").json
        self.assertTrue(d["text"].startswith("【物流日报】"))
        self.assertGreater(d["shipped"], 0)
        self.assertGreater(d["fee"], 0)
        self.assertGreaterEqual(d["signed"], 1)
        self.assertIn("主力承运商", d["text"])


    # ---------------- 列表筛选与分页 ----------------
    def test_30_shipment_filters(self):
        one = q("SELECT * FROM logistics_shipments ORDER BY id DESC LIMIT 1", one=True)
        d = self.c.get(f"/api/logistics/shipments?kw={one['waybill']}").json
        self.assertEqual(d["total"], 1)                            # 精确搜运单号
        self.assertEqual(d["rows"][0]["waybill"], one["waybill"])
        d2 = self.c.get("/api/logistics/shipments?status=SIGNED").json
        self.assertTrue(all(r["status"] == "SIGNED" for r in d2["rows"]))
        d3 = self.c.get(f"/api/logistics/shipments?carrier={one['carrier_id']}").json
        self.assertTrue(all(r["carrier_code"] for r in d3["rows"]))
        self.assertTrue(all(r["carrier_id"] == one["carrier_id"] for r in d3["rows"]))
        d4 = self.c.get("/api/logistics/shipments?page=1").json
        self.assertLessEqual(len(d4["rows"]), d4["size"])          # 分页尺寸
        self.assertGreaterEqual(d4["total"], len(d4["rows"]))

    # ---------------- 按订单联查运费（成本分析出口） ----------------
    def test_30a_shipment_by_order(self):
        s = q("""SELECT s.order_id, s.fee FROM logistics_shipments s
                 JOIN orders o ON o.id=s.order_id LIMIT 1""", one=True)
        d = self.c.get(f"/api/logistics/shipments/by_order/{s['order_id']}").json
        self.assertTrue(d["ok"])
        self.assertEqual(d["freight_cost"], s["fee"])              # 订单级运费成本可联查
        self.assertIn("node", d["shipment"])
        self.assertFalse(self.c.get("/api/logistics/shipments/by_order/999999").json["ok"])

    # ---------------- 看板卡片一致性 ----------------
    def test_31_stats_consistency(self):
        st = self.c.get("/api/logistics/stats").json
        n_it = q("SELECT COUNT(*) n FROM logistics_shipments WHERE status='IN_TRANSIT'", one=True)["n"]
        n_ex = q("SELECT COUNT(*) n FROM logistics_shipments WHERE status='EXCEPTION'", one=True)["n"]
        self.assertEqual(st["in_transit"], n_it + n_ex)            # 在途卡片含异常件
        self.assertEqual(st["exceptions"], n_ex)
        fee = q("SELECT COALESCE(SUM(fee),0) v, COUNT(*) n FROM logistics_shipments", one=True)
        self.assertAlmostEqual(st["total_fee"], round(fee["v"], 2))
        self.assertAlmostEqual(st["avg_fee"], round(fee["v"] / fee["n"], 2))

    # ---------------- 配置持久化与校验 ----------------
    def test_32_config_validation(self):
        self.assertFalse(self.c.post("/api/logistics/config", json={"mode": "random"}).json["ok"])
        self.assertFalse(self.c.post("/api/logistics/config", json={"stall_sec": "abc"}).json["ok"])
        self.assertTrue(self.c.post("/api/logistics/config",
                                    json={"stall_sec": 3, "timeout_sec": 5}).json["ok"])
        th = self.c.get("/api/logistics/config").json["thresholds"]
        self.assertEqual((th["stall_sec"], th["timeout_sec"]), (10, 30))   # 下限保护
        self.assertTrue(self.c.post("/api/logistics/config",
                                    json={"stall_sec": 180, "timeout_sec": 900}).json["ok"])
        cfg = self.c.get("/api/logistics/config").json
        self.assertEqual(cfg["thresholds"]["stall_sec"], 180)      # 持久化生效
        self.assertEqual(cfg["strategy"]["mode"], "cheapest")


if __name__ == "__main__":
    unittest.main(verbosity=2)
