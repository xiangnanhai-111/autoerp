"""通道 C（文件摆渡）测试：CsvFileAdapter 五方法 + ferry 模块端点。

覆盖：Ozon 表头订单导入走完流水线、同单多行合并、幂等重放、逐行校验（未知 SKU/
非法数量）、取消文件条件关单、结算文件勾对出利润、发货单出箱导出（平台模板 +
exported 标记）、列名映射配置、库存表/模板导出、权限（非 admin 写 403）。

运行：cd backend && python -m unittest tests.test_ferry -v
"""
import os
import unittest

os.environ["ERP_DB"] = "/tmp/erp_test_ferry.db"
os.environ["ERP_NO_SCHED"] = "1"
os.environ.setdefault("ERP_ADMIN_PASS", "admin123")
if os.path.exists("/tmp/erp_test_ferry.db"):
    os.remove("/tmp/erp_test_ferry.db")

from app import create_app  # noqa: E402
from app.db import q, x, now  # noqa: E402

OZON_CSV = """Номер отправления,Покупатель,Адрес доставки,Артикул,Количество,Ваша цена
OZ-90001,Ivan Petrov,Москва ул. Ленина 1,SKU-T001,2,49.9
OZ-90001,Ivan Petrov,Москва ул. Ленина 1,SKU-H101,1,29.9
OZ-90002,Anna Sidorova,СПб Невский 10,SKU-D201,1,199
"""

BAD_CSV = """Номер отправления,Артикул,Количество,Ваша цена
OZ-90101,SKU-T001,2,49.9
OZ-90102,SKU-NOPE,1,9.9
OZ-90103,SKU-T002,abc,129
"""


