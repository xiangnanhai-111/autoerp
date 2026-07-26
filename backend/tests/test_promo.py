"""促销引擎模块测试：活动状态 / 满赠边界 / 时间窗 / 券核销与上限 / 效果统计 / 大促系数 / 鉴权 / 幂等。
运行：cd backend && python -m unittest tests.test_promo -v
"""
import os
import random
import unittest

os.environ["ERP_DB"] = "/tmp/erp_test_promo.db"
os.environ["ERP_NO_SCHED"] = "1"
os.environ.setdefault("ERP_ADMIN_PASS", "admin123")  # 测试用初始管理密码（走正式环境变量通道）
if os.path.exists("/tmp/erp_test_promo.db"):
    os.remove("/tmp/erp_test_promo.db")

from app import create_app                       # noqa: E402
from app.db import q, x, now                     # noqa: E402
from app.modules import promo                    # noqa: E402


def mk_order(amount, items=None, shop_id=1, audited_ts=None, status="AUDITED"):
    """直接落库一笔已审结订单（绕过 mock 抓单，便于构造精确金额/明细）"""
    ts = audited_ts or now()
    pno = f"TP{int(ts * 1000)}{random.randint(1000, 9999)}"
    oid = x("""INSERT INTO orders(shop_id,platform_no,buyer,receiver,address,region,amount,
               status,auto,created_at,paid_at,audited_at)
               VALUES(?,?,?,?,?,?,?,?,1,?,?,?)""",
            (shop_id, pno, "测试买家", "测试收件人", "上海市浦东新区张江路100号8栋", "华东",
             amount, status, ts, ts, ts))
    for sku, qty, price in (items or []):
        p = q("SELECT id FROM products WHERE sku=?", (sku,), one=True)
        x("INSERT INTO order_items(order_id,product_id,qty,price) VALUES(?,?,?,?)",
          (oid, p["id"], qty, price))
    return oid


