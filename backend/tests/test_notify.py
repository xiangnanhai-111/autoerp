"""通知中心模块测试：事件触发 / 订阅过滤 / 模板渲染 / 聚合 / 免打扰 / 收件箱 / 渠道启停 / 降级重试 / 鉴权。
运行：cd backend && python -m unittest tests.test_notify -v
"""
import os, time, unittest

os.environ["ERP_DB"] = "/tmp/erp_test_notify.db"
os.environ["ERP_NO_SCHED"] = "1"
os.environ.setdefault("ERP_ADMIN_PASS", "admin123")  # 测试用初始管理密码（走正式环境变量通道）
if os.path.exists("/tmp/erp_test_notify.db"):
    os.remove("/tmp/erp_test_notify.db")

from app import create_app  # noqa: E402
from app.db import q, x, now  # noqa: E402

UNREACHABLE = '{"webhook": "http://127.0.0.1:1/hook"}'  # 端口 1 立即拒绝连接 → 优雅降级路径


class TestNotify(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(start_scheduler=False)
        cls.c = cls.app.test_client()
        cls.c.post("/api/login", json={"username": "admin", "password": "admin123"})
        # 企微渠道指向不可达地址（测试环境无外网，验证降级路径且不拖慢用例）
        cls.wecom = q("SELECT id FROM notify_channels WHERE ctype='wecom'", one=True)["id"]
        cls.inbox = q("SELECT id FROM notify_channels WHERE ctype='inbox'", one=True)["id"]
        cls.c.post(f"/api/notify/channels/{cls.wecom}", json={"config_json": UNREACHABLE})
        # 默认关闭聚合与免打扰，相关用例内单独开启
        cls.c.post("/api/notify/settings",
                   json={"dnd": {"enabled": False, "start": "22:00", "end": "08:00"}, "agg_window": 0})

    # -------- 辅助 --------
    def scan(self):
        r = self.c.post("/api/notify/scan")
        self.assertEqual(r.status_code, 200)
        return r.get_json()

    def add_alert(self, level, title, atype="test_at", detail="测试详情"):
        return x("INSERT INTO alerts(ts,level,atype,title,detail) VALUES(?,?,?,?,?)",
                 (now(), level, atype, title, detail))

    def msgs(self, **kw):
        cond = " AND ".join(f"{k}=?" for k in kw) or "1=1"
        return q(f"SELECT * FROM notify_messages WHERE {cond} ORDER BY id", tuple(kw.values()))

    # -------- 用例 --------
    def test_01_seed_channels_and_overview(self):
        d = self.c.get("/api/notify/channels").get_json()
        types = {r["ctype"] for r in d["rows"]}
        self.assertTrue({"inbox", "wecom", "dingtalk", "email"} <= types)
        ov = self.c.get("/api/notify/overview").get_json()
        for k in ("unread", "today_sent", "degraded", "delayed", "agg_blocked"):
            self.assertIn(k, ov)
        self.assertGreaterEqual(ov["unread"], 1)  # 欢迎消息未读

    def test_02_alert_triggers_notification(self):
        self.add_alert("HIGH", "超卖风险：SKU-XX 可售为负")
        self.scan()
        ib = self.msgs(event_type="alert_high", ctype="inbox")
        self.assertEqual(len(ib), 1)
        self.assertEqual(ib[0]["status"], "SENT")           # 站内信真实投递
        self.assertEqual(ib[0]["receiver"], "admin")
        wc = self.msgs(event_type="alert_high", ctype="wecom")
        self.assertEqual(len(wc), 1)
        self.assertEqual(wc[0]["status"], "DEGRADED")       # 无外网 → 降级待发
        self.assertIn("markdown", wc[0]["rendered"])        # 企微 markdown 报文已真实拼装
        before = len(self.msgs())
        self.scan()                                         # 幂等：同一告警不重复触发
        self.assertEqual(len(self.msgs()), before)

    def test_03_source_scan_all_kinds(self):
        oid = x("""INSERT INTO orders(shop_id,platform_no,buyer,receiver,address,region,amount,status,
                   exception_reason,created_at) VALUES(1,'NTF-EX-1','张三','张三','地址','华东',88,
                   'EXCEPTION','命中黑名单',?)""", (now(),))
        x("""INSERT INTO orders(shop_id,platform_no,buyer,amount,status,profit,created_at)
             VALUES(1,'NTF-LOSS-1','李四',50,'DELIVERED',-12.5,?)""", (now(),))
        x("INSERT INTO purchase_orders(supplier_id,status,created_at,total_cost) VALUES(1,'SUGGESTED',?,6800)", (now(),))
        x("""INSERT INTO recons(order_id,expected,actual,diff,status,category,created_at)
             VALUES(?,95.0,90.5,-4.5,'DIFF','佣金异常',?)""", (oid, now()))
        x("""INSERT INTO stock_logs(ts,product_id,warehouse_id,delta,type,ref)
             VALUES(?,1,1,-3,'ADJ','盘点差异修正')""", (now(),))
        self.scan()
        for et in ("exception_order", "loss_order", "po_pending", "recon_diff", "stocktake_diff"):
            rows = self.msgs(event_type=et, ctype="inbox")
            self.assertGreaterEqual(len(rows), 1, f"事件 {et} 未生成通知")
            self.assertEqual(rows[-1]["status"], "SENT")
        loss = self.msgs(event_type="loss_order", ctype="inbox")[-1]
        self.assertIn("NTF-LOSS-1", loss["title"])
        self.assertIn("12.5", loss["title"])                # {loss} 变量 = 亏损绝对值

    def test_04_template_variable_render(self):
        marker = "模板渲染专用告警XYZ"
        self.add_alert("HIGH", marker, atype="tpl_case", detail="detail-abc")
        self.scan()
        m = self.msgs(event_type="alert_high", ctype="inbox")[-1]
        self.assertIn("【高危告警】", m["title"])            # 模板前缀
        self.assertIn(marker, m["title"])                   # {title} 替换
        self.assertIn("tpl_case", m["body"])                # {atype} 替换
        self.assertIn("detail-abc", m["body"])              # {detail} 替换
        self.assertNotIn("{title}", m["title"])
        # 自定义模板立即生效
        tpl = q("SELECT id FROM notify_templates WHERE event_type='alert_high'", one=True)
        r = self.c.post(f"/api/notify/templates/{tpl['id']}",
                        json={"title_tpl": "T#{title}#", "body_tpl": "B#{atype}#"})
        self.assertTrue(r.get_json()["ok"])
        self.add_alert("HIGH", "第二次渲染", atype="tpl2")
        self.scan()
        m2 = self.msgs(event_type="alert_high", ctype="inbox")[-1]
        self.assertEqual(m2["title"], "T#第二次渲染#")
        self.assertEqual(m2["body"], "B#tpl2#")
        x("UPDATE notify_templates SET title_tpl=?, body_tpl=? WHERE id=?",
          ("【高危告警】{title}", "级别 {level} / 类型 {atype}。{detail}", tpl["id"]))

    def test_05_subscription_filter(self):
        # 未订阅的「渠道×事件」不发：po_pending 仅订阅了站内信，企微不应有消息
        self.assertEqual(len(self.msgs(event_type="po_pending", ctype="wecom")), 0)
        # 取消站内信订阅后，同类事件完全不产生通知
        r = self.c.post("/api/notify/subs/toggle",
                        json={"event_type": "po_pending", "channel_id": self.inbox, "receiver": "admin"})
        self.assertEqual(r.get_json()["enabled"], 0)
        before = len(self.msgs(event_type="po_pending"))
        x("INSERT INTO purchase_orders(supplier_id,status,created_at,total_cost) VALUES(1,'SUGGESTED',?,7200)", (now(),))
        self.scan()
        self.assertEqual(len(self.msgs(event_type="po_pending")), before, "未订阅仍产生了通知")
        # 恢复订阅后重新可达
        self.c.post("/api/notify/subs/toggle",
                    json={"event_type": "po_pending", "channel_id": self.inbox, "receiver": "admin"})
        x("INSERT INTO purchase_orders(supplier_id,status,created_at,total_cost) VALUES(1,'SUGGESTED',?,7300)", (now(),))
        self.scan()
        self.assertEqual(len(self.msgs(event_type="po_pending")), before + 1)

    def test_06_aggregation_window(self):
        self.c.post("/api/notify/settings",
                    json={"dnd": {"enabled": False, "start": "22:00", "end": "08:00"}, "agg_window": 10})
        base = len(self.msgs(event_type="alert_med", ctype="inbox"))
        self.add_alert("MED", "聚合窗口告警一号", atype="agg_case")
        self.add_alert("MED", "聚合窗口告警二号", atype="agg_case")
        self.scan()
        rows = self.msgs(event_type="alert_med", ctype="inbox")
        self.assertEqual(len(rows), base + 1, "聚合窗口内同事件应只发 1 条")
        self.assertEqual(rows[-1]["agg_count"], 2)          # 第二条累加到聚合计数
        ov = self.c.get("/api/notify/overview").get_json()
        self.assertGreaterEqual(ov["agg_blocked"], 1)
        self.c.post("/api/notify/settings",
                    json={"dnd": {"enabled": False, "start": "22:00", "end": "08:00"}, "agg_window": 0})

    def test_07_dnd_delay_and_flush(self):
        lt = time.localtime()
        start = f"{(lt.tm_hour - 1) % 24:02d}:00"
        end = f"{(lt.tm_hour + 1) % 24:02d}:00"          # 当前时刻必然处于免打扰时段内
        self.c.post("/api/notify/settings", json={"dnd": {"enabled": True, "start": start, "end": end},
                                                  "agg_window": 0})
        self.add_alert("MED", "免打扰期间的中级告警", atype="dnd_med")
        self.add_alert("HIGH", "免打扰期间的高危告警", atype="dnd_high")
        self.scan()
        med = self.msgs(event_type="alert_med", ctype="inbox")[-1]
        self.assertEqual(med["status"], "DELAYED", "免打扰时段内低级别应延迟")
        self.assertGreater(med["deliver_after"], now())
        high = self.msgs(event_type="alert_high", ctype="inbox")[-1]
        self.assertEqual(high["status"], "SENT", "HIGH 级别不受免打扰限制")
        # 模拟时段结束：deliver_after 提前，扫描即补发
        x("UPDATE notify_messages SET deliver_after=? WHERE id=?", (now() - 1, med["id"]))
        r = self.scan()
        self.assertGreaterEqual(r["flushed"], 1)
        self.assertEqual(q("SELECT status FROM notify_messages WHERE id=?", (med["id"],), one=True)["status"], "SENT")
        self.c.post("/api/notify/settings",
                    json={"dnd": {"enabled": False, "start": "22:00", "end": "08:00"}, "agg_window": 0})

    def test_08_inbox_read_flow(self):
        n0 = self.c.get("/api/notify/unread_count").get_json()["unread"]
        self.assertGreater(n0, 0)
        d = self.c.get("/api/notify/inbox?tab=unread").get_json()
        self.assertTrue(all(r["unread"] for r in d["rows"]))
        mid = d["rows"][0]["id"]
        self.c.post(f"/api/notify/inbox/{mid}/read")
        self.assertEqual(self.c.get("/api/notify/unread_count").get_json()["unread"], n0 - 1)
        self.assertIsNotNone(q("SELECT read_at FROM notify_messages WHERE id=?", (mid,), one=True)["read_at"])
        self.c.post("/api/notify/inbox/read_all")           # 一键全部已读
        self.assertEqual(self.c.get("/api/notify/unread_count").get_json()["unread"], 0)
        d2 = self.c.get("/api/notify/inbox?tab=read").get_json()
        self.assertGreater(d2["total"], 0)
        self.assertTrue(all(not r["unread"] for r in d2["rows"]))

    def test_09_disabled_channel_not_send(self):
        self.c.post(f"/api/notify/channels/{self.inbox}/toggle")   # 停用站内信渠道
        marker = "渠道停用期间的告警"
        self.add_alert("HIGH", marker, atype="ch_off")
        self.scan()
        hit = [m for m in self.msgs(ctype="inbox") if marker in (m["title"] or "")]
        self.assertEqual(len(hit), 0, "渠道停用后不应再产生该渠道消息")
        wc = [m for m in self.msgs(ctype="wecom") if marker in (m["title"] or "")]
        self.assertEqual(len(wc), 1)                        # 其他渠道订阅不受影响
        r = self.c.post(f"/api/notify/channels/{self.inbox}/toggle").get_json()
        self.assertEqual(r["enabled"], 1)

    def test_10_degraded_retry_and_test_send(self):
        wc = self.msgs(ctype="wecom", status="DEGRADED")
        self.assertGreater(len(wc), 0)
        m = wc[-1]
        r = self.c.post(f"/api/notify/logs/{m['id']}/retry").get_json()
        self.assertEqual(r["status"], "DEGRADED")           # 仍不可达 → 保持降级
        m2 = q("SELECT * FROM notify_messages WHERE id=?", (m["id"],), one=True)
        self.assertGreater(m2["retries"], m["retries"])
        # 已发送消息不允许重试
        sent = self.msgs(ctype="inbox", status="SENT")[-1]
        self.assertEqual(self.c.post(f"/api/notify/logs/{sent['id']}/retry").status_code, 400)
        # 发送测试：站内信真发（收件箱可见），企微降级
        r = self.c.post(f"/api/notify/channels/{self.inbox}/test").get_json()
        self.assertTrue(r["ok"])
        self.assertEqual(r["status"], "SENT")
        t = self.msgs(event_type="test", ctype="inbox")[-1]
        self.assertEqual(t["receiver"], "admin")
        r2 = self.c.post(f"/api/notify/channels/{self.wecom}/test").get_json()
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["status"], "DEGRADED")

    def test_11_channel_crud_and_validation(self):
        bad = self.c.post("/api/notify/channels", json={"ctype": "dingtalk", "name": "坏配置", "config_json": "{oops"})
        self.assertEqual(bad.status_code, 400)
        bad2 = self.c.post("/api/notify/channels", json={"ctype": "nope", "name": "x"})
        self.assertEqual(bad2.status_code, 400)
        r = self.c.post("/api/notify/channels", json={
            "ctype": "dingtalk", "name": "钉钉测试群",
            "config_json": '{"webhook": "http://127.0.0.1:1/ding", "secret": "SECabc"}'}).get_json()
        self.assertTrue(r["ok"])
        cid = r["id"]
        # 新渠道订阅 → 触发事件 → 钉钉 markdown 报文拼装 + 降级
        self.c.post("/api/notify/subs/toggle",
                    json={"event_type": "alert_high", "channel_id": cid, "receiver": "admin"})
        self.add_alert("HIGH", "钉钉渠道联动告警", atype="dt_case")
        self.scan()
        dm = self.msgs(ctype="dingtalk", event_type="alert_high")
        self.assertEqual(len(dm), 1)
        self.assertEqual(dm[0]["status"], "DEGRADED")
        self.assertIn("msgtype", dm[0]["rendered"])
        self.assertIn("### ", dm[0]["rendered"])            # 钉钉 markdown 标题
        # 设置校验
        self.assertEqual(self.c.post("/api/notify/settings",
                                     json={"dnd": {"enabled": True, "start": "25:99x", "end": "08:00"},
                                           "agg_window": 5}).status_code, 400)
        self.assertEqual(self.c.post("/api/notify/settings",
                                     json={"dnd": {"enabled": False, "start": "22:00", "end": "08:00"},
                                           "agg_window": "abc"}).status_code, 400)

    def test_13_contacts_and_email_routing(self):
        bad = self.c.post("/api/notify/contacts", json={"name": "ops1", "email": "不是邮箱"})
        self.assertEqual(bad.status_code, 400)
        r = self.c.post("/api/notify/contacts", json={
            "name": "ops1", "email": "ops1@example.com", "mobile": "13800000000",
            "wecom_uid": "OpsUser", "note": "值班运营"}).get_json()
        self.assertTrue(r["ok"])
        dup = self.c.post("/api/notify/contacts", json={"name": "ops1"})
        self.assertEqual(dup.status_code, 400)
        # 邮件渠道（不可达 SMTP）+ 按联系人邮箱投递
        er = self.c.post("/api/notify/channels", json={
            "ctype": "email", "name": "邮件测试通道",
            "config_json": '{"host": "127.0.0.1", "port": 1, "ssl": false, "to": "fallback@example.com"}'}).get_json()
        self.assertTrue(er["ok"])
        self.c.post("/api/notify/subs/toggle",
                    json={"event_type": "alert_high", "channel_id": er["id"], "receiver": "ops1"})
        self.add_alert("HIGH", "邮件联系人路由告警", atype="mail_case")
        self.scan()
        em = self.msgs(ctype="email", receiver="ops1")
        self.assertEqual(len(em), 1)
        self.assertEqual(em[0]["status"], "DEGRADED")           # SMTP 不可达 → 优雅降级
        self.assertTrue(em[0]["rendered"].startswith("To: ops1@example.com"))  # 联系人邮箱优先于渠道默认

    def test_14_mention_payloads(self):
        wecom = q("SELECT id FROM notify_channels WHERE ctype='wecom'", one=True)["id"]
        ding = q("SELECT id FROM notify_channels WHERE ctype='dingtalk' ORDER BY id DESC", one=True)["id"]
        for cid in (wecom, ding):
            self.c.post("/api/notify/subs/toggle",
                        json={"event_type": "alert_high", "channel_id": cid, "receiver": "ops1"})
        self.add_alert("HIGH", "提醒渲染告警", atype="at_case")
        self.scan()
        wm = self.msgs(ctype="wecom", receiver="ops1")[-1]
        self.assertIn("<@OpsUser>", wm["rendered"])             # 企微 @UserID
        dm = self.msgs(ctype="dingtalk", receiver="ops1")[-1]
        self.assertIn("atMobiles", dm["rendered"])              # 钉钉 at 结构
        self.assertIn("13800000000", dm["rendered"])

    def test_15_daily_digest(self):
        r = self.c.post("/api/notify/digest/run", json={}).get_json()
        self.assertGreaterEqual(r["created"], 1)                # 摘要走订阅矩阵投递到收件箱
        dg = self.msgs(event_type="digest", ctype="inbox")
        self.assertEqual(len(dg), 1)
        self.assertIn("每日摘要", dg[0]["title"])
        self.assertIn("发送", dg[0]["body"])
        self.assertNotIn("{sent}", dg[0]["body"])               # 统计变量已替换
        r2 = self.c.post("/api/notify/digest/run", json={}).get_json()
        self.assertEqual(r2["created"], 0)                      # 每天最多一次
        self.assertIn("skipped", r2)

    def test_16_stats_and_export(self):
        st = self.c.get("/api/notify/stats").get_json()
        self.assertEqual(len(st["days"]), 7)
        self.assertGreater(st["days"][-1]["sent"], 0)           # 今天有成功投递
        self.assertIn("alert_high", [e["event_type"] for e in st["by_event"]])
        ex = self.c.get("/api/notify/logs/export").get_json()
        self.assertTrue(ex["ok"])
        self.assertGreater(ex["count"], 0)
        self.assertIn("时间", ex["csv"])                        # CSV 表头
        self.assertIn(",SENT,", ex["csv"])
        exd = self.c.get("/api/notify/logs/export?status=DEGRADED").get_json()
        self.assertGreater(exd["count"], 0)
        self.assertNotIn(",SENT,", exd["csv"])                  # 状态过滤生效

    def test_17_retention_cleanup(self):
        from app.db import set_setting
        total = q("SELECT COUNT(*) n FROM notify_messages", one=True)["n"]
        self.assertGreater(total, 10)
        set_setting("notify_retention", 8)
        self.scan()                                             # 分发循环内执行保留策略
        left = q("SELECT COUNT(*) n FROM notify_messages", one=True)["n"]
        self.assertLessEqual(left, 8)
        set_setting("notify_retention", 2000)

    def test_18_auth_required(self):
        anon = self.app.test_client()
        for path in ("/api/notify/inbox", "/api/notify/channels", "/api/notify/logs", "/api/notify/overview"):
            self.assertEqual(anon.get(path).status_code, 401, path)
        self.assertEqual(anon.post("/api/notify/scan").status_code, 401)
        self.assertEqual(self.c.get("/api/notify/inbox").status_code, 200)

    def test_19_channel_rate_limit(self):
        inbox_cfg = q("SELECT config_json FROM notify_channels WHERE id=?", (self.inbox,), one=True)
        self.c.post(f"/api/notify/channels/{self.inbox}", json={"config_json": '{"max_per_min": 1}'})
        for i in (1, 2):
            r = self.c.post("/api/notify/simulate", json={
                "event_type": "stocktake_diff",
                "vars": {"sku": "SKU-RL", "delta": f"+{i}", "wh": "上海仓", "ref": "限流演练"}}).get_json()
            self.assertTrue(r["ok"])
        hits = [m for m in self.msgs(ctype="inbox") if "SKU-RL" in (m["title"] or "")]
        self.assertEqual(len(hits), 2)
        limited = [m for m in hits if m["status"] == "DELAYED"]
        self.assertGreaterEqual(len(limited), 1, "超出渠道限流的消息应延迟")
        self.assertIn("限流", limited[-1]["fail_reason"])
        # 限流窗口过后由分发循环平滑补发
        x("UPDATE notify_messages SET deliver_after=? WHERE id=?", (now() - 1, limited[-1]["id"]))
        self.scan()
        st = q("SELECT status FROM notify_messages WHERE id=?", (limited[-1]["id"],), one=True)["status"]
        self.assertEqual(st, "SENT")
        self.c.post(f"/api/notify/channels/{self.inbox}", json={"config_json": inbox_cfg["config_json"]})

    def test_20_auto_retry_with_backoff(self):
        from app.modules.notify import _fail_cache
        self.c.post("/api/notify/settings", json={
            "dnd": {"enabled": False, "start": "22:00", "end": "08:00"},
            "retry": {"max": 3, "backoff": 0}, "agg_window": 0})
        self.c.post("/api/notify/simulate", json={
            "event_type": "alert_high",
            "vars": {"title": "重试退避演练", "atype": "rt_case", "detail": "d", "level": "HIGH"}})
        # 同渠道多条降级消息中，每轮只真实探测最早一条（其余被渠道退避跳过，避免雪崩）
        wm = [m for m in self.msgs(ctype="wecom") if "重试退避演练" in (m["title"] or "")][0]
        self.assertEqual(wm["status"], "DEGRADED")
        self.assertEqual(wm["retries"], 1)
        for expect in (2, 3):
            _fail_cache.clear()                                 # 解除进程内退避，模拟时间流逝
            self.scan()
            cur = q("SELECT retries FROM notify_messages WHERE id=?", (wm["id"],), one=True)["retries"]
            self.assertEqual(cur, expect)
        _fail_cache.clear()
        self.scan()                                             # 达到 max 后不再自动重试
        cur = q("SELECT retries, status FROM notify_messages WHERE id=?", (wm["id"],), one=True)
        self.assertEqual(cur["retries"], 3)
        self.assertEqual(cur["status"], "DEGRADED")
        self.c.post("/api/notify/settings", json={
            "dnd": {"enabled": False, "start": "22:00", "end": "08:00"},
            "retry": {"max": 3, "backoff": 300}, "agg_window": 0})

    def test_21_generic_webhook_channel(self):
        r = self.c.post("/api/notify/channels", json={
            "ctype": "webhook", "name": "回调网关",
            "config_json": '{"webhook": "http://127.0.0.1:1/cb", "secret": "sec1"}'}).get_json()
        self.assertTrue(r["ok"])
        self.c.post("/api/notify/subs/toggle",
                    json={"event_type": "alert_med", "channel_id": r["id"], "receiver": "admin"})
        self.c.post("/api/notify/simulate", json={
            "event_type": "alert_med",
            "vars": {"title": "Webhook演练", "atype": "wh_case", "detail": "x", "level": "MED"}})
        import json as _json
        wm = [m for m in self.msgs(ctype="webhook") if "Webhook演练" in (m["title"] or "")]
        self.assertEqual(len(wm), 1)
        self.assertEqual(wm[0]["status"], "DEGRADED")           # 不可达 → 降级
        payload = _json.loads(wm[0]["rendered"])                # 标准 JSON 报文已真实拼装
        self.assertEqual(payload["source"], "AutoERP")
        self.assertEqual(payload["event_type"], "alert_med")
        self.assertEqual(payload["title"], "【告警】Webhook演练")

    def test_22_simulate_validation_and_search(self):
        self.assertEqual(self.c.post("/api/notify/simulate", json={"event_type": "nope"}).status_code, 400)
        self.assertEqual(self.c.post("/api/notify/simulate",
                                     json={"event_type": "alert_med", "vars": "{bad"}).status_code, 400)
        d = self.c.get("/api/notify/logs?kw=Webhook演练").get_json()
        self.assertGreaterEqual(d["total"], 1)
        self.assertTrue(all("Webhook演练" in r["title"] for r in d["rows"]))
        d2 = self.c.get("/api/notify/logs?kw=绝对不存在的关键词XyZ").get_json()
        self.assertEqual(d2["total"], 0)
        d3 = self.c.get("/api/notify/inbox?tab=all&kw=重试退避演练").get_json()
        self.assertGreaterEqual(d3["total"], 1)                 # 收件箱搜索同样生效

    def test_23_inbox_clear_read(self):
        self.c.post("/api/notify/inbox/read_all")
        before = self.c.get("/api/notify/inbox?tab=read").get_json()["total"]
        self.assertGreater(before, 0)
        r = self.c.post("/api/notify/inbox/clear_read").get_json()
        self.assertEqual(r["removed"], before)
        self.assertEqual(self.c.get("/api/notify/inbox?tab=read").get_json()["total"], 0)
        self.assertEqual(self.c.get("/api/notify/unread_count").get_json()["unread"], 0)

    def test_24_channel_health(self):
        d = self.c.get("/api/notify/channels/health").get_json()
        by_id = {r["id"]: r for r in d["rows"]}
        self.assertEqual(by_id[self.inbox]["state"], "ok")      # 站内信从不失败
        self.assertEqual(by_id[self.wecom]["state"], "degraded")  # 不可达 webhook 近 1 小时有降级
        self.assertGreater(by_id[self.wecom]["recent_fail"], 0)
        disabled = [r for r in d["rows"] if r["state"] == "disabled"]
        self.assertGreaterEqual(len(disabled), 1)               # 种子数据里有停用渠道

    def test_25_escalation_on_unread_high(self):
        self.c.post("/api/notify/settings", json={
            "dnd": {"enabled": False, "start": "22:00", "end": "08:00"},
            "escalate": {"enabled": True, "minutes": 0}, "agg_window": 0})
        self.c.post("/api/notify/simulate", json={
            "event_type": "alert_high",
            "vars": {"title": "升级源告警", "atype": "esc_case", "detail": "d", "level": "HIGH"}})
        src = [m for m in self.msgs(ctype="inbox") if "升级源告警" in (m["title"] or "")][-1]
        self.assertIsNone(src["read_at"])
        self.scan()
        esc = self.msgs(event_type="escalation", ctype="inbox")
        self.assertEqual(len(esc), 1, "超时未读 HIGH 应触发一条升级提醒")
        self.assertIn("超时未读", esc[0]["title"])
        self.assertIn(str(src["id"]), esc[0]["body"])           # 关联原消息 ID
        self.scan()                                             # 每条只升级一次
        self.assertEqual(len(self.msgs(event_type="escalation", ctype="inbox")), 1)
        self.c.post("/api/notify/settings", json={
            "dnd": {"enabled": False, "start": "22:00", "end": "08:00"},
            "escalate": {"enabled": False, "minutes": 30}, "agg_window": 0})

    def test_26_disable_auto_retry_and_level_filter(self):
        # max=0 关闭自动重试：降级消息保持 retries 不变
        self.c.post("/api/notify/settings", json={
            "dnd": {"enabled": False, "start": "22:00", "end": "08:00"},
            "retry": {"max": 0, "backoff": 0}, "agg_window": 0})
        from app.modules.notify import _fail_cache
        deg = self.msgs(status="DEGRADED")
        self.assertGreater(len(deg), 0)
        before = {m["id"]: m["retries"] for m in deg}
        _fail_cache.clear()
        self.scan()
        for m in self.msgs(status="DEGRADED"):
            if m["id"] in before:
                self.assertEqual(m["retries"], before[m["id"]], "max=0 时不应自动重试")
        self.c.post("/api/notify/settings", json={
            "dnd": {"enabled": False, "start": "22:00", "end": "08:00"},
            "retry": {"max": 3, "backoff": 300}, "agg_window": 0})
        # 日志级别过滤 + 总览新卡片字段
        d = self.c.get("/api/notify/logs?level=HIGH").get_json()
        self.assertGreater(d["total"], 0)
        self.assertTrue(all(r["level"] == "HIGH" for r in d["rows"]))
        ov = self.c.get("/api/notify/overview").get_json()
        self.assertIn("high_unread", ov)
        self.assertGreaterEqual(ov["escalated_today"], 1)       # test_25 产生过升级提醒

    def test_27_message_detail(self):
        mid = self.msgs(ctype="inbox")[-1]["id"]
        r = self.c.get(f"/api/notify/messages/{mid}").get_json()
        self.assertTrue(r["ok"])
        self.assertEqual(r["row"]["id"], mid)
        self.assertIn("event_label", r["row"])
        self.assertIn("type_label", r["row"])
        self.assertIsInstance(r["related"], list)
        self.assertEqual(self.c.get("/api/notify/messages/9999999").status_code, 404)


if __name__ == "__main__":
    unittest.main()