class TestFerry(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(start_scheduler=False)
        cls.c = cls.app.test_client()
        r = cls.c.post("/api/login", json={"username": "admin", "password": "admin123"})
        assert r.status_code == 200
        cls.shop = q("SELECT * FROM shops WHERE code='OZ-CSV'", one=True)
        assert cls.shop, "ferry.seed_demo 必须创建 OZ-CSV 演示店铺"

    def upload(self, csv_text, kind="orders", shop_id=None):
        return self.c.post("/api/ferry/upload", json={
            "shop_id": shop_id or self.shop["id"], "kind": kind,
            "filename": "t.csv", "csv": csv_text}).get_json()

    # ---------- 导入 → 完整流水线 ----------
    def test_01_import_runs_pipeline(self):
        d = self.upload(OZON_CSV)
        self.assertTrue(d["ok"])
        self.assertEqual(d["imported"], 2)
        o1 = q("SELECT * FROM orders WHERE platform_no='OZ-90001'", one=True)
        self.assertIsNotNone(o1, "同单两行必须合并为一单")
        items = q("SELECT * FROM order_items WHERE order_id=?", (o1["id"],))
        self.assertEqual(len(items), 2)
        self.assertAlmostEqual(o1["amount"], 49.9 * 2 + 29.9, places=2)
        # 导入即触发流水线：审单+分仓已完成（锁库存 → ROUTED）
        self.assertEqual(o1["status"], "ROUTED")
        self.assertIsNotNone(o1["warehouse_id"])
        locked = q("SELECT COALESCE(SUM(locked),0) v FROM stocks", one=True)["v"]
        self.assertGreater(locked, 0)
        # 摆渡区文件标记已消费
        f = q("SELECT * FROM ferry_files WHERE kind='orders' ORDER BY id DESC LIMIT 1", one=True)
        self.assertEqual(f["status"], "CONSUMED")
        self.assertEqual(f["rows_ok"], 2)

    def test_02_reupload_idempotent(self):
        n0 = q("SELECT COUNT(*) n FROM orders", one=True)["n"]
        d = self.upload(OZON_CSV)
        self.assertTrue(d["ok"])
        self.assertEqual(d["imported"], 0, "重复上传必须幂等")
        self.assertEqual(q("SELECT COUNT(*) n FROM orders", one=True)["n"], n0)
        self.assertEqual(q("SELECT COUNT(*) n FROM orders WHERE platform_no='OZ-90001'",
                           one=True)["n"], 1)

    def test_03_row_validation(self):
        d = self.upload(BAD_CSV)
        self.assertTrue(d["ok"])
        self.assertEqual(d["imported"], 1, "只有合法行入库")
        msgs = " ".join(r.get("msg", "") for r in d["results"])
        self.assertIn("SKU-NOPE", msgs)
        self.assertIn("不是数字", msgs)
        self.assertIsNotNone(q("SELECT id FROM orders WHERE platform_no='OZ-90101'", one=True))
        self.assertIsNone(q("SELECT id FROM orders WHERE platform_no='OZ-90102'", one=True))

    def test_04_header_missing(self):
        d = self.upload("foo,bar\n1,2\n")
        self.assertFalse(d.get("staged"))
        self.assertIn("表头缺少必要列", d["results"][0]["msg"])

    # ---------- 取消文件 ----------
    def test_10_cancel_only_before_ship(self):
        x("""INSERT INTO orders(shop_id,platform_no,buyer,amount,status,created_at)
             VALUES(?,'OZ-CXL-1','买家',100,'NEW',?)""", (self.shop["id"], now()))
        x("""INSERT INTO orders(shop_id,platform_no,buyer,amount,status,created_at,shipped_at)
             VALUES(?,'OZ-CXL-2','买家',100,'SHIPPED',?,?)""", (self.shop["id"], now(), now()))
        d = self.upload("platform_no\nOZ-CXL-1\nOZ-CXL-2\n", kind="cancel")
        self.assertTrue(d["ok"])
        self.assertEqual(q("SELECT status FROM orders WHERE platform_no='OZ-CXL-1'",
                           one=True)["status"], "CANCELLED")
        self.assertEqual(q("SELECT status FROM orders WHERE platform_no='OZ-CXL-2'",
                           one=True)["status"], "SHIPPED", "已发货订单不允许文件取消")

    # ---------- 结算文件 → 勾对利润 ----------
    def test_20_settlement_reconcile(self):
        oid = x("""INSERT INTO orders(shop_id,platform_no,buyer,amount,status,created_at,cost)
                   VALUES(?,'OZ-STL-1','买家',200,'DELIVERED',?,80)""", (self.shop["id"], now()))
        d = self.upload("platform_no,amount,commission,fee\nOZ-STL-1,200,16,4\n", kind="settlement")
        self.assertTrue(d["ok"])
        rec = q("SELECT * FROM recons WHERE order_id=?", (oid,), one=True)
        self.assertIsNotNone(rec, "结算文件必须走 finance 勾对链路")
        o = q("SELECT * FROM orders WHERE id=?", (oid,), one=True)
        self.assertAlmostEqual(o["profit"], 200 - 16 - 4 - 80, places=2)

    # ---------- 发货单出箱 ----------
    def test_30_shipment_outbox_export(self):
        from app.adapters import get_adapter
        shop = q("SELECT * FROM shops WHERE id=?", (self.shop["id"],), one=True)
        get_adapter(shop).notify_shipment("OZ-90001", "SF123456789012")
        r = self.c.get(f"/api/ferry/export/shipments.csv?shop_id={self.shop['id']}")
        self.assertEqual(r.status_code, 200)
        body = r.get_data(as_text=True)
        self.assertIn("Номер отправления", body, "Ozon 店必须用 Ozon 批量发货模板表头")
        self.assertIn("OZ-90001", body)
        self.assertIn("SF123456789012", body)
        # 已导出的不重复出现
        r2 = self.c.get(f"/api/ferry/export/shipments.csv?shop_id={self.shop['id']}")
        self.assertNotIn("OZ-90001", r2.get_data(as_text=True))
        # all=1 可重导历史
        r3 = self.c.get(f"/api/ferry/export/shipments.csv?shop_id={self.shop['id']}&all=1")
        self.assertIn("OZ-90001", r3.get_data(as_text=True))

    def test_31_inventory_and_template_export(self):
        r = self.c.get("/api/ferry/export/inventory.csv")
        self.assertEqual(r.status_code, 200)
        self.assertIn("SKU-T001", r.get_data(as_text=True))
        r = self.c.get("/api/ferry/template/orders.csv?platform=ozon")
        self.assertIn("Номер отправления", r.get_data(as_text=True))

    # ---------- 列名映射 ----------
    def test_40_mapping_config(self):
        r = self.c.get("/api/ferry/mappings").get_json()
        self.assertIn("ozon", r["platforms"])
        custom = {"platform_no": ["我的单号"], "sku": ["我的SKU"], "qty": ["件数"]}
        d = self.c.post("/api/ferry/mappings/generic", json={"mapping": custom}).get_json()
        self.assertTrue(d["ok"])
        # 用自定义映射的 generic 店铺导入
        from app.vault import enc_config
        sid = x("""INSERT INTO shops(code,name,platform,adapter,enabled,config_json)
                   VALUES('GEN-CSV','通用文件店','generic','csv',1,?)""",
                (enc_config({"ferry_platform": "generic"}),))
        d = self.upload("我的单号,我的SKU,件数\nGEN-1,SKU-T001,1\n", shop_id=sid)
        self.assertEqual(d["imported"], 1)
        # 恢复默认
        d = self.c.post("/api/ferry/mappings/generic", json={"mapping": None}).get_json()
        self.assertTrue(d["ok"])
        self.assertIn("订单号", d["mapping"]["platform_no"])

    def test_41_mapping_validation(self):
        self.assertEqual(self.c.post("/api/ferry/mappings/generic",
                                     json={"mapping": {"sku": ["x"]}}).status_code, 400)
        self.assertEqual(self.c.post("/api/ferry/mappings/bad key!",
                                     json={"mapping": {"platform_no": ["x"]}}).status_code, 400)

    # ---------- 边界与权限 ----------
    def test_50_upload_validation(self):
        self.assertFalse(self.upload("", kind="orders")["ok"])
        self.assertEqual(self.c.post("/api/ferry/upload", json={
            "shop_id": 99999, "kind": "orders", "csv": "a,b\n1,2"}).status_code, 404)
        d = self.c.post("/api/ferry/upload", json={
            "shop_id": self.shop["id"], "kind": "hack", "csv": "a"})
        self.assertEqual(d.status_code, 400)
        # 非 csv 通道店铺拒绝
        mock_shop = q("SELECT * FROM shops WHERE adapter='mock' LIMIT 1", one=True)
        d = self.upload(OZON_CSV, shop_id=mock_shop["id"])
        self.assertFalse(d["ok"])

    def test_51_write_requires_permission(self):
        v = self.app.test_client()
        r = v.post("/api/login", json={"username": "view1", "password": "view123456"})
        self.assertEqual(r.status_code, 200)
        r = v.post("/api/ferry/upload", json={
            "shop_id": self.shop["id"], "kind": "orders", "csv": "a,b\n1,2"})
        self.assertEqual(r.status_code, 403, "插件模块写端点默认仅 admin")
        self.assertEqual(v.get("/api/ferry/overview").status_code, 200)


if __name__ == "__main__":
    unittest.main()