class TestPromo(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(start_scheduler=False)
        cls.c = cls.app.test_client()
        cls.c.post("/api/login", json={"username": "admin", "password": "admin123"})
        # 演示数据必须已就位（seed_demo 幂等）
        assert q("SELECT COUNT(*) n FROM promo_campaigns", one=True)["n"] > 0
        assert q("SELECT COUNT(*) n FROM promo_calendar", one=True)["n"] >= 9
        assert q("SELECT COUNT(*) n FROM promo_coupon_tpls", one=True)["n"] >= 2
        # 关闭演示活动，避免干扰用例的精确断言（日历/券模板保留）
        x("UPDATE promo_campaigns SET enabled=0")

    # ---------------- 鉴权 ----------------
    def test_01_auth_required(self):
        anon = self.app.test_client()
        for path in ("/api/promo/campaigns", "/api/promo/overview",
                     "/api/promo/calendar/factor", "/api/promo/effect"):
            self.assertEqual(anon.get(path).status_code, 401, path)
        self.assertEqual(self.c.get("/api/promo/campaigns").status_code, 200)
        self.assertEqual(self.c.get("/api/promo/overview").status_code, 200)

    # ---------------- 活动时间状态判断 ----------------
    def test_02_campaign_status(self):
        t = now()
        mk = lambda name, s, e: self.c.post("/api/promo/campaigns", json={
            "name": name, "ptype": "FULL_REDUCE", "start": s, "end": e,
            "threshold": 100, "off": 10}).get_json()
        r_pending = mk("状态-未开始", t + 3600, t + 7200)
        r_active = mk("状态-进行中", t - 3600, t + 3600)
        r_ended = mk("状态-已结束", t - 7200, t - 3600)
        for r in (r_pending, r_active, r_ended):
            self.assertTrue(r["ok"], r)
        # 停用一个
        tg = self.c.post(f"/api/promo/campaigns/{r_active['id']}/toggle").get_json()
        self.assertTrue(tg["ok"])
        self.assertEqual(tg["enabled"], 0)
        rows = {c["id"]: c for c in self.c.get("/api/promo/campaigns").get_json()["rows"]}
        self.assertEqual(rows[r_pending["id"]]["status"], "PENDING")
        self.assertEqual(rows[r_active["id"]]["status"], "DISABLED")
        self.assertEqual(rows[r_ended["id"]]["status"], "ENDED")
        # 再启用 → 恢复按时间判定为进行中
        self.c.post(f"/api/promo/campaigns/{r_active['id']}/toggle")
        rows = {c["id"]: c for c in self.c.get("/api/promo/campaigns").get_json()["rows"]}
        self.assertEqual(rows[r_active["id"]]["status"], "ACTIVE")
        x("UPDATE promo_campaigns SET enabled=0 WHERE id IN (?,?,?)",
          (r_pending["id"], r_active["id"], r_ended["id"]))

    # ---------------- 满赠命中金额边界（刚好等于阈值） ----------------
    def test_03_full_gift_boundary(self):
        t = now()
        r = self.c.post("/api/promo/campaigns", json={
            "name": "满300赠马克杯", "ptype": "FULL_GIFT",
            "start": t - 3600, "end": t + 3600,
            "threshold": 300, "gift_sku": "SKU-H101", "gift_qty": 2}).get_json()
        self.assertTrue(r["ok"], r)
        cid = r["id"]
        oid_eq = mk_order(300.0, [("SKU-T002", 2, 129.0)])      # 刚好等于阈值 → 命中
        oid_below = mk_order(299.99, [("SKU-T002", 2, 129.0)])  # 差 0.01 → 不命中
        promo.scan_orders()
        gifts = q("SELECT * FROM promo_gifts WHERE campaign_id=?", (cid,))
        self.assertEqual(len(gifts), 1)
        self.assertEqual(gifts[0]["order_id"], oid_eq)
        self.assertEqual(gifts[0]["gift_sku"], "SKU-H101")
        self.assertEqual(gifts[0]["gift_qty"], 2)
        # 赠品成本 = 商品成本 8.5 × 2
        self.assertAlmostEqual(gifts[0]["cost"], 17.0, places=2)
        self.assertEqual(gifts[0]["stock_deducted"], 0)
        hits = q("SELECT * FROM promo_hits WHERE campaign_id=?", (cid,))
        self.assertEqual({h["order_id"] for h in hits}, {oid_eq})
        self.assertIsNone(q("SELECT 1 FROM promo_hits WHERE campaign_id=? AND order_id=?",
                            (cid, oid_below), one=True))
        x("UPDATE promo_campaigns SET enabled=0 WHERE id=?", (cid,))
        self._gift_id = gifts[0]["id"]
        TestPromo.gift_id = gifts[0]["id"]

    # ---------------- 不在时间范围不命中 ----------------
    def test_04_out_of_window_no_hit(self):
        t = now()
        r = self.c.post("/api/promo/campaigns", json={
            "name": "已过期的满100减50", "ptype": "FULL_REDUCE",
            "start": t - 7200, "end": t - 3600, "threshold": 100, "off": 50}).get_json()
        self.assertTrue(r["ok"], r)
        oid = mk_order(500.0, [("SKU-D201", 2, 199.0)])   # 金额满足但活动已结束
        promo.scan_orders()
        self.assertIsNone(q("SELECT 1 FROM promo_hits WHERE campaign_id=? AND order_id=?",
                            (r["id"], oid), one=True))
        # 未开始的活动同样不命中
        r2 = self.c.post("/api/promo/campaigns", json={
            "name": "未来才开始的满100减50", "ptype": "FULL_REDUCE",
            "start": t + 3600, "end": t + 7200, "threshold": 100, "off": 50}).get_json()
        oid2 = mk_order(500.0, [("SKU-D201", 2, 199.0)])
        promo.scan_orders()
        self.assertIsNone(q("SELECT 1 FROM promo_hits WHERE campaign_id=? AND order_id=?",
                            (r2["id"], oid2), one=True))
        x("UPDATE promo_campaigns SET enabled=0 WHERE id IN (?,?)", (r["id"], r2["id"]))

    # ---------------- 券核销：有效 ----------------
    def test_05_coupon_redeem_valid(self):
        t = now()
        r = self.c.post("/api/promo/coupons/tpl", json={
            "name": "测试满100减15券", "ctype": "CASH", "threshold": 100, "value": 15,
            "valid_from": t - 60, "valid_to": t + 3600, "total": 10}).get_json()
        self.assertTrue(r["ok"], r)
        tid = r["id"]
        iss = self.c.post(f"/api/promo/coupons/tpl/{tid}/issue", json={"count": 2}).get_json()
        self.assertTrue(iss["ok"])
        self.assertEqual(iss["generated"], 2)
        code = iss["codes"][0]
        # 门槛不足 → 拒绝
        rj = self.c.post("/api/promo/coupons/redeem",
                         json={"code": code, "order_amount": 99.5, "shop_id": 1}).get_json()
        self.assertFalse(rj["ok"])
        self.assertIn("门槛", rj["msg"])
        # 满足门槛 → 核销成功，成本=面额，归属店铺
        ok = self.c.post("/api/promo/coupons/redeem",
                         json={"code": code, "order_amount": 150, "shop_id": 1}).get_json()
        self.assertTrue(ok["ok"], ok)
        self.assertAlmostEqual(ok["cost"], 15.0, places=2)
        cp = q("SELECT * FROM promo_coupons WHERE code=?", (code,), one=True)
        self.assertEqual(cp["status"], "USED")
        self.assertEqual(cp["shop_id"], 1)
        self.assertAlmostEqual(cp["cost"], 15.0, places=2)
        tpl = q("SELECT * FROM promo_coupon_tpls WHERE id=?", (tid,), one=True)
        self.assertEqual(tpl["used"], 1)
        # 店铺成本分摊出现在统计里
        cost = self.c.get("/api/promo/coupons").get_json()["cost_by_shop"]
        self.assertTrue(any(row["n"] >= 1 for row in cost))
        TestPromo.reuse_code = code
        # 折扣券成本 = 金额 ×(1-折扣/10)
        r2 = self.c.post("/api/promo/coupons/tpl", json={
            "name": "测试9折券", "ctype": "DISCOUNT", "threshold": 0, "value": 9,
            "valid_from": t - 60, "valid_to": t + 3600, "total": 5}).get_json()
        iss2 = self.c.post(f"/api/promo/coupons/tpl/{r2['id']}/issue", json={"count": 1}).get_json()
        ok2 = self.c.post("/api/promo/coupons/redeem",
                          json={"code": iss2["codes"][0], "order_amount": 200, "shop_id": 2}).get_json()
        self.assertTrue(ok2["ok"])
        self.assertAlmostEqual(ok2["cost"], 20.0, places=2)   # 200×(1-0.9)

    # ---------------- 券核销：过期 / 重复使用 ----------------
    def test_06_coupon_expired_and_reuse(self):
        t = now()
        # 已过期模板
        r = self.c.post("/api/promo/coupons/tpl", json={
            "name": "早已过期的券", "ctype": "CASH", "threshold": 0, "value": 5,
            "valid_from": t - 7200, "valid_to": t - 3600, "total": 3}).get_json()
        iss = self.c.post(f"/api/promo/coupons/tpl/{r['id']}/issue", json={"count": 1}).get_json()
        exp = self.c.post("/api/promo/coupons/redeem",
                          json={"code": iss["codes"][0], "order_amount": 100}).get_json()
        self.assertFalse(exp["ok"])
        self.assertIn("过期", exp["msg"])
        # 重复核销 test_05 已用过的券
        dup = self.c.post("/api/promo/coupons/redeem",
                          json={"code": TestPromo.reuse_code, "order_amount": 500, "shop_id": 1}).get_json()
        self.assertFalse(dup["ok"])
        self.assertIn("重复", dup["msg"])
        # 不存在的券码
        nf = self.c.post("/api/promo/coupons/redeem", json={"code": "PM99NOTEXIST"}).get_json()
        self.assertFalse(nf["ok"])
        self.assertIn("不存在", nf["msg"])
        # 重复核销后 used 计数没有被再次累加
        cp = q("SELECT * FROM promo_coupons WHERE code=?", (TestPromo.reuse_code,), one=True)
        tpl = q("SELECT * FROM promo_coupon_tpls WHERE id=?", (cp["tpl_id"],), one=True)
        self.assertEqual(tpl["used"], 1)

    # ---------------- 发放量上限 ----------------
    def test_07_issue_limit(self):
        t = now()
        r = self.c.post("/api/promo/coupons/tpl", json={
            "name": "限量5张券", "ctype": "CASH", "threshold": 50, "value": 5,
            "valid_from": t, "valid_to": t + 3600, "total": 5}).get_json()
        tid = r["id"]
        a = self.c.post(f"/api/promo/coupons/tpl/{tid}/issue", json={"count": 3}).get_json()
        self.assertEqual(a["generated"], 3)
        self.assertFalse(a["capped"])
        b = self.c.post(f"/api/promo/coupons/tpl/{tid}/issue", json={"count": 5}).get_json()
        self.assertTrue(b["ok"])
        self.assertEqual(b["generated"], 2)          # 只剩 2 张额度
        self.assertTrue(b["capped"])
        c = self.c.post(f"/api/promo/coupons/tpl/{tid}/issue", json={"count": 1}).get_json()
        self.assertFalse(c["ok"])                    # 上限已满
        self.assertIn("上限", c["msg"])
        self.assertEqual(q("SELECT COUNT(*) n FROM promo_coupons WHERE tpl_id=?",
                           (tid,), one=True)["n"], 5)
        self.assertEqual(q("SELECT issued FROM promo_coupon_tpls WHERE id=?",
                           (tid,), one=True)["issued"], 5)

    # ---------------- 效果统计数字正确 ----------------
    def test_08_effect_stats(self):
        t = now()
        r = self.c.post("/api/promo/campaigns", json={
            "name": "效果统计-满100减20", "ptype": "FULL_REDUCE",
            "start": t - 3600, "end": t + 3600, "threshold": 100, "off": 20}).get_json()
        cid = r["id"]
        mk_order(150.0, [("SKU-T001", 3, 49.9)])
        mk_order(200.0, [("SKU-T002", 1, 129.0)])
        mk_order(80.0, [("SKU-H101", 2, 29.9)])      # 未达门槛，不命中
        promo.scan_orders()
        eff = {row["id"]: row for row in self.c.get("/api/promo/effect").get_json()["rows"]}
        row = eff[cid]
        self.assertEqual(row["hits"], 2)
        self.assertAlmostEqual(row["gmv"], 350.0, places=2)
        self.assertAlmostEqual(row["discount"], 40.0, places=2)
        self.assertAlmostEqual(row["total_cost"], 40.0, places=2)
        self.assertAlmostEqual(row["roi"], 8.75, places=2)     # 350 / 40
        # 概览卡片累计优惠包含该 40 元
        ov = self.c.get("/api/promo/overview").get_json()
        self.assertGreaterEqual(ov["total_discount"], 40.0)
        self.assertGreaterEqual(ov["today_hits"], 2)
        x("UPDATE promo_campaigns SET enabled=0 WHERE id=?", (cid,))

    # ---------------- 大促系数 ----------------
    def test_09_calendar_factor(self):
        get = lambda d: self.c.get(f"/api/promo/calendar/factor?date={d}").get_json()
        in618 = get("2026-06-10")                    # 618 档期内（06-01~06-18，×2.5）
        self.assertAlmostEqual(in618["factor"], 2.5, places=2)
        self.assertEqual(in618["phase"], "大促中")
        d11 = get("2026-11-01")                      # 双11 档期内（10-20~11-11，×3.0）
        self.assertAlmostEqual(d11["factor"], 3.0, places=2)
        pre = get("2026-05-28")                      # 618 前 4 天 → 预热 1+(2.5-1)/2=1.75
        self.assertAlmostEqual(pre["factor"], 1.75, places=2)
        self.assertEqual(pre["phase"], "大促预热")
        normal = get("2026-04-15")                   # 平时
        self.assertAlmostEqual(normal["factor"], 1.0, places=2)
        self.assertEqual(normal["phase"], "平时")
        # 自定义节点立即生效，且系数取重叠事件最大值
        add = self.c.post("/api/promo/calendar", json={
            "name": "测试品牌日", "date_start": "04-14", "date_end": "04-16",
            "factor": 2.2}).get_json()
        self.assertTrue(add["ok"], add)
        self.assertAlmostEqual(get("2026-04-15")["factor"], 2.2, places=2)
        # 删除后恢复平时
        self.assertTrue(self.c.post(f"/api/promo/calendar/{add['id']}/del").get_json()["ok"])
        self.assertAlmostEqual(get("2026-04-15")["factor"], 1.0, places=2)
        # 预置节点不可删除
        pid = q("SELECT id FROM promo_calendar WHERE preset=1 LIMIT 1", one=True)["id"]
        self.assertFalse(self.c.post(f"/api/promo/calendar/{pid}/del").get_json()["ok"])
        # 非法日期格式被拒绝
        bad = self.c.post("/api/promo/calendar", json={
            "name": "坏日期", "date_start": "13-99", "date_end": "01-01", "factor": 2}).get_json()
        self.assertFalse(bad["ok"])

    # ---------------- 扫描幂等：重复扫描不重复计数 ----------------
    def test_10_scan_idempotent(self):
        t = now()
        r = self.c.post("/api/promo/campaigns", json={
            "name": "幂等-满50减5", "ptype": "FULL_REDUCE",
            "start": t - 3600, "end": t + 3600, "threshold": 50, "off": 5}).get_json()
        cid = r["id"]
        mk_order(60.0, [("SKU-H102", 1, 39.9)])
        promo.scan_orders()
        n1 = q("SELECT COUNT(*) n FROM promo_hits WHERE campaign_id=?", (cid,), one=True)["n"]
        self.assertEqual(n1, 1)
        promo.scan_orders()
        promo.scan_orders()
        n2 = q("SELECT COUNT(*) n FROM promo_hits WHERE campaign_id=?", (cid,), one=True)["n"]
        self.assertEqual(n2, 1)                      # 不因重复扫描翻倍
        # 手动触发接口同样幂等
        rr = self.c.post("/api/promo/scan").get_json()
        self.assertTrue(rr["ok"])
        self.assertEqual(rr["hits"], 0)
        x("UPDATE promo_campaigns SET enabled=0 WHERE id=?", (cid,))

    # ---------------- 赠品出库扣减（标记 + 库存流水，幂等） ----------------
    def test_11_gift_stock_deduct(self):
        gid = TestPromo.gift_id                      # test_03 登记的赠品：SKU-H101 ×2
        p = q("SELECT id FROM products WHERE sku='SKU-H101'", one=True)
        before = q("SELECT COALESCE(SUM(qty),0) v FROM stocks WHERE product_id=?",
                   (p["id"],), one=True)["v"]
        r = self.c.post(f"/api/promo/gifts/{gid}/deduct").get_json()
        self.assertTrue(r["ok"], r)
        after = q("SELECT COALESCE(SUM(qty),0) v FROM stocks WHERE product_id=?",
                  (p["id"],), one=True)["v"]
        self.assertEqual(before - after, 2)
        self.assertEqual(q("SELECT stock_deducted FROM promo_gifts WHERE id=?",
                           (gid,), one=True)["stock_deducted"], 1)
        lg = q("SELECT * FROM stock_logs WHERE ref=? AND type='PROMO'", (f"GIFT-{gid}",))
        self.assertEqual(len(lg), 1)
        self.assertEqual(lg[0]["delta"], -2)
        # 重复出库 → 幂等，不再扣
        r2 = self.c.post(f"/api/promo/gifts/{gid}/deduct").get_json()
        self.assertTrue(r2["ok"])
        again = q("SELECT COALESCE(SUM(qty),0) v FROM stocks WHERE product_id=?",
                  (p["id"],), one=True)["v"]
        self.assertEqual(again, after)

    # ---------------- 活动参数校验（边界/异常输入） ----------------
    def test_12_campaign_validation(self):
        t = now()
        post = lambda body: self.c.post("/api/promo/campaigns", json=body).get_json()
        base = {"start": t, "end": t + 3600}
        self.assertFalse(post({**base, "name": "", "ptype": "FULL_REDUCE",
                               "threshold": 100, "off": 10})["ok"])          # 空名称
        self.assertFalse(post({**base, "name": "x", "ptype": "NOT_A_TYPE"})["ok"])  # 非法类型
        self.assertFalse(post({"name": "x", "ptype": "FULL_REDUCE", "start": t + 100,
                               "end": t, "threshold": 100, "off": 10})["ok"])       # 结束早于开始
        self.assertFalse(post({**base, "name": "x", "ptype": "FULL_REDUCE",
                               "threshold": 100, "off": 100})["ok"])         # 减免≥门槛
        self.assertFalse(post({**base, "name": "x", "ptype": "FULL_GIFT",
                               "threshold": 100, "gift_sku": "SKU-NOPE"})["ok"])    # 赠品SKU不存在
        self.assertFalse(post({**base, "name": "x", "ptype": "NTH_DISCOUNT",
                               "nth": 2, "pct": 5})["ok"])                   # 缺 SKU
        self.assertFalse(post({**base, "name": "x", "ptype": "NTH_DISCOUNT", "sku": "SKU-T001",
                               "nth": 1, "pct": 5})["ok"])                   # N<2
        self.assertFalse(post({**base, "name": "x", "ptype": "DIRECT_CUT", "sku": "SKU-T001",
                               "cut": 999})["ok"])                           # 直降超过售价
        self.assertFalse(post({**base, "name": "x", "ptype": "FULL_REDUCE", "sku": "SKU-NOPE",
                               "threshold": 100, "off": 10})["ok"])          # 适用SKU不存在
        # 合法创建 + 编辑闭环
        ok = post({**base, "name": "校验-合法活动", "ptype": "DIRECT_CUT",
                   "sku": "SKU-T001", "cut": 5})
        self.assertTrue(ok["ok"], ok)
        up = self.c.post(f"/api/promo/campaigns/{ok['id']}", json={
            "name": "校验-改名后", "ptype": "DIRECT_CUT", "sku": "SKU-T001", "cut": 8,
            "start": t, "end": t + 7200}).get_json()
        self.assertTrue(up["ok"], up)
        row = q("SELECT * FROM promo_campaigns WHERE id=?", (ok["id"],), one=True)
        self.assertEqual(row["name"], "校验-改名后")
        self.assertIn('"cut": 8', row["params_json"].replace("8.0", "8"))
        x("UPDATE promo_campaigns SET enabled=0 WHERE id=?", (ok["id"],))


    # ---------------- 命中明细下钻接口（过滤 + 分页） ----------------
    def test_13_hits_detail_api(self):
        t = now()
        r = self.c.post("/api/promo/campaigns", json={
            "name": "明细-满60减6", "ptype": "FULL_REDUCE",
            "start": t - 3600, "end": t + 3600, "threshold": 60, "off": 6}).get_json()
        cid = r["id"]
        oids = [mk_order(70.0 + i, [("SKU-T001", 1, 49.9)]) for i in range(3)]
        promo.scan_orders()
        d = self.c.get(f"/api/promo/hits?campaign_id={cid}").get_json()
        self.assertEqual(d["total"], 3)
        self.assertEqual(len(d["rows"]), 3)
        row = d["rows"][0]
        self.assertEqual(row["camp_name"], "明细-满60减6")
        self.assertIn(row["order_id"], oids)
        self.assertTrue(row["platform_no"].startswith("TP"))
        self.assertAlmostEqual(row["discount_amount"], 6.0, places=2)
        # 分页参数生效（size=20，第 2 页应为空）
        p2 = self.c.get(f"/api/promo/hits?campaign_id={cid}&page=2").get_json()
        self.assertEqual(p2["rows"], [])
        self.assertEqual(p2["total"], 3)
        # 不过滤时至少包含这 3 条
        allhits = self.c.get("/api/promo/hits").get_json()
        self.assertGreaterEqual(allhits["total"], 3)
        x("UPDATE promo_campaigns SET enabled=0 WHERE id=?", (cid,))

    # ---------------- 大促预告接口 ----------------
    def test_14_calendar_upcoming(self):
        # 2026-05-20 往后 30 天：应包含 618（06-01 开始，12 天后，待开始）
        d = self.c.get("/api/promo/calendar/upcoming?date=2026-05-20&days=30").get_json()
        names = {r["name"]: r for r in d["rows"]}
        self.assertIn("618大促", names)
        self.assertEqual(names["618大促"]["days_to"], 12)
        self.assertEqual(names["618大促"]["phase"], "待开始")
        # 2026-06-05：618 进行中，days_to=0 且排在最前
        d2 = self.c.get("/api/promo/calendar/upcoming?date=2026-06-05&days=30").get_json()
        self.assertTrue(d2["rows"])
        self.assertEqual(d2["rows"][0]["days_to"], 0)
        self.assertEqual(d2["rows"][0]["phase"], "进行中")
        self.assertIn("618大促", [r["name"] for r in d2["rows"] if r["days_to"] == 0])
        # 开始前 7 天内标记为预热期（2026-05-28 → 618 还有 4 天）
        d3 = self.c.get("/api/promo/calendar/upcoming?date=2026-05-28&days=10").get_json()
        n3 = {r["name"]: r for r in d3["rows"]}
        self.assertEqual(n3["618大促"]["phase"], "预热期")

    # ---------------- 过期券自动作废任务 ----------------
    def test_15_coupon_auto_expire(self):
        t = now()
        r = self.c.post("/api/promo/coupons/tpl", json={
            "name": "作废测试券", "ctype": "CASH", "threshold": 0, "value": 3,
            "valid_from": t - 7200, "valid_to": t - 60, "total": 4}).get_json()
        iss = self.c.post(f"/api/promo/coupons/tpl/{r['id']}/issue", json={"count": 2}).get_json()
        self.assertEqual(iss["generated"], 2)
        n = promo.expire_coupons()
        self.assertGreaterEqual(n, 2)
        sts = [row["status"] for row in q(
            "SELECT status FROM promo_coupons WHERE tpl_id=?", (r["id"],))]
        self.assertEqual(sts, ["EXPIRED", "EXPIRED"])
        # 作废券不可核销
        rj = self.c.post("/api/promo/coupons/redeem",
                         json={"code": iss["codes"][0], "order_amount": 100}).get_json()
        self.assertFalse(rj["ok"])
        self.assertIn("作废", rj["msg"])
        # 任务幂等：再跑一次不重复处理
        self.assertEqual(promo.expire_coupons(), 0)

    # ---------------- 券码导出 CSV ----------------
    def test_16_coupon_export_csv(self):
        t = now()
        r = self.c.post("/api/promo/coupons/tpl", json={
            "name": "导出测试券", "ctype": "CASH", "threshold": 0, "value": 2,
            "valid_from": t, "valid_to": t + 3600, "total": 3}).get_json()
        iss = self.c.post(f"/api/promo/coupons/tpl/{r['id']}/issue", json={"count": 3}).get_json()
        resp = self.c.get(f"/api/promo/coupons/export?tpl_id={r['id']}")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/csv", resp.headers["Content-Type"])
        body = resp.get_data(as_text=True)
        lines = [ln for ln in body.strip().split("\n")]
        self.assertEqual(lines[0], "code,template,status,issued_at")
        self.assertEqual(len(lines), 4)               # 表头 + 3 张券
        for code in iss["codes"]:
            self.assertIn(code, body)
        self.assertIn("导出测试券", body)
        # 导出接口同样受登录保护
        anon = self.app.test_client()
        self.assertEqual(anon.get("/api/promo/coupons/export").status_code, 401)


    # ---------------- 活动试算器 ----------------
    def test_17_simulator(self):
        t = now()
        r = self.c.post("/api/promo/campaigns", json={
            "name": "试算-满100减20", "ptype": "FULL_REDUCE",
            "start": t - 3600, "end": t + 3600, "threshold": 100, "off": 20}).get_json()
        rg = self.c.post("/api/promo/campaigns", json={
            "name": "试算-满200赠面膜", "ptype": "FULL_GIFT",
            "start": t - 3600, "end": t + 3600,
            "threshold": 200, "gift_sku": "SKU-B301", "gift_qty": 1}).get_json()
        # 金额 250：两个活动都命中，含赠品
        sim = self.c.post("/api/promo/simulate", json={"amount": 250}).get_json()
        self.assertTrue(sim["ok"], sim)
        names = {m["name"] for m in sim["matched"]}
        self.assertIn("试算-满100减20", names)
        self.assertIn("试算-满200赠面膜", names)
        self.assertAlmostEqual(sim["total_discount"], 20.0, places=2)
        self.assertAlmostEqual(sim["final_amount"], 230.0, places=2)
        self.assertEqual(sim["gifts"][0]["sku"], "SKU-B301")
        # 金额 150：只命中满100减20
        sim2 = self.c.post("/api/promo/simulate", json={"amount": 150}).get_json()
        names2 = {m["name"] for m in sim2["matched"]}
        self.assertIn("试算-满100减20", names2)
        self.assertNotIn("试算-满200赠面膜", names2)
        # 只给明细不给金额：按 SKU 单价×数量推算（SKU-T002 129×2=258 → 两个都命中）
        sim3 = self.c.post("/api/promo/simulate",
                           json={"items": [{"sku": "SKU-T002", "qty": 2}]}).get_json()
        self.assertAlmostEqual(sim3["amount"], 258.0, places=2)
        self.assertEqual(len(sim3["matched"]), 2)
        # 未知 SKU / 空入参 → 报错
        self.assertFalse(self.c.post("/api/promo/simulate",
                         json={"items": [{"sku": "SKU-NOPE"}]}).get_json()["ok"])
        self.assertFalse(self.c.post("/api/promo/simulate", json={}).get_json()["ok"])
        x("UPDATE promo_campaigns SET enabled=0 WHERE id IN (?,?)", (r["id"], rg["id"]))

    # ---------------- 状态过滤 + 赠品批量出库 ----------------
    def test_18_status_filter_and_batch_deduct(self):
        t = now()
        r = self.c.post("/api/promo/campaigns", json={
            "name": "过滤-进行中活动", "ptype": "FULL_REDUCE",
            "start": t - 60, "end": t + 3600, "threshold": 10, "off": 1}).get_json()
        act = self.c.get("/api/promo/campaigns?status=ACTIVE").get_json()["rows"]
        self.assertTrue(all(c["status"] == "ACTIVE" for c in act))
        self.assertIn(r["id"], [c["id"] for c in act])
        ended = self.c.get("/api/promo/campaigns?status=ENDED").get_json()["rows"]
        self.assertTrue(all(c["status"] == "ENDED" for c in ended))
        self.assertNotIn(r["id"], [c["id"] for c in ended])
        x("UPDATE promo_campaigns SET enabled=0 WHERE id=?", (r["id"],))
        # 造一条待出库赠品，批量出库应处理掉全部 pending
        gid = x("""INSERT INTO promo_gifts(ts,order_id,campaign_id,gift_sku,gift_qty,cost,stock_deducted)
                   VALUES(?,0,0,'SKU-H102',1,12.0,0)""", (t,))
        br = self.c.post("/api/promo/gifts/deduct_all").get_json()
        self.assertTrue(br["ok"])
        self.assertGreaterEqual(br["done"], 1)
        self.assertEqual(q("SELECT stock_deducted FROM promo_gifts WHERE id=?",
                           (gid,), one=True)["stock_deducted"], 1)
        self.assertEqual(q("SELECT COUNT(*) n FROM promo_gifts WHERE stock_deducted=0",
                           one=True)["n"], 0)
        # 再跑一次：没有待处理记录
        br2 = self.c.post("/api/promo/gifts/deduct_all").get_json()
        self.assertEqual(br2["done"], 0)
        self.assertEqual(br2["failed"], 0)

    # ---------------- 活动删除保护 ----------------
    def test_19_campaign_delete_guard(self):
        t = now()
        # 无命中的活动可删除
        r = self.c.post("/api/promo/campaigns", json={
            "name": "删除-无命中", "ptype": "FULL_REDUCE",
            "start": t + 3600, "end": t + 7200, "threshold": 100, "off": 10}).get_json()
        self.assertTrue(self.c.post(f"/api/promo/campaigns/{r['id']}/del").get_json()["ok"])
        self.assertIsNone(q("SELECT 1 FROM promo_campaigns WHERE id=?", (r["id"],), one=True))
        # 有命中的活动拒绝删除（保护统计口径）
        r2 = self.c.post("/api/promo/campaigns", json={
            "name": "删除-有命中", "ptype": "FULL_REDUCE",
            "start": t - 3600, "end": t + 3600, "threshold": 10, "off": 2}).get_json()
        mk_order(30.0, [("SKU-H101", 1, 29.9)])
        promo.scan_orders()
        d = self.c.post(f"/api/promo/campaigns/{r2['id']}/del").get_json()
        self.assertFalse(d["ok"])
        self.assertIn("停用", d["msg"])
        self.assertIsNotNone(q("SELECT 1 FROM promo_campaigns WHERE id=?", (r2["id"],), one=True))
        # 不存在的活动
        self.assertFalse(self.c.post("/api/promo/campaigns/999999/del").get_json()["ok"])
        x("UPDATE promo_campaigns SET enabled=0 WHERE id=?", (r2["id"],))


if __name__ == "__main__":
    unittest.main()
