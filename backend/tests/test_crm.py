"""会员 CRM 模块测试：建档聚合 / RFM 打分与分层 / 复购分析 / 黑名单联动审单 / 标签 / 鉴权。
运行：cd backend && python -m unittest tests.test_crm -v
"""
import os, json, unittest
from unittest import mock

os.environ["ERP_DB"] = "/tmp/erp_test_crm.db"
os.environ["ERP_NO_SCHED"] = "1"
os.environ.setdefault("ERP_ADMIN_PASS", "admin123")  # 测试用初始管理密码（走正式环境变量通道）
for _f in ("/tmp/erp_test_crm.db", "/tmp/erp_test_crm.db-wal", "/tmp/erp_test_crm.db-shm"):
    if os.path.exists(_f):
        os.remove(_f)

from app import create_app  # noqa: E402
from app.db import q, x, now  # noqa: E402
from app.modules import crm  # noqa: E402
from app.services import orders as ordsvc  # noqa: E402
from app.services import rules as rulesvc  # noqa: E402

DAY = 86400


class TestCRM(unittest.TestCase):
    """用例按编号顺序执行，共享同一测试库；测试自行构造订单数据（fixtures 均为 DELIVERED，
    不走履约流水线），黑名单用例单独构造 NEW 单走真实 orders.audit_new() 验证拦截。"""

    _pno = 0

    @classmethod
    def setUpClass(cls):
        cls.app = create_app(start_scheduler=False)
        cls.c = cls.app.test_client()
        cls.c.post("/api/login", json={"username": "admin", "password": "admin123"})
        # 其他插件模块（如售后）会在 seed_demo 里生成演示订单/售后单；
        # 本套件需要精确验证聚合数字，先清空订单相关与 CRM 派生数据，构造可控数据集。
        x("DELETE FROM orders")
        x("DELETE FROM order_items")
        x("DELETE FROM crm_customers")
        x("DELETE FROM crm_tags")
        for tb in q("""SELECT name FROM sqlite_master WHERE type='table' AND
                       (name LIKE '%aftersale%' OR name LIKE '%refund%' OR name LIKE '%return%')"""):
            if tb["name"].replace("_", "").isalnum():
                x(f"DELETE FROM {tb['name']}")
        cls.base = now()

    # ---------------------------------------------------------------- 工具
    @classmethod
    def mk_order(cls, buyer, amount, shop_id, region, created_at,
                 status="DELIVERED", items=(), address="上海市测试区测试路100号"):
        cls._pno += 1
        oid = x("""INSERT INTO orders(shop_id,platform_no,buyer,receiver,address,region,
                                      amount,status,created_at,paid_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (shop_id, f"CRMT-{cls._pno:04d}", buyer, buyer, address, region,
                 amount, status, created_at, created_at))
        for sku, qty in items:
            p = q("SELECT id, price FROM products WHERE sku=?", (sku,), one=True)
            x("INSERT INTO order_items(order_id,product_id,qty,price) VALUES(?,?,?,?)",
              (oid, p["id"], qty, p["price"]))
        return oid

    def cust(self, buyer):
        return q("SELECT * FROM crm_customers WHERE buyer=?", (buyer,), one=True)

    def tags_of(self, buyer, source=None):
        c = self.cust(buyer)
        if not c:
            return set()
        if source:
            rows = q("SELECT tag FROM crm_tags WHERE customer_id=? AND source=?", (c["id"], source))
        else:
            rows = q("SELECT tag FROM crm_tags WHERE customer_id=?", (c["id"],))
        return {r["tag"] for r in rows}

    # ---------------------------------------------------------------- 01 鉴权
    def test_01_auth_required(self):
        anon = self.app.test_client()
        for path in ("/api/crm/overview", "/api/crm/customers", "/api/crm/blacklist"):
            self.assertEqual(anon.get(path).status_code, 401, path)
        r = anon.post("/api/crm/blacklist/add", json={"buyer": "匿名黑客"})
        self.assertEqual(r.status_code, 401)
        self.assertEqual(self.c.get("/api/crm/overview").status_code, 200)

    # ---------------------------------------------------------------- 02 建档聚合
    def test_02_archive_aggregation(self):
        b = self.base
        # 王测一：3 笔有效订单（100+200+300）+ 1 笔取消单（999，必须排除）
        self.mk_order("王测一", 100, 1, "华东", b - 9 * DAY, items=[("SKU-T001", 2)])   # 服饰 99.8
        self.mk_order("王测一", 200, 1, "华东", b - 7 * DAY, items=[("SKU-D201", 1)])   # 数码 199.0
        self.mk_order("王测一", 300, 2, "华南", b - 5 * DAY, items=[("SKU-D202", 1)])   # 数码 89.0
        self.mk_order("王测一", 999, 1, "华东", b - 6 * DAY, status="CANCELLED")
        created, updated = crm.sync_customers()
        self.assertEqual(created, 1)
        c = self.cust("王测一")
        self.assertIsNotNone(c)
        self.assertEqual(c["order_count"], 3)                 # 取消单不计入
        self.assertAlmostEqual(c["total_amount"], 600.0, places=2)
        self.assertAlmostEqual(c["avg_amount"], 200.0, places=2)
        self.assertAlmostEqual(c["first_order_at"], b - 9 * DAY, delta=1)
        self.assertAlmostEqual(c["last_order_at"], b - 5 * DAY, delta=1)
        self.assertEqual(c["top_category"], "数码")            # 288.0 > 99.8，按金额取众数
        self.assertEqual(c["main_region"], "华东")             # 2 单华东 vs 1 单华南
        self.assertEqual(c["main_shop"], "淘宝旗舰店")          # 2 单 shop1 vs 1 单 shop2

    # ---------------------------------------------------------------- 03 RFM 打分与边界
    def test_03_rfm_scoring_and_boundary(self):
        b = self.base
        # 构造 5 位客户，R/F/M 三维取值全部互异 → 分位数打分应恰为 1..5
        self.mk_order("李测二", 100, 2, "华北", b - 60 * DAY)                      # F=1 M=100 R最远
        self.mk_order("张测三", 150, 1, "华东", b - 32 * DAY)                      # F=2 M=300
        self.mk_order("张测三", 150, 1, "华东", b - 30 * DAY)
        for i, dt in enumerate((8, 7, 4, 2)):                                      # F=4 M=800
            self.mk_order("刘测四", 200, 3, "西南", b - dt * DAY)
        for i, dt in enumerate((13 * DAY, 10 * DAY, 6 * DAY, 3 * DAY, 60)):        # F=5 M=1000 R最近
            self.mk_order("陈测五", 200, 2, "华南", b - dt)
        crm.sync_customers()
        crm.compute_rfm()
        expect = {"李测二": (1, 1, 1), "张测三": (2, 2, 2), "王测一": (3, 3, 3),
                  "刘测四": (4, 4, 4), "陈测五": (5, 5, 5)}
        for buyer, (er, ef, em) in expect.items():
            c = self.cust(buyer)
            self.assertEqual((c["r_score"], c["f_score"], c["m_score"]), (er, ef, em), buyer)
        # 打分函数边界：同值同分 / 单样本居中 / 两端取值 / 空序列
        self.assertEqual(crm._qscore(7, [7, 7, 7]), 3)         # 全部相同 → 一律 3 分
        self.assertEqual(crm._qscore(1, [1]), 3)               # 单客户 → 中位 3 分
        self.assertEqual(crm._qscore(1, [1, 2, 3, 4, 5]), 1)   # 最小值 → 1 分
        self.assertEqual(crm._qscore(5, [1, 2, 3, 4, 5]), 5)   # 最大值 → 5 分
        self.assertEqual(crm._qscore(1, [1, 2]), 2)            # n=2 两端为 2/4 分
        self.assertEqual(crm._qscore(2, [1, 2]), 4)
        self.assertEqual(crm._qscore(9, []), 3)                # 空样本兜底

    # ---------------------------------------------------------------- 04 分层归类
    def test_04_segmentation(self):
        # 8 类标准分层规则逐一验证（≥3 为高）
        self.assertEqual(crm._segment(5, 5, 5), "重要价值")
        self.assertEqual(crm._segment(3, 3, 3), "重要价值")
        self.assertEqual(crm._segment(2, 5, 5), "重要保持")
        self.assertEqual(crm._segment(5, 2, 5), "重要发展")
        self.assertEqual(crm._segment(1, 1, 5), "重要挽留")
        self.assertEqual(crm._segment(5, 5, 1), "一般价值")
        self.assertEqual(crm._segment(2, 4, 2), "一般保持")
        self.assertEqual(crm._segment(4, 2, 2), "一般发展")
        self.assertEqual(crm._segment(1, 2, 1), "流失风险")
        # 库内客户归类与得分一致
        self.assertEqual(self.cust("陈测五")["segment"], "重要价值")
        self.assertEqual(self.cust("刘测四")["segment"], "重要价值")
        self.assertEqual(self.cust("王测一")["segment"], "重要价值")
        self.assertEqual(self.cust("张测三")["segment"], "流失风险")
        self.assertEqual(self.cust("李测二")["segment"], "流失风险")
        # 分层看板接口：8 层齐全、人数/GMV 占比自洽
        d = self.c.get("/api/crm/segments").json
        self.assertEqual([r["name"] for r in d["rows"]],
                         ["重要价值", "重要保持", "重要发展", "重要挽留",
                          "一般价值", "一般保持", "一般发展", "流失风险"])
        self.assertEqual(sum(r["n"] for r in d["rows"]), 5)
        vip = d["rows"][0]
        self.assertEqual(vip["n"], 3)
        self.assertAlmostEqual(vip["gmv"], 2400.0, places=2)   # 600+800+1000
        self.assertAlmostEqual(sum(r["gmv"] for r in d["rows"]), 2800.0, places=2)

    # ---------------------------------------------------------------- 05 复购分析
    def test_05_repurchase(self):
        d = self.c.get("/api/crm/repurchase").json
        self.assertEqual(d["total_n"], 5)
        self.assertEqual(d["repeat_n"], 4)                     # ≥2 单：王/张/刘/陈
        self.assertEqual(d["rate"], 80.0)
        # 首购→复购平均间隔：王2天 + 张2天 + 刘1天 + 陈3天 = 平均 2 天
        self.assertAlmostEqual(d["avg_interval_sec"], 2 * DAY, delta=1)
        self.assertEqual(d["avg_interval_str"], "2.0 天")
        # 间隔分布：1-3天 → 3 人（含正好 1 天），3-7天 → 1 人
        dist = {r["label"]: r["n"] for r in d["buckets"]}
        self.assertEqual(dist["24小时内"], 0)
        self.assertEqual(dist["1-3天"], 3)
        self.assertEqual(dist["3-7天"], 1)
        # 分渠道复购：淘宝店 2 买家全复购；京东店 3 买家仅陈测五复购
        shops = {r["shop"]: r for r in d["by_shop"]}
        self.assertEqual((shops["淘宝旗舰店"]["buyers"], shops["淘宝旗舰店"]["repeat_n"]), (2, 2))
        self.assertEqual(shops["淘宝旗舰店"]["rate"], 100.0)
        self.assertEqual((shops["京东自营店"]["buyers"], shops["京东自营店"]["repeat_n"]), (3, 1))
        self.assertEqual(shops["京东自营店"]["rate"], 33.3)

    # ---------------------------------------------------------------- 06 黑名单写入规则并真实拦截
    def test_06_blacklist_blocks_audit(self):
        r = self.c.post("/api/crm/blacklist/add", json={"buyer": "赵黑六"})
        self.assertTrue(r.json["ok"])
        self.assertIn("赵黑六", r.json["blacklist"])
        # 核心 rules 表 params_json 已被读-改-写更新，且原有参数完整保留
        rule = q("SELECT * FROM rules WHERE rtype='AUDIT' ORDER BY priority LIMIT 1", one=True)
        p = json.loads(rule["params_json"])
        self.assertIn("赵黑六", p["blacklist_buyers"])
        self.assertEqual(p["max_amount"], 2000)                # 读-改-写不得丢其他参数
        self.assertIn("黄牛党", p["blacklist_buyers"])          # 原名单保留
        # 重复加入幂等
        r2 = self.c.post("/api/crm/blacklist/add", json={"buyer": "赵黑六"})
        self.assertTrue(r2.json["ok"])
        self.assertEqual(r2.json["blacklist"].count("赵黑六"), 1)
        # 该买家构造一笔完全合规的新单（金额/数量/地址均达标），走真实审单必须被拦截
        self.oid_black = TestCRM.oid_black = self.mk_order(
            "赵黑六", 88, 1, "华东", now(), status="NEW", items=[("SKU-H101", 1)])
        ok, reason = rulesvc.audit_order(
            q("SELECT * FROM orders WHERE id=?", (self.oid_black,), one=True),
            q("SELECT * FROM order_items WHERE order_id=?", (self.oid_black,)))
        self.assertFalse(ok)
        ordsvc.audit_new()
        o = q("SELECT * FROM orders WHERE id=?", (self.oid_black,), one=True)
        self.assertEqual(o["status"], "EXCEPTION")
        self.assertIn("黑名单", o["exception_reason"])
        # 黑名单接口能看到该买家、拦截统计与拦截明细
        d = self.c.get("/api/crm/blacklist").json
        self.assertIn("赵黑六", [row["buyer"] for row in d["rows"]])
        self.assertGreaterEqual(d["blocked_orders"], 1)
        blocked = next(o for o in d["recent_blocked"] if o["id"] == TestCRM.oid_black)
        self.assertEqual(blocked["buyer"], "赵黑六")
        self.assertIn("黑名单", blocked["exception_reason"])

    # ---------------------------------------------------------------- 07 移出黑名单恢复放行
    def test_07_blacklist_remove_recovers(self):
        r = self.c.post("/api/crm/blacklist/remove", json={"buyer": "赵黑六"})
        self.assertTrue(r.json["ok"])
        self.assertNotIn("赵黑六", r.json["blacklist"])
        for rule in q("SELECT params_json FROM rules WHERE rtype='AUDIT'"):
            self.assertNotIn("赵黑六", json.loads(rule["params_json"]).get("blacklist_buyers", []))
        # 同一笔订单重回 NEW，再走审单 → 放行为 AUDITED
        x("UPDATE orders SET status='NEW', exception_reason=NULL WHERE id=?", (TestCRM.oid_black,))
        ordsvc.audit_new()
        self.assertEqual(q("SELECT status FROM orders WHERE id=?",
                           (TestCRM.oid_black,), one=True)["status"], "AUDITED")
        # 原种子黑名单（黄牛党/刷单王）不受影响
        self.assertIn("黄牛党", crm.get_blacklist())

    # ---------------------------------------------------------------- 08 自动标签
    def test_08_auto_tags(self):
        crm._job_sync()   # 定时任务入口：建档+打分+自动标签（赵黑六此时入档）
        self.assertEqual(self.tags_of("王测一", "auto"), {"大额买家", "复购客"})   # 600≥500 且 3 单
        self.assertEqual(self.tags_of("张测三", "auto"), {"复购客"})              # 300<500
        self.assertEqual(self.tags_of("李测二", "auto"), set())                   # 1 单 100 元
        # 售后表为空时：任何客户都不应有「高退货率」
        self.assertEqual(q("SELECT COUNT(*) n FROM crm_tags WHERE tag='高退货率'", one=True)["n"], 0)
        # 写入售后模块的真实工单表：刘测四 2/4=50% 触发，陈测五 1/5=20% 不触发；
        # 已驳回（REJECTED）的工单不计入退货率
        x("INSERT INTO aftersale_tickets(buyer,status,atype,created_at) VALUES('刘测四','APPROVED','RETURN_REFUND',?)", (now(),))
        x("INSERT INTO aftersale_tickets(buyer,status,atype,created_at) VALUES('刘测四','PENDING','REFUND_ONLY',?)", (now(),))
        x("INSERT INTO aftersale_tickets(buyer,status,atype,created_at) VALUES('陈测五','APPROVED','RETURN_REFUND',?)", (now(),))
        x("INSERT INTO aftersale_tickets(buyer,status,atype,created_at) VALUES('陈测五','REJECTED','REFUND_ONLY',?)", (now(),))
        crm.apply_auto_tags()
        self.assertIn("高退货率", self.tags_of("刘测四", "auto"))
        self.assertNotIn("高退货率", self.tags_of("陈测五", "auto"))   # 1/5=20%，驳回单不计
        # 售后数据源不存在（返回 None）时：跳过该标签的增删，存量标签不动、不报错
        with mock.patch.object(crm, "_aftersale_counts", return_value=None):
            crm.apply_auto_tags()
        self.assertIn("高退货率", self.tags_of("刘测四", "auto"))
        # 大额阈值调高 → 过期自动标签被回收；调回 → 恢复
        r = self.c.post("/api/crm/settings", json={"big_amount": 5000})
        self.assertTrue(r.json["ok"])
        self.assertNotIn("大额买家", self.tags_of("王测一", "auto"))
        self.c.post("/api/crm/settings", json={"big_amount": 500})
        self.assertIn("大额买家", self.tags_of("王测一", "auto"))

    # ---------------------------------------------------------------- 09 手工标签增删
    def test_09_manual_tags(self):
        cid = self.cust("李测二")["id"]
        r = self.c.post(f"/api/crm/customers/{cid}/tags", json={"tag": "羊毛党"})
        self.assertTrue(r.json["ok"])
        self.assertIn("羊毛党", self.tags_of("李测二", "manual"))
        # 重复添加幂等（UNIQUE 约束）
        self.c.post(f"/api/crm/customers/{cid}/tags", json={"tag": "羊毛党"})
        self.assertEqual(q("SELECT COUNT(*) n FROM crm_tags WHERE customer_id=? AND tag='羊毛党'",
                           (cid,), one=True)["n"], 1)
        # 详情接口返回标签
        d = self.c.get(f"/api/crm/customers/{cid}").json
        self.assertIn("羊毛党", [t["tag"] for t in d["customer"]["tags"]])
        # 删除
        r = self.c.post(f"/api/crm/customers/{cid}/tags/remove", json={"tag": "羊毛党"})
        self.assertTrue(r.json["ok"])
        self.assertEqual(r.json["removed"], 1)
        self.assertNotIn("羊毛党", self.tags_of("李测二"))
        # 边界：空标签 400 / 超长 400 / 客户不存在 404
        self.assertEqual(self.c.post(f"/api/crm/customers/{cid}/tags", json={"tag": "  "}).status_code, 400)
        self.assertEqual(self.c.post(f"/api/crm/customers/{cid}/tags",
                                     json={"tag": "超" * 21}).status_code, 400)
        self.assertEqual(self.c.post("/api/crm/customers/99999/tags", json={"tag": "x"}).status_code, 404)

    # ---------------------------------------------------------------- 10 列表检索与接口面
    def test_10_list_search_filter_sort(self):
        d = self.c.get("/api/crm/customers?search=李测").json
        self.assertEqual(d["total"], 1)
        self.assertEqual(d["rows"][0]["buyer"], "李测二")
        # 分层筛选：返回行全部属于该层，且包含已知成员
        d = self.c.get("/api/crm/customers?segment=重要价值").json
        self.assertTrue(all(r["segment"] == "重要价值" for r in d["rows"]))
        self.assertIn("王测一", [r["buyer"] for r in d["rows"]])
        # 标签筛选
        d = self.c.get("/api/crm/customers?tag=复购客").json
        self.assertTrue(all("复购客" in [t["tag"] for t in r["tags"]] for r in d["rows"]))
        # 标签统计：复购客计数与实际打标客户数一致
        ts = self.c.get("/api/crm/tags/stats").json["rows"]
        rep = next(t for t in ts if t["tag"] == "复购客")
        self.assertEqual(rep["n"], q("SELECT COUNT(*) n FROM crm_tags WHERE tag='复购客'", one=True)["n"])
        self.assertIn("auto", rep["sources"])
        # 排序：按累计消费降序，首位必为陈测五（1000）
        d = self.c.get("/api/crm/customers?sort=total").json
        self.assertEqual(d["rows"][0]["buyer"], "陈测五")
        # 分页：size=15，第二页为空
        d2 = self.c.get("/api/crm/customers?page=2").json
        self.assertEqual(d2["rows"], [])
        self.assertEqual(d2["total"], d["total"])
        # 详情 404 / CSV 导出 / 其他 GET 接口全部可用
        self.assertEqual(self.c.get("/api/crm/customers/99999").status_code, 404)
        csv_r = self.c.get("/api/crm/customers/export")
        self.assertEqual(csv_r.status_code, 200)
        self.assertIn("text/csv", csv_r.content_type)
        self.assertIn("王测一", csv_r.get_data(as_text=True))
        for path in ("/api/crm/overview", "/api/crm/segments", "/api/crm/repurchase", "/api/crm/blacklist"):
            self.assertEqual(self.c.get(path).status_code, 200, path)

    # ---------------------------------------------------------------- 11 同步幂等
    def test_11_sync_idempotent(self):
        n1 = q("SELECT COUNT(*) n FROM crm_customers", one=True)["n"]
        before = self.cust("王测一")
        t1 = q("SELECT COUNT(*) n FROM crm_tags", one=True)["n"]
        crm._job_sync()
        crm._job_sync()
        self.assertEqual(q("SELECT COUNT(*) n FROM crm_customers", one=True)["n"], n1)  # 不重复建档
        after = self.cust("王测一")
        self.assertEqual(after["order_count"], before["order_count"])
        self.assertAlmostEqual(after["total_amount"], before["total_amount"], places=2)
        self.assertEqual(q("SELECT COUNT(*) n FROM crm_tags", one=True)["n"], t1)       # 标签不重复
        # 手动同步接口
        r = self.c.post("/api/crm/sync")
        self.assertTrue(r.json["ok"])
        self.assertEqual(r.json["created"], 0)

    # ---------------------------------------------------------------- 12 总览卡片自洽
    def test_12_overview_cards(self):
        d = self.c.get("/api/crm/overview").json
        k = d["cards"]
        self.assertEqual(k["customers"], q("SELECT COUNT(*) n FROM crm_customers", one=True)["n"])
        self.assertEqual(k["repeat_n"],
                         q("SELECT COUNT(*) n FROM crm_customers WHERE order_count>=2", one=True)["n"])
        self.assertEqual(k["vip_n"],
                         q("SELECT COUNT(*) n FROM crm_customers WHERE segment='重要价值'", one=True)["n"])
        self.assertEqual(k["blacklist_n"], len(crm.get_blacklist()))
        self.assertEqual(k["blacklist_n"], 2)   # 赵黑六已移出，仅剩种子黑名单
        expect_rate = round(k["repeat_n"] / k["customers"] * 100, 1)
        self.assertEqual(k["repurchase_rate"], expect_rate)
        self.assertEqual(len(d["trend"]["days"]), 14)
        self.assertEqual(len(d["trend"]["counts"]), 14)
        # 等级分布：四档齐全且人数合计等于客户总数
        self.assertEqual([l["name"] for l in d["levels"]],
                         ["青铜会员", "白银会员", "黄金会员", "钻石会员"])
        self.assertEqual(sum(l["n"] for l in d["levels"]), k["customers"])
        # 模块已注册进前端导航元数据
        mods = self.c.get("/api/modules").json["rows"]
        m = next((mm for mm in mods if mm["key"] == "crm"), None)
        self.assertIsNotNone(m)
        self.assertEqual(m["label"], "会员 CRM")
        self.assertTrue(m["js"])

    # ---------------------------------------------------------------- 13 跟进备注
    def test_13_notes(self):
        cid = self.cust("王测一")["id"]
        r = self.c.post(f"/api/crm/customers/{cid}/notes", json={"note": "电话回访：对新款卫衣有意向"})
        self.assertTrue(r.json["ok"])
        nid = r.json["id"]
        d = self.c.get(f"/api/crm/customers/{cid}").json
        self.assertEqual(d["notes"][0]["note"], "电话回访：对新款卫衣有意向")
        self.assertEqual(d["notes"][0]["operator"], "admin")   # 记录操作人
        # 边界：空备注 400 / 超长 400
        self.assertEqual(self.c.post(f"/api/crm/customers/{cid}/notes", json={"note": " "}).status_code, 400)
        self.assertEqual(self.c.post(f"/api/crm/customers/{cid}/notes",
                                     json={"note": "长" * 201}).status_code, 400)
        # 删除后消失；重复删除 404
        r = self.c.post(f"/api/crm/customers/{cid}/notes/{nid}/delete")
        self.assertTrue(r.json["ok"])
        self.assertEqual(len(self.c.get(f"/api/crm/customers/{cid}").json["notes"]), 0)
        self.assertEqual(self.c.post(f"/api/crm/customers/{cid}/notes/{nid}/delete").status_code, 404)
        # 鉴权
        self.assertEqual(self.app.test_client().post(
            f"/api/crm/customers/{cid}/notes", json={"note": "x"}).status_code, 401)

    # ---------------------------------------------------------------- 14 分层快照
    def test_14_snapshots(self):
        day = crm.snapshot_segments()
        crm.snapshot_segments()   # 同日重跑覆盖更新，不产生重复行
        self.assertEqual(q("SELECT COUNT(*) n FROM crm_snapshots WHERE snap_date=?",
                           (day,), one=True)["n"], 8)
        d = self.c.get("/api/crm/snapshots?days=14").json
        self.assertEqual(len(d["dates"]), 14)
        self.assertEqual(len(d["series"]), 8)   # 8 个分层各一条序列
        vip = next(s for s in d["series"] if s["segment"] == "重要价值")
        self.assertEqual(len(vip["counts"]), 14)
        self.assertEqual(vip["latest"],
                         q("SELECT COUNT(*) n FROM crm_customers WHERE segment='重要价值'", one=True)["n"])

    # ---------------------------------------------------------------- 15 沉睡召回与 CLV
    def test_15_dormant_and_clv(self):
        # 超过 14 天未购买：李测二(60天/100元) + 张测三(30天/300元)，按历史价值倒序
        d = self.c.get("/api/crm/dormant?days=14").json
        self.assertEqual(d["dormant_n"], 2)
        self.assertAlmostEqual(d["gmv_at_risk"], 400.0, places=2)
        self.assertEqual([r["buyer"] for r in d["rows"]], ["张测三", "李测二"])
        self.assertGreaterEqual(d["rows"][1]["days_since"], 59.9)
        # 超过 90 天：无人命中
        self.assertEqual(self.c.get("/api/crm/dormant?days=90").json["dormant_n"], 0)
        # CLV 估算：固定参考时间可精确验证 消费跨度100天/2单/客单价50 → 50×(2/100×365)×3=1095
        ref = now()
        c = {"order_count": 2, "first_order_at": ref - 100 * 86400, "avg_amount": 50.0}
        self.assertAlmostEqual(crm._clv_estimate(c, ref), 1095.0, places=1)
        # 新客保底：首单仅 1 天前，跨度按 30 天下限计 → 100×(1/30×365)×3
        c2 = {"order_count": 1, "first_order_at": ref - 86400, "avg_amount": 100.0}
        self.assertAlmostEqual(crm._clv_estimate(c2, ref), round(100 * (1 / 30 * 365) * 3, 2), places=1)
        self.assertEqual(crm._clv_estimate({"order_count": 0, "first_order_at": ref,
                                            "avg_amount": 0}, ref), 0.0)

    # ---------------------------------------------------------------- 16 跨渠道分析
    def test_16_cross_channel(self):
        d = self.c.get("/api/crm/cross_channel").json
        # 王测一在淘宝+京东两渠道购买，其余 5 人（含赵黑六）均单渠道
        dist = {r["label"]: r["n"] for r in d["dist"]}
        self.assertEqual(dist["单一渠道"], 5)
        self.assertEqual(dist["2 个渠道"], 1)
        self.assertEqual(dist["3 个及以上"], 0)
        self.assertEqual(d["total"], 6)
        self.assertEqual(d["multi_n"], 1)
        self.assertEqual(d["multi_pct"], 16.7)
        self.assertEqual(d["top"][0]["buyer"], "王测一")

    # ---------------------------------------------------------------- 17 会员等级
    def test_17_levels(self):
        # 等级边界：门槛取“满足的最高档”
        self.assertEqual(crm._level_of(0), "青铜会员")
        self.assertEqual(crm._level_of(499.99), "青铜会员")
        self.assertEqual(crm._level_of(500), "白银会员")
        self.assertEqual(crm._level_of(1999.99), "白银会员")
        self.assertEqual(crm._level_of(2000), "黄金会员")
        self.assertEqual(crm._level_of(5000), "钻石会员")
        self.assertEqual(crm._level_of(None), "青铜会员")
        # 列表与详情接口带出等级
        d = self.c.get("/api/crm/customers?search=王测一").json
        self.assertEqual(d["rows"][0]["level"], "白银会员")     # 600 元
        cid = self.cust("李测二")["id"]
        det = self.c.get(f"/api/crm/customers/{cid}").json
        self.assertEqual(det["customer"]["level"], "青铜会员")  # 100 元

    # ---------------------------------------------------------------- 18 客群圈选
    def test_18_audiences(self):
        rules = {"min_orders": 2, "min_total": 500}
        # 试算：订单≥2 且累计≥500 → 王测一(3/600)、刘测四(4/800)、陈测五(5/1000)
        r = self.c.post("/api/crm/audiences/preview", json={"rules": rules})
        self.assertEqual(r.json["count"], 3)
        self.assertEqual(r.json["sample"][0]["buyer"], "陈测五")   # 按累计消费倒序
        # 保存后列表实时统计人数一致；条件摘要可读
        r = self.c.post("/api/crm/audiences", json={"name": "高价值复购客", "rules": rules})
        self.assertTrue(r.json["ok"])
        aid = r.json["id"]
        lst = self.c.get("/api/crm/audiences").json["rows"]
        a = next(row for row in lst if row["id"] == aid)
        self.assertEqual(a["count"], 3)
        self.assertIn("订单≥2", a["summary"])
        # 导出名单 CSV 含成员
        csv_r = self.c.get(f"/api/crm/audiences/{aid}/export")
        self.assertEqual(csv_r.status_code, 200)
        body = csv_r.get_data(as_text=True)
        for buyer in ("王测一", "刘测四", "陈测五"):
            self.assertIn(buyer, body)
        self.assertNotIn("李测二", body)
        # 分层 + 沉睡组合条件：流失风险 且 沉睡>14天（张测三/李测二至少命中沉睡条件的交集）
        r = self.c.post("/api/crm/audiences/preview",
                        json={"rules": {"segments": ["流失风险"], "dormant_days": 14}})
        for s in r.json["sample"]:
            self.assertEqual(s["segment"], "流失风险")
        # 边界：空名称 400；删除后消失；删除不存在 404
        self.assertEqual(self.c.post("/api/crm/audiences", json={"name": " ", "rules": {}}).status_code, 400)
        self.assertTrue(self.c.post(f"/api/crm/audiences/{aid}/delete").json["ok"])
        self.assertNotIn(aid, [row["id"] for row in self.c.get("/api/crm/audiences").json["rows"]])
        self.assertEqual(self.c.post(f"/api/crm/audiences/{aid}/delete").status_code, 404)

    # ---------------------------------------------------------------- 19 回购到期预测
    def test_19_repurchase_predict(self):
        d = self.c.get("/api/crm/repurchase_predict").json
        rows = {r["buyer"]: r for r in d["rows"]}
        # 张测三：个人平均间隔 (32d-30d)/(2-1)=2 天，末单 30 天前 → 预计回购已逾期约 28 天
        self.assertIn("张测三", rows)
        z = rows["张测三"]
        self.assertEqual(z["status"], "OVERDUE")
        self.assertEqual(z["interval_days"], 2.0)
        self.assertAlmostEqual(z["overdue_days"], 28.0, delta=0.2)
        # 陈测五：平均间隔 (13d-60s)/4≈3.2 天，末单 60 秒前 → 远未到期，不出现在跟进名单
        self.assertNotIn("陈测五", rows)
        self.assertGreaterEqual(d["counts"]["OK"], 1)
        # 逾期客户排在窗口期之前
        statuses = [r["status"] for r in d["rows"]]
        self.assertEqual(statuses, sorted(statuses, key=lambda s: 0 if s == "OVERDUE" else 1))

    # ---------------------------------------------------------------- 20 地区客群分析
    def test_20_regions(self):
        d = self.c.get("/api/crm/regions").json
        rg = {r["region"]: r for r in d["rows"]}
        # 华东为主的客户：王测一(600/复购) + 张测三(300/复购) + 赵黑六(88/单次)
        hd = rg["华东"]
        self.assertEqual(hd["customers"], 3)
        self.assertAlmostEqual(hd["gmv"], 988.0, places=2)
        self.assertEqual(hd["repeat_n"], 2)
        self.assertEqual(hd["repurchase_rate"], 66.7)
        # 华南=陈测五、西南=刘测四、华北=李测二
        self.assertEqual(rg["华南"]["customers"], 1)
        self.assertAlmostEqual(rg["华南"]["gmv"], 1000.0, places=2)
        self.assertEqual(rg["西南"]["repurchase_rate"], 100.0)
        self.assertEqual(rg["华北"]["repurchase_rate"], 0.0)
        # GMV 占比合计 ≈ 100%，按 GMV 倒序
        self.assertAlmostEqual(sum(r["gmv_pct"] for r in d["rows"]), 100.0, delta=0.5)
        gmvs = [r["gmv"] for r in d["rows"]]
        self.assertEqual(gmvs, sorted(gmvs, reverse=True))
        self.assertAlmostEqual(d["total_gmv"], 2888.0, places=2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
