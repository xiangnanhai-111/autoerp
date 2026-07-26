"""AI 员工 MVP 测试：断货比价采购闭环（rules 引擎）。

覆盖：闭环全链路（发现断货→比价→查记忆避开负面供应商→阈值内自主下单→写回记忆）、
红级转人工（超阈值 / 全部货源负面）、批准执行与驳回写记忆、权限阈值可配、
决策轨迹可解释、无货源兜底、工具层单测、权限（viewer 403）。

运行：cd backend && python -m unittest tests.test_aiagent -v
"""
import json
import os
import unittest

os.environ["ERP_DB"] = "/tmp/erp_test_agent.db"
os.environ["ERP_NO_SCHED"] = "1"
os.environ.setdefault("ERP_ADMIN_PASS", "admin123")
os.environ.pop("ANTHROPIC_API_KEY", None)  # 强制 rules 引擎路径
if os.path.exists("/tmp/erp_test_agent.db"):
    os.remove("/tmp/erp_test_agent.db")

from app import create_app  # noqa: E402
from app.db import q, x, now  # noqa: E402
from app.modules import aiagent  # noqa: E402


def drain_stock(sku, keep=0):
    p = q("SELECT id FROM products WHERE sku=?", (sku,), one=True)
    for st in q("SELECT * FROM stocks WHERE product_id=?", (p["id"],)):
        x("UPDATE stocks SET qty=?, locked=0 WHERE product_id=? AND warehouse_id=?",
          (keep, p["id"], st["warehouse_id"]))
    # 清掉在途采购（inbound 会抵消缺货判定）
    x("UPDATE purchase_orders SET status='RECEIVED' WHERE status IN ('SUGGESTED','PLACED')")
    return p["id"]


