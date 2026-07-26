"""售后中心模块测试：状态机流转 / 小额秒退 / 质检回补 / 次品账 / 部分退款 /
售后率统计 / 鉴权 / 幂等 / 换货补发扣库存 / 退货物流跟踪 / SLA 告警 / 留言 / CSV 导出。
运行：cd backend && python -m unittest tests.test_aftersale -v
"""
import os, unittest

os.environ["ERP_DB"] = "/tmp/erp_test_aftersale.db"
os.environ["ERP_NO_SCHED"] = "1"
os.environ.setdefault("ERP_ADMIN_PASS", "admin123")  # 测试用初始管理密码（走正式环境变量通道）
if os.path.exists("/tmp/erp_test_aftersale.db"):
    os.remove("/tmp/erp_test_aftersale.db")

from app import create_app  # noqa: E402
from app.db import q, x, now  # noqa: E402
from app.modules import aftersale as m  # noqa: E402

_seq = [1000]


def mk_delivered(amount=None, items=None, shop_id=1):
    """插入一笔已签收订单。items: [(product_id, qty, price)]，默认取第一个商品 1 件。"""
    _seq[0] += 1
    if items is None:
        p = q("SELECT id, price FROM products ORDER BY id LIMIT 1", one=True)
        items = [(p["id"], 1, p["price"])]
    amt = round(amount if amount is not None else sum(qy * pr for _, qy, pr in items), 2)
    t0 = now() - 3600
    oid = x("""INSERT INTO orders(shop_id,platform_no,buyer,receiver,address,region,amount,status,
               warehouse_id,auto,created_at,paid_at,shipped_at,delivered_at,cost)
               VALUES(?,?,'测试买家','测试买家','上海市测试路1号','华东',?,'DELIVERED',1,0,?,?,?,?,0)""",
            (shop_id, f"T-AS-{_seq[0]}", amt, t0, t0, t0 + 60, t0 + 120))
    for pid, qy, pr in items:
        x("INSERT INTO order_items(order_id,product_id,qty,price) VALUES(?,?,?,?)", (oid, pid, qy, pr))
    return q("SELECT * FROM orders WHERE id=?", (oid,), one=True)


def stock_total(pid):
    return q("SELECT COALESCE(SUM(qty),0) v FROM stocks WHERE product_id=?", (pid,), one=True)["v"]


