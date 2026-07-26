"""商品中心模块测试：类目CRUD / 规格组合生成SKU / BOM展开 / 组合可售 / 映射唯一性 / CSV导入导出 / 上下架 / 鉴权
运行：cd backend && python -m unittest tests.test_products -v
"""
import os, unittest

os.environ["ERP_DB"] = "/tmp/erp_test_products.db"
os.environ["ERP_NO_SCHED"] = "1"
os.environ.setdefault("ERP_ADMIN_PASS", "admin123")  # 测试用初始管理密码（走正式环境变量通道）
if os.path.exists("/tmp/erp_test_products.db"):
    os.remove("/tmp/erp_test_products.db")

from app import create_app  # noqa: E402
from app.db import q, x, now  # noqa: E402
from app.modules.products import _job_expand_bom, _job_combo_alert, _combo_available  # noqa: E402


class TestProducts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = create_app(start_scheduler=False)
        cls.c = cls.app.test_client()
        cls.c.post("/api/login", json={"username": "admin", "password": "admin123"})

    # ---------- 1. 鉴权 ----------
    def test_01_auth_required(self):
        anon = self.app.test_client()
        for path in ("/api/products/overview", "/api/products/sku/list",
                     "/api/products/export.csv", "/api/products/bom/list"):
            self.assertEqual(anon.get(path).status_code, 401, path)
        self.assertEqual(self.c.get("/api/products/overview").status_code, 200)

    # ---------- 2. 类目 CRUD：三级限制 / 改名 / 删除保护 ----------
    def test_02_category_crud(self):
        r1 = self.c.post("/api/products/categories", json={"name": "测试一级", "parent_id": 0}).get_json()
        self.assertTrue(r1["ok"]); self.assertEqual(r1["level"], 1)
        r2 = self.c.post("/api/products/categories", json={"name": "测试二级", "parent_id": r1["id"]}).get_json()
        self.assertTrue(r2["ok"]); self.assertEqual(r2["level"], 2)
        r3 = self.c.post("/api/products/categories", json={"name": "测试三级", "parent_id": r2["id"]}).get_json()
        self.assertTrue(r3["ok"]); self.assertEqual(r3["level"], 3)
        # 第四级必须被拒绝
        r4 = self.c.post("/api/products/categories", json={"name": "测试四级", "parent_id": r3["id"]}).get_json()
        self.assertFalse(r4["ok"])
        # 同级重名拒绝
        dup = self.c.post("/api/products/categories", json={"name": "测试二级", "parent_id": r1["id"]}).get_json()
        self.assertFalse(dup["ok"])
        # 改名生效
        self.assertTrue(self.c.post(f"/api/products/categories/{r3['id']}/update",
                                    json={"name": "测试三级改"}).get_json()["ok"])
        row = q("SELECT name FROM products_categories WHERE id=?", (r3["id"],), one=True)
        self.assertEqual(row["name"], "测试三级改")
        # 有子类目的节点不能删；叶子可删
        self.assertFalse(self.c.post(f"/api/products/categories/{r1['id']}/delete").get_json()["ok"])
        self.assertTrue(self.c.post(f"/api/products/categories/{r3['id']}/delete").get_json()["ok"])
        self.assertIsNone(q("SELECT 1 FROM products_categories WHERE id=?", (r3["id"],), one=True))
        # 类目树接口返回结构
        tree = self.c.get("/api/products/categories").get_json()
        self.assertIn("tree", tree); self.assertIn("flat", tree)
        self.assertTrue(any(n["name"] == "测试一级" for n in tree["tree"]))

    # ---------- 3. 多规格 SPU：笛卡尔积生成 SKU 数量正确 + 核心表同步 + 库存初始化 0 ----------
    def test_03_spu_spec_combination(self):
        before = q("SELECT COUNT(*) n FROM products", one=True)["n"]
        r = self.c.post("/api/products/spu", json={
            "code": "SPU-UT01", "name": "单元测试卫衣", "cost": 40, "price": 119,
            "dims": [{"name": "颜色", "values": ["灰", "黑"]},
                     {"name": "尺码", "values": ["M", "L", "XL"]}]}).get_json()
        self.assertTrue(r["ok"])
        self.assertEqual(len(r["skus"]), 6)  # 2 × 3 = 6
        after = q("SELECT COUNT(*) n FROM products", one=True)["n"]
        self.assertEqual(after - before, 6)  # 核心 products 表同步插入
        wh_n = q("SELECT COUNT(*) n FROM warehouses", one=True)["n"]
        for sku in r["skus"]:
            p = q("SELECT id FROM products WHERE sku=?", (sku,), one=True)
            self.assertIsNotNone(p, sku)
            stocks = q("SELECT qty,locked FROM stocks WHERE product_id=?", (p["id"],))
            self.assertEqual(len(stocks), wh_n)          # 每个仓库都有库存行
            self.assertTrue(all(s["qty"] == 0 and s["locked"] == 0 for s in stocks))  # 初始化为 0
        # SPU 编码重复拒绝
        r2 = self.c.post("/api/products/spu", json={
            "code": "SPU-UT01", "name": "重复", "dims": []}).get_json()
        self.assertFalse(r2["ok"])
        # 规格 JSON 正确落库
        ms = q("SELECT specs_json FROM products_sku WHERE sku=?", (r["skus"][0],), one=True)
        self.assertIn("颜色", ms["specs_json"])

    # ---------- 4. BOM 定义与订单展开正确 ----------
    def test_04_bom_expand(self):
        r = self.c.post("/api/products/bom", json={
            "sku": "CMB-UT1", "name": "测试三件套", "price": 150,
            "components": [{"sku": "SKU-T001", "qty": 2}, {"sku": "SKU-H101", "qty": 1}]}).get_json()
        self.assertTrue(r["ok"])
        combo_pid = r["product_id"]
        self.assertIsNotNone(q("SELECT 1 FROM products WHERE id=?", (combo_pid,), one=True))
        # 模拟平台订单：买了 3 个组合装
        oid = x("""INSERT INTO orders(shop_id,platform_no,buyer,receiver,address,region,amount,status,created_at)
                   VALUES(1,'UT-BOM-001','测试买家','测试','上海市浦东新区测试路1号','华东',450,'NEW',?)""", (now(),))
        oiid = x("INSERT INTO order_items(order_id,product_id,qty,price) VALUES(?,?,3,150)", (oid, combo_pid))
        n = _job_expand_bom()
        self.assertGreaterEqual(n, 1)
        lines = q("SELECT * FROM products_bom_expand WHERE order_item_id=?", (oiid,))
        self.assertEqual(len(lines), 2)  # 两个成分各一条
        by_pid = {l["component_product_id"]: l["qty"] for l in lines}
        t001 = q("SELECT id FROM products WHERE sku='SKU-T001'", one=True)["id"]
        h101 = q("SELECT id FROM products WHERE sku='SKU-H101'", one=True)["id"]
        self.assertEqual(by_pid[t001], 6)  # 2 × 3
        self.assertEqual(by_pid[h101], 3)  # 1 × 3
        # 幂等：重复扫描不重复展开
        _job_expand_bom()
        self.assertEqual(len(q("SELECT * FROM products_bom_expand WHERE order_item_id=?", (oiid,))), 2)
        # 展开明细接口可读且不改核心 order_items
        ex = self.c.get("/api/products/bom/expansions").get_json()
        self.assertTrue(any(e["order_item_id"] == oiid for e in ex["rows"]))
        oi = q("SELECT * FROM order_items WHERE id=?", (oiid,), one=True)
        self.assertEqual((oi["product_id"], oi["qty"]), (combo_pid, 3))
        # 有展开记录的组合装拒绝删除
        bid = q("SELECT id FROM products_bom WHERE sku='CMB-UT1'", one=True)["id"]
        self.assertFalse(self.c.post(f"/api/products/bom/{bid}/delete").get_json()["ok"])

    # ---------- 5. 组合可售 = min(成分可售 // 用量) ----------
    def test_05_combo_available_min(self):
        t001 = q("SELECT id FROM products WHERE sku='SKU-T001'", one=True)["id"]
        h101 = q("SELECT id FROM products WHERE sku='SKU-H101'", one=True)["id"]
        # 精确设置成分库存：T001 可售 10（仓1 全部），H101 可售 7
        x("UPDATE stocks SET qty=0, locked=0 WHERE product_id IN (?,?)", (t001, h101))
        x("UPDATE stocks SET qty=10 WHERE product_id=? AND warehouse_id=1", (t001,))
        x("UPDATE stocks SET qty=7 WHERE product_id=? AND warehouse_id=1", (h101,))
        bid = q("SELECT id FROM products_bom WHERE sku='CMB-UT1'", one=True)["id"]
        # min(10//2, 7//1) = min(5,7) = 5
        self.assertEqual(_combo_available(bid), 5)
        d = self.c.get("/api/products/bom/list").get_json()
        row = next(b for b in d["rows"] if b["sku"] == "CMB-UT1")
        self.assertEqual(row["available"], 5)
        # 锁定库存也要扣减：T001 锁 4 → 可售 6 → min(3,7)=3
        x("UPDATE stocks SET locked=4 WHERE product_id=? AND warehouse_id=1", (t001,))
        self.assertEqual(_combo_available(bid), 3)
        # 成分不存在的边界：不允许创建空成分/未知成分/嵌套组合
        self.assertFalse(self.c.post("/api/products/bom", json={
            "sku": "CMB-BAD", "name": "坏组合", "components": []}).get_json()["ok"])
        self.assertFalse(self.c.post("/api/products/bom", json={
            "sku": "CMB-BAD", "name": "坏组合",
            "components": [{"sku": "SKU-NOPE", "qty": 1}]}).get_json()["ok"])
        self.assertFalse(self.c.post("/api/products/bom", json={
            "sku": "CMB-BAD", "name": "嵌套",
            "components": [{"sku": "CMB-UT1", "qty": 1}]}).get_json()["ok"])

    # ---------- 6. 平台映射：批量绑定 + 双向唯一性 + 未映射预警 ----------
    def test_06_mapping_uniqueness(self):
        shop = q("SELECT id,code FROM shops WHERE enabled=1 ORDER BY id DESC LIMIT 1", one=True)
        r = self.c.post("/api/products/mappings/bind", json={"rows": [
            {"sku": "SPU-UT01-01", "shop_code": shop["code"],
             "platform_item_id": "ITEM-90001", "platform_sku_id": "PSKU-1"},
            {"sku": "SPU-UT01-02", "shop_code": shop["code"],
             "platform_item_id": "ITEM-90001", "platform_sku_id": "PSKU-2"},
        ]}).get_json()
        self.assertEqual(r["ok_n"], 2)
        # 同一 SKU 同店铺重复绑定 → 拒绝
        r2 = self.c.post("/api/products/mappings/bind", json={"rows": [
            {"sku": "SPU-UT01-01", "shop_code": shop["code"],
             "platform_item_id": "ITEM-99999", "platform_sku_id": "X"}]}).get_json()
        self.assertEqual(r2["ok_n"], 0)
        self.assertIn("已有映射", r2["results"][0]["msg"])
        # 同店铺同平台ID绑到其他 SKU → 拒绝
        r3 = self.c.post("/api/products/mappings/bind", json={"rows": [
            {"sku": "SPU-UT01-03", "shop_code": shop["code"],
             "platform_item_id": "ITEM-90001", "platform_sku_id": "PSKU-1"}]}).get_json()
        self.assertEqual(r3["ok_n"], 0)
        self.assertIn("已绑定", r3["results"][0]["msg"])
        # 不存在的 SKU / 店铺 / 空平台ID → 逐行报错不中断
        r4 = self.c.post("/api/products/mappings/bind", json={"rows": [
            {"sku": "SKU-NOPE", "shop_code": shop["code"], "platform_item_id": "A"},
            {"sku": "SPU-UT01-04", "shop_code": "NOSHOP", "platform_item_id": "B"},
            {"sku": "SPU-UT01-04", "shop_code": shop["code"], "platform_item_id": ""}]}).get_json()
        self.assertEqual(r4["ok_n"], 0)
        self.assertEqual(len(r4["results"]), 3)
        # 未映射预警：SPU-UT01-05 尚未绑定任何店铺，必须出现
        um = self.c.get("/api/products/mappings/unmapped").get_json()
        self.assertTrue(any(w["sku"] == "SPU-UT01-05" for w in um["rows"]))
        # 解绑后再绑定可通过
        mid = q("""SELECT m.id FROM products_mappings m JOIN products p ON p.id=m.product_id
                   WHERE p.sku='SPU-UT01-01' AND m.shop_id=?""", (shop["id"],), one=True)["id"]
        self.assertTrue(self.c.post(f"/api/products/mappings/{mid}/delete").get_json()["ok"])
        r5 = self.c.post("/api/products/mappings/bind", json={"rows": [
            {"sku": "SPU-UT01-01", "shop_code": shop["code"],
             "platform_item_id": "ITEM-90008", "platform_sku_id": ""}]}).get_json()
        self.assertEqual(r5["ok_n"], 1)

    # ---------- 7. CSV 导入：重复拒绝 / 缺必填拒绝 / 合法通过（逐行结果） ----------
    def test_07_csv_import_validation(self):
        csv_text = "\n".join([
            "sku,name,category,price,cost,specs",
            "SKU-IMP1,导入测试A 米白,家居,79.9,25,颜色=米白",       # 合法
            "SKU-T001,重复的老SKU,服饰,49.9,18,",                    # 与库内重复 → 拒绝
            "SKU-IMP2,,家居,59.9,20,",                               # 缺 name → 拒绝
            "SKU-IMP3,导入测试C,家居,abc,20,",                       # 价格非数字 → 拒绝
            "SKU-IMP1,同文件重复,家居,79.9,25,",                     # 文件内重复 → 拒绝
            "SKU-IMP4,导入测试D 军绿,家居,89.9,30,颜色=军绿",        # 合法
        ])
        r = self.c.post("/api/products/import", json={"csv": csv_text}).get_json()
        self.assertTrue(r["ok"])
        self.assertEqual(r["total"], 6)
        self.assertEqual(r["ok_n"], 2)
        by_line = {t["line"]: t for t in r["results"]}
        self.assertTrue(by_line[2]["ok"])
        self.assertFalse(by_line[3]["ok"]); self.assertIn("已存在", by_line[3]["msg"])
        self.assertFalse(by_line[4]["ok"])
        self.assertFalse(by_line[5]["ok"])
        self.assertFalse(by_line[6]["ok"])
        self.assertTrue(by_line[7]["ok"])
        # 合法行真实入库且库存初始化为 0
        p = q("SELECT * FROM products WHERE sku='SKU-IMP1'", one=True)
        self.assertIsNotNone(p)
        self.assertEqual(p["price"], 79.9)
        self.assertEqual(q("SELECT COALESCE(SUM(qty),0) v FROM stocks WHERE product_id=?",
                           (p["id"],), one=True)["v"], 0)
        # 规格解析入模块 SKU 表
        ms = q("SELECT specs_json FROM products_sku WHERE sku='SKU-IMP1'", one=True)
        self.assertIn("米白", ms["specs_json"])
        # 表头缺必填列 → 整体拒绝
        bad = self.c.post("/api/products/import", json={"csv": "sku,name\nA,B"}).get_json()
        self.assertFalse(bad["ok"])
        # 拒绝的行不应入库
        self.assertIsNone(q("SELECT 1 FROM products WHERE sku='SKU-IMP2'", one=True))

    # ---------- 8. CSV 导出格式 ----------
    def test_08_csv_export_format(self):
        resp = self.c.get("/api/products/export.csv")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/csv", resp.headers["Content-Type"])
        self.assertIn("attachment", resp.headers.get("Content-Disposition", ""))
        lines = resp.get_data(as_text=True).strip().splitlines()
        self.assertEqual(lines[0].strip(), "sku,name,category,cost,price,safety_stock,specs,spu_code")
        n_products = q("SELECT COUNT(*) n FROM products", one=True)["n"]
        self.assertEqual(len(lines) - 1, n_products)  # 全量导出
        body = "\n".join(lines)
        self.assertIn("SKU-IMP1", body)
        self.assertIn("SPU-UT01-01", body)
        self.assertIn("颜色=", body)  # 规格列格式

    # ---------- 9. 上下架矩阵：状态切换 + 下架店铺可分配为 0 + 操作记录 ----------
    def test_09_listing_matrix(self):
        p = q("SELECT id FROM products WHERE sku='SKU-T001'", one=True)
        shop = q("SELECT id FROM shops WHERE enabled=1 ORDER BY id LIMIT 1", one=True)
        for action in ("ON", "OFF"):
            r = self.c.post("/api/products/listing/set",
                            json={"product_id": p["id"], "shop_id": shop["id"], "action": action}).get_json()
            self.assertTrue(r["ok"])
        mx = self.c.get("/api/products/listing/matrix").get_json()
        row = next(r for r in mx["rows"] if r["id"] == p["id"])
        cell = next(c for c in row["cells"] if c["shop_id"] == shop["id"])
        self.assertEqual(cell["status"], "OFF")
        self.assertEqual(cell["allocatable"], 0)          # 下架不再分配库存
        self.assertGreater(row["available"], 0)           # 但商品本身仍有可售
        # 重新上架后可分配恢复
        self.c.post("/api/products/listing/set",
                    json={"product_id": p["id"], "shop_id": shop["id"], "action": "ON"})
        mx2 = self.c.get("/api/products/listing/matrix").get_json()
        cell2 = next(c for r2 in mx2["rows"] if r2["id"] == p["id"] for c in r2["cells"]
                     if c["shop_id"] == shop["id"])
        self.assertEqual(cell2["status"], "ON")
        self.assertEqual(cell2["allocatable"], row["available"])
        # 操作记录已落库
        self.assertGreaterEqual(len(mx2["logs"]), 3)
        # 一键批量下架
        rb = self.c.post("/api/products/listing/batch",
                         json={"shop_id": shop["id"], "action": "OFF"}).get_json()
        self.assertTrue(rb["ok"]); self.assertGreater(rb["n"], 0)
        off_n = q("SELECT COUNT(*) n FROM products_listing WHERE shop_id=? AND status='OFF'",
                  (shop["id"],), one=True)["n"]
        self.assertEqual(off_n, rb["n"])
        # 非法 action 拒绝
        self.assertFalse(self.c.post("/api/products/listing/set",
                                     json={"product_id": p["id"], "shop_id": shop["id"],
                                           "action": "XX"}).get_json()["ok"])

    # ---------- 10. 总览卡片与演示数据 ----------
    def test_10_overview_and_seed(self):
        ov = self.c.get("/api/products/overview").get_json()
        self.assertGreaterEqual(ov["spu_n"], 2)     # seed 的 SPU-TS10 + 测试的 SPU-UT01
        self.assertGreaterEqual(ov["bom_n"], 3)     # seed 2 个 + 测试 1 个
        self.assertGreater(ov["sku_n"], 8)
        self.assertGreaterEqual(ov["unmapped_n"], 1)
        # seed 幂等：重复调用不追加数据
        from app.modules.products import seed_demo
        cat_n = q("SELECT COUNT(*) n FROM products_categories", one=True)["n"]
        seed_demo()
        self.assertEqual(q("SELECT COUNT(*) n FROM products_categories", one=True)["n"], cat_n)
        # SKU 列表搜索/类目筛选可用
        d = self.c.get("/api/products/sku/list?kw=SPU-UT01").get_json()
        self.assertEqual(d["total"], 6)
        cat = q("SELECT id FROM products_categories WHERE name='服饰'", one=True)
        d2 = self.c.get(f"/api/products/sku/list?category_id={cat['id']}").get_json()
        self.assertGreater(d2["total"], 0)

    # ---------- 11. SPU 补充规格值：增量生成缺失组合 ----------
    def test_11_spu_add_spec_value(self):
        sid = q("SELECT id FROM products_spu WHERE code='SPU-UT01'", one=True)["id"]
        before = q("SELECT COUNT(*) n FROM products_sku WHERE spu_id=?", (sid,), one=True)["n"]
        self.assertEqual(before, 6)  # 颜色2 × 尺码3
        # 尺码补充 XXL → 新增 颜色2 × 1 = 2 个 SKU
        r = self.c.post(f"/api/products/spu/{sid}/add-value",
                        json={"dim": "尺码", "value": "XXL"}).get_json()
        self.assertTrue(r["ok"])
        self.assertEqual(len(r["skus"]), 2)
        after = q("SELECT COUNT(*) n FROM products_sku WHERE spu_id=?", (sid,), one=True)["n"]
        self.assertEqual(after, 8)
        for sku in r["skus"]:
            p = q("SELECT id FROM products WHERE sku=?", (sku,), one=True)
            self.assertIsNotNone(p)  # 同步进核心表
            ms = q("SELECT specs_json FROM products_sku WHERE sku=?", (sku,), one=True)
            self.assertIn("XXL", ms["specs_json"])
        # 重复值 / 不存在的维度 → 拒绝
        self.assertFalse(self.c.post(f"/api/products/spu/{sid}/add-value",
                                     json={"dim": "尺码", "value": "XXL"}).get_json()["ok"])
        self.assertFalse(self.c.post(f"/api/products/spu/{sid}/add-value",
                                     json={"dim": "材质", "value": "纯棉"}).get_json()["ok"])
        # SPU 详情接口能看到 8 个 SKU 且 dims 已含 XL
        det = self.c.get(f"/api/products/spu/{sid}").get_json()
        self.assertEqual(len(det["skus"]), 8)
        size_dim = next(t for t in det["spu"]["dims"] if t["name"] == "尺码")
        self.assertIn("XXL", size_dim["values"])

    # ---------- 12. 商品资料维护（业务动作写核心表 + 留痕） ----------
    def test_12_sku_update(self):
        p = q("SELECT id FROM products WHERE sku='SKU-IMP1'", one=True)
        r = self.c.post(f"/api/products/sku/{p['id']}/update",
                        json={"price": 88.8, "cost": 30, "safety_stock": 15}).get_json()
        self.assertTrue(r["ok"])
        row = q("SELECT * FROM products WHERE id=?", (p["id"],), one=True)
        self.assertEqual((row["price"], row["cost"], row["safety_stock"]), (88.8, 30, 15))
        self.assertIsNotNone(q("""SELECT 1 FROM events WHERE kind='products'
                                  AND message LIKE '%SKU-IMP1%' LIMIT 1""", one=True))
        # 非法值拒绝
        self.assertFalse(self.c.post(f"/api/products/sku/{p['id']}/update",
                                     json={"price": 0}).get_json()["ok"])
        self.assertFalse(self.c.post(f"/api/products/sku/{p['id']}/update",
                                     json={"price": "abc"}).get_json()["ok"])
        self.assertFalse(self.c.post(f"/api/products/sku/{p['id']}/update",
                                     json={"safety_stock": -1}).get_json()["ok"])
        self.assertFalse(self.c.post("/api/products/sku/999999/update",
                                     json={"price": 1}).get_json()["ok"])

    # ---------- 13. 组合装库存预警任务（写核心 alerts，去重不重复报） ----------
    def test_13_combo_stock_alert(self):
        # test_05 已把 CMB-UT1 可售压到 3（< 阈值 5）
        bid = q("SELECT id FROM products_bom WHERE sku='CMB-UT1'", one=True)["id"]
        self.assertLess(_combo_available(bid), 5)
        n1 = _job_combo_alert()
        self.assertGreaterEqual(n1, 1)
        open_n = q("""SELECT COUNT(*) n FROM alerts WHERE atype='COMBO_STOCK'
                      AND title LIKE '%CMB-UT1%' AND status='OPEN'""", one=True)["n"]
        self.assertEqual(open_n, 1)
        # 再跑一次不重复报警
        _job_combo_alert()
        open_n2 = q("""SELECT COUNT(*) n FROM alerts WHERE atype='COMBO_STOCK'
                       AND title LIKE '%CMB-UT1%' AND status='OPEN'""", one=True)["n"]
        self.assertEqual(open_n2, 1)
        al = self.c.get("/api/products/bom/alerts").get_json()
        self.assertTrue(any("CMB-UT1" in a["title"] for a in al["rows"]))

    # ---------- 14. 映射导出 CSV + 导入更新模式 ----------
    def test_14_mapping_export_and_import_update(self):
        resp = self.c.get("/api/products/mappings/export.csv")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/csv", resp.headers["Content-Type"])
        lines = resp.get_data(as_text=True).strip().splitlines()
        self.assertEqual(lines[0].strip(), "sku,shop_code,platform,platform_item_id,platform_sku_id")
        map_n = q("SELECT COUNT(*) n FROM products_mappings", one=True)["n"]
        self.assertEqual(len(lines) - 1, map_n)
        # 导入更新模式：同 SKU 不再拒绝而是更新资料
        csv_text = "sku,name,category,price,cost\nSKU-IMP1,导入测试A 米白 改,家居,99.9,33"
        r0 = self.c.post("/api/products/import", json={"csv": csv_text}).get_json()
        self.assertEqual(r0["ok_n"], 0)  # 默认仍拒绝
        r1 = self.c.post("/api/products/import",
                         json={"csv": csv_text, "update_existing": True}).get_json()
        self.assertEqual(r1["ok_n"], 1)
        row = q("SELECT name,price,cost FROM products WHERE sku='SKU-IMP1'", one=True)
        self.assertEqual((row["name"], row["price"], row["cost"]), ("导入测试A 米白 改", 99.9, 33))
        # 更新模式不会新增商品行
        self.assertEqual(q("SELECT COUNT(*) n FROM products WHERE sku='SKU-IMP1'", one=True)["n"], 1)

    # ---------- 15. 规格维度模板：seed 内置 + 增删 + 校验 ----------
    def test_15_dim_templates(self):
        d = self.c.get("/api/products/dim-templates").get_json()
        names = [t["name"] for t in d["rows"]]
        self.assertIn("服装标准", names)  # seed 内置模板
        tpl = next(t for t in d["rows"] if t["name"] == "服装标准")
        self.assertEqual([dm["name"] for dm in tpl["dims"]], ["颜色", "尺码"])
        r = self.c.post("/api/products/dim-templates", json={
            "name": "杯具容量", "dims": [{"name": "容量", "values": ["350ml", "500ml"]}]}).get_json()
        self.assertTrue(r["ok"])
        # 重名 / 空维度拒绝
        self.assertFalse(self.c.post("/api/products/dim-templates", json={
            "name": "杯具容量", "dims": [{"name": "容量", "values": ["1L"]}]}).get_json()["ok"])
        self.assertFalse(self.c.post("/api/products/dim-templates", json={
            "name": "坏模板", "dims": [{"name": "", "values": []}]}).get_json()["ok"])
        self.assertTrue(self.c.post(f"/api/products/dim-templates/{r['id']}/delete").get_json()["ok"])
        self.assertIsNone(q("SELECT 1 FROM products_dim_templates WHERE id=?", (r["id"],), one=True))

    # ---------- 16. 类目移动：合法移动 / 深度超限 / 环 校验 ----------
    def test_16_category_move(self):
        a = self.c.post("/api/products/categories", json={"name": "移动测试A", "parent_id": 0}).get_json()
        b = self.c.post("/api/products/categories", json={"name": "移动测试B", "parent_id": a["id"]}).get_json()
        c3 = self.c.post("/api/products/categories", json={"name": "移动测试C", "parent_id": b["id"]}).get_json()
        top = self.c.post("/api/products/categories", json={"name": "移动测试新家", "parent_id": 0}).get_json()
        # 带子树移动会超过三级 → 拒绝（A 子树深 3，挂到 top 下变 4 级）
        r = self.c.post(f"/api/products/categories/{a['id']}/move",
                        json={"parent_id": top["id"]}).get_json()
        self.assertFalse(r["ok"])
        # 环：父移动到自己的子孙下 → 拒绝
        self.assertFalse(self.c.post(f"/api/products/categories/{a['id']}/move",
                                     json={"parent_id": c3["id"]}).get_json()["ok"])
        # 合法：叶子 C 移到 top 下，层级重算为 2
        r2 = self.c.post(f"/api/products/categories/{c3['id']}/move",
                         json={"parent_id": top["id"]}).get_json()
        self.assertTrue(r2["ok"]); self.assertEqual(r2["level"], 2)
        row = q("SELECT parent_id,level FROM products_categories WHERE id=?", (c3["id"],), one=True)
        self.assertEqual((row["parent_id"], row["level"]), (top["id"], 2))
        # 带子树的 B（深 2）移到 top 下：B→2 级、原 C 位置已空，合法
        r3 = self.c.post(f"/api/products/categories/{b['id']}/move",
                         json={"parent_id": top["id"]}).get_json()
        self.assertTrue(r3["ok"])
        self.assertEqual(q("SELECT level FROM products_categories WHERE id=?",
                           (b["id"],), one=True)["level"], 2)

    # ---------- 17. 组合装配方调整：成本重算 + 校验 ----------
    def test_17_bom_update(self):
        bid = q("SELECT id FROM products_bom WHERE sku='CMB-UT1'", one=True)["id"]
        t002 = q("SELECT id,cost FROM products WHERE sku='SKU-T002'", one=True)
        h102 = q("SELECT id,cost FROM products WHERE sku='SKU-H102'", one=True)
        r = self.c.post(f"/api/products/bom/{bid}/update", json={
            "components": [{"sku": "SKU-T002", "qty": 2}, {"sku": "SKU-H102", "qty": 1}]}).get_json()
        self.assertTrue(r["ok"])
        expect_cost = round(t002["cost"] * 2 + h102["cost"], 2)
        self.assertEqual(r["cost"], expect_cost)
        # 核心商品成本同步重算
        combo = q("""SELECT p.cost FROM products p JOIN products_bom b ON b.product_id=p.id
                     WHERE b.id=?""", (bid,), one=True)
        self.assertEqual(combo["cost"], expect_cost)
        items = q("SELECT component_product_id,qty FROM products_bom_items WHERE bom_id=?", (bid,))
        self.assertEqual({(i["component_product_id"], i["qty"]) for i in items},
                         {(t002["id"], 2), (h102["id"], 1)})
        # 嵌套组合 / 未知 SKU / 空清单 拒绝
        self.assertFalse(self.c.post(f"/api/products/bom/{bid}/update", json={
            "components": [{"sku": "CMB-T3", "qty": 1}]}).get_json()["ok"])
        self.assertFalse(self.c.post(f"/api/products/bom/{bid}/update", json={
            "components": [{"sku": "SKU-NOPE", "qty": 1}]}).get_json()["ok"])
        self.assertFalse(self.c.post(f"/api/products/bom/{bid}/update",
                                     json={"components": []}).get_json()["ok"])

    # ---------- 18. 结构统计：总数一致、类目/品牌/覆盖率字段完整 ----------
    def test_18_stats(self):
        st = self.c.get("/api/products/stats").get_json()
        self.assertEqual(st["total"], q("SELECT COUNT(*) n FROM products", one=True)["n"])
        self.assertTrue(any(c["name"] == "服饰" and c["sku_n"] > 0 for c in st["by_cat"]))
        self.assertTrue(any(c["name"] == "组合装" and c["sku_n"] >= 3 for c in st["by_cat"]))
        self.assertEqual(len(st["coverage"]),
                         q("SELECT COUNT(*) n FROM shops WHERE enabled=1", one=True)["n"])
        for c in st["coverage"]:
            self.assertEqual(c["total"], st["total"])
            self.assertLessEqual(c["mapped"], c["total"])
            self.assertAlmostEqual(c["pct"], round(c["mapped"] * 100.0 / c["total"], 1))
        self.assertTrue(any(b["name"] == "简研 BASIC" for b in st["by_brand"]))

    # ---------- 19. 类目同级排序：上移/下移交换顺序，边界拒绝 ----------
    def test_19_category_sort(self):
        p = self.c.post("/api/products/categories", json={"name": "排序父", "parent_id": 0}).get_json()
        c1 = self.c.post("/api/products/categories", json={"name": "排序1", "parent_id": p["id"]}).get_json()
        c2 = self.c.post("/api/products/categories", json={"name": "排序2", "parent_id": p["id"]}).get_json()
        c3 = self.c.post("/api/products/categories", json={"name": "排序3", "parent_id": p["id"]}).get_json()

        def order():
            return [r["name"] for r in q(
                "SELECT name FROM products_categories WHERE parent_id=? ORDER BY sort,id", (p["id"],))]
        self.assertEqual(order(), ["排序1", "排序2", "排序3"])
        # 排序3 上移一位
        self.assertTrue(self.c.post(f"/api/products/categories/{c3['id']}/sort",
                                    json={"direction": "up"}).get_json()["ok"])
        self.assertEqual(order(), ["排序1", "排序3", "排序2"])
        # 排序1 下移一位
        self.assertTrue(self.c.post(f"/api/products/categories/{c1['id']}/sort",
                                    json={"direction": "down"}).get_json()["ok"])
        self.assertEqual(order(), ["排序3", "排序1", "排序2"])
        # 边界：第一个再上移 / 最后一个再下移 → 拒绝且顺序不变
        self.assertFalse(self.c.post(f"/api/products/categories/{c3['id']}/sort",
                                     json={"direction": "up"}).get_json()["ok"])
        self.assertFalse(self.c.post(f"/api/products/categories/{c2['id']}/sort",
                                     json={"direction": "down"}).get_json()["ok"])
        self.assertEqual(order(), ["排序3", "排序1", "排序2"])
        # 非法参数
        self.assertFalse(self.c.post(f"/api/products/categories/{c1['id']}/sort",
                                     json={"direction": "left"}).get_json()["ok"])


if __name__ == "__main__":
    unittest.main()