class TestAgent(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(start_scheduler=False)
        cls.c = cls.app.test_client()
        cls.c.post("/api/login", json={"username": "admin", "password": "admin123"})
        # 只留 SKU-T001 一个缺货样本：其余全部抬高库存
        for prod in q("SELECT * FROM products"):
            x("UPDATE stocks SET qty=9999, locked=0 WHERE product_id=?", (prod["id"],))
        cls.pid = drain_stock("SKU-T001", keep=0)
        # 清掉既有在途采购，避免 inbound 抵消缺货
        x("UPDATE purchase_orders SET status='RECEIVED'")

    # ---------- 闭环：比价 + 记忆避坑 + 黄级自主下单 ----------
    def test_01_full_loop_memory_avoids_bad_supplier(self):
        r = self.c.post("/api/aiagent/run", json={"mode": "auto", "scenario": "restock"}).get_json()
        self.assertTrue(r["ok"])
        self.assertEqual(r["engine"], "rules")
        step = next(s for s in r["steps"] if s.get("sku") == "SKU-T001")
        # 记忆里「杭州四季青」有负面记录（seed），必须换到义乌备选
        self.assertEqual(step["chosen"], "义乌市百汇日用品厂")
        self.assertIn("避开原主推", step.get("note", ""))
        self.assertEqual(step["action"], "auto_po", "阈值内必须自主下单（黄级）")
        po = q("SELECT * FROM purchase_orders WHERE id=?", (step["po"]["po_id"],), one=True)
        self.assertEqual(po["status"], "PLACED")
        sup = q("SELECT name FROM suppliers WHERE id=?", (po["supplier_id"],), one=True)
        self.assertEqual(sup["name"], "义乌市百汇日用品厂")
        # 决策写回记忆
        m = q("SELECT * FROM agent_memory WHERE subject='义乌市百汇日用品厂' "
              "ORDER BY id DESC LIMIT 1", one=True)
        self.assertIsNotNone(m)
        self.assertIn("SKU-T001", m["content"])
        # 决策轨迹落库可解释
        run = q("SELECT * FROM agent_runs WHERE id=?", (r["run_id"],), one=True)
        steps = json.loads(run["steps_json"])
        self.assertTrue(any("compare" in s for s in steps))

    # ---------- 红级：超阈值转人工，批准后才执行 ----------
    def test_02_red_over_threshold_needs_confirm(self):
        x("UPDATE rules SET params_json=? WHERE rtype='AGENT'",
          (json.dumps({"auto_po_limit_amount": 10, "max_skus_per_run": 10}),))
        drain_stock("SKU-T001", keep=0)
        r = self.c.post("/api/aiagent/run", json={"scenario": "restock"}).get_json()
        step = next(s for s in r["steps"] if s.get("sku") == "SKU-T001")
        self.assertEqual(step["action"], "need_confirm")
        po = q("SELECT * FROM purchase_orders WHERE id=?", (step["po"]["po_id"],), one=True)
        self.assertEqual(po["status"], "SUGGESTED", "红级动作绝不自主 PLACED")
        t = q("SELECT * FROM agent_tasks WHERE status='PENDING' ORDER BY id DESC LIMIT 1", one=True)
        self.assertIn("超过自主阈值", t["detail"])
        # 批准 → 采购单转 PLACED，结果写记忆
        d = self.c.post(f"/api/aiagent/tasks/{t['id']}/approve", json={}).get_json()
        self.assertTrue(d["ok"])
        po = q("SELECT status FROM purchase_orders WHERE id=?", (po["id"],), one=True)
        self.assertEqual(po["status"], "PLACED")
        self.assertIsNotNone(q("SELECT 1 FROM agent_memory WHERE kind='outcome' "
                               "AND content LIKE '%人工批准%'", one=True))

    def test_03_reject_writes_memory(self):
        x("UPDATE rules SET params_json=? WHERE rtype='AGENT'",
          (json.dumps({"auto_po_limit_amount": 10, "max_skus_per_run": 10}),))
        drain_stock("SKU-T001", keep=0)
        r = self.c.post("/api/aiagent/run", json={"scenario": "restock"}).get_json()
        t = q("SELECT * FROM agent_tasks WHERE status='PENDING' ORDER BY id DESC LIMIT 1", one=True)
        d = self.c.post(f"/api/aiagent/tasks/{t['id']}/reject",
                        json={"note": "这家最近涨价，先不补"}).get_json()
        self.assertTrue(d["ok"])
        self.assertIsNotNone(q("SELECT 1 FROM agent_memory WHERE content LIKE '%这家最近涨价%'",
                               one=True))
        # 恢复阈值
        x("UPDATE rules SET params_json=? WHERE rtype='AGENT'",
          (json.dumps({"auto_po_limit_amount": 3000, "max_skus_per_run": 10}),))

    # ---------- 全部货源负面 → 仍取最优但必须转人工 ----------
    def test_04_all_flagged_escalates(self):
        aiagent.t_write_memory("outcome", "义乌市百汇日用品厂", "义乌市百汇日用品厂 质量问题批量退货 → 不再优先")
        drain_stock("SKU-T001", keep=0)
        r = self.c.post("/api/aiagent/run", json={"scenario": "restock"}).get_json()
        step = next(s for s in r["steps"] if s.get("sku") == "SKU-T001")
        self.assertEqual(step["action"], "need_confirm")
        t = q("SELECT * FROM agent_tasks WHERE status='PENDING' ORDER BY id DESC LIMIT 1", one=True)
        self.assertIn("负面记录", t["detail"])
        self.c.post(f"/api/aiagent/tasks/{t['id']}/reject", json={"note": "先人工找新货源"})
        x("DELETE FROM agent_memory WHERE content LIKE '%质量问题批量退货%'")

    # ---------- 无货源绑定 → 默认供应链兜底 ----------
    def test_05_no_link_fallback(self):
        drain_stock("SKU-H102", keep=0)  # H102 无 1688 货源绑定
        r = self.c.post("/api/aiagent/run", json={"scenario": "restock"}).get_json()
        step = next((s for s in r["steps"] if s.get("sku") == "SKU-H102"), None)
        self.assertIsNotNone(step)
        self.assertEqual(step["action"], "fallback_po")
        self.assertIn("无 1688 货源绑定", step["note"])
        x("UPDATE stocks SET qty=9999 WHERE product_id=?",
          (q("SELECT id FROM products WHERE sku='SKU-H102'", one=True)["id"],))

    # ---------- 工具层 ----------
    def test_10_tools(self):
        rows = aiagent.t_low_stock_skus()
        self.assertTrue(all("need_qty" in r for r in rows))
        sources = aiagent.t_compare_suppliers(self.pid)
        self.assertEqual(len(sources), 2)
        self.assertLess(sources[0]["score"], sources[1]["score"])
        hits = aiagent.t_check_memory("杭州四季青")
        self.assertTrue(hits)
        flags = aiagent._memory_flags("杭州四季青服饰一件代发")
        self.assertTrue(flags, "负面记忆必须被识别")

    def test_11_overview_headline(self):
        d = self.c.get("/api/aiagent/overview").get_json()
        self.assertIn("AI 处理了", d["headline"])
        self.assertIn("需要你确认", d["headline"])
        self.assertFalse(d["llm_available"])

    def test_12_llm_mode_unavailable(self):
        r = self.c.post("/api/aiagent/run", json={"mode": "llm"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("ANTHROPIC_API_KEY", r.get_json()["msg"])

    def test_13_memory_crud_and_perms(self):
        d = self.c.post("/api/aiagent/memory", json={
            "subject": "买家王磊", "content": "历史 3 次退货，地址常填错，建议人工核对"}).get_json()
        self.assertTrue(d["ok"])
        rows = self.c.get("/api/aiagent/memory?kw=王磊").get_json()["rows"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(self.c.delete(f"/api/aiagent/memory/{d['id']}").get_json()["ok"], True)
        v = self.app.test_client()
        v.post("/api/login", json={"username": "view1", "password": "view123456"})
        self.assertEqual(v.get("/api/aiagent/overview").status_code, 200)
        self.assertEqual(v.post("/api/aiagent/run", json={}).status_code, 403)


if __name__ == "__main__":
    unittest.main()