class TestAftersale(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(start_scheduler=False)
        cls.c = cls.app.test_client()
        cls.c.post("/api/login", json={"username": "admin", "password": "admin123"})
        cls.pid = q("SELECT id FROM products ORDER BY id LIMIT 1", one=True)["id"]
        cls.price = q("SELECT price FROM products WHERE id=?", (cls.pid,), one=True)["price"]

    # -------- 工具 --------
    def _create(self, order, atype="RETURN_REFUND", amount=None, reason="质量问题"):
        body = {"order_id": order["id"], "atype": atype, "reason": reason}
        if amount is not None:
            body["amount"] = amount
        r = self.c.post("/api/aftersale/create", json=body)
        self.assertEqual(r.status_code, 200)
        return r.get_json()

    def _tk(self, tid):
        return q("SELECT * FROM aftersale_tickets WHERE id=?", (tid,), one=True)

    def _post(self, path, body=None):
        return self.c.post(f"/api/aftersale{path}", json=body or {}).get_json()

    # -------- 用例 1：鉴权 --------
    def test_01_auth_required(self):
        anon = self.app.test_client()
        for path in ["/api/aftersale/list", "/api/aftersale/stats", "/api/aftersale/defects"]:
            self.assertEqual(anon.get(path).status_code, 401, path)
        self.assertEqual(anon.post("/api/aftersale/1/audit", json={"action": "approve"}).status_code, 401)
        self.assertEqual(self.c.get("/api/aftersale/list").status_code, 200)

    # -------- 用例 2：创建校验（仅 DELIVERED 可发起、RMA 单号生成） --------
    def test_02_create_requires_delivered(self):
        o = mk_delivered(items=[(self.pid, 1, 100.0)], amount=100.0)
        x("UPDATE orders SET status='SHIPPED' WHERE id=?", (o["id"],))
        r = self._create(dict(o, status="SHIPPED"))
        self.assertFalse(r["ok"])
        self.assertIn("已签收", r["msg"])
        x("UPDATE orders SET status='DELIVERED' WHERE id=?", (o["id"],))
        r = self._create(o, atype="RETURN_REFUND")
        self.assertTrue(r["ok"])
        self.assertTrue(r["rma_no"].startswith("RMA-"))
        self.assertEqual(r["status"], "PENDING")
        t = self._tk(r["id"])
        self.assertEqual(t["order_id"], o["id"])
        self.assertEqual(t["amount"], 100.0)
        # 非法类型
        r2 = self.c.post("/api/aftersale/create",
                         json={"order_id": o["id"], "atype": "XXX", "reason": "质量问题"}).get_json()
        self.assertFalse(r2["ok"])

    # -------- 用例 3：小额仅退款自动秒退 --------
    def test_03_small_refund_auto_approved(self):
        o = mk_delivered(items=[(self.pid, 1, 30.0)], amount=30.0)
        r = self._create(o, atype="REFUND_ONLY", amount=30.0, reason="不想要")
        self.assertTrue(r["ok"])
        t = self._tk(r["id"])
        self.assertEqual(t["status"], "REFUNDED", "金额<50 的仅退款必须自动秒退")
        self.assertEqual(t["refund_amount"], 30.0)
        self.assertIsNotNone(t["audited_at"])
        self.assertIsNotNone(t["refunded_at"])
        rf = q("SELECT * FROM aftersale_refunds WHERE ticket_id=?", (r["id"],))
        self.assertEqual(len(rf), 1)
        self.assertEqual(rf[0]["amount"], 30.0)
        ops = q("SELECT action FROM aftersale_ops WHERE ticket_id=? ORDER BY id", (r["id"],))
        self.assertEqual([o_["action"] for o_ in ops], ["创建工单", "审核同意", "退款登记"])
        # 大额仅退款不秒退，停在待审核
        o2 = mk_delivered(items=[(self.pid, 1, 120.0)], amount=120.0)
        r2 = self._create(o2, atype="REFUND_ONLY", amount=120.0)
        self.assertEqual(self._tk(r2["id"])["status"], "PENDING")

    # -------- 用例 4：状态机全流程 + 时间戳/操作记录 --------
    def test_04_state_machine_full_flow(self):
        o = mk_delivered(items=[(self.pid, 2, 60.0)], amount=120.0)
        tid = self._create(o, atype="RETURN_REFUND")["id"]
        # 非法跃迁：未同意不能收货/质检/退款
        self.assertFalse(self._post(f"/{tid}/receive")["ok"])
        self.assertFalse(self._post(f"/{tid}/inspect", {"results": [{"product_id": self.pid, "good": 1, "bad": 0}]})["ok"])
        self.assertFalse(self._post(f"/{tid}/refund", {"amount": 10})["ok"])
        self.assertFalse(self._post(f"/{tid}/close")["ok"])
        # 待审核 → 已同意
        r = self._post(f"/{tid}/audit", {"action": "approve"})
        self.assertTrue(r["ok"]); self.assertEqual(r["status"], "APPROVED")
        # 已同意 → 已收货
        r = self._post(f"/{tid}/receive")
        self.assertTrue(r["ok"]); self.assertEqual(r["status"], "RECEIVED")
        # 已收货 → 质检完成
        r = self._post(f"/{tid}/inspect", {"results": [{"product_id": self.pid, "good": 2, "bad": 0}]})
        self.assertTrue(r["ok"]); self.assertEqual(r["status"], "INSPECTED")
        # 质检完成 → 已退款 → 关闭
        r = self._post(f"/{tid}/refund", {"amount": 120.0})
        self.assertTrue(r["ok"]); self.assertEqual(r["status"], "REFUNDED")
        r = self._post(f"/{tid}/close")
        self.assertTrue(r["ok"]); self.assertEqual(r["status"], "CLOSED")
        t = self._tk(tid)
        for f in ("created_at", "audited_at", "received_at", "inspected_at", "refunded_at", "closed_at"):
            self.assertIsNotNone(t[f], f"{f} 必须留时间戳")
        self.assertLessEqual(t["created_at"], t["audited_at"])
        self.assertLessEqual(t["audited_at"], t["received_at"])
        self.assertLessEqual(t["received_at"], t["inspected_at"])
        self.assertLessEqual(t["inspected_at"], t["refunded_at"])
        self.assertLessEqual(t["refunded_at"], t["closed_at"])
        ops = q("SELECT action FROM aftersale_ops WHERE ticket_id=? ORDER BY id", (tid,))
        self.assertEqual([o_["action"] for o_ in ops],
                         ["创建工单", "审核同意", "收货登记", "质检完成", "退款登记", "关闭工单"])

    # -------- 用例 5：拒绝分支 --------
    def test_05_reject_branch(self):
        o = mk_delivered(items=[(self.pid, 1, 80.0)], amount=80.0)
        tid = self._create(o)["id"]
        r = self._post(f"/{tid}/audit", {"action": "reject", "note": "超出退货期限"})
        self.assertTrue(r["ok"]); self.assertEqual(r["status"], "REJECTED")
        t = self._tk(tid)
        self.assertEqual(t["reject_reason"], "超出退货期限")
        self.assertIsNotNone(t["closed_at"])
        # 拒绝后不可再操作
        self.assertFalse(self._post(f"/{tid}/audit", {"action": "approve"})["ok"])
        self.assertFalse(self._post(f"/{tid}/receive")["ok"])
        # 拒绝后同一订单可重新发起
        self.assertTrue(self._create(o)["ok"])

    # -------- 用例 6：良品质检自动回补库存（stocks + stock_logs IN, ref=RMA） --------
    def test_06_good_replenishes_stock(self):
        o = mk_delivered(items=[(self.pid, 2, 50.0)], amount=100.0)
        rr = self._create(o, atype="RETURN_REFUND")
        tid, rma = rr["id"], rr["rma_no"]
        self._post(f"/{tid}/audit", {"action": "approve"})
        self._post(f"/{tid}/receive")
        before = stock_total(self.pid)
        r = self._post(f"/{tid}/inspect", {"results": [{"product_id": self.pid, "good": 2, "bad": 0}]})
        self.assertTrue(r["ok"])
        self.assertEqual(stock_total(self.pid), before + 2, "良品必须全额回补库存")
        lg = q("SELECT * FROM stock_logs WHERE ref=? AND type='IN'", (rma,))
        self.assertEqual(len(lg), 1)
        self.assertEqual(lg[0]["delta"], 2)
        self.assertEqual(lg[0]["product_id"], self.pid)
        self.assertEqual(lg[0]["warehouse_id"], 1)  # 回补到原订单发货仓
        self.assertEqual(q("SELECT COUNT(*) n FROM aftersale_defects WHERE ticket_id=?",
                           (tid,), one=True)["n"], 0)

    # -------- 用例 7：次品不回补、入次品账；翻新/报废处理 --------
    def test_07_defect_no_replenish(self):
        o = mk_delivered(items=[(self.pid, 3, 40.0)], amount=120.0)
        rr = self._create(o, atype="RETURN_REFUND")
        tid, rma = rr["id"], rr["rma_no"]
        self._post(f"/{tid}/audit", {"action": "approve"})
        self._post(f"/{tid}/receive")
        before = stock_total(self.pid)
        r = self._post(f"/{tid}/inspect", {"results": [{"product_id": self.pid, "good": 1, "bad": 2}]})
        self.assertTrue(r["ok"])
        self.assertEqual(stock_total(self.pid), before + 1, "只有良品回补，次品不得回补")
        d = q("SELECT * FROM aftersale_defects WHERE ticket_id=?", (tid,))
        self.assertEqual(len(d), 1)
        self.assertEqual(d[0]["qty"], 2)
        self.assertEqual(d[0]["status"], "IN_STOCK")
        # 翻新回补：库存 +2，流水 ref=RMA-x-REP
        mid = stock_total(self.pid)
        r = self._post(f"/defects/{d[0]['id']}/handle", {"action": "repair"})
        self.assertTrue(r["ok"])
        self.assertEqual(stock_total(self.pid), mid + 2)
        self.assertTrue(q("SELECT 1 FROM stock_logs WHERE ref=? AND type='IN'",
                          (f"{rma}-REP",), one=True))
        # 已处理的次品不可重复处理（幂等）
        self.assertFalse(self._post(f"/defects/{d[0]['id']}/handle", {"action": "scrap"})["ok"])
        # 报废分支：不回补
        o2 = mk_delivered(items=[(self.pid, 1, 40.0)], amount=40.0)
        tid2 = self._create(o2, atype="RETURN_REFUND")["id"]
        self._post(f"/{tid2}/audit", {"action": "approve"})
        self._post(f"/{tid2}/receive")
        self._post(f"/{tid2}/inspect", {"results": [{"product_id": self.pid, "good": 0, "bad": 1}]})
        d2 = q("SELECT * FROM aftersale_defects WHERE ticket_id=?", (tid2,), one=True)
        before2 = stock_total(self.pid)
        self.assertTrue(self._post(f"/defects/{d2['id']}/handle", {"action": "scrap"})["ok"])
        self.assertEqual(stock_total(self.pid), before2)
        self.assertEqual(q("SELECT status FROM aftersale_defects WHERE id=?",
                           (d2["id"],), one=True)["status"], "SCRAPPED")

    # -------- 用例 8：部分退款金额计算与超额拦截 --------
    def test_08_partial_refund(self):
        o = mk_delivered(items=[(self.pid, 1, 100.0)], amount=100.0)
        tid = self._create(o, atype="REFUND_ONLY", amount=100.0)["id"]  # ≥50 不秒退
        self.assertEqual(self._tk(tid)["status"], "PENDING")
        self._post(f"/{tid}/audit", {"action": "approve"})
        # 第一次部分退款 40
        r = self._post(f"/{tid}/refund", {"amount": 40})
        self.assertTrue(r["ok"])
        self.assertEqual(r["refund_amount"], 40.0)
        self.assertEqual(r["remaining"], 60.0)
        self.assertEqual(r["status"], "REFUNDED")
        # 超额退款拦截：40 + 70 > 100
        r = self._post(f"/{tid}/refund", {"amount": 70})
        self.assertFalse(r["ok"])
        self.assertEqual(self._tk(tid)["refund_amount"], 40.0)
        # 非法金额拦截
        self.assertFalse(self._post(f"/{tid}/refund", {"amount": 0})["ok"])
        self.assertFalse(self._post(f"/{tid}/refund", {"amount": "abc"})["ok"])
        # 补足剩余 60，退满
        r = self._post(f"/{tid}/refund", {"amount": 60})
        self.assertTrue(r["ok"])
        self.assertEqual(r["refund_amount"], 100.0)
        self.assertEqual(r["remaining"], 0.0)
        self.assertEqual(q("SELECT COUNT(*) n, SUM(amount) s FROM aftersale_refunds WHERE ticket_id=?",
                           (tid,), one=True)["s"], 100.0)

    # -------- 用例 9：售后率与统计口径 --------
    def test_09_rate_stats(self):
        r = self.c.get("/api/aftersale/stats").get_json()
        c = r["cards"]
        delivered = q("SELECT COUNT(*) n FROM orders WHERE status='DELIVERED'", one=True)["n"]
        total = q("SELECT COUNT(*) n FROM aftersale_tickets", one=True)["n"]
        self.assertEqual(c["delivered"], delivered)
        self.assertEqual(c["total"], total)
        self.assertEqual(c["rate"], round(total / delivered * 100, 2))
        self.assertEqual(c["refund_total"],
                         round(q("SELECT COALESCE(SUM(amount),0) v FROM aftersale_refunds",
                                 one=True)["v"], 2))
        self.assertEqual(c["pending"],
                         q("SELECT COUNT(*) n FROM aftersale_tickets WHERE status='PENDING'",
                           one=True)["n"])
        self.assertGreater(c["avg_hours"], 0)  # 演示数据里已有完结工单
        self.assertTrue(any(x_["reason"] for x_ in r["reasons"]))
        self.assertEqual(len(r["trend"]), 7)
        # 按店铺口径：tickets/delivered
        for s in r["by_shop"]:
            if s["delivered"]:
                self.assertEqual(s["rate"], round(s["tickets"] / s["delivered"] * 100, 2))

    # -------- 用例 10：幂等（重复审核 / 重复质检 / 重复工单） --------
    def test_10_idempotency(self):
        o = mk_delivered(items=[(self.pid, 1, 90.0)], amount=90.0)
        rr = self._create(o, atype="RETURN_REFUND")
        tid, rma = rr["id"], rr["rma_no"]
        # 同一订单存在进行中工单时不可重复发起
        dup = self._create(o)
        self.assertFalse(dup["ok"])
        self.assertIn("进行中", dup["msg"])
        # 重复审核
        self.assertTrue(self._post(f"/{tid}/audit", {"action": "approve"})["ok"])
        self.assertFalse(self._post(f"/{tid}/audit", {"action": "approve"})["ok"])
        self.assertEqual(q("SELECT COUNT(*) n FROM aftersale_ops WHERE ticket_id=? AND action='审核同意'",
                           (tid,), one=True)["n"], 1)
        # 重复收货
        self.assertTrue(self._post(f"/{tid}/receive")["ok"])
        self.assertFalse(self._post(f"/{tid}/receive")["ok"])
        # 重复质检不得二次回补库存
        before = stock_total(self.pid)
        self.assertTrue(self._post(f"/{tid}/inspect",
                                   {"results": [{"product_id": self.pid, "good": 1, "bad": 0}]})["ok"])
        self.assertFalse(self._post(f"/{tid}/inspect",
                                    {"results": [{"product_id": self.pid, "good": 1, "bad": 0}]})["ok"])
        self.assertEqual(stock_total(self.pid), before + 1)
        self.assertEqual(q("SELECT COUNT(*) n FROM stock_logs WHERE ref=? AND type='IN'",
                           (rma,), one=True)["n"], 1)

    # -------- 用例 11：补发同意后自动建换发单并扣库存 --------
    def test_11_resend_deducts_stock(self):
        o = mk_delivered(items=[(self.pid, 2, 45.0)], amount=90.0)
        rr = self._create(o, atype="RESEND", reason="破损")
        tid, rma = rr["id"], rr["rma_no"]
        before = stock_total(self.pid)
        r = self._post(f"/{tid}/audit", {"action": "approve"})
        self.assertTrue(r["ok"])
        self.assertEqual(r["status"], "RESENT", "补发同意后应直接进入已换发")
        self.assertEqual(stock_total(self.pid), before - 2, "补发必须扣减库存")
        lg = q("SELECT * FROM stock_logs WHERE ref=? AND type='OUT'", (rma,))
        self.assertEqual(len(lg), 1)
        self.assertEqual(lg[0]["delta"], -2)
        rs = q("SELECT * FROM aftersale_resends WHERE ticket_id=?", (tid,))
        self.assertEqual(len(rs), 1)
        self.assertEqual(rs[0]["status"], "CREATED")
        self.assertTrue(rs[0]["waybill"].startswith("RS"))
        self.assertIsNotNone(self._tk(tid)["resent_at"])
        # 补发类型不涉及退款
        self.assertFalse(self._post(f"/{tid}/refund", {"amount": 10})["ok"])
        # 换发出库单模拟发货任务
        x("UPDATE aftersale_resends SET ts=? WHERE id=?", (now() - 60, rs[0]["id"]))
        m._job_ship_resends()
        self.assertEqual(q("SELECT status FROM aftersale_resends WHERE id=?",
                           (rs[0]["id"],), one=True)["status"], "SHIPPED")

    # -------- 用例 12：换货全流程（同意建换发扣库存 → 寄回 → 质检后闭环） --------
    def test_12_exchange_flow(self):
        o = mk_delivered(items=[(self.pid, 1, 70.0)], amount=70.0)
        rr = self._create(o, atype="EXCHANGE", reason="尺寸不合")
        tid = rr["id"]
        before = stock_total(self.pid)
        r = self._post(f"/{tid}/audit", {"action": "approve"})
        self.assertTrue(r["ok"])
        self.assertEqual(r["status"], "APPROVED", "换货同意后等待买家寄回")
        self.assertEqual(stock_total(self.pid), before - 1, "换货同意即扣库存发新品")
        self.assertEqual(q("SELECT COUNT(*) n FROM aftersale_resends WHERE ticket_id=?",
                           (tid,), one=True)["n"], 1)
        self._post(f"/{tid}/receive")
        r = self._post(f"/{tid}/inspect", {"results": [{"product_id": self.pid, "good": 1, "bad": 0}]})
        self.assertTrue(r["ok"])
        self.assertEqual(r["status"], "RESENT", "换货质检完成后进入已换发")
        self.assertEqual(stock_total(self.pid), before, "旧品回补后库存打平")
        self.assertTrue(self._post(f"/{tid}/close")["ok"])

    # -------- 用例 13：自动生成任务（平台推送模拟） --------
    def test_13_auto_generation_job(self):
        for _ in range(6):
            mk_delivered(items=[(self.pid, 1, 66.0)], amount=66.0)
        before = q("SELECT COUNT(*) n FROM aftersale_tickets", one=True)["n"]
        from app.db import set_setting
        set_setting("aftersale_auto_gen_prob", 1.0)  # 拉满概率保证必然生成
        try:
            n = m._job_auto_gen()
        finally:
            set_setting("aftersale_auto_gen_prob", 0.03)
        self.assertGreaterEqual(n, 1)
        after = q("SELECT COUNT(*) n FROM aftersale_tickets", one=True)["n"]
        self.assertEqual(after, before + n)
        t = q("SELECT * FROM aftersale_tickets ORDER BY id DESC LIMIT 1", one=True)
        self.assertEqual(t["auto"], 1)
        self.assertIn(t["reason"], ["质量问题", "不想要", "尺寸不合", "破损"])
        # 自动审核兜底任务：小额仅退款被秒退
        o = mk_delivered(items=[(self.pid, 1, 20.0)], amount=20.0)
        tk, err = m._create_ticket(dict(o), "RETURN_REFUND", "破损", auto=1, operator="平台推送")
        self.assertIsNone(err)
        x("UPDATE aftersale_tickets SET atype='REFUND_ONLY' WHERE id=?", (tk["id"],))  # 构造漏网小额单
        m._job_auto_audit()
        self.assertEqual(self._tk(tk["id"])["status"], "REFUNDED")

    # -------- 用例 14：退货物流跟踪：登记运单 → 在途 → 自动收货 --------
    def test_14_return_tracking_auto_receive(self):
        o = mk_delivered(items=[(self.pid, 1, 88.0)], amount=88.0)
        tid = self._create(o, atype="RETURN_REFUND")["id"]
        # 未同意前不可登记运单
        r = self._post(f"/{tid}/return_waybill", {"waybill": "SF123456789012", "carrier": "顺丰"})
        self.assertFalse(r["ok"])
        self._post(f"/{tid}/audit", {"action": "approve"})
        # 空运单拦截
        self.assertFalse(self._post(f"/{tid}/return_waybill", {"waybill": "  "})["ok"])
        r = self._post(f"/{tid}/return_waybill", {"waybill": "SF123456789012", "carrier": "顺丰"})
        self.assertTrue(r["ok"])
        # 重复登记拦截（幂等）
        self.assertFalse(self._post(f"/{tid}/return_waybill", {"waybill": "SF999", "carrier": "中通"})["ok"])
        ret = q("SELECT * FROM aftersale_returns WHERE ticket_id=?", (tid,), one=True)
        self.assertEqual(ret["status"], "IN_TRANSIT")
        # 模拟物流送达：跟踪任务自动收货
        x("UPDATE aftersale_returns SET ts=? WHERE id=?", (now() - 60, ret["id"]))
        m._job_track_returns()
        self.assertEqual(q("SELECT status FROM aftersale_returns WHERE id=?",
                           (ret["id"],), one=True)["status"], "ARRIVED")
        t = self._tk(tid)
        self.assertEqual(t["status"], "RECEIVED", "退货送达后必须自动完成收货登记")
        self.assertIsNotNone(t["received_at"])
        # 重复跑任务不重复收货
        m._job_track_returns()
        self.assertEqual(q("SELECT COUNT(*) n FROM aftersale_ops WHERE ticket_id=? AND action='收货登记'",
                           (tid,), one=True)["n"], 1)

    # -------- 用例 15：SLA 超时告警（写核心 alerts 表，去重） --------
    def test_15_sla_alert(self):
        o = mk_delivered(items=[(self.pid, 1, 75.0)], amount=75.0)
        rr = self._create(o, atype="RETURN_REFUND")
        tid, rma = rr["id"], rr["rma_no"]
        x("UPDATE aftersale_tickets SET created_at=? WHERE id=?", (now() - 3600, tid))
        n = m._job_sla_alerts()
        self.assertGreaterEqual(n, 1)
        title = f"售后工单 {rma} 待审核超时"
        self.assertEqual(q("SELECT COUNT(*) n FROM alerts WHERE title=?", (title,), one=True)["n"], 1)
        # 再跑一次不得重复告警
        m._job_sla_alerts()
        self.assertEqual(q("SELECT COUNT(*) n FROM alerts WHERE title=?", (title,), one=True)["n"], 1)
        self._post(f"/{tid}/audit", {"action": "approve"})  # 清理：避免影响后续待审核计数

    # -------- 用例 16：协商留言 --------
    def test_16_messages(self):
        o = mk_delivered(items=[(self.pid, 1, 95.0)], amount=95.0)
        tid = self._create(o, atype="RETURN_REFUND")["id"]
        r = self._post(f"/{tid}/message", {"content": "买家你好，已安排审核"})
        self.assertTrue(r["ok"])
        self.assertFalse(self._post(f"/{tid}/message", {"content": "   "})["ok"])
        d = self.c.get(f"/api/aftersale/ticket/{tid}").get_json()
        senders = [msg["sender"] for msg in d["messages"]]
        self.assertTrue(any(s.startswith("客服·") for s in senders))
        self.assertEqual(d["messages"][-1]["content"], "买家你好，已安排审核")
        self.assertEqual(self.c.post("/api/aftersale/999999/message",
                                     json={"content": "x"}).status_code, 404)

    # -------- 用例 17：CSV 导出 --------
    def test_17_csv_export(self):
        r = self.c.get("/api/aftersale/export/tickets.csv")
        self.assertEqual(r.status_code, 200)
        self.assertIn("text/csv", r.content_type)
        self.assertIn("attachment", r.headers.get("Content-Disposition", ""))
        body = r.get_data(as_text=True)
        self.assertIn("RMA单号", body)
        self.assertIn("RMA-", body)
        r = self.c.get("/api/aftersale/export/refunds.csv")
        self.assertEqual(r.status_code, 200)
        self.assertIn("退款ID", r.get_data(as_text=True))
        # 导出行数与库内一致（含表头）
        n = q("SELECT COUNT(*) n FROM aftersale_tickets", one=True)["n"]
        lines = [l for l in self.c.get("/api/aftersale/export/tickets.csv")
                 .get_data(as_text=True).strip().splitlines() if l]
        self.assertEqual(len(lines), n + 1)

    # -------- 用例 18：关键字搜索 + 批量审核 --------
    def test_18_search_and_batch_audit(self):
        o1 = mk_delivered(items=[(self.pid, 1, 77.0)], amount=77.0)
        o2 = mk_delivered(items=[(self.pid, 1, 78.0)], amount=78.0)
        r1, r2 = self._create(o1), self._create(o2)
        # 精确搜索 RMA 单号只命中一条
        d = self.c.get(f"/api/aftersale/list?kw={r1['rma_no']}").get_json()
        self.assertEqual(d["total"], 1)
        self.assertEqual(d["rows"][0]["rma_no"], r1["rma_no"])
        # 搜索不存在的关键字
        d = self.c.get("/api/aftersale/list?kw=不存在的关键字XYZ").get_json()
        self.assertEqual(d["total"], 0)
        # 批量同意：两笔 PENDING + 一笔已终态的（应被跳过）
        closed = q("SELECT id FROM aftersale_tickets WHERE status IN ('CLOSED','REFUNDED') LIMIT 1",
                   one=True)["id"]
        r = self._post("/batch_audit", {"ids": [r1["id"], r2["id"], closed], "action": "approve"})
        self.assertTrue(r["ok"])
        self.assertEqual(sorted(r["done"]), sorted([r1["id"], r2["id"]]))
        self.assertIn(closed, r["skipped"])
        self.assertEqual(self._tk(r1["id"])["status"], "APPROVED")
        self.assertEqual(self._tk(r2["id"])["status"], "APPROVED")
        # 参数校验
        self.assertFalse(self._post("/batch_audit", {"ids": [], "action": "approve"})["ok"])
        self.assertFalse(self._post("/batch_audit", {"ids": [r1["id"]], "action": "xxx"})["ok"])
        # 类型过滤：atype 过滤结果必须全部为该类型
        d = self.c.get("/api/aftersale/list?atype=RESEND").get_json()
        self.assertTrue(all(row["atype"] == "RESEND" for row in d["rows"]))
        self.assertEqual(d["total"],
                         q("SELECT COUNT(*) n FROM aftersale_tickets WHERE atype='RESEND'",
                           one=True)["n"])
        # 操作审计流水接口
        f = self.c.get("/api/aftersale/ops").get_json()
        self.assertGreater(len(f["rows"]), 0)
        self.assertIn("rma_no", f["rows"][0])

    # -------- 用例 19：退款按日汇总口径 --------
    def test_19_refunds_by_day(self):
        d = self.c.get("/api/aftersale/refunds").get_json()
        self.assertEqual(len(d["by_day"]), 7)
        st = self.c.get("/api/aftersale/stats").get_json()
        self.assertEqual(d["by_day"][-1]["amount"], st["cards"]["refund_today"],
                         "按日汇总的今天一栏必须与看板『今日退款』一致")
        self.assertGreater(d["by_day"][-1]["amount"], 0, "本测试产生的退款都在今天，今日金额应大于 0")
        # 近 7 天汇总不得超过全量退款总额
        self.assertLessEqual(round(sum(x_["amount"] for x_ in d["by_day"]), 2),
                             d["summary"]["total"] + 1e-6)

    # -------- 用例 20：售后简报与高风险买家 --------
    def test_20_summary_and_risk_buyers(self):
        d = self.c.get("/api/aftersale/summary").get_json()
        self.assertTrue(d["text"].startswith("【售后简报】"))
        self.assertIn("售后率", d["text"])
        # 测试买家（mk_delivered 固定 buyer=测试买家）已产生多笔售后，必然进入高风险名单
        buyers = {r["buyer"]: r for r in d["risk_buyers"]}
        self.assertIn("测试买家", buyers)
        self.assertGreaterEqual(buyers["测试买家"]["n"], 2)
        db_n = q("SELECT COUNT(*) n FROM aftersale_tickets WHERE buyer='测试买家' AND status<>'REJECTED'",
                 one=True)["n"]
        self.assertEqual(buyers["测试买家"]["n"], db_n, "高风险买家单数口径 = 非拒绝工单数")

    # -------- 用例 21：接口面 / 详情 / 配置 --------
    def test_21_api_surface(self):
        for path in ["/list", "/list?status=PENDING&page=1", "/orders", "/stats",
                     "/defects", "/refunds", "/resends", "/config", "/summary"]:
            self.assertEqual(self.c.get("/api/aftersale" + path).status_code, 200, path)
        tid = q("SELECT id FROM aftersale_tickets ORDER BY id LIMIT 1", one=True)["id"]
        d = self.c.get(f"/api/aftersale/ticket/{tid}").get_json()
        self.assertTrue(d["ok"])
        self.assertIn("ticket", d)
        self.assertIn("ops", d)
        self.assertGreater(len(d["ops"]), 0)
        self.assertEqual(self.c.get("/api/aftersale/ticket/999999").status_code, 404)
        # 配置读写闭环
        r = self.c.post("/api/aftersale/config", json={"auto_refund_limit": 30}).get_json()
        self.assertTrue(r["ok"])
        self.assertEqual(self.c.get("/api/aftersale/config").get_json()["auto_refund_limit"], 30.0)
        # 阈值调低后 40 元仅退款不再秒退
        o = mk_delivered(items=[(self.pid, 1, 40.0)], amount=40.0)
        tid2 = self._create(o, atype="REFUND_ONLY", amount=40.0)["id"]
        self.assertEqual(self._tk(tid2)["status"], "PENDING")
        self.c.post("/api/aftersale/config", json={"auto_refund_limit": 50})
        # 质检数量越界拦截
        o2 = mk_delivered(items=[(self.pid, 1, 80.0)], amount=80.0)
        tid3 = self._create(o2, atype="RETURN_REFUND")["id"]
        self._post(f"/{tid3}/audit", {"action": "approve"})
        self._post(f"/{tid3}/receive")
        r = self._post(f"/{tid3}/inspect", {"results": [{"product_id": self.pid, "good": 2, "bad": 1}]})
        self.assertFalse(r["ok"], "良品+次品超过退货数量必须被拦截")
        self.assertEqual(self._tk(tid3)["status"], "RECEIVED")


if __name__ == "__main__":
    unittest.main(verbosity=2)
